"""Troubleshooting tools for IXP staff.

1. :func:`prefix_diagnosis` - why the route servers filter a member's prefixes: every filtered route
   with IXP Manager's reason (``RS_ASN:1101:x``), checked live against the IRR and RPKI, a verdict
   ("the member must fix X" / "IXP Manager has not picked up the fix") and the text to send them.
2. :func:`p2p_diagnosis` - why one member's P2P graphs are wrong: its port counters (MRTG) against
   what sFlow recorded, per direction, per port, with the fix and the Junos commands.
3. :func:`accuracy_plan` - the same measurement for every member port on the exchange, grouped by
   switch and ranked by the traffic sFlow misses: what to change on which device, in order.
4. :func:`onboarding_check` - is a new member's connection complete: ports, VLAN interface, MACs,
   traffic, sFlow, route-server sessions, IRR, PeeringDB.

How the P2P measurement works: IXP Manager draws both member graphs from the switch port's point of
view - *in* is what the member sends into the exchange (the sFlow handler counts a sample as *in*
for its source MAC). sFlow samples at ingress, so a member's sFlow *in* is sampled on its own ports:
sFlow in / port counter in says whether *its* ports are sampled (about 0: no sFlow on the port or its
MAC is unknown; well above 1: the switch reports a sampling rate it does not use). The *out*
direction is sampled on the senders' ports, so a low out ratio means *other* members' ports lack
sFlow - an exchange-wide problem, which the accuracy plan locates.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import ExternalObject, Integration, IxpMember, RouteServerClient
from app.services.integrations import lookups
from app.services.integrations.ixpmanager import FILTER_CODES, BirdseyeClient, _decode_communities

log = logging.getLogger(__name__)


def _h(why: str, fix: str, customer: str) -> dict[str, str]:
    return {"why": why, "fix": fix, "customer": customer}


# IXP Manager's route-server template, RS_ASN:1101:x. "fix" is for staff, "customer" what the member
# is asked to do.
CODE_HELP: dict[int, dict[str, str]] = {
    1: _h(
        "The prefix is longer than the route servers accept (IPv4 longer than /24, IPv6 longer than /48).",
        "Nothing to change at the IXP: the member sends a more-specific the route servers do not take.",
        "announce the covering /24 (IPv4) or /48 (IPv6) instead of the more-specific",
    ),
    2: _h(
        "The prefix is shorter than the route servers accept.",
        "The member announces a very short prefix (a default route or a leak); it must stop.",
        "do not announce default routes or very short aggregates to the route servers",
    ),
    3: _h(
        "The prefix is a bogon: private, reserved or documentation address space.",
        "The member leaks internal or unallocated space; it must filter it outbound.",
        "filter private and reserved address space on your sessions to the route servers",
    ),
    4: _h(
        "The AS path contains a bogon ASN (private 64512-65534 or 4200000000+, AS23456, AS0 ...).",
        "The member leaks routes with private ASNs; it must strip them or filter these routes.",
        "strip private ASNs (remove-private-as) or stop announcing routes that carry them",
    ),
    5: _h(
        "The AS path is longer than the route servers allow.",
        "Usually excessive prepending or a leak; the member must shorten it.",
        "reduce prepending on these routes towards the route servers",
    ),
    6: _h(
        "The AS path is empty.",
        "A misconfigured session; the member must send its own ASN in the path.",
        "announce these routes with your ASN in the AS path",
    ),
    7: _h(
        "The first AS in the path is not the member's ASN.",
        "The member's router does not prepend its own ASN (local-as / transparent-as settings).",
        "make sure your ASN is the first AS in the path (check local-as / transparent-as settings)",
    ),
    8: _h(
        "The BGP next hop is not the member's own peering address.",
        "The member sets a third-party next hop (another router or another member's IP).",
        "use next-hop-self on your sessions to the route servers",
    ),
    9: _h(
        "IRR: the prefix is not in the prefix list built from the member's AS-SET.",
        "See the IRR check: the route object is missing, or IXP Manager has not refreshed since.",
        "create a route/route6 object for the prefix with the correct origin AS in an IRR we use",
    ),
    10: _h(
        "IRR: the origin AS is not in the member's AS-SET.",
        "See the IRR check: the AS-SET lacks this ASN, or IXP Manager has not refreshed since.",
        "add the origin AS to your AS-SET (and keep the AS-SET up to date in PeeringDB and with us)",
    ),
    11: _h(
        "IRR: the prefix has no route object for the AS that originates it.",
        "The route object exists for another origin, or not at all; the member must register it.",
        "register a route/route6 object for the prefix with the announcing AS as origin",
    ),
    12: _h(
        "RPKI unknown: no ROA covers the prefix, and the route servers filter RPKI-unknown routes.",
        "The holder of the address space has to create a ROA.",
        "create a ROA for the prefix at your RIR",
    ),
    13: _h(
        "RPKI invalid: a ROA exists, but for another origin AS or a shorter max length.",
        "The address holder must correct the ROA, or the member its announcement.",
        "correct the ROA (origin AS / max length) or announce the prefix exactly as the ROA allows",
    ),
    14: _h(
        "A transit-free network's ASN is in the path: the member leaks routes from a transit provider.",
        "A route leak: the member must send only its own and its customers' routes.",
        "send the route servers only your own and your customers' routes (transit routes leak)",
    ),
    15: _h(
        "The route carries more BGP communities than the route servers accept.",
        "The member must strip communities before announcing to the route servers.",
        "strip unneeded communities on announcements to the route servers",
    ),
}

STALE_IRR = (
    "Refresh IXP Manager's IRRDB data for the member, regenerate the route-server config and reload the session."
)


def _table(protocol: str) -> str:
    """IXP Manager names a client's BGP protocol pb_<vli>_as<asn> and its table t_<vli>_as<asn>."""
    return "t_" + protocol[3:] if protocol.startswith("pb_") else protocol


def _origin(path: list) -> int | None:
    for a in reversed(path or []):
        try:
            return int(str(a).strip("{}").split(",")[-1])
        except ValueError:
            continue
    return None


def _demo(i: Integration | None) -> bool:
    return bool(i is not None and (i.options or {}).get("demo"))


class _DemoBirdseye:
    def filtered_routes(self, protocol: str, rs_asn: int | None = None) -> list[dict]:
        from app.services.demo import demo_filtered_routes

        return demo_filtered_routes(protocol)


def _birdseye(i: Integration):
    return _DemoBirdseye() if _demo(i) else BirdseyeClient(i.base_url)


def _rs_integrations(db: Session, tenant_id) -> list[Integration]:
    rows = db.scalars(select(Integration).where(Integration.tenant_id == tenant_id, Integration.kind == "birdseye"))
    return [i for i in rows if i.enabled or _demo(i)]


def _ixpm(db: Session, tenant_id) -> Integration | None:
    return db.scalar(
        select(Integration)
        .where(Integration.tenant_id == tenant_id, Integration.kind == "ixpmanager", Integration.enabled)
        .order_by(Integration.created_at)
        .limit(1)
    )


def _member(db: Session, tenant_id, asn: int) -> IxpMember | None:
    return db.scalar(select(IxpMember).where(IxpMember.tenant_id == tenant_id, IxpMember.asn == asn))


def _sessions(db: Session, tenant_id, asn: int) -> list[RouteServerClient]:
    stmt = (
        select(RouteServerClient)
        .where(RouteServerClient.tenant_id == tenant_id, RouteServerClient.asn == asn)
        .order_by(RouteServerClient.route_server, RouteServerClient.protocol_name)
    )
    return list(db.scalars(stmt))


def _as_macro(m: IxpMember | None, asn: int) -> str:
    for c in (m.connections if m else None) or []:
        for v in c.get("vlans") or []:
            if v.get("as_macro"):
                return str(v["as_macro"]).split()[0]
    return f"AS{asn}"


def _lookups_enabled(*integrations: Integration | None) -> bool:
    return get_settings().ixp_tools_external_lookups and not any(_demo(i) for i in integrations)


def _verdict(who: str, text: str) -> dict:
    return {"who": who, "text": text}


# --- 1. prefix-filter diagnosis -------------------------------------------------------------------


def prefix_diagnosis(db: Session, tenant_id, asn: int, lookups_on: bool = True, limit: int = 500) -> dict:
    """Every route the route servers filtered for ``asn``, why, and what to do about it."""
    member = _member(db, tenant_id, asn)
    rs_ints = _rs_integrations(db, tenant_id)
    sessions = _sessions(db, tenant_id, asn)
    out: dict[str, Any] = {
        "asn": asn,
        "member": member.name if member else None,
        "as_set": _as_macro(member, asn),
        "sessions": [
            {
                "route_server": c.route_server,
                "protocol": c.protocol_name,
                "afi": c.address_family,
                "neighbor": c.neighbor_address,
                "state": c.state,
                "accepted": c.prefixes_accepted,
                "filtered": c.prefixes_filtered,
            }
            for c in sessions
        ],
        "total": 0,
        "routes": [],
        "by_reason": [],
        "actions": [],
        "customer_message": None,
        "commands": [],
        "lookups": None,
        "error": None,
    }
    if not rs_ints:
        out["error"] = (
            "No route server is connected: add a birdseye integration per route server and address family "
            "(Integrations -> Add integration -> birdseye; URL = the router's API URL in IXP Manager, "
            "option rs_asn = the route servers' ASN)."
        )
        return out
    if not sessions:
        out["error"] = (
            f"AS{asn} has no session on any connected route server (or the route-server integrations have not "
            "synced yet). The onboarding check shows whether it should have one."
        )
        return out
    by_rs = {(i.options or {}).get("name") or i.name: i for i in rs_ints}
    routes: list[dict] = []
    errors: list[str] = []
    for c in sessions:
        i = by_rs.get(c.route_server)
        if i is None:
            continue
        rs_asn = (i.options or {}).get("rs_asn")
        try:
            raw = _birdseye(i).filtered_routes(c.protocol_name, rs_asn)
        except Exception as e:  # noqa: BLE001 - a looking-glass failure is reported, not raised
            errors.append(f"{c.route_server}: could not read filtered routes ({e})")
            continue
        for r in raw:
            codes, rpki = _decode_communities(r, rs_asn)
            if codes:
                routes.append(_route_row(r, c, rs_asn, codes, rpki))
    out["error"] = "; ".join(errors) or None
    routes.sort(key=lambda r: (r["codes"], r["prefix"] or ""))
    out["total"] = len(routes)
    routes = routes[:limit]
    out["lookups"] = _run_lookups(routes, out["as_set"], asn, lookups_on and _lookups_enabled(*rs_ints))
    for r in routes:
        _route_checks(r, asn)
        if r["verdict"] is None:
            code = r["codes"][0]
            r["verdict"] = _verdict("member", CODE_HELP.get(code, {}).get("fix") or FILTER_CODES.get(code, ""))
    out["routes"] = routes
    counts: dict[int, int] = defaultdict(int)
    for r in routes:
        for x in r["codes"]:
            counts[x] += 1
    out["by_reason"] = [
        {"code": x, "reason": FILTER_CODES.get(x, f"code {x}"), "count": n, **CODE_HELP.get(x, {})}
        for x, n in sorted(counts.items(), key=lambda kv: -kv[1])
    ]
    out["actions"] = _actions(routes, asn)
    out["customer_message"] = _customer_message(out, routes, asn)
    out["commands"] = _rs_commands(routes, asn, out["as_set"])
    return out


def _route_row(r: dict, c: RouteServerClient, rs_asn, codes: set[int], rpki) -> dict:
    bgp = r.get("bgp") or {}
    path = bgp.get("as_path") or []
    return {
        "route_server": c.route_server,
        "protocol": c.protocol_name,
        "table": _table(c.protocol_name),
        "rs_asn": rs_asn,
        "prefix": r.get("network") or r.get("prefix"),
        "as_path": [str(a) for a in path],
        "origin": _origin(path),
        "next_hop": bgp.get("next_hop"),
        "peer_ip": c.neighbor_address,
        "codes": sorted(codes),
        "reasons": [FILTER_CODES.get(x, f"code {x}") for x in sorted(codes)],
        "rpki": rpki,
        "checks": [],
        "verdict": None,
    }


def _run_lookups(routes: list[dict], as_set: str, asn: int, run: bool) -> dict:
    lk: dict[str, Any] = {"enabled": run, "irr_server": None, "as_set_members": None, "errors": []}
    if not run or not routes:
        return lk
    s = get_settings()
    lk["irr_server"] = f"{s.irr_whois_host} ({s.irr_sources})"
    need_irr = [r for r in routes if set(r["codes"]) & {9, 10, 11}]
    if need_irr:
        try:
            with lookups.irr_client() as irr:
                members = irr.as_set_members(as_set)
                lk["as_set_members"] = len(members) if members is not None else None
                if members is None:
                    lk["errors"].append(f"{as_set} does not exist in the IRR sources queried")
                for r in need_irr[:200]:
                    _irr_checks(irr, r, as_set, members)
        except lookups.IrrError as e:
            lk["errors"].append(str(e))
    need_rpki = [r for r in routes if set(r["codes"]) & {12, 13}][:100]
    if need_rpki:
        with ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(lambda r: lookups.rpki_validation(r["origin"] or asn, r["prefix"]), need_rpki))
        for r, res in zip(need_rpki, results, strict=True):
            _rpki_check(r, res)
    return lk


def _irr_checks(irr: lookups.IrrClient, r: dict, as_set: str, members: set[int] | None) -> None:
    origin, prefix = r["origin"], r["prefix"]
    if 10 in r["codes"] and origin is not None and members is not None:
        found = origin in members
        r["checks"].append(
            {
                "check": "origin in AS-SET",
                "ok": found,
                "detail": f"AS{origin} {'IS' if found else 'is not'} in {as_set} ({len(members)} ASNs)",
            }
        )
        if found:
            r["verdict"] = _verdict(
                "ixp",
                f"{as_set} now contains AS{origin}, yet the route server still filters the route: IXP Manager's "
                f"IRRDB data or the route-server config predates the change. {STALE_IRR}",
            )
        else:
            r["verdict"] = _verdict(
                "member",
                f"The member must add AS{origin} to {as_set} (or stop announcing the route if AS{origin} is not "
                "its customer). If the member uses another AS-SET, update it in IXP Manager.",
            )
    if not (set(r["codes"]) & {9, 11}) or origin is None or not prefix:
        return
    fam = 6 if ":" in prefix else 4
    obj_kind = "route6" if fam == 6 else "route"
    try:
        objs = irr.origin_routes(origin, fam)
    except lookups.IrrError as e:
        r["checks"].append({"check": "route object", "ok": None, "detail": str(e)})
        return
    how, obj = lookups.route_object_match(prefix, objs)
    if how == "exact":
        r["checks"].append({"check": "route object", "ok": True, "detail": f"{obj_kind} {obj} origin AS{origin}"})
        if members is None or origin in members:
            r["verdict"] = _verdict(
                "ixp",
                f"The IRR now has {prefix} with origin AS{origin}, yet the route server still filters it: IXP "
                f"Manager's prefix list or the route-server config is older than the route object. {STALE_IRR}",
            )
        else:
            r["verdict"] = _verdict(
                "member", f"The route object exists, but AS{origin} is not in the member's AS-SET: add it."
            )
    elif how == "covered":
        r["checks"].append(
            {"check": "route object", "ok": False, "detail": f"no exact object; covering {obj} (AS{origin})"}
        )
        r["verdict"] = _verdict(
            "member",
            f"Only the covering {obj} is registered. Register {prefix} with origin AS{origin} - or, if the "
            "member may announce more-specifics, allow them for the member in IXP Manager.",
        )
    else:
        r["checks"].append(
            {"check": "route object", "ok": False, "detail": f"no {obj_kind} object for {prefix} / AS{origin}"}
        )
        r["verdict"] = _verdict(
            "member",
            f"No {obj_kind} object for {prefix} with origin AS{origin} in the IRR sources we use: "
            "the member must create one.",
        )


def _rpki_check(r: dict, res: dict) -> None:
    if res.get("error"):
        r["checks"].append({"check": "RPKI", "ok": None, "detail": res["error"]})
        return
    status = res["status"]
    roas = ", ".join(f"{x['prefix']} AS{x['origin']} maxlen {x['max_length']}" for x in res["roas"][:5])
    roas = roas or "no ROA"
    r["checks"].append({"check": "RPKI", "ok": status == "valid", "detail": f"{status} ({roas})"})
    if status == "valid":
        r["verdict"] = _verdict(
            "ixp",
            "RPKI says valid now: the route servers' validator (RTR) is behind or the ROA changed recently - "
            "reload the session once the validator has the new ROA.",
        )
    elif status in ("invalid", "invalid_asn", "invalid_length"):
        what = {
            "invalid_length": "the ROA's max length is shorter than the prefix",
            "invalid_asn": "the ROA authorises another origin AS",
        }.get(status, "no ROA matches origin and length")
        r["verdict"] = _verdict("member", f"RPKI invalid: {what} ({roas}). The address holder must fix the ROA.")
    else:
        r["verdict"] = _verdict("member", "No ROA covers the prefix: the address holder should create one.")


def _route_checks(r: dict, asn: int) -> None:
    codes = set(r["codes"])
    if 7 in codes and r["as_path"]:
        r["checks"].append(
            {"check": "first AS", "ok": False, "detail": f"path starts with AS{r['as_path'][0]}, member is AS{asn}"}
        )
    if 8 in codes:
        r["checks"].append(
            {"check": "next hop", "ok": False, "detail": f"next hop {r['next_hop']}, peering IP {r['peer_ip']}"}
        )


def _actions(routes: list[dict], asn: int) -> list[dict]:
    ixp = [r for r in routes if r["verdict"]["who"] == "ixp"]
    member = [r for r in routes if r["verdict"]["who"] == "member"]
    acts = []
    if ixp:
        acts.append(
            {
                "who": "ixp",
                "title": f"{len(ixp)} route(s) are filtered on stale data - fix on our side",
                "steps": [
                    f"On the IXP Manager server: php artisan irrdb:update-asn-db {asn} && "
                    f"php artisan irrdb:update-prefix-db {asn}",
                    "Regenerate and apply the route-server configs (your reconfigure script or its cron job)",
                    "Then on each route server: birdc reload in <protocol> (see Commands)",
                ],
            }
        )
    if member:
        acts.append(
            {
                "who": "member",
                "title": f"{len(member)} route(s) need a change by the member",
                "steps": ["Send the member the message below; re-run this diagnosis once they confirm."],
            }
        )
    if not routes:
        acts.append({"who": "none", "title": "Nothing is filtered for this member", "steps": []})
    return acts


def _customer_message(out: dict, routes: list[dict], asn: int) -> str | None:
    member = [r for r in routes if r["verdict"]["who"] == "member"]
    if not member:
        return None
    groups: dict[int, list[str]] = defaultdict(list)
    for r in member:
        groups[r["codes"][0]].append(r["prefix"])
    lines = [
        f"Hello {out['member'] or f'AS{asn}'},",
        "",
        f"our route servers currently filter {len(member)} of the prefixes AS{asn} announces to them, so other "
        "members do not receive them:",
        "",
    ]
    for code, prefixes in sorted(groups.items()):
        shown = ", ".join(prefixes[:20]) + (f" and {len(prefixes) - 20} more" if len(prefixes) > 20 else "")
        lines.append(f"- {FILTER_CODES.get(code, f'code {code}')}: {shown}")
        if CODE_HELP.get(code, {}).get("customer"):
            lines.append(f"  Please {CODE_HELP[code]['customer']}.")
    lines += [
        "",
        f"We build the route-server filters from your AS-SET {out['as_set']} in the IRR. Changes are picked up "
        "automatically within a few hours; tell us once they are in place and we will refresh straight away.",
    ]
    return "\n".join(lines)


def _rs_commands(routes: list[dict], asn: int, as_set: str) -> list[str]:
    cmds: list[str] = []
    seen: set[str] = set()
    for r in routes:
        if r["protocol"] in seen:
            continue
        seen.add(r["protocol"])
        lc = f"({r['rs_asn'] or 'RS_ASN'}, 1101, *)"
        cmds += [
            f"# {r['route_server']}: the filtered routes as the route server holds them",
            f"birdc show route table {r['table']} where bgp_large_community ~ [{lc}] all",
            f"birdc reload in {r['protocol']}    # after IXP Manager / the IRR is fixed",
        ]
    s = get_settings()
    irr = f"bgpq4 -h {s.irr_whois_host} -S {s.irr_sources}"
    cmds += ["# the IRR, as IXP Manager queries it", f"{irr} -t {as_set}    # ASNs in the AS-SET"]
    for o in sorted({r["origin"] for r in routes if r["origin"]})[:5]:
        cmds.append(f"{irr} -4 -l pl AS{o}    # route objects of AS{o}")
    return cmds


# --- P2P measurement ----------------------------------------------------------------------------

# below this average the port carries too little to judge (bits/s)
QUIET_BPS = 5_000_000


def _grapher(i: Integration):
    from app.services.integrations.grapher import Grapher

    return Grapher(i)


def _stat(g, graph: str, params: dict) -> tuple[float | None, float | None, str | None]:
    from app.services.integrations.grapher import GraphError

    try:
        st = g.statistics(graph, params) or {}
    except GraphError as e:
        return None, None, str(e)
    return st.get("averagein"), st.get("averageout"), None


def _ratio(sflow: float | None, mrtg: float | None) -> float | None:
    if sflow is None or not mrtg:
        return None
    return round(sflow / mrtg, 3)


def _ifnames(m: dict) -> list[str]:
    return [p["ifname"] for p in m.get("interfaces") or [] if p.get("ifname")]


def measure_connection(g, conn: dict, period: str = "day") -> dict:
    """Port counters (MRTG on the virtual interface: all LAG members) against sFlow (its VLAN
    interfaces, IPv4 + IPv6) for one member connection, per direction."""
    base = {"period": period, "category": "bits"}
    m: dict[str, Any] = {
        "vi_id": conn.get("vi_id"),
        "switch": conn.get("switch"),
        "lag": conn.get("lag"),
        "interfaces": conn.get("interfaces") or [],
        "capacity_mbps": sum((p.get("speed_mbps") or 0) for p in conn.get("ports") or []) or None,
        "vlans": [],
        "mrtg_in": None,
        "mrtg_out": None,
        "sflow_in": None,
        "sflow_out": None,
        "errors": [],
    }
    if conn.get("vi_id"):
        m["mrtg_in"], m["mrtg_out"], err = _stat(g, "virtualinterface", {**base, "id": conn["vi_id"]})
        if err:
            m["errors"].append(f"port counters: {err}")
    s_in = s_out = 0.0
    any_sflow = False
    for v in conn.get("vlans") or []:
        m["vlans"].append(
            {
                "vlan": v.get("vlan"),
                "tag": v.get("tag"),
                "vli_id": v.get("vli_id"),
                "vlaninterfaceid": v.get("vlaninterfaceid") or v.get("vli_id"),
                "macs": v.get("macs"),
                "ipv4": v.get("ipv4"),
                "ipv6": v.get("ipv6"),
            }
        )
        if not v.get("vli_id"):
            continue
        for proto in ("ipv4", "ipv6"):
            si, so, err = _stat(g, "vlaninterface", {**base, "id": v["vli_id"], "protocol": proto})
            if err:
                m["errors"].append(f"sFlow {proto}: {err}")
                continue
            any_sflow = True
            s_in += si or 0
            s_out += so or 0
    if any_sflow:
        m["sflow_in"], m["sflow_out"] = s_in, s_out
    m["ratio_in"] = _ratio(m["sflow_in"], m["mrtg_in"])
    m["ratio_out"] = _ratio(m["sflow_out"], m["mrtg_out"])
    m["verdict"] = classify(m)
    return m


def classify(m: dict) -> dict:
    """What a connection's measurement says about its own ports (the *in* direction)."""
    if m["vlans"] and not any(v.get("vli_id") for v in m["vlans"]):
        return {
            "status": "no_mac",
            "text": "IXP Manager has no MAC address for this member's VLAN interface, so the sFlow handler cannot "
            "attribute any of its traffic: none of its member or P2P graphs can show it.",
        }
    mi, r = m.get("mrtg_in"), m.get("ratio_in")
    if mi is None:
        return {"status": "unknown", "text": "No port counters (MRTG) for this connection: cannot judge."}
    if mi < QUIET_BPS:
        return {"status": "quiet", "text": "The port carries too little traffic to judge sFlow accuracy."}
    if r is None or r < 0.05:
        return {
            "status": "no_sflow",
            "text": "sFlow records (almost) nothing of what this member sends: its port(s) are not sFlow-enabled, "
            "or the switch's sFlow does not reach the collector.",
        }
    if r < 0.85:
        return {
            "status": "partial",
            "text": f"sFlow records {r:.0%} of what this member sends: some ports (LAG members) lack sFlow, the "
            "switch drops samples, or the traffic goes to MACs IXP Manager does not know.",
        }
    if r > 1.15:
        return {
            "status": "over",
            "text": f"sFlow records {r:.0%} of what this member sends: the switch reports a higher sampling rate "
            "than it samples at (adaptive sampling), or the port is sampled twice.",
        }
    return {"status": "ok", "text": f"sFlow records {r:.0%} of what this member sends - its ports are sampled."}


def junos_for(m: dict, member: str) -> list[str]:
    """Device commands for one connection's verdict (the forms used in tools/p2p/sflow-ports.py)."""
    st = m["verdict"]["status"]
    names = _ifnames(m)
    sw = m.get("switch") or "the switch"
    if st in ("no_sflow", "partial"):
        if not names:
            return [f"# {sw}: port names unknown (sync IXP Manager with a superuser key) - enable sFlow on them"]
        lag = f" - {m['lag']} members (sFlow goes on the physical members)" if m.get("lag") else ""
        return [
            f"# on {sw}{lag}",
            *[f"show sflow interface | match {n}" for n in names],
            "configure",
            *[f"set protocols sflow interfaces {n}    # {member}" for n in names],
            "commit confirmed 10",
            "# 'show sflow interface' must list the ports; then: commit",
        ]
    if st == "over":
        return [
            f"# on {sw}: compare 'Sample rate' with 'Adapted sample rate' per port",
            "show sflow interface",
            "show configuration protocols sflow | display set",
            "configure",
            "delete protocols sflow sample-rate egress",
            "set protocols sflow sample-rate ingress 20000",
            *[f"delete protocols sflow interfaces {n} sample-rate" for n in names],
            "set protocols sflow adaptive-sample-rate ?    # pick the highest value the platform accepts",
            "set protocols sflow adaptive-sample-rate 1000 fallback",
            "commit confirmed 10",
            "# 'Adapted sample rate' must equal 'Sample rate' on every port; then: commit",
        ]
    return []


def _no_mac_fix(m: dict, member: str) -> list[str]:
    out = []
    for v in m["vlans"]:
        if v.get("vli_id"):
            continue
        vlan = v.get("vlan") or v.get("tag")
        if v.get("macs"):
            out.append(
                f"VLAN {vlan}: IXP Manager lists {', '.join(v['macs'])} but its sFlow MAC table does not have it "
                "yet - sync again; if it persists, check the MAC is not on another VLAN interface."
            )
        else:
            out.append(
                f"VLAN {vlan}: add {member}'s router MAC in IXP Manager (the VLAN interface's Layer 2 addresses). "
                "Find it with 'show ethernet-switching table interface <port>' on the switch."
            )
    return out


def p2p_diagnosis(db: Session, tenant_id, asn: int, period: str = "day") -> dict:
    """Why one member's P2P graphs are inaccurate, per connection and direction."""
    i = _ixpm(db, tenant_id)
    if i is None:
        return {"asn": asn, "error": "No IXP Manager integration is configured.", "connections": []}
    member = _member(db, tenant_id, asn)
    if member is None:
        return {"asn": asn, "error": f"AS{asn} is not in IXP Manager's member export.", "connections": []}
    g = _grapher(i)
    conns = [c for c in member.connections or [] if c.get("vlans")]
    with ThreadPoolExecutor(max_workers=4) as ex:
        ms = list(ex.map(lambda c: measure_connection(g, c, period), conns))
    findings: list[dict] = []
    for m in ms:
        st = m["verdict"]["status"]
        m["commands"] = junos_for(m, member.name)
        m["fixes"] = _no_mac_fix(m, member.name)
        where = f"{m.get('switch') or 'connection'} {m.get('lag') or ', '.join(_ifnames(m))}".strip()
        if st not in ("ok", "quiet"):
            findings.append({"severity": "high", "where": where, "text": m["verdict"]["text"]})
        ro, busy = m.get("ratio_out"), (m.get("mrtg_out") or 0) >= QUIET_BPS
        if ro is not None and busy and ro < 0.85:
            findings.append(
                {
                    "severity": "medium",
                    "where": where,
                    "text": f"Of what other members send to {member.name}, sFlow records only {ro:.0%}: the senders' "
                    "ports are not all sFlow-enabled. Not fixable on this member's port - the P2P accuracy plan "
                    "lists the switches and ports.",
                }
            )
        elif ro is not None and busy and ro > 1.15:
            findings.append(
                {
                    "severity": "medium",
                    "where": where,
                    "text": f"Traffic towards {member.name} reads {ro:.0%} in sFlow: some senders' switches "
                    "over-report (adaptive sampling) - see the P2P accuracy plan.",
                }
            )
    if not conns:
        findings.append({"severity": "high", "where": "", "text": "No VLAN interface in IXP Manager's export."})
    lookup = (i.last_sync_detail or {}).get("port_lookup")
    if lookup not in (None, "ok"):
        findings.append(
            {"severity": "info", "where": "", "text": f"Switch port names are unknown ({lookup}): commands name none."}
        )
    if not findings:
        findings.append(
            {
                "severity": "ok",
                "where": "",
                "text": "Both directions match the port counters: the member's P2P graphs are as accurate as "
                "sampling allows.",
            }
        )
    return {
        "asn": asn,
        "member": member.name,
        "period": period,
        "connections": ms,
        "findings": findings,
        "explanation": "IXP Manager graphs are drawn from the switch port's view: 'in' is what the member sends. "
        "sFlow samples at ingress, so 'in' is sampled on this member's ports and 'out' on the senders' ports.",
        "error": None,
    }


# --- 3. exchange-wide accuracy plan ---------------------------------------------------------------

PLAN_SOURCE = "ixp-tools"
PLAN_TYPE = "p2p-accuracy-plan"
PROBLEMS = ("no_sflow", "partial", "over", "no_mac")


def accuracy_plan(db: Session, tenant_id, period: str = "day", workers: int = 8) -> dict:
    """Measure every member connection, then group what is wrong by switch, biggest loss first."""
    i = _ixpm(db, tenant_id)
    if i is None:
        return {"error": "No IXP Manager integration is configured.", "switches": []}
    g = _grapher(i)
    fabric = (i.last_sync_detail or {}).get("fabric") or []
    sw_info = {s.get("name"): s for f in fabric for s in f.get("switches") or []}
    items = [
        (m, c)
        for m in db.scalars(select(IxpMember).where(IxpMember.tenant_id == tenant_id))
        for c in m.connections or []
        if c.get("vlans")
    ]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        ms = list(ex.map(lambda mc: measure_connection(g, mc[1], period), items))
    by_sw: dict[str, dict] = {}
    tot_mrtg = tot_sflow = 0.0
    no_mac: list[dict] = []
    for (mem, _c), m in zip(items, ms, strict=True):
        name = m.get("switch") or "(port names unknown)"
        info = sw_info.get(name) or {}
        sw = by_sw.setdefault(
            name,
            {
                "switch": name,
                **{k: info.get(k) for k in ("hostname", "ipv4addr", "loopback_ip", "model", "os")},
                "ports": 0,
                "mrtg_in": 0.0,
                "sflow_in": 0.0,
                **{k: [] for k in PROBLEMS},
            },
        )
        sw["ports"] += 1
        st = m["verdict"]["status"]
        row = {
            "asn": mem.asn,
            "member": mem.name,
            "lag": m.get("lag"),
            "interfaces": _ifnames(m),
            "mrtg_in": m.get("mrtg_in"),
            "sflow_in": m.get("sflow_in"),
            "ratio_in": m.get("ratio_in"),
            "missed_bps": max((m.get("mrtg_in") or 0) - (m.get("sflow_in") or 0), 0) if st != "over" else 0,
        }
        if m.get("mrtg_in") and (m.get("sflow_in") is not None or st == "no_mac"):
            sw["mrtg_in"] += m["mrtg_in"]
            sw["sflow_in"] += m.get("sflow_in") or 0
            tot_mrtg += m["mrtg_in"]
            tot_sflow += m.get("sflow_in") or 0
        if st in PROBLEMS:
            sw[st].append(row)
        if st == "no_mac":
            row["fixes"] = _no_mac_fix(m, mem.name)
            no_mac.append({**row, "switch": name})
    switches = []
    for sw in by_sw.values():
        for k in PROBLEMS:
            sw[k].sort(key=lambda r: -(r["missed_bps"] or r["mrtg_in"] or 0))
        sw["ratio"] = round(sw["sflow_in"] / sw["mrtg_in"], 3) if sw["mrtg_in"] else None
        sw["missed_bps"] = sum(r["missed_bps"] for k in ("no_sflow", "partial", "no_mac") for r in sw[k])
        sw["commands"] = _switch_commands(sw)
        if any(sw[k] for k in PROBLEMS):
            switches.append(sw)
    switches.sort(key=lambda s: -s["missed_bps"])
    missed = sum(s["missed_bps"] for s in switches)
    return {
        "period": period,
        "ratio": round(tot_sflow / tot_mrtg, 3) if tot_mrtg else None,
        "potential_ratio": round(min((tot_sflow + missed) / tot_mrtg, 1.0), 3) if tot_mrtg else None,
        "ports": len(items),
        "mrtg_in": tot_mrtg,
        "sflow_in": tot_sflow,
        "missed_bps": missed,
        "counts": {k: sum(len(s[k]) for s in switches) for k in PROBLEMS},
        "switches": switches,
        "no_mac": sorted(no_mac, key=lambda r: -(r["mrtg_in"] or 0)),
        "collector_steps": [
            "After the switch changes, on the collector: tools/p2p/capture-and-audit.sh -s 300 - the "
            "'Do the samples account' section should read about 100% per agent.",
            "tools/p2p/collector-check.sh: the handler must flush every 5 minutes without socket drops.",
            "Re-run this plan the next day: the ratio should approach 0.95-1.0.",
        ],
        "error": None,
    }


def _switch_commands(sw: dict) -> list[str]:
    where = sw.get("hostname") or sw.get("ipv4addr")
    cmds = [f"# {sw['switch']}" + (f" ({where})" if where else "")]
    todo = [r for r in sw["no_sflow"] + sw["partial"] if r["interfaces"]]
    for r in sw["no_sflow"] + sw["partial"]:
        if not r["interfaces"]:
            cmds.append(f"# {r['member']} AS{r['asn']}: port name unknown - enable sFlow on its port(s)")
    over = sw["over"] or (sw.get("ratio") or 0) > 1.15
    if todo or over:
        cmds.append("configure")
    for r in todo:
        lag = f" ({r['lag']})" if r["lag"] else ""
        cmds += [f"set protocols sflow interfaces {n}    # {r['member']} AS{r['asn']}{lag}" for n in r["interfaces"]]
    if over:
        cmds += [
            "# samples over-count here: fix the rate so the switch never adapts",
            "delete protocols sflow sample-rate egress",
            "set protocols sflow sample-rate ingress 20000",
            *[f"delete protocols sflow interfaces {n} sample-rate" for r in sw["over"] for n in r["interfaces"]],
            "set protocols sflow adaptive-sample-rate 1000 fallback    # check the range with '?'",
        ]
    if todo or over:
        cmds += ["commit confirmed 10", "show sflow interface    # then: commit"]
    return cmds


def _plan_row(db: Session, tenant_id, period: str) -> ExternalObject | None:
    return db.scalar(
        select(ExternalObject).where(
            ExternalObject.tenant_id == tenant_id,
            ExternalObject.source == PLAN_SOURCE,
            ExternalObject.object_type == PLAN_TYPE,
            ExternalObject.external_id == period,
        )
    )


def store_plan(db: Session, tenant_id, period: str, payload: dict) -> None:
    from app.db.base import utcnow

    row = _plan_row(db, tenant_id, period)
    if row is None:
        row = ExternalObject(
            tenant_id=tenant_id,
            source=PLAN_SOURCE,
            object_type=PLAN_TYPE,
            external_id=period,
            display=f"P2P accuracy plan ({period})",
        )
        db.add(row)
    row.data = payload
    row.synced_at = utcnow()


def load_plan(db: Session, tenant_id, period: str) -> dict | None:
    row = _plan_row(db, tenant_id, period)
    return row.data if row is not None else None


# --- 4. onboarding check --------------------------------------------------------------------------


def _check(checks: list, area: str, status: str, title: str, detail: str = "", fix: str = "") -> None:
    checks.append({"area": area, "status": status, "title": title, "detail": detail, "fix": fix})


def _bps(v: float | None) -> str:
    if v is None:
        return "-"
    for unit, div in (("Gb/s", 1e9), ("Mb/s", 1e6), ("kb/s", 1e3)):
        if v >= div:
            return f"{v / div:.1f} {unit}"
    return f"{v:.0f} b/s"


def onboarding_check(db: Session, tenant_id, asn: int, lookups_on: bool = True) -> dict:
    """Is a (new) member's connection complete and working, end to end?"""
    i = _ixpm(db, tenant_id)
    checks: list[dict] = []
    out: dict[str, Any] = {"asn": asn, "member": None, "checks": checks, "commands": [], "error": None}
    if i is None:
        out["error"] = "No IXP Manager integration is configured."
        return out
    member = _member(db, tenant_id, asn)
    if member is None:
        out["error"] = (
            f"AS{asn} is not in IXP Manager's member export. If they were added just now, sync the IXP Manager "
            "integration (Integrations -> Sync now); a member appears once it has a connection."
        )
        return out
    out["member"] = member.name
    port_lookup = (i.last_sync_detail or {}).get("port_lookup")
    g = _grapher(i)
    rs_client = False
    ips: list[str] = []
    conns = member.connections or []
    if not conns:
        _check(checks, "IXP Manager", "fail", "No connection in IXP Manager", fix="Add the port and VLAN interface.")
    for n, c in enumerate(conns, 1):
        port = c.get("lag") or ", ".join(_ifnames(c))
        where = f"Connection {n}" + (f" ({c['switch']} {port})" if c.get("switch") else "")
        _ports_checks(checks, where, c, port_lookup)
        rs_client |= _vlan_checks(checks, where, c, asn, ips)
        if c.get("vi_id"):
            _traffic_checks(checks, where, measure_connection(g, c, "day"), member.name)
        out["commands"] += _onboarding_commands(c, member.name)
    _rs_checks(checks, db, tenant_id, asn, rs_client)
    if lookups_on and _lookups_enabled(i):
        _irr_onboarding(checks, _as_macro(member, asn))
        _peeringdb_check(checks, asn, ips)
    else:
        _check(checks, "IRR", "info", "Live IRR / PeeringDB checks are off")
    out["summary"] = {k: sum(1 for c in checks if c["status"] == k) for k in ("fail", "warn", "info", "ok")}
    out["ready"] = out["summary"]["fail"] == 0
    return out


def _ports_checks(checks: list, where: str, c: dict, port_lookup: str | None) -> None:
    ifs = c.get("interfaces") or []
    if not ifs and port_lookup == "ok":
        _check(
            checks,
            where,
            "warn",
            "Port not in IXP Manager's provisioning data",
            "IXP Manager leaves out ports still awaiting the cross-connect.",
            "Set the physical interface to Connected (or Quarantine for testing) once the cross-connect is done.",
        )
    for p in ifs:
        st = (p.get("status") or "").lower()
        speed = f"{(p.get('speed') or 0) // 1000}G"
        if st == "connected" and not p.get("shutdown"):
            _check(checks, where, "ok", f"Port {p.get('ifname')} is Connected in IXP Manager", speed)
        elif st == "quarantine":
            _check(
                checks,
                where,
                "warn",
                f"Port {p.get('ifname')} is in Quarantine",
                "Quarantine is for testing on the quarantine VLAN.",
                "Move it to Connected when the member passes the quarantine checks.",
            )
        else:
            _check(
                checks,
                where,
                "fail",
                f"Port {p.get('ifname')} is '{st or 'unknown'}' in IXP Manager",
                fix="Set the physical interface status to Connected.",
            )


def _vlan_checks(checks: list, where: str, c: dict, asn: int, ips: list[str]) -> bool:
    rs_client = False
    for v in c.get("vlans") or []:
        vname = v.get("vlan") or f"VLAN {v.get('vlan_id')}"
        addrs = [x for x in (v.get("ipv4"), v.get("ipv6")) if x]
        ips += addrs
        if addrs:
            _check(checks, where, "ok", f"{vname}: IPs assigned", " / ".join(addrs))
        else:
            _check(checks, where, "fail", f"{vname}: no IP address", fix="Assign the peering addresses in IXP Manager.")
        if v.get("vli_id"):
            _check(checks, where, "ok", f"{vname}: MAC known to the sFlow pipeline", ", ".join(v.get("macs") or []))
        elif v.get("macs"):
            _check(
                checks,
                where,
                "warn",
                f"{vname}: MAC configured but not in the sFlow MAC table yet",
                ", ".join(v["macs"]),
                "Sync the IXP Manager integration again in a few minutes.",
            )
        else:
            _check(
                checks,
                where,
                "fail",
                f"{vname}: no MAC address in IXP Manager",
                "Without it the member's traffic is missing from all sFlow and P2P graphs.",
                "Add the router's MAC under the VLAN interface (Layer 2 addresses); find it with "
                "'show ethernet-switching table interface <port>' on the switch.",
            )
        rs_client |= bool(v.get("rs_client_v4") or v.get("rs_client_v6"))
        if not v.get("as_macro"):
            _check(
                checks,
                where,
                "warn",
                f"{vname}: no AS-SET in IXP Manager",
                f"The route servers filter on AS{asn}'s own route objects only.",
                "Set the member's IRRDB AS-SET (peering macro) in IXP Manager if it has customers.",
            )
    return rs_client


def _traffic_checks(checks: list, where: str, m: dict, member: str) -> None:
    mi, mo = m.get("mrtg_in"), m.get("mrtg_out")
    if mi is None:
        _check(
            checks,
            where,
            "warn",
            "No port counters yet",
            "; ".join(m["errors"]) or "MRTG has no data for the port.",
            "New ports appear in MRTG after IXP Manager regenerates the MRTG config (cron).",
        )
    elif (mi or 0) + (mo or 0) > 0:
        _check(checks, where, "ok", "Port passes traffic", f"in {_bps(mi)}, out {_bps(mo)} (24 h average)")
    else:
        _check(
            checks,
            where,
            "fail",
            "Port carries no traffic",
            "Link down, or the member has not started peering.",
            "Check link and optics on the switch (commands below).",
        )
    v = m["verdict"]
    if v["status"] in ("ok", "quiet"):
        _check(checks, where, "ok" if v["status"] == "ok" else "info", "sFlow", v["text"])
    elif v["status"] != "unknown":
        cmds = [x for x in junos_for(m, member) if x.startswith("set ")]
        status = "fail" if v["status"] in ("no_sflow", "no_mac") else "warn"
        _check(checks, where, status, "sFlow", v["text"], "; ".join(cmds))


def _rs_checks(checks: list, db: Session, tenant_id, asn: int, rs_client: bool) -> None:
    area = "Route servers"
    if not rs_client:
        _check(checks, area, "info", "Not a route-server client in IXP Manager", "Bilateral peering only.")
        return
    if not _rs_integrations(db, tenant_id):
        _check(checks, area, "info", "Route-server sessions not checked", "No birdseye integration is configured.")
        return
    sessions = _sessions(db, tenant_id, asn)
    if not sessions:
        _check(
            checks,
            area,
            "fail",
            "No route-server session found",
            "IXP Manager marks the member as a route-server client, but no route server has a session for it.",
            "Regenerate the route-server configs (after the member's IRRDB data exists), then ask the member to "
            "configure its sessions.",
        )
    for s in sessions:
        name = f"{s.route_server} ({s.address_family})"
        if (s.state or "").lower() not in ("up", "established"):
            _check(
                checks,
                area,
                "fail",
                f"{name}: session {s.state}",
                f"Neighbor {s.neighbor_address}",
                "Check the member's side: neighbor address, ASN, MD5 password, max-prefix.",
            )
            continue
        bad = s.prefixes_filtered or 0
        hint = " - run the prefix diagnosis" if bad else ""
        detail = f"{s.prefixes_accepted} accepted, {bad} filtered{hint}"
        _check(checks, area, "warn" if bad else "ok", f"{name}: session up", detail)
        if not s.prefixes_accepted and not bad:
            _check(checks, area, "warn", f"{name}: no prefixes received", "The member announces nothing yet.")


def _irr_onboarding(checks: list, as_set: str) -> None:
    try:
        with lookups.irr_client() as irr:
            members = irr.as_set_members(as_set)
            if members is None:
                _check(
                    checks,
                    "IRR",
                    "fail",
                    f"{as_set} does not exist in the IRR",
                    f"Sources: {get_settings().irr_sources}",
                    "Ask the member for its correct AS-SET and set it in IXP Manager.",
                )
                return
            sample = sorted(members)[:50]
            v4 = sum(len(irr.origin_routes(a, 4)) for a in sample)
            detail = (
                f"{v4} IPv4 route objects for {len(sample)} of the ASNs"
                if v4
                else "No IPv4 route objects - every prefix would be IRR-filtered."
            )
            _check(checks, "IRR", "ok" if v4 else "warn", f"{as_set} expands to {len(members)} ASN(s)", detail)
    except lookups.IrrError as e:
        _check(checks, "IRR", "info", "IRR not checked", str(e))


def _peeringdb_check(checks: list, asn: int, ips: list[str]) -> None:
    pdb = lookups.peeringdb_netixlan(asn)
    if pdb.get("error"):
        _check(checks, "PeeringDB", "info", "PeeringDB not checked", pdb["error"])
        return
    listed = {str(x.get(k)).lower() for x in pdb["entries"] for k in ("ipaddr4", "ipaddr6") if x.get(k)}
    ours = [ip.split("/")[0].lower() for ip in ips]
    missing = [ip for ip in ours if ip not in listed]
    if ours and not missing:
        _check(checks, "PeeringDB", "ok", "PeeringDB lists the member's IXP addresses")
    elif ours:
        _check(
            checks,
            "PeeringDB",
            "warn",
            "PeeringDB does not list all IXP addresses",
            ", ".join(missing),
            "Ask the member to add the IX connection to its PeeringDB record (peers look for it there).",
        )


def _onboarding_commands(c: dict, member: str) -> list[str]:
    names = _ifnames(c)
    if not names:
        return []
    cmds = [f"# on {c.get('switch')}: {member}"]
    for n in names:
        cmds += [
            f'show interfaces {n} extensive | match "Physical|Link-level|rate|errors|FEC"',
            f'show interfaces diagnostics optics {n} | match "power|Laser"',
        ]
    if c.get("lag"):
        cmds.append(f"show lacp interfaces {c['lag']}")
    cmds += [
        f"show ethernet-switching table interface {c.get('lag') or names[0]}    # one MAC per router expected",
        f"show lldp neighbors interface {names[0]}",
        f'show sflow interface | match "{"|".join(names)}"',
    ]
    for v in c.get("vlans") or []:
        if v.get("ipv4"):
            ip = str(v["ipv4"]).split("/")[0]
            cmds.append(f"ping {ip} count 5 rapid    # from a route server or a host on the peering LAN")
    return cmds

"""Module 15 - IXP Manager connector + route-server (BIRD / birdseye) awareness.

* Members, ports, VLANs, IPs and route-server participation come from the standard IX-F Member
  Export (``/api/v4/member-export/ixf/1.0``) that every IXP Manager exposes.
* Traffic statistics come from IXP Manager's Grapher API (``/grapher/{graph}?type=json``).
* Route-server client state comes from the IXP Manager looking glass / birdseye API
  (``/api/protocols/bgp``) of each BIRD route server, including accepted/filtered prefix counts.
  Filter reasons are decoded from IXP Manager's large communities (``RS_ASN:1101:X``), and RPKI
  state from ``RS_ASN:1000:X`` - the code table below follows IXP Manager's route-server template
  (``IXP_LC_FILTERED_*`` in its generated BIRD config).
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import decrypt_secret
from app.db.base import utcnow
from app.models import Integration, IxpMember, RouteServerClient
from app.services import metrics

log = logging.getLogger(__name__)

# IXP Manager's route-server template: RS_ASN:1101:X marks why a route was filtered. As defined
# in its generated BIRD config (IXP_LC_FILTERED_*); a looking glass that labels these differently
# is wrong, not the route server.
FILTER_CODES = {
    1: "prefix length too long",
    2: "prefix length too short",
    3: "bogon prefix",
    4: "bogon ASN in path",
    5: "AS path too long",
    6: "AS path too short",
    7: "first AS != peer AS",
    8: "next hop != peer IP",
    9: "IRR: prefix not in the member's AS-SET",
    10: "IRR: origin AS not in the member's AS-SET",
    11: "IRR: prefix not registered for its origin AS",
    12: "RPKI unknown",
    13: "RPKI invalid",
    14: "transit-free ASN in path",
    15: "too many communities",
}
IRR_CODES = {9, 10, 11}
RPKI_INVALID = 13
RPKI_CODES = {1: "valid", 2: "unknown", 3: "not_checked"}


class IxpManagerClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 60):
        self.http = httpx.Client(
            base_url=base_url.rstrip("/"), headers={"X-IXP-Manager-API-Key": api_key}, timeout=timeout
        )

    def ixf_export(self) -> dict:
        r = self.http.get("/api/v4/member-export/ixf/1.0")
        r.raise_for_status()
        return r.json()

    def _superuser_get(self, path: str) -> Any:
        """IXP Manager 7.x serves its superuser API under /admin/api/v4; the old /api/v4 path for it
        exists only with UNSECURED_API_ACCESS (off by default), and 404s otherwise. Older releases
        have only /api/v4."""
        r = self.http.get(f"/admin/api/v4/{path}")
        if r.status_code == 404:
            r = self.http.get(f"/api/v4/{path}")
        r.raise_for_status()
        return r.json()

    def configured_macs(self) -> dict:
        """{infrastructure id: {vlan tag: {mac: vlan interface id}}} - superuser API key only."""
        return self._superuser_get("sflow-db-mapper/configured-macs")

    def switches(self) -> list[dict]:
        """[{id, name, infrastructure, active}] - the provisioner's switch list (superuser)."""
        return (self._superuser_get("provisioner/switch/list.json") or {}).get("switches") or []

    def switch_detail(self, switch_id: int) -> dict:
        """Hostname, management/loopback address, model and OS of one switch (superuser). IXP Manager
        includes the SNMP community; it is dropped here and never stored."""
        sw = dict((self._superuser_get(f"provisioner/switch/switch-id/{switch_id}.json") or {}).get("switch") or {})
        sw.pop("snmpcommunity", None)
        return sw

    def layer2interfaces(self, switch_id: int) -> list[dict]:
        """Every member port on a switch as IXP Manager would provision it: interface names, LAG members,
        port status, speed, and per VLAN the VLAN interface id, MAC addresses and IPs (superuser)."""
        return (self._superuser_get(f"provisioner/layer2interfaces/switch/{switch_id}.json") or {}).get(
            "layer2interfaces"
        ) or []

    def graph(self, graph: str, params: dict) -> Any:
        r = self.http.get(f"/grapher/{graph}", params={"type": "json", **params})
        r.raise_for_status()
        return r.json()


def _routes(data: Any) -> list[dict]:
    routes = (data or {}).get("routes") if isinstance(data, dict) else None
    if isinstance(routes, dict):  # some birdseye versions key routes by network
        routes = list(routes.values())
    return [r for r in routes or [] if isinstance(r, dict)]


class BirdseyeClient:
    """birdseye (the BIRD looking glass API IXP Manager uses). IXP Manager's router records hold its
    URL with the ``/api`` suffix; both forms work here."""

    def __init__(self, base_url: str, timeout: float = 30):
        base = base_url.rstrip("/")
        base = base.removesuffix("/api")
        self.http = httpx.Client(base_url=base, timeout=timeout)

    def bgp_protocols(self) -> dict:
        r = self.http.get("/api/protocols/bgp")
        r.raise_for_status()
        return r.json().get("protocols", {})

    def filtered_routes(self, protocol: str, rs_asn: int | None = None) -> list[dict]:
        """Routes the route server filtered for ``protocol``.

        IXP Manager's route-server template does not reject a filtered route at import: it accepts it
        into the client's table tagged with ``RS_ASN:1101:<reason>`` and keeps it out of the export, so
        the looking glass can show why. BIRD's own "filtered" count therefore stays 0 and birdseye has
        no filtered-routes call - the tagged routes come from its large-community query. Without the
        route server's ASN, fall back to birdwatcher's ``/routes/filtered`` (other templates)."""
        if rs_asn:
            r = self.http.get(f"/api/routes/lc-zwild/protocol/{protocol}/{int(rs_asn)}/1101")
            if r.status_code != 404:
                r.raise_for_status()
                return _routes(r.json())
        r = self.http.get(f"/api/routes/filtered/{protocol}")
        r.raise_for_status()
        return _routes(r.json())


def _mac(m: str) -> str:
    return "".join(c for c in str(m).lower() if c in "0123456789abcdef")


def vlan_interface_ids(client: IxpManagerClient) -> tuple[dict[str, tuple[int, int, int]], str]:
    """mac -> (infrastructure id, vlan tag, vlan interface id) from IXP Manager's configured MACs, and
    a status. The VLAN interface id is what per-member and P2P traffic graphs are keyed by."""
    try:
        data = client.configured_macs()
    except httpx.HTTPStatusError as e:
        code = e.response.status_code
        if code == 401:
            # IXP Manager 7.x: "API key expired", "Invalid credentials", "Valid API key required", ...
            why = " ".join((e.response.text or "").split())[:160] or "unauthorised"
            return {}, f"rejected: the API key was refused ({why}) - create a new superuser API key"
        return {}, (
            "forbidden: the API key is not an IXP Manager superuser - member and P2P traffic graphs need one"
            if code == 403
            else f"failed: HTTP {code}"
        )
    except (httpx.HTTPError, ValueError) as e:
        return {}, f"failed: {e}"
    out: dict[str, tuple[int, int, int]] = {}
    for infra, tags in (data or {}).items() if isinstance(data, dict) else []:
        for tag, macs in (tags or {}).items():
            for mac, vli in (macs or {}).items():
                try:
                    out[_mac(mac)] = (int(infra), int(tag), int(vli))
                except (TypeError, ValueError):
                    continue
    return out, "ok"


def _http_status(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        if code in (401, 403):
            return f"forbidden: HTTP {code} - switch and port details need the API key of an IXP Manager superuser"
        return f"failed: HTTP {code}"
    return f"failed: {e}"


def port_inventory(client: IxpManagerClient, switch_ids: list[int]) -> tuple[dict, list[dict], str]:
    """Switch details and every member virtual interface on them, from IXP Manager's provisioner API.

    Returns ({switch id: details}, [virtual interface], status). A virtual interface is
    {vi_id, switch_id, switch, description, lag (bundle name or None), interfaces: [{ifname, status,
    shutdown, speed}], vlans: [{number, vlaninterfaceid, macs, ipv4, ipv6}]}."""
    from concurrent.futures import ThreadPoolExecutor

    try:
        listed = {int(s["id"]): s for s in client.switches() if s.get("id") is not None}
    except (httpx.HTTPError, ValueError) as e:
        return {}, [], _http_status(e)
    ids = sorted(set(listed) | {int(i) for i in switch_ids if i is not None})

    def one(sid: int):
        try:
            detail = client.switch_detail(sid)
        except (httpx.HTTPError, ValueError):
            detail = {}
        try:
            ports = client.layer2interfaces(sid)
        except (httpx.HTTPError, ValueError) as e:
            return sid, detail, None, _http_status(e)
        return sid, detail, ports, None

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(one, ids))
    switches: dict[int, dict] = {}
    vis: dict[int, dict] = {}
    errors = []
    for sid, detail, ports, err in results:
        base = listed.get(sid, {})
        switches[sid] = {
            "id": sid,
            "name": detail.get("name") or base.get("name"),
            "infrastructure": base.get("infrastructure"),
            "active": bool(base.get("active", detail.get("active", True))),
            **{k: detail.get(k) for k in ("hostname", "ipv4addr", "loopback_ip", "model", "os", "osversion")},
        }
        if err:
            errors.append(f"switch {sid}: {err}")
            continue
        for p in ports or []:
            if p.get("type") != "edge" or p.get("virtualinterfaceid") is None:
                continue
            vi_id = int(p["virtualinterfaceid"])
            vi = vis.setdefault(
                vi_id,
                {
                    "vi_id": vi_id,
                    "switch_id": sid,
                    "switch": switches[sid]["name"],
                    "description": p.get("description"),
                    "lag": None,
                    "interfaces": [],
                    "vlans": [
                        {
                            "number": v.get("number"),
                            "vlaninterfaceid": v.get("vlaninterfaceid"),
                            "macs": [m for m in v.get("macaddresses") or [] if m],
                            "ipv4": (v.get("ipaddresses") or {}).get("ipv4"),
                            "ipv6": (v.get("ipaddresses") or {}).get("ipv6"),
                        }
                        for v in p.get("vlans") or []
                    ],
                },
            )
            if p.get("lagmaster"):
                vi["lag"] = p.get("name")
                vi["lag_status"] = p.get("status")
                continue
            vi["interfaces"].append(
                {
                    "ifname": p.get("name"),
                    "status": p.get("status"),
                    "shutdown": bool(p.get("shutdown")),
                    "speed": p.get("speed"),
                }
            )
    status = "ok" if not errors else ("; ".join(errors[:3]) if len(errors) < len(ids) else errors[0])
    return switches, list(vis.values()), status


def _attach_ports(conns: list[dict], vis: list[dict]) -> int:
    """Join provisioner virtual interfaces to IX-F connections by their peering IPs (the IX-F export
    carries no internal ids). Returns how many connections were matched."""
    by_ip: dict[str, dict] = {}
    for vi in vis:
        for v in vi["vlans"]:
            for fam in ("ipv4", "ipv6"):
                if v.get(fam):
                    by_ip[str(v[fam]).split("/")[0].lower()] = vi
    matched = 0
    for c in conns:
        vi = next(
            (
                by_ip[str(v[fam]).split("/")[0].lower()]
                for v in c.get("vlans") or []
                for fam in ("ipv4", "ipv6")
                if v.get(fam) and str(v[fam]).split("/")[0].lower() in by_ip
            ),
            None,
        )
        if vi is None:
            continue
        matched += 1
        c["vi_id"], c["lag"] = vi["vi_id"], vi.get("lag")
        c["switch_id"], c["switch"] = vi["switch_id"], vi["switch"]
        c["interfaces"] = vi["interfaces"]
        for v in c.get("vlans") or []:
            ips = {str(v[f]).split("/")[0].lower() for f in ("ipv4", "ipv6") if v.get(f)}
            pv = next(
                (
                    x
                    for x in vi["vlans"]
                    if ips & {str(x[f]).split("/")[0].lower() for f in ("ipv4", "ipv6") if x.get(f)}
                ),
                None,
            )
            if pv:
                v["vlaninterfaceid"], v["macs"] = pv.get("vlaninterfaceid"), pv.get("macs") or []
                v.setdefault("tag", pv.get("number"))
    return matched


def sync_members(db: Session, integration: Integration, client: IxpManagerClient | None = None) -> dict:
    client = client or IxpManagerClient(integration.base_url, decrypt_secret(integration.token_enc) or "")
    data = client.ixf_export()
    switches = {sw["id"]: sw.get("name") for ixp in data.get("ixp_list", []) for sw in ixp.get("switch", [])}
    vlans = {v["id"]: v.get("name") for ixp in data.get("ixp_list", []) for v in ixp.get("vlan", [])}
    by_mac, vli_status = vlan_interface_ids(client)
    sw_info, vis, port_status = port_inventory(client, list(switches))
    ports_matched = 0
    mapped = 0
    existing = {m.asn: m for m in db.scalars(select(IxpMember).where(IxpMember.tenant_id == integration.tenant_id))}
    n = 0
    for mem in data.get("member_list", []):
        asn = mem.get("asnum")
        if asn is None:
            continue
        m = existing.get(asn)
        if m is None:
            m = IxpMember(tenant_id=integration.tenant_id, asn=asn, name=mem.get("name") or f"AS{asn}")
            db.add(m)
            existing[asn] = m
        m.name = mem.get("name") or m.name
        m.url = mem.get("url")
        m.peering_policy = mem.get("peering_policy")
        m.member_type = mem.get("member_type")
        m.contacts = mem.get("contact_email", [])
        conns = []
        for c in mem.get("connection_list", []):
            conns.append(
                {
                    "state": c.get("state"),
                    "ports": [
                        {
                            "switch": switches.get(i.get("switch_id"), i.get("switch_id")),
                            "speed_mbps": i.get("if_speed"),
                        }
                        for i in c.get("if_list", [])
                    ],
                    "ixp_id": c.get("ixp_id"),
                    "vlans": [
                        {
                            "vlan_id": v.get("vlan_id"),
                            "vlan": vlans.get(v.get("vlan_id")),
                            "ipv4": (v.get("ipv4") or {}).get("address"),
                            "ipv6": (v.get("ipv6") or {}).get("address"),
                            "rs_client_v4": bool((v.get("ipv4") or {}).get("routeserver")),
                            "rs_client_v6": bool((v.get("ipv6") or {}).get("routeserver")),
                            "as_macro": (v.get("ipv4") or {}).get("as_macro") or (v.get("ipv6") or {}).get("as_macro"),
                            "max_prefix_v4": (v.get("ipv4") or {}).get("max_prefix"),
                            "max_prefix_v6": (v.get("ipv6") or {}).get("max_prefix"),
                        }
                        for v in c.get("vlan_list", [])
                    ],
                }
            )
        for conn, c in zip(conns, mem.get("connection_list", []), strict=True):
            for entry, v in zip(conn["vlans"], c.get("vlan_list", []), strict=True):
                macs = [_mac(x) for fam in ("ipv4", "ipv6") for x in ((v.get(fam) or {}).get("mac_addresses") or [])]
                hit = next((by_mac[x] for x in macs if x in by_mac), None)
                if hit:
                    entry["tag"], entry["vli_id"] = hit[1], hit[2]
                    mapped += 1
        ports_matched += _attach_ports(conns, vis)
        m.connections = conns
        n += 1
    integration.last_sync_at = utcnow()
    integration.last_sync_status = "success"
    integration.last_sync_detail = {
        "members": n,
        "vlan_interfaces": mapped,
        "vlan_interface_lookup": vli_status,
        # switch ports (names, LAGs, MACs) from IXP Manager's provisioner API (superuser)
        "port_lookup": port_status,
        "ports_matched": ports_matched,
        # what the traffic graph pickers offer
        "fabric": [
            {
                "id": ixp.get("ixp_id"),
                "name": ixp.get("shortname") or ixp.get("name"),
                "switches": [
                    {**sw_info.get(sw.get("id"), {}), "id": sw.get("id"), "name": sw.get("name")}
                    for sw in ixp.get("switch", [])
                ],
                "vlans": [{"id": v.get("id"), "name": v.get("name")} for v in ixp.get("vlan", [])],
            }
            for ixp in data.get("ixp_list", [])
        ],
    }
    from app.services.integrations.ixpm_routers import discover_route_servers

    result: dict[str, Any] = {"members": n, "vlan_interfaces": mapped}
    rs = discover_route_servers(db, integration)
    if rs is not None:
        new_ids = rs.pop("new_ids", [])
        integration.last_sync_detail = {**integration.last_sync_detail, "route_servers": rs}
        if new_ids:
            result["new_route_server_integrations"] = new_ids
    metrics.SYNC_RUNS.labels(kind="ixpmanager", status="success").inc()
    db.flush()
    return result


def _decode_communities(route: dict, rs_asn: int | None) -> tuple[set[int], str | None]:
    reasons: set[int] = set()
    rpki = None
    for lc in (route.get("bgp") or {}).get("large_communities", []):
        if len(lc) != 3 or (rs_asn and lc[0] != rs_asn):
            continue
        if lc[1] == 1101:
            reasons.add(lc[2])
        elif lc[1] == 1000:
            rpki = RPKI_CODES.get(lc[2], rpki)
    if RPKI_INVALID in reasons:
        rpki = "invalid"
    return reasons, rpki


def _check_afi(afi, protos: dict, url: str) -> None:
    """A router's API URL pointing at the other address family's BIRD (IPv6 router, IPv4 daemon) would
    record every session a second time under the wrong name: refuse it with the reason."""
    if afi not in (4, 6):
        return
    addrs = [p.get("neighbor_address") or "" for p in protos.values() if p.get("neighbor_address")]
    v6 = sum(1 for a in addrs if ":" in a)
    if addrs and afi == 6 and v6 == 0:
        raise ValueError(
            f"{url} has only IPv4 sessions but the router is IPv6 in IXP Manager: wrong API URL "
            "(IPv6 BIRD usually listens on another port) - correct it in IXP Manager (Routers)"
        )
    if addrs and afi == 4 and v6 == len(addrs):
        raise ValueError(
            f"{url} has only IPv6 sessions but the router is IPv4 in IXP Manager: wrong API URL - correct it "
            "in IXP Manager (Routers)"
        )


def sync_route_server(db: Session, integration: Integration, client: BirdseyeClient | None = None) -> dict:
    """``integration.kind == 'birdseye'``; ``options``: {"name": "rs1-v4", "rs_asn": 65000, "filter_reasons": true}."""
    opts = integration.options or {}
    rs_name = opts.get("name") or integration.name
    client = client or BirdseyeClient(integration.base_url)
    protos = client.bgp_protocols()
    _check_afi(opts.get("afi"), protos, integration.base_url)
    existing = {
        c.protocol_name: c
        for c in db.scalars(
            select(RouteServerClient).where(
                RouteServerClient.tenant_id == integration.tenant_id, RouteServerClient.route_server == rs_name
            )
        )
    }
    for pname, p in protos.items():
        asn = p.get("neighbor_as")
        if not asn:
            continue
        c = existing.get(pname)
        if c is None:
            c = RouteServerClient(
                tenant_id=integration.tenant_id,
                route_server=rs_name,
                protocol_name=pname,
                asn=asn,
                neighbor_address=p.get("neighbor_address", ""),
                address_family="ipv6" if ":" in str(p.get("neighbor_address", "")) else "ipv4",
                state="unknown",
            )
            db.add(c)
        routes = p.get("routes") or {}
        c.asn = asn
        c.state = str(p.get("state") or p.get("bgp_state") or "unknown")
        imported = int(routes.get("imported") or 0)
        c.prefixes_accepted = imported
        c.prefixes_filtered = int(routes.get("filtered") or 0)
        c.prefixes_exported = int(routes.get("exported") or 0)
        c.since = p.get("state_changed")
        rs_asn = opts.get("rs_asn")
        # IXP Manager's template keeps filtered routes in the client table (tagged RS_ASN:1101:x), so
        # BIRD counts them as imported and "filtered" stays 0: ask for the tagged routes whenever the
        # session imported anything.
        wants = opts.get("filter_reasons", bool(rs_asn))
        if wants and (c.prefixes_filtered or (rs_asn and imported)):
            irr = rpki_inv = tagged = 0
            rpki: dict[str, int] = {}
            try:
                for route in client.filtered_routes(pname, rs_asn):
                    reasons, state = _decode_communities(route, rs_asn)
                    if not reasons:
                        continue
                    tagged += 1
                    irr += bool(reasons & IRR_CODES)
                    rpki_inv += state == "invalid"
                    if state:
                        rpki[state] = rpki.get(state, 0) + 1
            except httpx.HTTPError:
                log.warning("could not fetch filtered routes for %s", pname, exc_info=True)
            if rs_asn and tagged and not c.prefixes_filtered:
                c.prefixes_filtered = tagged
                c.prefixes_accepted = max(imported - tagged, 0)
            c.irr_filtered, c.rpki_invalid, c.rpki_status = irr, rpki_inv, rpki
            c.irr_status = "filtered" if irr else "ok"
        elif not c.prefixes_filtered:
            c.irr_filtered = c.rpki_invalid = 0
            c.irr_status = "ok"
    integration.last_sync_at = utcnow()
    integration.last_sync_status = "success"
    integration.last_sync_detail = {"protocols": len(protos)}
    metrics.SYNC_RUNS.labels(kind="birdseye", status="success").inc()
    db.flush()
    return {"protocols": len(protos)}

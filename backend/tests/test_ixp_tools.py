"""IXP troubleshooting tools: prefix-filter diagnosis, P2P diagnosis, accuracy plan, onboarding check."""

import socket
import threading

import pytest

from app.core.config import get_settings
from app.models import Integration, RouteServerClient
from app.services import ixp_tools
from app.services.integrations import ixpmanager, lookups
from tests.test_ixp_graphs import FakeIxpm, _integration

# --- IRRd protocol client -----------------------------------------------------------------------


def _irrd(answers: dict[str, str]):
    """A one-connection IRRd speaking the !-protocol from canned answers."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    seen: list[str] = []

    def run():
        conn, _ = srv.accept()
        buf = b""
        with conn:
            while True:
                data = conn.recv(4096)
                if not data:
                    return
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    cmd = line.decode().strip()
                    seen.append(cmd)
                    if cmd == "!q":
                        return
                    if cmd == "!!":
                        continue
                    if cmd.startswith("!s"):
                        conn.sendall(b"C\n")
                        continue
                    ans = answers.get(cmd)
                    if ans is None:
                        conn.sendall(b"D\n")
                    elif ans == "":
                        conn.sendall(b"C\n")
                    else:
                        body = ans.encode()
                        conn.sendall(b"A%d\n" % len(body) + body + b"\nC\n")

    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1], seen


def test_irr_client_speaks_irrd():
    port, seen = _irrd(
        {
            "!iAS-EXAMPLE,1": "AS64500 AS64501 AS64502",
            "!gAS64500": "198.51.100.0/24 203.0.113.0/24",
            "!6AS64500": "",
        }
    )
    with lookups.IrrClient("127.0.0.1", "RADB,RIPE", port=port) as irr:
        assert irr.as_set_members("AS-EXAMPLE") == {64500, 64501, 64502}
        assert irr.as_set_members("as-example") == {64500, 64501, 64502}  # cached, case-insensitive
        assert irr.as_set_members("AS-MISSING") is None
        assert irr.as_set_members("AS64999") == {64999}  # a single ASN needs no query
        assert irr.origin_routes(64500, 4) == ["198.51.100.0/24", "203.0.113.0/24"]
        assert irr.origin_routes(64500, 6) == []
    assert seen[:3] == ["!!", "!sRADB,RIPE", "!iAS-EXAMPLE,1"] and "!iAS-MISSING,1" in seen


def test_irr_unreachable_is_reported_not_raised_as_oserror():
    with pytest.raises(lookups.IrrError, match="cannot reach"):
        lookups.IrrClient("127.0.0.1", "", port=1, timeout=1).as_set_members("AS-X")


def test_route_object_match():
    objs = ["198.51.100.0/22", "198.51.100.0/23", "203.0.113.0/24", "2001:db8::/32"]
    assert lookups.route_object_match("203.0.113.0/24", objs) == ("exact", "203.0.113.0/24")
    assert lookups.route_object_match("198.51.100.0/24", objs) == ("covered", "198.51.100.0/23")
    assert lookups.route_object_match("192.0.2.0/24", objs) == ("none", None)
    assert lookups.route_object_match("2001:db8:1::/48", objs) == ("covered", "2001:db8::/32")


# --- fixtures ---------------------------------------------------------------------------------------


class FakeGrapher:
    """sFlow / port-counter averages per (graph, id[, protocol]) in bits/s."""

    def __init__(self, stats: dict):
        self.stats = stats

    def statistics(self, graph, params):
        key = (graph, params.get("id"), params.get("protocol")) if graph == "vlaninterface" else (graph, params["id"])
        v = self.stats.get(key)
        return None if v is None else {"averagein": v[0], "averageout": v[1]}


GBPS = 1e9


@pytest.fixture
def ixp(db, tenant, monkeypatch):
    """IXP Manager synced from FakeIxpm: Cloudflare (ae1: et-0/0/0, et-0/0/1), Google, HE on bom-sw1."""
    monkeypatch.setattr(get_settings(), "ixp_tools_external_lookups", True)
    i = _integration(db, tenant)
    ixpmanager.sync_members(db, i, client=FakeIxpm())
    db.commit()
    g = FakeGrapher(
        {
            # Cloudflare: 10G in on its ports, sFlow sees nothing of it -> ports not sampled
            ("virtualinterface", 41): (10 * GBPS, 8 * GBPS),
            ("vlaninterface", 501, "ipv4"): (0.0, 4 * GBPS),
            ("vlaninterface", 501, "ipv6"): (0.0, 1 * GBPS),
            # Google: matches
            ("virtualinterface", 42): (5 * GBPS, 5 * GBPS),
            ("vlaninterface", 502, "ipv4"): (4 * GBPS, 4.5 * GBPS),
            ("vlaninterface", 502, "ipv6"): (0.8 * GBPS, 0.4 * GBPS),
            # HE: over-counts (adaptive sampling)
            ("virtualinterface", 43): (2 * GBPS, 2 * GBPS),
            ("vlaninterface", 503, "ipv4"): (5 * GBPS, 2 * GBPS),
            ("vlaninterface", 503, "ipv6"): (0.0, 0.0),
        }
    )
    monkeypatch.setattr(ixp_tools, "_grapher", lambda _i: g)
    return i


# --- 2/3: P2P diagnosis and the accuracy plan --------------------------------------------------------


def test_p2p_diagnosis_finds_unsampled_ports_and_names_them(admin, ixp):
    r = admin.get("/api/v1/ixp/tools/p2p-diagnosis", params={"asn": 13335}).json()
    assert r["error"] is None and r["member"] == "Cloudflare"
    c = r["connections"][0]
    assert (c["switch"], c["lag"], c["ratio_in"], c["ratio_out"]) == ("bom-sw1", "ae1", 0.0, 0.625)
    assert c["verdict"]["status"] == "no_sflow"
    assert "set protocols sflow interfaces et-0/0/0    # Cloudflare" in c["commands"]
    assert "set protocols sflow interfaces et-0/0/1    # Cloudflare" in c["commands"]
    sev = [f["severity"] for f in r["findings"]]
    assert sev == ["high", "medium"]  # own ports unsampled; senders' ports partly unsampled

    ok = admin.get("/api/v1/ixp/tools/p2p-diagnosis", params={"asn": 15169}).json()
    assert ok["connections"][0]["verdict"]["status"] == "ok" and ok["findings"][0]["severity"] == "ok"
    over = admin.get("/api/v1/ixp/tools/p2p-diagnosis", params={"asn": 6939}).json()
    assert over["connections"][0]["verdict"]["status"] == "over"
    assert "set protocols sflow adaptive-sample-rate 1000 fallback" in over["connections"][0]["commands"]
    assert admin.get("/api/v1/ixp/tools/p2p-diagnosis", params={"asn": 1}).json()["error"]


def test_accuracy_plan_groups_by_switch_and_runs_in_the_background(admin, ixp):
    assert admin.get("/api/v1/ixp/tools/p2p-accuracy-plan").json() == {"status": "none", "period": "day"}
    r = admin.post("/api/v1/ixp/tools/p2p-accuracy-plan", params={"run_async": False}).json()
    assert r["status"] == "done" and r["ports"] == 3 and r["finished_at"]
    assert r["ratio"] == round((0 + 4.8 + 5) / 17, 3)
    assert r["counts"] == {"no_sflow": 1, "partial": 0, "over": 1, "no_mac": 0}
    (sw,) = r["switches"]
    assert sw["switch"] == "bom-sw1" and sw["hostname"] == "bom-sw1.example"
    assert sw["missed_bps"] == 10 * GBPS and r["potential_ratio"] == 1.0
    cmds = sw["commands"]
    assert cmds[0] == "# bom-sw1 (bom-sw1.example)" and cmds[1] == "configure"
    assert "set protocols sflow interfaces et-0/0/1    # Cloudflare AS13335 (ae1)" in cmds
    assert "delete protocols sflow interfaces et-0/0/4 sample-rate" in cmds  # HE's over-counting port
    assert cmds[-2:] == ["commit confirmed 10", "show sflow interface    # then: commit"]
    # stored: the GET returns the same plan
    assert admin.get("/api/v1/ixp/tools/p2p-accuracy-plan").json()["finished_at"] == r["finished_at"]


def test_accuracy_plan_run_that_died_is_reported(admin, db, tenant, ixp, monkeypatch):
    from datetime import timedelta

    from app.db.base import utcnow
    from app.workers import tasks

    queued = []
    monkeypatch.setattr(tasks.run_p2p_accuracy_plan, "delay", lambda *a: queued.append(a))
    first = admin.post("/api/v1/ixp/tools/p2p-accuracy-plan", params={"run_async": False}).json()
    r = admin.post("/api/v1/ixp/tools/p2p-accuracy-plan").json()
    # the previous result stays readable while the new run is going; a second click queues nothing more
    assert r["status"] == "running" and r["switches"] == first["switches"] and len(queued) == 1
    assert admin.post("/api/v1/ixp/tools/p2p-accuracy-plan").json()["status"] == "running" and len(queued) == 1
    # the worker died: after the task's time limit the run reads as failed, and can be started again
    plan = ixp_tools.load_plan(db, tenant.id, "day")
    ixp_tools.store_plan(db, tenant.id, "day", {**plan, "started_at": (utcnow() - timedelta(hours=1)).isoformat()})
    db.commit()
    dead = admin.get("/api/v1/ixp/tools/p2p-accuracy-plan").json()
    assert dead["status"] == "failed" and "worker" in dead["error"] and dead["switches"]
    assert admin.post("/api/v1/ixp/tools/p2p-accuracy-plan").json()["status"] == "running" and len(queued) == 2


def test_member_without_mac_is_reported_with_the_fix(admin, db, tenant, ixp):
    from app.models import IxpMember

    m = db.query(IxpMember).filter_by(asn=15169).one()
    conns = [dict(c) for c in m.connections]
    conns[0]["vlans"] = [{**v, "vli_id": None, "macs": []} for v in conns[0]["vlans"]]
    m.connections = conns
    db.commit()
    r = admin.get("/api/v1/ixp/tools/p2p-diagnosis", params={"asn": 15169}).json()
    c = r["connections"][0]
    assert c["verdict"]["status"] == "no_mac" and "add Google's router MAC" in c["fixes"][0]
    plan = admin.post("/api/v1/ixp/tools/p2p-accuracy-plan", params={"run_async": False}).json()
    assert plan["counts"]["no_mac"] == 1 and plan["no_mac"][0]["member"] == "Google"


# --- 1: prefix-filter diagnosis ----------------------------------------------------------------------


class FakeIrr:
    def __init__(self, sets, routes):
        self.sets, self.routes = sets, routes

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def as_set_members(self, s):
        return self.sets.get(s)

    def origin_routes(self, asn, fam):
        return self.routes.get((asn, fam), [])


def _route(prefix, path, codes, nh="185.1.0.1"):
    return {
        "network": prefix,
        "bgp": {
            "as_path": [str(a) for a in path],
            "next_hop": nh,
            "large_communities": [[65000, 1101, c] for c in codes],
        },
    }


@pytest.fixture
def rs(db, tenant, ixp, monkeypatch):
    i = Integration(
        tenant_id=tenant.id,
        kind="birdseye",
        name="rs1-v4",
        base_url="https://rs1.example/api",
        enabled=True,
        options={"name": "rs1-v4", "rs_asn": 65000},
    )
    db.add(i)
    db.add(
        RouteServerClient(
            tenant_id=tenant.id,
            route_server="rs1-v4",
            protocol_name="pb_0001_as13335",
            asn=13335,
            neighbor_address="185.1.0.1",
            address_family="ipv4",
            state="up",
            prefixes_accepted=100,
            prefixes_filtered=6,
        )
    )
    db.commit()
    routes = [
        _route("198.51.100.0/24", [13335, 64500], [10]),  # origin now in the AS-SET -> stale at the IXP
        _route("203.0.113.0/24", [13335, 64666], [10]),  # origin not in the AS-SET -> member
        _route("192.0.2.0/24", [13335, 64500], [9]),  # route object exists now -> stale at the IXP
        _route("100.64.0.0/22", [13335, 64501], [9]),  # covered only -> member
        _route("2.57.168.0/24", [13335], [13]),  # RPKI invalid -> member
        _route("5.8.0.0/24", [13335], [8], nh="185.1.0.99"),  # next hop
        {"network": "9.9.9.0/24", "bgp": {"large_communities": [[65000, 1000, 1]]}},  # not filtered
    ]

    class B:
        def filtered_routes(self, protocol, rs_asn=None):
            assert (protocol, rs_asn) == ("pb_0001_as13335", 65000)
            return routes

    monkeypatch.setattr(ixp_tools, "_birdseye", lambda _i: B())
    irr = FakeIrr(
        {"AS13335": {13335, 64500, 64501}},
        {(64500, 4): ["192.0.2.0/24"], (64501, 4): ["100.64.0.0/16"]},
    )
    monkeypatch.setattr(lookups, "irr_client", lambda: irr)
    monkeypatch.setattr(
        lookups,
        "rpki_validation",
        lambda asn, prefix: {
            "status": "invalid_length",
            "roas": [{"origin": "13335", "prefix": "2.57.168.0/22", "max_length": 22, "validity": "invalid"}],
        },
    )
    return i


def test_prefix_diagnosis_tells_whose_fix_it_is(admin, rs):
    r = admin.get("/api/v1/ixp/tools/prefix-diagnosis", params={"asn": 13335}).json()
    assert r["error"] is None and r["total"] == 6 and r["as_set"] == "AS13335"
    by = {x["prefix"]: x for x in r["routes"]}
    assert by["198.51.100.0/24"]["verdict"]["who"] == "ixp"
    assert by["198.51.100.0/24"]["checks"][0] == {
        "check": "origin in AS-SET",
        "ok": True,
        "detail": "AS64500 IS in AS13335 (3 ASNs)",
    }
    assert by["203.0.113.0/24"]["verdict"]["who"] == "member"
    assert "add AS64666 to AS13335" in by["203.0.113.0/24"]["verdict"]["text"]
    assert by["192.0.2.0/24"]["verdict"]["who"] == "ixp"
    assert (
        by["100.64.0.0/22"]["verdict"]["who"] == "member"
        and "covering 100.64.0.0/16" in by["100.64.0.0/22"]["verdict"]["text"]
    )
    assert "max length is shorter" in by["2.57.168.0/24"]["verdict"]["text"]
    assert by["5.8.0.0/24"]["checks"][0]["detail"] == "next hop 185.1.0.99, peering IP 185.1.0.1"
    assert by["5.8.0.0/24"]["table"] == "t_0001_as13335"
    assert {a["who"] for a in r["actions"]} == {"ixp", "member"}
    ixp_steps = next(a for a in r["actions"] if a["who"] == "ixp")["steps"]
    assert ixp_steps[0].startswith("On the IXP Manager server: php artisan irrdb:update-asn-db 13335")
    msg = r["customer_message"]
    assert msg.startswith("Hello Cloudflare,") and "203.0.113.0/24" in msg and "198.51.100.0/24" not in msg
    assert "birdc reload in pb_0001_as13335    # after IXP Manager / the IRR is fixed" in r["commands"]
    assert {x["code"]: x["count"] for x in r["by_reason"]} == {10: 2, 9: 2, 13: 1, 8: 1}

    # without live lookups every IRR route is left to the member, with the template's explanation
    off = admin.get("/api/v1/ixp/tools/prefix-diagnosis", params={"asn": 13335, "lookups": False}).json()
    assert off["lookups"]["enabled"] is False and all(x["verdict"]["who"] == "member" for x in off["routes"])


def test_prefix_diagnosis_without_route_servers_says_how_to_connect_them(admin, ixp):
    r = admin.get("/api/v1/ixp/tools/prefix-diagnosis", params={"asn": 13335}).json()
    assert "birdseye integration" in r["error"]


def test_birdseye_filtered_routes_use_large_communities():
    import httpx

    seen = []

    def handler(req):
        seen.append(req.url.path)
        return httpx.Response(200, json={"routes": [{"network": "1.0.0.0/24"}]})

    c = ixpmanager.BirdseyeClient("https://rs1.example/api")  # IXP Manager's URL form, with /api
    c.http = httpx.Client(base_url=str(c.http.base_url), transport=httpx.MockTransport(handler))
    assert c.filtered_routes("pb_0001_as13335", 65000) == [{"network": "1.0.0.0/24"}]
    assert seen == ["/api/routes/lc-zwild/protocol/pb_0001_as13335/65000/1101"]


# --- 4: onboarding check -------------------------------------------------------------------------------


def test_onboarding_check(admin, db, tenant, ixp, monkeypatch):
    monkeypatch.setattr(get_settings(), "ixp_tools_external_lookups", False)
    r = admin.get("/api/v1/ixp/tools/onboarding", params={"asn": 13335}).json()
    titles = {c["title"]: c for c in r["checks"]}
    assert titles["Port et-0/0/0 is Connected in IXP Manager"]["status"] == "ok"
    assert titles["Peering LAN: IPs assigned"]["detail"] == "185.1.0.1"
    assert titles["Peering LAN: MAC known to the sFlow pipeline"]["status"] == "ok"
    assert titles["Port passes traffic"]["detail"] == "in 10.0 Gb/s, out 8.0 Gb/s (24 h average)"
    assert titles["sFlow"]["status"] == "fail" and "set protocols sflow interfaces et-0/0/0" in titles["sFlow"]["fix"]
    assert titles["Peering LAN: no AS-SET in IXP Manager"]["status"] == "warn"
    assert r["ready"] is False and r["summary"]["fail"] == 1
    assert "show lacp interfaces ae1" in r["commands"]
    assert "show ethernet-switching table interface ae1    # one MAC per router expected" in r["commands"]
    missing = admin.get("/api/v1/ixp/tools/onboarding", params={"asn": 64999}).json()
    assert "not in IXP Manager's member export" in missing["error"]


def test_failed_sync_keeps_the_last_good_fabric(db, tenant):
    from app.workers.tasks import run_integration_sync

    i = _integration(db, tenant)
    ixpmanager.sync_members(db, i, client=FakeIxpm())
    db.commit()

    def boom(*a, **k):
        raise OSError("[Errno -3] Temporary failure in name resolution")

    import app.services.integrations.ixpmanager as mod

    orig = mod.sync_members
    mod.sync_members = boom
    try:
        with pytest.raises(OSError):
            run_integration_sync(db, i)
    finally:
        mod.sync_members = orig
    db.refresh(i)
    assert i.last_sync_status == "failed" and "name resolution" in i.last_sync_detail["error"]
    assert i.last_sync_detail["fabric"][0]["switches"][0]["name"] == "bom-sw1"


def test_tools_work_on_the_demo_tenant(admin, capsys):
    from app.cli import main

    main(["seed-demo", "--tenant", "decix"])
    capsys.readouterr()
    # Google (k=1) has three routes filtered on the demo route server
    r = admin.get("/api/v1/ixp/tools/prefix-diagnosis", params={"asn": 15169}).json()
    assert r["error"] is None and r["total"] == 3 and r["lookups"]["enabled"] is False
    assert {x["code"] for x in r["by_reason"]} == {10, 1, 3}
    p = admin.get("/api/v1/ixp/tools/p2p-diagnosis", params={"asn": 13335}).json()
    assert p["error"] is None and p["connections"][0]["lag"] == "ae10"
    assert [i["ifname"] for i in p["connections"][0]["interfaces"]] == ["et-0/0/0", "et-0/0/1"]
    # the last demo peer has no MAC in IXP Manager yet
    he = admin.get("/api/v1/ixp/tools/p2p-diagnosis", params={"asn": 6939}).json()
    assert he["connections"][0]["verdict"]["status"] == "no_mac"
    plan = admin.post("/api/v1/ixp/tools/p2p-accuracy-plan", params={"run_async": False}).json()
    assert plan["status"] == "done" and plan["ports"] == 8 and plan["counts"]["no_mac"] == 1
    o = admin.get("/api/v1/ixp/tools/onboarding", params={"asn": 6939}).json()
    titles = {c["title"]: c["status"] for c in o["checks"]}
    assert titles["Port et-7/0/0 is in Quarantine"] == "warn"
    assert titles["Peering LAN FRA: no MAC address in IXP Manager"] == "fail"

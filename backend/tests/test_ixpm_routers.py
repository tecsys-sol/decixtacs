"""Route-server discovery from IXP Manager's routers table."""

import sqlite3

import pytest

from app.core.config import get_settings
from app.models import Integration
from app.services.integrations import ixpmanager
from tests.test_ixp_graphs import FakeIxpm, _integration

ROUTERS = [
    # handle, name, protocol, type, asn, api, api_type, vlan_id
    ("bom-rs1-v4", "Route Server #1 - BOM - v4", 4, 1, 59200, "http://rs1-ipv4.bom.example/api", 1, 1),
    ("bom-rs1-v6", "Route Server #1 - BOM - v6", 6, 1, 59200, "http://rs1-ipv6.bom.example:8080/api", 1, 1),
    ("hyd-rs2-v4", "Route Server #2 - HYD - v4", 4, 1, 9437, "http://172.17.147.53/api", 1, 2),
    ("hyd-rs2-v6", "Route Server #2 - HYD - v6", 6, 1, 9437, "http://172.17.147.53/api", 1, 2),  # same URL
    ("del-rs3-v4", "Route Server #3 - DEL - v4", 4, 1, 24457, "", 0, 3),  # no looking glass
    ("as112-maa-v4", "AS112-MAA-v4", 4, 3, 65501, "https://172.17.143.118/api", 1, 3),  # not a route server
]


def _ixpm_db(path, rows=ROUTERS):
    c = sqlite3.connect(path)
    c.executescript(
        "CREATE TABLE IF NOT EXISTS vlan (id INTEGER PRIMARY KEY, name TEXT);"
        "CREATE TABLE IF NOT EXISTS routers (id INTEGER PRIMARY KEY, handle TEXT, name TEXT, protocol INT, type INT, asn INT,"
        " api TEXT, api_type INT, vlan_id INT);"
        "INSERT OR REPLACE INTO vlan VALUES (1, 'BOM Peering LAN'), (2, 'HYD Peering LAN'), (3, 'DEL Peering LAN');"
    )
    c.execute("DELETE FROM routers")
    c.executemany(
        "INSERT INTO routers (handle, name, protocol, type, asn, api, api_type, vlan_id) VALUES (?,?,?,?,?,?,?,?)",
        rows,
    )
    c.commit()
    c.close()
    return f"sqlite:///{path}"


@pytest.fixture
def ixpm_db(tmp_path, monkeypatch):
    url = _ixpm_db(tmp_path / "ixpmanager.db")
    monkeypatch.setattr(get_settings(), "ixpm_db_url", url)
    return tmp_path / "ixpmanager.db"


def _birdseye(db, tenant):
    return {i.name: i for i in db.query(Integration).filter_by(tenant_id=tenant.id, kind="birdseye")}


def test_sync_creates_birdseye_integrations_for_route_servers(db, tenant, ixpm_db):
    i = _integration(db, tenant)
    stats = ixpmanager.sync_members(db, i, client=FakeIxpm())
    db.commit()
    rs = i.last_sync_detail["route_servers"]
    assert rs["status"] == "ok" and rs["routers"] == 6
    assert rs["created"] == ["bom-rs1-v4", "bom-rs1-v6", "hyd-rs2-v4"]
    assert rs["problems"] == [
        "del-rs3-v4: no birdseye API URL in IXP Manager (Routers)",
        "hyd-rs2-v6: same API URL as hyd-rs2-v4 (http://172.17.147.53/api) - not added; correct it in IXP "
        "Manager (Routers)",
    ]
    assert len(stats["new_route_server_integrations"]) == 3
    b = _birdseye(db, tenant)
    assert set(b) == {"bom-rs1-v4", "bom-rs1-v6", "hyd-rs2-v4"}
    v6 = b["bom-rs1-v6"]
    assert v6.base_url == "http://rs1-ipv6.bom.example:8080/api" and v6.enabled
    assert v6.options == {
        "name": "bom-rs1-v6",
        "rs_asn": 59200,
        "afi": 6,
        "vlan": "BOM Peering LAN",
        "managed_by": str(i.id),
    }

    # a second sync changes nothing
    ixpmanager.sync_members(db, i, client=FakeIxpm())
    rs = i.last_sync_detail["route_servers"]
    assert rs["created"] == rs["updated"] == rs["disabled"] == []
    assert "new_route_server_integrations" not in ixpmanager.sync_members(db, i, client=FakeIxpm())


def test_changes_in_ixp_manager_follow_and_hand_made_ones_are_left_alone(db, tenant, ixpm_db):
    i = _integration(db, tenant)
    # added by hand before discovery: same URL as bom-rs1-v4, under another name
    db.add(
        Integration(tenant_id=tenant.id, kind="birdseye", name="rs1-bom", base_url="http://rs1-ipv4.bom.example/api/")
    )
    db.commit()
    ixpmanager.sync_members(db, i, client=FakeIxpm())
    assert i.last_sync_detail["route_servers"]["by_hand"] == ["rs1-bom"]
    assert "bom-rs1-v4" not in _birdseye(db, tenant)

    # hyd-rs2-v6's URL fixed, bom-rs1-v6 removed from IXP Manager, bom's ASN changed
    rows = [r for r in ROUTERS if r[0] != "bom-rs1-v6"]
    rows = [(*r[:5], "http://172.17.147.53:8080/api", *r[6:]) if r[0] == "hyd-rs2-v6" else r for r in rows]
    rows = [(*r[:4], 59201, *r[5:]) if r[0] == "hyd-rs2-v4" else r for r in rows]
    _ixpm_db(ixpm_db, rows)
    ixpmanager.sync_members(db, i, client=FakeIxpm())
    db.commit()
    rs = i.last_sync_detail["route_servers"]
    assert rs["created"] == ["hyd-rs2-v6"] and rs["updated"] == ["hyd-rs2-v4"] and rs["disabled"] == ["bom-rs1-v6"]
    b = _birdseye(db, tenant)
    assert b["hyd-rs2-v4"].options["rs_asn"] == 59201
    assert not b["bom-rs1-v6"].enabled and b["bom-rs1-v6"].options["removed"] is True
    assert b["rs1-bom"].base_url == "http://rs1-ipv4.bom.example/api/"  # untouched

    # back in IXP Manager: re-enabled
    _ixpm_db(ixpm_db)
    ixpmanager.sync_members(db, i, client=FakeIxpm())
    assert _birdseye(db, tenant)["bom-rs1-v6"].enabled
    assert "bom-rs1-v6" in i.last_sync_detail["route_servers"]["updated"]


def test_discovery_off_or_failing_never_breaks_the_member_sync(db, tenant, monkeypatch):
    i = _integration(db, tenant)
    monkeypatch.setattr(get_settings(), "ixpm_db_url", None)
    ixpmanager.sync_members(db, i, client=FakeIxpm())
    assert "route_servers" not in i.last_sync_detail and _birdseye(db, tenant) == {}

    monkeypatch.setattr(get_settings(), "ixpm_db_url", "sqlite:////nonexistent/dir/ixpm.db")
    assert ixpmanager.sync_members(db, i, client=FakeIxpm())["members"] == 3
    assert i.last_sync_status == "success"
    assert i.last_sync_detail["route_servers"]["status"].startswith("error: cannot read IXP Manager's routers table")


def test_discovery_can_be_turned_off_per_integration(db, tenant, ixpm_db):
    i = _integration(db, tenant)
    i.options = {**(i.options or {}), "discover_route_servers": False}
    ixpmanager.sync_members(db, i, client=FakeIxpm())
    assert "route_servers" not in i.last_sync_detail and _birdseye(db, tenant) == {}


class FakeBirdseye:
    def __init__(self, addrs):
        self.addrs = addrs

    def bgp_protocols(self):
        return {
            f"pb_{n:04}_as{64500 + n}": {"neighbor_address": a, "neighbor_as": 64500 + n, "state": "up"}
            for n, a in enumerate(self.addrs, 1)
        }

    def filtered_routes(self, *a, **k):
        return []


def test_birdseye_sync_refuses_the_other_address_family(db, tenant):
    i = Integration(
        tenant_id=tenant.id,
        kind="birdseye",
        name="hyd-rs2-v6",
        base_url="http://172.17.147.53/api",
        options={"name": "hyd-rs2-v6", "afi": 6, "rs_asn": 9437},
    )
    db.add(i)
    db.flush()
    with pytest.raises(ValueError, match="only IPv4 sessions but the router is IPv6"):
        ixpmanager.sync_route_server(db, i, client=FakeBirdseye(["185.1.1.10", "185.1.1.11"]))
    assert ixpmanager.sync_route_server(db, i, client=FakeBirdseye(["2001:7f8::1"]))["protocols"] == 1
    i.options = {**i.options, "afi": 4}
    with pytest.raises(ValueError, match="only IPv6 sessions but the router is IPv4"):
        ixpmanager.sync_route_server(db, i, client=FakeBirdseye(["2001:7f8::1"]))
    i.options = {"name": "hyd-rs2-v6"}  # added by hand without afi: not checked
    assert ixpmanager.sync_route_server(db, i, client=FakeBirdseye(["185.1.1.10"]))["protocols"] == 1


def test_new_route_servers_are_synced_straight_away(db, tenant, ixpm_db, monkeypatch):
    from app.workers import tasks

    queued = []
    monkeypatch.setattr(tasks.sync_integration, "delay", lambda i: queued.append(i))
    monkeypatch.setattr(ixpmanager, "IxpManagerClient", lambda *a, **k: FakeIxpm())
    i = _integration(db, tenant)
    tasks.run_integration_sync(db, i)
    b = _birdseye(db, tenant)
    assert sorted(queued) == sorted(str(x.id) for x in b.values()) and len(queued) == 3
    tasks.run_integration_sync(db, i)
    assert len(queued) == 3  # nothing new, nothing queued

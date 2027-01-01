"""Route-server discovery: birdseye integrations kept in step with IXP Manager's ``routers`` table.

IXP Manager's API has no endpoint that lists routers with their looking-glass URL, so this reads
its database (read-only; only ``routers`` and ``vlan`` are queried) when ``NOM_IXPM_DB_URL`` is set.
It runs as part of the IXP Manager sync. Per route server (``type`` 1) with a birdseye API URL:

* no integration yet -> a birdseye integration named after the router's handle is created, with
  ``{"name": handle, "rs_asn": asn, "afi": 4|6}``, and synced straight away;
* one this discovery created -> its URL, ASN and address family follow IXP Manager;
* one added by hand (same name, or same URL) -> left alone;
* a router gone from IXP Manager (or no longer a route server) -> its created integration is
  disabled, not deleted, so its history stays.

Two routers with the same URL are reported and only the first is added: an IPv6 router pointing at
the IPv4 daemon would record every session twice. The birdseye sync checks the address family too.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.models import Integration

log = logging.getLogger(__name__)

ROUTERS_SQL = text(
    "SELECT r.handle, r.name, r.protocol, r.type, r.asn, r.api, r.api_type, v.name AS vlan "
    "FROM routers r LEFT JOIN vlan v ON v.id = r.vlan_id ORDER BY r.handle"
)
ROUTE_SERVER = 1  # IXP Manager Router::TYPE_ROUTE_SERVER
API_BIRDSEYE = 1  # IXP Manager Router::API_TYPE_BIRDSEYE


def fetch_routers(url: str) -> list[dict[str, Any]]:
    """The routers table, read with a short-lived connection (no pool kept open to IXP Manager)."""
    connect_args = {"connect_timeout": 10, "read_timeout": 30} if url.startswith("mysql") else {}
    engine = create_engine(url, poolclass=NullPool, connect_args=connect_args)
    try:
        with engine.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(ROUTERS_SQL)]
    finally:
        engine.dispose()


def _norm(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    return url[:-4] if url.endswith("/api") else url


def discover(db: Session, ixpm: Integration, routers: list[dict[str, Any]]) -> dict[str, Any]:
    """Create / update / disable this tenant's birdseye integrations from ``routers``."""
    owner = str(ixpm.id)
    existing = list(
        db.scalars(select(Integration).where(Integration.tenant_id == ixpm.tenant_id, Integration.kind == "birdseye"))
    )
    by_name = {i.name: i for i in existing}
    managed = {i.name: i for i in existing if (i.options or {}).get("managed_by") == owner}
    by_hand_urls = {_norm(i.base_url): i.name for i in existing if (i.options or {}).get("managed_by") != owner}
    out: dict[str, Any] = {"created": [], "updated": [], "disabled": [], "by_hand": [], "problems": []}
    seen_urls: dict[str, str] = {}
    new: list[Integration] = []
    wanted: set[str] = set()
    for r in routers:
        if int(r.get("type") or 0) != ROUTE_SERVER:
            continue
        handle = str(r["handle"])[:64]
        url = (r.get("api") or "").strip()
        if int(r.get("api_type") or 0) != API_BIRDSEYE or not url:
            out["problems"].append(f"{handle}: no birdseye API URL in IXP Manager (Routers)")
            continue
        key = _norm(url)
        if key in seen_urls:
            out["problems"].append(
                f"{handle}: same API URL as {seen_urls[key]} ({url}) - not added; correct it in IXP Manager (Routers)"
            )
            continue
        seen_urls[key] = handle
        opts = {
            "name": handle,
            "rs_asn": int(r["asn"]) if r.get("asn") else None,
            "afi": int(r["protocol"]) if r.get("protocol") else None,
            "vlan": r.get("vlan"),
            "managed_by": owner,
        }
        i = managed.get(handle)
        if i is None and (handle in by_name or key in by_hand_urls):
            out["by_hand"].append(by_name[handle].name if handle in by_name else by_hand_urls[key])
            continue
        wanted.add(handle)
        if i is None:
            i = Integration(
                tenant_id=ixpm.tenant_id, kind="birdseye", name=handle, base_url=url, options=opts, enabled=True
            )
            db.add(i)
            new.append(i)
            out["created"].append(handle)
        elif (
            i.base_url != url or {k: v for k, v in (i.options or {}).items() if k != "removed"} != opts or not i.enabled
        ):
            i.base_url, i.options, i.enabled = url, opts, True
            out["updated"].append(handle)
    for name, i in managed.items():
        if name not in wanted and i.enabled:
            i.enabled = False
            i.options = {**(i.options or {}), "removed": True}
            out["disabled"].append(name)
    db.flush()
    out["new_ids"] = [str(i.id) for i in new]
    return out


def discover_route_servers(db: Session, ixpm: Integration) -> dict[str, Any] | None:
    """Run discovery if configured; never fails the member sync (the outcome goes into its detail)."""
    url = get_settings().ixpm_db_url
    if not url or (ixpm.options or {}).get("discover_route_servers") is False:
        return None
    try:
        routers = fetch_routers(url)
    except Exception as e:  # noqa: BLE001 - reported in the sync detail
        log.warning("route-server discovery: cannot read IXP Manager's routers table: %s", e)
        msg = str(e).splitlines()[0][:300]
        return {"status": f"error: cannot read IXP Manager's routers table ({msg})"}
    return {"status": "ok", "routers": len(routers), **discover(db, ixpm, routers)}

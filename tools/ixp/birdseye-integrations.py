#!/usr/bin/env python3
"""Create the portal's birdseye integrations from IXP Manager's routers table.

1. Export the routers (tab-separated, header line) from the IXP Manager database:

   mysql -B -h <ixp db> -u <ro user> -p ixpmanager -e "
     SELECT handle, protocol, type, asn, api, api_type FROM routers ORDER BY handle" > routers.tsv

2. Dry run - checks every route server, changes nothing:

   python3 birdseye-integrations.py --portal https://noc.example.net --token nomt_... routers.tsv

3. Create the integrations and sync them: add --apply.

Checks per route server (type 1, api_type 1): birdseye answers, its BGP sessions are of the address
family the row says (an IPv6 row pointing at the IPv4 daemon would record every session twice), the
URL is not used by another row, and no integration of that name exists yet. Rows that fail are
reported and skipped. Standard library only; run it where the portal's API containers' network is
(the docker host), since that is where the syncs run from.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import urllib.error
import urllib.request


def http(method: str, url: str, token: str | None = None, body: dict | None = None, timeout: float = 15):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Accept", "application/json")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        return json.loads(data) if data else None


def api_base(url: str) -> str:
    url = url.rstrip("/")
    return url if url.endswith("/api") else url + "/api"


def check_birdseye(url: str, protocol: int) -> tuple[bool, str]:
    base = api_base(url)
    try:
        status = http("GET", f"{base}/status")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return False, f"birdseye not reachable ({getattr(e, 'reason', e)})"
    try:
        protos = (http("GET", f"{base}/protocols/bgp") or {}).get("protocols") or {}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return False, f"status ok but protocols failed ({getattr(e, 'reason', e)})"
    addrs = [p.get("neighbor_address") or "" for p in protos.values() if p.get("neighbor_address")]
    v6 = sum(1 for a in addrs if ":" in a)
    v4 = len(addrs) - v6
    router = (status or {}).get("status", {}).get("router_id") or "?"
    summary = f"router-id {router}, {len(addrs)} sessions ({v4} IPv4, {v6} IPv6)"
    if addrs and protocol == 6 and v6 == 0:
        return False, f"row is IPv6 but this birdseye has only IPv4 sessions - wrong URL? {summary}"
    if addrs and protocol == 4 and v4 == 0:
        return False, f"row is IPv4 but this birdseye has only IPv6 sessions - wrong URL? {summary}"
    return True, summary


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("routers_tsv", help="mysql -B output of the routers query (see above)")
    ap.add_argument("--portal", required=True, help="portal URL, e.g. https://noc.example.net")
    ap.add_argument("--token", required=True, help="portal API token (nomt_..., integrations:write)")
    ap.add_argument("--tenant", help="tenant slug (superusers acting in another tenant)")
    ap.add_argument("--apply", action="store_true", help="create the integrations and start a sync of each")
    ap.add_argument("--include-collectors", action="store_true", help="also route collectors (type 2)")
    a = ap.parse_args()

    portal = a.portal.rstrip("/") + "/api/v1"
    headers_tenant = a.tenant

    def portal_call(method: str, path: str, body: dict | None = None):
        req_url = portal + path
        req = urllib.request.Request(
            req_url, method=method, data=json.dumps(body).encode() if body is not None else None
        )
        req.add_header("Authorization", f"Bearer {a.token}")
        req.add_header("Accept", "application/json")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        if headers_tenant:
            req.add_header("X-Tenant", headers_tenant)
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read()
            return json.loads(data) if data else None

    try:
        existing = portal_call("GET", "/integrations")
    except urllib.error.HTTPError as e:
        print(f"portal refused the token: HTTP {e.code} {e.read().decode()[:200]}", file=sys.stderr)
        return 2
    taken = {i["name"] for i in existing} | {(i.get("options") or {}).get("name") for i in existing}
    taken_urls = {api_base(i["base_url"]) for i in existing if i["kind"] == "birdseye"}

    with open(a.routers_tsv, newline="") as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    types = {"1"} | ({"2"} if a.include_collectors else set())
    seen_urls: dict[str, str] = {}
    todo, problems = [], 0
    for r in rows:
        handle, url = r["handle"], (r.get("api") or "").strip()
        if r.get("type") not in types:
            print(f"  skip  {handle:18} type {r.get('type')} (not a route server)")
            continue
        if r.get("api_type") != "1" or not url:
            print(f"  FIX   {handle:18} no birdseye URL in IXP Manager")
            problems += 1
            continue
        base = api_base(url)
        if handle in taken:
            print(f"  have  {handle:18} integration exists")
            continue
        if base in seen_urls or base in taken_urls:
            other = seen_urls.get(base, "an existing integration")
            print(f"  FIX   {handle:18} {url} is also {other}'s URL - correct it in IXP Manager (Routers)")
            problems += 1
            continue
        seen_urls[base] = handle
        ok, msg = check_birdseye(url, int(r.get("protocol") or 4))
        print(f"  {'ok  ' if ok else 'FIX '}  {handle:18} {url}  {msg}")
        if ok:
            todo.append({"handle": handle, "url": url, "asn": int(r["asn"])})
        else:
            problems += 1

    print(f"\n{len(todo)} to add, {problems} to fix in IXP Manager or the network")
    if not a.apply:
        print("dry run - add --apply to create them")
        return 0
    for t in todo:
        body = {
            "kind": "birdseye",
            "name": t["handle"],
            "base_url": t["url"],
            "options": {"name": t["handle"], "rs_asn": t["asn"]},
            "enabled": True,
        }
        try:
            i = portal_call("POST", "/integrations", body)
            portal_call("POST", f"/integrations/{i['id']}/sync")
            print(f"  added {t['handle']} and started a sync")
        except urllib.error.HTTPError as e:
            print(f"  FAILED {t['handle']}: HTTP {e.code} {e.read().decode()[:200]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

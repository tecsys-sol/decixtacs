"""Live lookups for the IXP troubleshooting tools: IRR (IRRd whois), RPKI and PeeringDB.

* IRR - the same data IXP Manager builds route-server filters from. IRRd's machine protocol on
  port 43: ``!s`` selects the sources, ``!i<AS-SET>,1`` expands a set to its ASNs, ``!gAS<n>`` /
  ``!6AS<n>`` list the IPv4 / IPv6 route objects of an origin AS. Comparing what the IRR says *now*
  with what the route server filtered tells staff whether the member has to fix its IRR objects or
  IXP Manager / the route server has not picked up a fix yet.
* RPKI - RIPEstat's rpki-validation (status and the ROAs that decide it).
* PeeringDB - whether the member lists its IXP addresses (netixlan).

Every lookup fails soft: it returns an ``error`` string instead of raising, so a blocked port 43
or a rate-limited API never breaks a diagnosis.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass, field

import httpx

from app.core.config import get_settings


class IrrError(Exception):
    pass


@dataclass
class IrrClient:
    """One IRRd session (``!!`` keeps it open for several queries), cached per diagnosis."""

    host: str
    sources: str
    timeout: float = 15.0
    port: int = 43
    _sock: socket.socket | None = None
    _buf: bytes = b""
    _sets: dict[str, set[int] | None] = field(default_factory=dict)
    _routes: dict[tuple[int, int], list[str] | None] = field(default_factory=dict)

    def __enter__(self) -> IrrClient:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.sendall(b"!q\n")
            except OSError:
                pass
            self._sock.close()
            self._sock = None

    def _connect(self) -> None:
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as e:
            raise IrrError(f"cannot reach the IRR server {self.host}:{self.port} ({e})") from e
        self._buf = b""
        self._sock.sendall(b"!!\n")
        if self.sources:
            self._send(f"!s{self.sources}")
            self._read()

    def _send(self, cmd: str) -> None:
        assert self._sock is not None
        self._sock.sendall(cmd.encode() + b"\n")

    def _line(self) -> bytes:
        assert self._sock is not None
        while b"\n" not in self._buf:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise IrrError("the IRR server closed the connection")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line

    def _exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise IrrError("the IRR server closed the connection")
            self._buf += chunk
        data, self._buf = self._buf[:n], self._buf[n:]
        return data

    def _read(self) -> str | None:
        """IRRd answers ``A<len>`` + data + ``C``, ``C`` (no data), ``D`` (key not found) or ``F <error>``."""
        line = self._line().strip()
        while not line:
            line = self._line().strip()
        kind = line[:1]
        if kind == b"A":
            data = self._exact(int(line[1:]))
            end = self._line().strip()
            while not end:
                end = self._line().strip()
            return data.decode(errors="replace").strip()
        if kind == b"C":
            return ""
        if kind == b"D":
            return None
        raise IrrError(line.decode(errors="replace").removeprefix("F").strip() or "IRR query failed")

    def query(self, cmd: str) -> str | None:
        try:
            if self._sock is None:
                self._connect()
            self._send(cmd)
            return self._read()
        except (OSError, ValueError) as e:
            self.close()
            raise IrrError(f"IRR query {cmd!r} failed ({e})") from e

    def as_set_members(self, as_set: str) -> set[int] | None:
        """ASNs of an AS-SET (recursively), or of a single ``AS<n>``; None if the set does not exist."""
        key = as_set.upper()
        if key in self._sets:
            return self._sets[key]
        if key.startswith("AS") and key[2:].isdigit():
            out: set[int] | None = {int(key[2:])}
        else:
            raw = self.query(f"!i{as_set},1")
            out = (
                None
                if raw is None
                else {int(t[2:]) for t in raw.split() if t.upper().startswith("AS") and t[2:].isdigit()}
            )
        self._sets[key] = out
        return out

    def origin_routes(self, asn: int, family: int) -> list[str]:
        """Route (family 4) or route6 (family 6) objects with ``origin: AS<asn>``."""
        key = (asn, family)
        if key not in self._routes:
            raw = self.query(f"!{'g' if family == 4 else '6'}AS{asn}")
            self._routes[key] = (raw or "").split()
        return self._routes[key] or []


def irr_client() -> IrrClient:
    s = get_settings()
    return IrrClient(s.irr_whois_host, s.irr_sources)


def route_object_match(prefix: str, objects: list[str]) -> tuple[str, str | None]:
    """How a prefix relates to an origin's route objects: ("exact", obj), ("covered", covering obj -
    accepted only where the member may announce more specifics) or ("none", None)."""
    try:
        net = ipaddress.ip_network(prefix, strict=False)
    except ValueError:
        return "none", None
    covering = None
    for o in objects:
        try:
            on = ipaddress.ip_network(o, strict=False)
        except ValueError:
            continue
        if on.version != net.version:
            continue
        if on == net:
            return "exact", o
        if net.subnet_of(on) and (covering is None or on.prefixlen > ipaddress.ip_network(covering).prefixlen):
            covering = o
    return ("covered", covering) if covering else ("none", None)


def rpki_validation(asn: int, prefix: str, timeout: float = 10.0) -> dict:
    """{status: valid|invalid|invalid_asn|invalid_length|unknown, roas: [{origin, prefix, max_length,
    validity}]} or {error}."""
    s = get_settings()
    try:
        r = httpx.get(s.rpki_lookup_url, params={"resource": f"AS{asn}", "prefix": prefix}, timeout=timeout)
        r.raise_for_status()
        data = (r.json() or {}).get("data") or {}
    except (httpx.HTTPError, ValueError) as e:
        return {"error": f"RPKI lookup failed ({e})"}
    return {
        "status": data.get("status") or "unknown",
        "roas": [
            {k: roa.get(k) for k in ("origin", "prefix", "max_length", "validity")}
            for roa in data.get("validating_roas") or []
        ],
    }


def peeringdb_netixlan(asn: int, timeout: float = 10.0) -> dict:
    """{entries: [{ix, ipaddr4, ipaddr6, speed}]} - the IXP connections the network lists - or {error}."""
    s = get_settings()
    try:
        r = httpx.get(f"{s.peeringdb_url.rstrip('/')}/netixlan", params={"asn": asn}, timeout=timeout)
        r.raise_for_status()
        rows = (r.json() or {}).get("data") or []
    except (httpx.HTTPError, ValueError) as e:
        return {"error": f"PeeringDB lookup failed ({e})"}
    return {
        "entries": [
            {"ix": x.get("name"), "ipaddr4": x.get("ipaddr4"), "ipaddr6": x.get("ipaddr6"), "speed": x.get("speed")}
            for x in rows
        ]
    }

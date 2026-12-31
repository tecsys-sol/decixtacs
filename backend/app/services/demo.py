"""Deterministic demo data for a tenant (``python -m app.cli seed-demo --tenant <slug>``).

Everything goes through the real services - the backup engine (with a fake collector feeding
generated configs, back-dated so the Git history spans the last 30 days), TACACS log ingestion,
the compliance runner, the change-request state machine, the IXP Manager / birdseye sync code
(with canned API payloads) and alerting - so every page of the UI has realistic content. Used by
demos and the end-to-end test suite. Content is driven by a seeded RNG; timestamps are relative to
"now" so the 24h/7d dashboard windows are populated.
"""

from __future__ import annotations

import json
import random
import secrets
import shutil
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import encrypt_secret, hash_password, sha256
from app.db.base import utcnow
from app.models import (
    Alert,
    AlertChannel,
    AlertRule,
    ChangeRequest,
    ChangeRequestComment,
    CommandLog,
    ComplianceRun,
    ConfigBackup,
    ConfigIndexEntry,
    ConfigRestore,
    Credential,
    Device,
    DeviceGroup,
    DeviceModel,
    DriftEvent,
    ExternalObject,
    GoldenConfig,
    Group,
    Integration,
    IxpMember,
    Platform,
    Rack,
    Region,
    ReportSchedule,
    Role,
    RoleBinding,
    RouteServerClient,
    SessionRecording,
    Site,
    TacacsAuthEvent,
    TacacsCommandPolicy,
    TacacsConfigRevision,
    TacacsDevice,
    TacacsPolicy,
    TacacsServer,
    TacacsUserMapping,
    Tenant,
    User,
)
from app.services import audit, metrics
from app.services.backup.collector import CollectResult, CollectTarget
from app.services.backup.engine import run_backups
from app.services.bootstrap import seed_global
from app.services.changes import apply_transition
from app.services.compliance.runner import run_compliance
from app.services.integrations import ixpmanager
from app.services.tacacs.crypt import tacacs_crypt
from app.services.tacacs.ingest import ingest_lines

DEMO_PASSWORD = "Demo-Passw0rd-2026"  # demo users only; documented in docs/deployment.md
DEMO_USERS = {
    "alice": ("Alice Engineer", "network-engineers"),
    "bob": ("Bob Operator", "noc-operators"),
    "carol": ("Carol Manager", "change-managers"),
}
DEMO_GROUPS = {"network-engineers": "network-engineer", "noc-operators": "noc", "change-managers": "change-manager"}
SITES = [
    ("fra1", "Frankfurt FRA1", "Europe", 50.1109, 8.6821),
    ("ams1", "Amsterdam AMS1", "Europe", 52.3676, 4.9041),
    ("blr1", "Bangalore BLR1", "APAC", 12.9716, 77.5946),
    ("sin1", "Singapore SIN1", "APAC", 1.3521, 103.8198),
]
# hostname, site, platform, role, model, os_version, group
DEVICES = [
    ("mx204-fra1-core", "fra1", "junos", "core", "MX204", "23.4R2-S2", "Core routers"),
    ("mx10003-fra1-edge", "fra1", "junos", "edge", "MX10003", "22.4R3-S4", "Core routers"),
    ("7280r3-fra1-peer1", "fra1", "eos", "switch", "DCS-7280CR3-32P4", "4.31.2F", "Peering switches"),
    ("7280r3-fra1-peer2", "fra1", "eos", "switch", "DCS-7280CR3-32P4", "4.31.2F", "Peering switches"),
    ("fg600f-fra1-fw", "fra1", "fortios", "firewall", "FortiGate-600F", "7.2.8", "Firewalls"),
    ("mx204-ams1-core", "ams1", "junos", "core", "MX204", "23.4R2-S2", "Core routers"),
    ("7050x3-ams1-peer1", "ams1", "eos", "switch", "DCS-7050SX3-48YC8", "4.30.5M", "Peering switches"),
    ("asr1001x-ams1-ce", "ams1", "ios", "ce", "ASR1001-X", "17.9.4a", "Customer edge"),
    ("mx204-blr1-core", "blr1", "junos", "core", "MX204", "22.4R3-S4", "Core routers"),
    ("isr4451-blr1-ce", "blr1", "ios", "ce", "ISR4451-X", "17.6.6a", "Customer edge"),
    ("fg200f-blr1-fw", "blr1", "fortios", "firewall", "FortiGate-200F", "7.2.8", "Firewalls"),
    ("7280r3-sin1-peer1", "sin1", "eos", "switch", "DCS-7280CR3-32P4", "4.31.2F", "Peering switches"),
    ("asr1001x-sin1-ce", "sin1", "ios", "ce", "ASR1001-X", "17.9.4a", "Customer edge"),
]

# Point-to-point core / CE links (a, a_if, b, b_if); addresses are /31s from 10.200.0.0/24.
LINKS = [
    ("mx204-fra1-core", "et-0/0/0", "mx10003-fra1-edge", "et-0/0/0"),
    ("mx204-fra1-core", "et-0/0/1", "mx204-ams1-core", "et-0/0/0"),
    ("mx204-ams1-core", "et-0/0/1", "mx204-blr1-core", "et-0/0/0"),
    ("mx204-blr1-core", "et-0/0/1", "mx10003-fra1-edge", "et-0/0/1"),
    ("mx204-ams1-core", "xe-0/1/6", "asr1001x-ams1-ce", "TenGigabitEthernet0/1/0"),
    ("mx204-blr1-core", "xe-0/1/6", "isr4451-blr1-ce", "GigabitEthernet0/0/0"),
    ("mx10003-fra1-edge", "xe-1/0/6", "asr1001x-sin1-ce", "TenGigabitEthernet0/1/0"),
    ("mx10003-fra1-edge", "xe-1/0/7", "fg600f-fra1-fw", "port1"),
    ("isr4451-blr1-ce", "GigabitEthernet0/1/0", "fg200f-blr1-fw", "port1"),
]
# Router IX LAG (ae0) -> peering switch Port-Channel1
IX_UPLINKS = {
    "mx204-fra1-core": "7280r3-fra1-peer1",
    "mx10003-fra1-edge": "7280r3-fra1-peer2",
    "mx204-ams1-core": "7050x3-ams1-peer1",
}
UNREACHABLE = "asr1001x-sin1-ce"
PEERS = [
    (13335, "Cloudflare", "AS-CLOUDFLARE"),
    (15169, "Google", "AS-GOOGLE"),
    (20940, "Akamai", "AS-AKAMAI"),
    (2906, "Netflix", "AS-NFLX"),
    (32934, "Meta", "AS-FACEBOOK"),
    (16509, "Amazon", "AS-AMAZON"),
    (8075, "Microsoft", "AS-MICROSOFT"),
    (6939, "Hurricane Electric", "AS-HURRICANE"),
]
RS_ASN = 65000


def demo_layer2interfaces(switch_id: int) -> list[dict]:
    """Member ports as IXP Manager's provisioner API lists them, for the demo exchange."""
    out = []
    for k, (asn, name, _) in enumerate(PEERS):
        if 1 + k % 2 != switch_id:
            continue
        vlan = {
            "number": 100,
            "vlaninterfaceid": 100 + k,
            "macaddresses": [] if k == len(PEERS) - 1 else [f"02:00:00:00:{k:02x}:01"],
            "ipaddresses": {"ipv4": f"185.1.1.{10 + k}", "ipv6": f"2001:7f8:1::{asn:x}:1"},
        }
        base = {"type": "edge", "description": name, "dot1q": False, "virtualinterfaceid": 10 + k, "vlans": [vlan]}
        if k in (0, 4):  # two members on 2x100G LAGs
            out.append({**base, "lagframing": True, "lagmaster": True, "name": f"ae{k + 10}", "status": "connected"})
            for j in range(2):
                out.append(
                    {
                        **base,
                        "lagframing": True,
                        "lagmaster": False,
                        "name": f"et-{k}/0/{j}",
                        "status": "connected",
                        "shutdown": False,
                        "speed": 100000,
                    }
                )
        else:
            status = "quarantine" if k == len(PEERS) - 1 else "connected"
            out.append(
                {
                    **base,
                    "lagframing": False,
                    "name": f"et-{k}/0/0",
                    "status": status,
                    "shutdown": False,
                    "speed": 100000,
                }
            )
    return out


DEMO_FILTERED = {
    # protocol index -> [(prefix, origin AS path tail, reason codes)]
    1: [("198.51.100.0/24", [64500], [10]), ("203.0.113.0/25", [], [1]), ("192.0.2.0/24", [], [3])],
    3: [(f"100.{64 + j}.0.0/22", [64510 + j % 3], [9]) for j in range(8)]
    + [
        ("2.57.168.0/24", [], [13]),
        ("45.12.0.0/23", [64999], [10]),
        ("5.8.0.0/24", [], [8]),
        ("31.13.64.0/18", [], [13]),
    ],
    6: [("157.240.0.0/24", [], [12])],
}


def demo_filtered_routes(protocol: str) -> list[dict]:
    """Routes the demo route server tagged as filtered (IXP Manager's RS_ASN:1101:x), in birdseye's shape."""
    try:
        k = int(protocol[3:7]) - 1
        asn = int(protocol.rsplit("as", 1)[1])
    except (ValueError, IndexError):
        return []
    out = []
    for prefix, tail, codes in DEMO_FILTERED.get(k, []):
        path = [asn, *tail]
        nh = f"185.1.1.{10 + k}" if 8 not in codes else f"185.1.1.{200 + k}"
        out.append(
            {
                "network": prefix,
                "gateway": f"185.1.1.{10 + k}",
                "from_protocol": protocol,
                "bgp": {
                    "as_path": [str(a) for a in path],
                    "next_hop": nh,
                    # RPKI-invalid routes carry only the filter tag; others the RPKI info tag
                    "large_communities": [[RS_ASN, 1101, c] for c in codes]
                    + ([] if 13 in codes else [[RS_ASN, 1000, 2 if 12 in codes else 1]]),
                },
            }
        )
    return out


class DemoExists(RuntimeError):
    pass


@dataclass
class DevState:
    """Configuration state of one demo device; rendered per platform."""

    hostname: str
    platform: str
    idx: int
    ntp: list[str] = field(default_factory=lambda: ["10.255.0.10"])
    syslog: bool = False
    snmp_public: bool = False
    telnet: bool = False
    re_filter: bool = False
    tacacs: bool = True
    vlans: list[int] = field(default_factory=list)
    neighbors: list[tuple[str, int, str]] = field(default_factory=list)
    policies: list[str] = field(default_factory=list)
    customers: int = 1
    mgmt_ip: str = ""
    # (local interface, address/prefix, description) of point-to-point links
    p2p: list[tuple[str, str, str]] = field(default_factory=list)
    ix_uplink: str | None = None  # peering switch behind ae0 (routers) / router behind Port-Channel1 (switches)
    # (local port, neighbour system name, neighbour port) as LLDP reports them
    lldp: list[tuple[str, str, str]] = field(default_factory=list)

    def lldp_output(self) -> str | None:
        """What the device's LLDP command prints (native format per platform); None = not collected."""
        if self.platform == "junos":

            def d(v: str) -> list[dict]:
                return [{"data": v}]

            items = [
                {"lldp-local-port-id": d(a), "lldp-remote-system-name": d(sys_), "lldp-remote-port-id": d(b)}
                for a, sys_, b in self.lldp
            ]
            body = json.dumps({"lldp-neighbors-information": [{"lldp-neighbor-information": items}]}, indent=1)
            return "{master:0}\n" + body + "\n"
        if self.platform == "eos":
            rows = [{"port": a, "neighborDevice": sys_, "neighborPort": b, "ttl": 120} for a, sys_, b in self.lldp]
            return json.dumps({"lldpNeighbors": rows})
        if self.platform == "ios":
            blocks = [
                f"Local Intf: {a}\nChassis id: 2c6b.f5{n:02x}.0001\nPort id: {b}\nSystem Name: {sys_}\n"
                for n, (a, sys_, b) in enumerate(self.lldp)
            ]
            return (
                "------------------------------------------------\n".join([""] + blocks) + "\nTotal entries displayed"
            )
        return None

    def render(self) -> str:
        return {"junos": self._junos, "fortios": self._fortios}.get(self.platform, self._ios_like)()

    def _junos(self) -> str:
        out = [
            f"set system host-name {self.hostname}",
            "set system time-zone UTC",
            "set system login class noc permissions view",
            'set system login user netops authentication encrypted-password "$6$demo$0fT0Kc3y"',
            "set system services ssh protocol-version v2",
        ]
        if self.telnet:
            out.append("set system services telnet")
        if self.tacacs:
            out.append('set system tacplus-server 10.255.0.5 secret "$9$demoKey"')
        out += [f"set system ntp server {n}" for n in self.ntp]
        if self.syslog:
            out.append("set system syslog host 10.255.0.20 any notice")
        out.append(f"set snmp community {'public' if self.snmp_public else 'nom-ro-7f3a'} authorization read-only")
        out.append(f"set interfaces lo0 unit 0 family inet address 10.254.{self.idx}.1/32")
        if self.re_filter:
            out.append("set interfaces lo0 unit 0 family inet filter input PROTECT-RE")
            out.append("set firewall family inet filter PROTECT-RE term ssh from source-prefix-list MGMT")
            out.append("set firewall family inet filter PROTECT-RE term ssh then accept")
        if self.mgmt_ip:
            out.append(f"set interfaces fxp0 unit 0 family inet address {self.mgmt_ip}/24")
        for ifn, addr, desc in self.p2p:
            out.append(f'set interfaces {ifn} description "{desc}"')
            out.append(f"set interfaces {ifn} mtu 9192")
            out.append(f"set interfaces {ifn} unit 0 family inet address {addr}")
            out.append(f"set interfaces {ifn} unit 0 family iso")
            if ifn.startswith("et-"):
                out.append(f"set protocols isis interface {ifn}.0 point-to-point")
        cust = "xe-1/0" if self.hostname.startswith("mx10003") else "xe-0/1"
        for k in range(self.customers):
            cid, asn = 1000 + self.idx * 10 + k, 64500 + self.idx * 10 + k
            out.append(f'set interfaces {cust}/{k} description "CUST-{cid} AS{asn} 10G transit"')
        if self.vlans:
            members = ["et-0/0/2", "et-0/0/3"]
            for m in members:
                to = f" to {self.ix_uplink}" if self.ix_uplink else ""
                out.append(f'set interfaces {m} description "IX LAG ae0{to}"')
                out.append(f"set interfaces {m} gigether-options 802.3ad ae0")
            out.append('set interfaces ae0 description "IX peering LAN"')
            out.append("set interfaces ae0 flexible-vlan-tagging")
            out.append("set interfaces ae0 aggregated-ether-options lacp active")
        for n, v in enumerate(self.vlans):
            out.append(f'set interfaces ae0 unit {v} description "IX VLAN {v}"')
            out.append(f"set interfaces ae0 unit {v} vlan-id {v}")
            if n == 0:
                out.append(f"set interfaces ae0 unit {v} family inet address 185.1.{self.idx}.1/24")
        if self.platform == "junos" and self.hostname.startswith("mx204"):
            out.append('set interfaces xe-0/1/7 description "spare - faulty optic, RMA 44121"')
            out.append("set interfaces xe-0/1/7 disable")
        out.append("set protocols bgp group IX type external")
        for ip, asn, desc in self.neighbors:
            out.append(f'set protocols bgp group IX neighbor {ip} description "{desc}"')
            out.append(f"set protocols bgp group IX neighbor {ip} peer-as {asn}")
        out.append("set policy-options community IX-LEARNED members 65000:100")
        return "\n".join(out) + "\n"

    def _ios_like(self) -> str:
        out = [f"hostname {self.hostname}", "!"]
        if self.platform == "ios":
            out.append("ip ssh version 2")
        if self.tacacs:
            out += [
                "tacacs-server host 10.255.0.5 key 7 0822455D0A16",
                "aaa accounting commands 15 default start-stop group tacacs+",
            ]
        out += [f"ntp server {n}" for n in self.ntp]
        if self.syslog:
            out.append("logging host 10.255.0.20")
        out.append(f"snmp-server community {'public' if self.snmp_public else 'nom-ro-7f3a'} ro")
        out.append("!")
        for v in self.vlans:
            out += [f"vlan {v}", f"   name IX-VLAN-{v}", "!"]
        out += ["interface Loopback0", f"   ip address 10.254.{self.idx}.1/32", "!"]
        eos = self.platform == "eos"
        for ifn, addr, desc in self.p2p:
            ip, plen = addr.split("/")
            mask = "255.255.255.254" if plen == "31" else "255.255.255.252"
            out += [f"interface {ifn}", f"   description {desc}", "   mtu 9100"]
            out += [
                f"   ip address {addr}" if eos else f"   ip address {ip} {mask}",
                "   ip ospf network point-to-point",
                "!",
            ]
        if eos and self.ix_uplink:
            for m in ("Ethernet31/1", "Ethernet32/1") if "7280" in self.hostname else ("Ethernet49/1", "Ethernet50/1"):
                out += [
                    f"interface {m}",
                    f"   description to {self.ix_uplink} ae0",
                    "   channel-group 1 mode active",
                    "!",
                ]
            out += ["interface Port-Channel1", f"   description uplink {self.ix_uplink}", "   switchport mode trunk"]
            out += [f"   switchport trunk allowed vlan {','.join(str(v) for v in self.vlans) or '1'}", "!"]
        for k in range(self.customers):
            name = (
                (f"Ethernet{k + 1}/1" if "7280" in self.hostname else f"Ethernet{k + 1}")
                if eos
                else f"GigabitEthernet0/0/{k + 1}"
            )
            asn = 64500 + self.idx * 10 + k
            out += [f"interface {name}", f"   description CUST-{1000 + self.idx * 10 + k} AS{asn}"]
            if eos and self.vlans:
                out += ["   switchport mode access", f"   switchport access vlan {self.vlans[0]}"]
            out.append("!")
        if self.mgmt_ip:
            mg = "Management1" if eos else "GigabitEthernet0"
            out += [
                f"interface {mg}",
                "   description oob management",
                f"   ip address {self.mgmt_ip}/24" if eos else f"   ip address {self.mgmt_ip} 255.255.255.0",
                "!",
            ]
        if self.neighbors:
            out.append("router bgp 65000")
            for ip, asn, desc in self.neighbors:
                out.append(f"   neighbor {ip} remote-as {asn}")
                out.append(f"   neighbor {ip} description {desc.replace(' ', '-')}")
            out.append("!")
        out.append("end")
        return "\n".join(out) + "\n"

    def _fortios(self) -> str:
        out = ["config system global", f'    set hostname "{self.hostname}"', '    set timezone "Etc/UTC"', "end"]
        out += ["config system interface"]
        if self.mgmt_ip:
            out += [
                '    edit "mgmt"',
                f"        set ip {self.mgmt_ip} 255.255.255.0",
                "        set allowaccess ping https ssh",
            ]
            out += ['        set description "oob management"', "    next"]
        for ifn, addr, desc in self.p2p:
            ip, plen = addr.split("/")
            mask = "255.255.255.254" if plen == "31" else "255.255.255.252"
            out += [
                f'    edit "{ifn}"',
                '        set vdom "root"',
                f"        set ip {ip} {mask}",
                "        set type physical",
            ]
            out += [f'        set description "{desc}"', "        set role wan", "    next"]
        out += [
            '    edit "LAN-AGG"',
            '        set vdom "root"',
            "        set type aggregate",
            '        set member "port3" "port4"',
        ]
        out += ['        set description "inside LAN"', f"        set ip 10.50.{self.idx}.1 255.255.255.0", "    next"]
        out += [
            '    edit "port9"',
            '        set vdom "root"',
            "        set status down",
            '        set description "spare"',
            "    next",
        ]
        out.append("end")
        out += ["config system ntp", "    set ntpsync enable", "    config ntpserver"]
        for i, n in enumerate(self.ntp, 1):
            out += [f"        edit {i}", f'            set server "{n}"', "        next"]
        out += ["    end", "end"]
        if self.syslog:
            out += ["config log syslogd setting", "    set status enable", '    set server "10.255.0.20"', "end"]
        if self.tacacs:
            out += [
                "config user tacacs+",
                '    edit "tac-fra1"',
                '        set server "10.255.0.5"',
                "        set key ENC demoKey",
                "    next",
                "end",
            ]
        out += ["config firewall policy"]
        for i, p in enumerate(self.policies, 1):
            out += [
                f"    edit {i}",
                f'        set name "{p}"',
                "        set action accept",
                "        set logtraffic all",
                "    next",
            ]
        out.append("end")
        return "\n".join(out) + "\n"


def _initial_state(rng: random.Random, i: int, hostname: str, platform: str) -> DevState:
    st = DevState(hostname, platform, i)
    st.ntp = ["10.255.0.10"] + (["10.255.0.11"] if rng.random() < 0.5 else [])
    st.syslog = rng.random() < 0.6
    st.snmp_public = hostname in ("mx204-ams1-core", "isr4451-blr1-ce", "7050x3-ams1-peer1")
    st.telnet = hostname == "mx204-blr1-core"
    st.re_filter = platform == "junos" and rng.random() < 0.5
    st.tacacs = hostname != "fg200f-blr1-fw"
    if platform in ("junos", "eos"):
        st.vlans = sorted(rng.sample([100, 200, 300, 400, 444, 445], 2))
        st.neighbors = [(f"185.1.{i}.{10 + k}", asn, name) for k, (asn, name, _) in enumerate(rng.sample(PEERS, 3))]
    if platform == "fortios":
        st.policies = ["MGMT-to-DEVICES", "NOC-to-MONITORING", "OUTBOUND-WEB"]
    return st


def _change_ops(st: DevState, rng: random.Random) -> list[tuple[str, Callable[[], object]]]:
    """(reason, mutation) candidates that make sense for the device right now."""
    ops: list[tuple[str, Callable[[], object]]] = []
    if st.platform != "fortios" and st.customers < 6:
        ops.append(("Provision customer port", lambda: setattr(st, "customers", st.customers + 1)))
    if len(st.ntp) < 2:
        ops.append(("Add secondary NTP server", lambda: st.ntp.append("10.255.0.11")))
    if not st.syslog:
        ops.append(("Send logs to central syslog collector", lambda: setattr(st, "syslog", True)))
    if st.platform in ("junos", "eos"):
        free = [v for v in (447, 500, 501, 600, 601) if v not in st.vlans]
        if free:
            v = free[0]
            ops.append((f"Added new IX VLAN {v}", lambda: st.vlans.append(v)))
        used = {asn for _, asn, _ in st.neighbors}
        cand = [p for p in PEERS if p[0] not in used]
        if cand:
            asn, name, _ = rng.choice(cand)
            ip = f"185.1.{st.idx}.{10 + len(st.neighbors) + rng.randint(3, 40)}"
            ops.append((f"New peering session with AS{asn} {name}", lambda: st.neighbors.append((ip, asn, name))))
        if len(st.neighbors) > 2:
            ops.append(("Remove depeered neighbour", lambda: st.neighbors.pop(0)))
    if st.platform == "junos" and not st.re_filter:
        ops.append(("Apply RE protection filter to lo0", lambda: setattr(st, "re_filter", True)))
    if st.platform == "fortios":
        n = len(st.policies)
        ops.append((f"Allow new monitoring flow #{n}", lambda: st.policies.append(f"MONITORING-{n}")))
    return ops


def _config_commands(platform: str, before: str, after: str) -> list[str]:
    """The commands an engineer would have typed to turn ``before`` into ``after``."""
    old, new = before.splitlines(), after.splitlines()
    removed = [ln for ln in old if ln not in set(new)]
    added = [ln for ln in new if ln not in set(old)]
    if platform == "junos":
        return [f"delete {ln.removeprefix('set ')}" for ln in removed] + added
    if platform == "fortios":
        return []
    cmds: list[str] = []
    for ln in removed:
        cmds.append(f"no {ln.strip()}")
    parent = None
    for ln in added:
        if ln.startswith(" "):  # sub-command: enter its parent block first
            idx = new.index(ln)
            p = next((new[k] for k in range(idx, -1, -1) if not new[k].startswith(" ")), None)
            if p and p != parent:
                cmds.append(p)
                parent = p
        else:
            parent = None
        cmds.append(ln.strip())
    return cmds


def _acct_lines(
    st: DevState,
    ip: str,
    user: str,
    when: datetime,
    reason: str,
    commands: list[str] | None = None,
    helper: str | None = None,
) -> list[str]:
    """Accounting records of one change; with ``helper`` a second engineer typed the last part."""
    commands = commands or []
    if st.platform == "junos":
        head, tail = ["configure private"], ["show | compare", f'commit comment "{reason}"', "exit"]
        svc = "junos-exec"
    elif st.platform == "fortios":
        head, tail = ["config firewall policy", "edit 0"], ["end"]
        svc = "fortigate"
    else:
        head, tail = ["configure terminal"], ["end", "write memory"]
        svc = "shell"
    split = len(commands) - len(commands) // 3 if helper and len(commands) >= 3 else len(commands)
    seq = [(user, c) for c in head + commands[:split]]
    if split < len(commands):
        seq += [(helper, c) for c in head + commands[split:]] + [(helper, "exit" if st.platform == "junos" else "end")]
    seq += [(user, c) for c in tail]
    total = len(seq)
    out = []
    for k, (u, c) in enumerate(seq):
        ts = (when - timedelta(seconds=20 * (total - k) + 60)).strftime("%Y-%m-%d %H:%M:%S +0000")
        out.append(f"{ts}\t{ip}\t{u}\tssh\t192.0.2.{10 + len(u)}\tstop\tservice={svc}\tcmd={c}")
    return out


class _Collector:
    def __init__(self):
        self.configs: dict[str, str] = {}  # device_id -> running config
        self.neighbors: dict[str, str | None] = {}  # device_id -> LLDP command output
        self.failing: set[str] = set()

    def __call__(self, targets: list[CollectTarget]) -> list[CollectResult]:
        return [
            CollectResult(t.device_id, False, error="connection timed out after 60s")
            if t.device_id in self.failing
            else CollectResult(
                t.device_id,
                True,
                config=self.configs[t.device_id],
                duration_ms=900 + len(t.hostname) * 37,
                neighbors=self.neighbors.get(t.device_id),
            )
            for t in targets
        ]


def _backdate(db: Session, tenant_id: uuid.UUID, marker: datetime, when: datetime) -> None:
    """Move alerts/drift events created since ``marker`` (wall clock) to the simulated time."""
    db.flush()
    db.execute(update(Alert).where(Alert.tenant_id == tenant_id, Alert.created_at >= marker).values(created_at=when))
    db.execute(
        update(DriftEvent)
        .where(DriftEvent.tenant_id == tenant_id, DriftEvent.detected_at >= marker)
        .values(detected_at=when)
    )


WIPE_ORDER = [
    ChangeRequestComment,
    ConfigRestore,
    ComplianceRun,
    DriftEvent,
    GoldenConfig,
    ConfigIndexEntry,
    ConfigBackup,
    ChangeRequest,
    Alert,
    AlertRule,
    AlertChannel,
    ReportSchedule,
    RouteServerClient,
    IxpMember,
    ExternalObject,
    TacacsUserMapping,
    TacacsCommandPolicy,
    TacacsPolicy,
    TacacsDevice,
    TacacsConfigRevision,
    TacacsServer,
    CommandLog,
    TacacsAuthEvent,
    SessionRecording,
    Device,
    DeviceGroup,
    Credential,
    Rack,
    Site,
    Region,
]


def wipe(db: Session, tenant: Tenant) -> None:
    """Remove the tenant's inventory/activity data (audit trail and non-demo users are kept)."""
    for model in WIPE_ORDER:
        db.execute(delete(model).where(model.tenant_id == tenant.id).execution_options(synchronize_session=False))
    db.execute(delete(Integration).where(Integration.tenant_id == tenant.id, Integration.name.like("%-demo")))
    demo_users = select(User.id).where(User.tenant_id == tenant.id, User.username.in_(DEMO_USERS))
    db.execute(delete(RoleBinding).where(RoleBinding.user_id.in_(demo_users)))
    db.execute(delete(User).where(User.tenant_id == tenant.id, User.username.in_(DEMO_USERS)))
    db.execute(delete(Group).where(Group.tenant_id == tenant.id, Group.name.in_(DEMO_GROUPS)))
    db.flush()
    s = get_settings()
    shutil.rmtree(Path(s.backup_repo_root) / tenant.slug, ignore_errors=True)
    shutil.rmtree(Path(s.backup_repo_root).parent / "recordings" / str(tenant.id), ignore_errors=True)
    db.expire_all()


def seed_demo(db: Session, tenant: Tenant, *, force: bool = False, seed: int = 42) -> dict[str, int]:
    has_devices = db.scalar(select(func.count()).select_from(Device).where(Device.tenant_id == tenant.id))
    if has_devices and not force:
        raise DemoExists(f"tenant {tenant.slug} already has {has_devices} devices; use --force to wipe and re-seed")
    if force:
        wipe(db, tenant)
    rng = random.Random(seed)  # noqa: S311 - deterministic demo content, not security
    now = utcnow().replace(microsecond=0)
    tid = tenant.id
    seed_global(db)

    # --- people ---------------------------------------------------------------------------
    roles = {r.name: r for r in db.scalars(select(Role).where(Role.tenant_id.is_(None)))}
    groups: dict[str, Group] = {}
    for gname, role in DEMO_GROUPS.items():
        g = Group(tenant_id=tid, name=gname, description=f"Demo group ({role})")
        db.add(g)
        db.flush()
        db.add(RoleBinding(tenant_id=tid, role_id=roles[role].id, group_id=g.id))
        groups[gname] = g
    users: dict[str, User] = {}
    for uname, (full, gname) in DEMO_USERS.items():
        u = User(
            tenant_id=tid,
            username=uname,
            email=f"{uname}@example.net",
            full_name=full,
            password_hash=hash_password(DEMO_PASSWORD),
            password_changed_at=now,
        )
        u.groups = [groups[gname]]
        db.add(u)
        users[uname] = u
    db.flush()

    # --- inventory ------------------------------------------------------------------------
    platforms = {p.slug: p for p in db.scalars(select(Platform))}
    regions: dict[str, Region] = {}
    sites: dict[str, Site] = {}
    for slug, name, region, lat, lon in SITES:
        if region not in regions:
            regions[region] = Region(tenant_id=tid, name=region, slug=region.lower())
            db.add(regions[region])
            db.flush()
        sites[slug] = Site(
            tenant_id=tid, slug=slug, name=name, kind="pop", region_id=regions[region].id, latitude=lat, longitude=lon
        )
        db.add(sites[slug])
    db.flush()
    for s in sites.values():
        db.add(Rack(tenant_id=tid, site_id=s.id, name=f"{s.slug.upper()}-R01"))
    cred = Credential(
        tenant_id=tid, name="demo-backup", username="nom-backup", password_enc=encrypt_secret("demo"), rotated_at=now
    )
    db.add(cred)
    dgroups = {
        name: DeviceGroup(tenant_id=tid, name=name, kind=kind, description=f"Demo: {name.lower()}")
        for name, kind in [
            ("Core routers", "core-routers"),
            ("Peering switches", "custom"),
            ("Firewalls", "firewalls"),
            ("Customer edge", "customer-edge"),
        ]
    }
    db.add_all(dgroups.values())
    db.flush()
    devices: dict[str, Device] = {}
    states: dict[str, DevState] = {}
    for i, (host, site, plat, role, _model, osv, gname) in enumerate(DEVICES, 1):
        p = platforms[plat]
        d = Device(
            tenant_id=tid,
            hostname=host,
            management_ip=f"10.{10 + [s[0] for s in SITES].index(site)}.0.{i}",
            site_id=sites[site].id,
            platform_id=p.id,
            vendor_id=p.vendor_id,
            credential_id=cred.id,
            serial=f"{plat[:2].upper()}{rng.randint(10**7, 10**8 - 1)}",
            os_version=osv,
            role=role,
            tags=["demo", site] + (["ixp"] if role == "switch" else []),
            custom_fields={"model": _model},
        )
        d.groups = [dgroups[gname]]
        db.add(d)
        devices[host] = d
        states[host] = _initial_state(rng, i, host, plat)
    db.flush()
    # hardware models (NetBox would provide these) and the physical topology
    models: dict[tuple, DeviceModel] = {}
    for host, _site, _plat, _role, model, _osv, _g in DEVICES:
        d = devices[host]
        if d.vendor_id:
            key = (d.vendor_id, model)
            if key not in models:
                models[key] = db.scalar(
                    select(DeviceModel).where(DeviceModel.vendor_id == d.vendor_id, DeviceModel.name == model)
                ) or DeviceModel(vendor_id=d.vendor_id, name=model)
                db.add(models[key])
            d.model = models[key]
        states[host].mgmt_ip = d.management_ip
    for n, (a, a_if, b, b_if) in enumerate(LINKS):
        states[a].p2p.append((a_if, f"10.200.0.{2 * n}/31", f"core: to {b} {b_if}"))
        states[b].p2p.append((b_if, f"10.200.0.{2 * n + 1}/31", f"core: to {a} {a_if}"))
    for router, switch in IX_UPLINKS.items():
        states[router].ix_uplink = switch
        states[switch].ix_uplink = router
    for a, a_if, b, b_if in LINKS:
        if states[a].platform != "fortios" and states[b].platform != "fortios":
            states[a].lldp.append((a_if, b, b_if))
            states[b].lldp.append((b_if, a, a_if))
    for router, switch in IX_UPLINKS.items():
        sw_ports = ("Ethernet31/1", "Ethernet32/1") if "7280" in switch else ("Ethernet49/1", "Ethernet50/1")
        for r_if, s_if in zip(("et-0/0/2", "et-0/0/3"), sw_ports, strict=True):
            states[router].lldp.append((r_if, f"{switch}.demo.example", s_if))
            states[switch].lldp.append((s_if, router, r_if))
    for host, st in states.items():
        if st.platform == "junos":  # a transit customer's router answers LLDP on the first customer port
            cust = "xe-1/0/0" if host.startswith("mx10003") else "xe-0/1/0"
            st.lldp.append((cust, f"cust-{1000 + st.idx * 10}-rtr1", "TenGigE0/0/0/0"))
    db.flush()

    # --- TACACS+ --------------------------------------------------------------------------
    server = TacacsServer(
        tenant_id=tid, name="tac-fra1", address="10.255.0.5", agent_token_hash=sha256(secrets.token_urlsafe(32))
    )
    db.add(server)
    vendor_map = {"junos": "juniper", "eos": "arista", "ios": "cisco", "fortios": "fortinet"}
    for host, d in devices.items():
        db.add(
            TacacsDevice(
                tenant_id=tid,
                name=host,
                address=d.management_ip,
                device_id=d.id,
                vendor=vendor_map[states[host].platform],
                key_enc=encrypt_secret(secrets.token_urlsafe(24)),
                key_rotated_at=now - timedelta(days=rng.randint(10, 200)),
            )
        )
    eng = TacacsPolicy(
        tenant_id=tid,
        name="engineers-full",
        description="Network engineers: full access, everything accounted",
        priority=10,
        group_id=groups["network-engineers"].id,
        privilege_level=15,
        junos_class="super-user",
        fortigate_profile="super_admin",
        arista_role="network-admin",
        default_action="permit",
    )
    noc = TacacsPolicy(
        tenant_id=tid,
        name="noc-readonly",
        description="NOC: operational commands only",
        priority=20,
        group_id=groups["noc-operators"].id,
        privilege_level=1,
        junos_class="read-only",
        fortigate_profile="prof_admin_ro",
        arista_role="network-operator",
        default_action="deny",
    )
    db.add_all([eng, noc])
    db.flush()
    for seq, (action, pattern, alert) in enumerate(
        [
            ("deny", "^request system (reboot|halt|power-off)", True),
            ("permit", "^show ", False),
            ("permit", "^ping ", False),
            ("permit", "^traceroute ", False),
            ("permit", "^monitor interface", False),
        ],
        1,
    ):
        db.add(
            TacacsCommandPolicy(
                tenant_id=tid, policy_id=noc.id, sequence=seq * 10, action=action, pattern=pattern, alert_on_match=alert
            )
        )
    for uname, u in users.items():
        db.add(
            TacacsUserMapping(
                tenant_id=tid,
                user_id=u.id,
                tacacs_username=uname,
                auth_method="crypt",
                password_crypt=tacacs_crypt(DEMO_PASSWORD),
                valid_until=(now + timedelta(days=90)) if uname == "bob" else None,
            )
        )
    db.flush()

    # --- Git history through the backup engine ---------------------------------------------
    collector = _Collector()
    ids = {h: str(d.id) for h, d in devices.items()}
    stats = {"backups": 0, "changes": 0, "compliance_runs": 0}

    def snapshot(hosts: list[str], when: datetime, **kw) -> list[ConfigBackup]:
        for h in hosts:
            collector.configs[ids[h]] = states[h].render()
            collector.neighbors[ids[h]] = states[h].lldp_output()
        marker = utcnow()
        out = run_backups(db, tid, [devices[h].id for h in hosts], collector=collector, at=when, **kw)
        _backdate(db, tid, marker, when)
        stats["backups"] += len(out)
        return out

    def change(host: str, when: datetime) -> None:
        st = states[host]
        ops = _change_ops(st, rng)
        if not ops:
            return
        why, op = rng.choice(ops)
        before = st.render()
        op()
        author = rng.choice(["alice", "alice", "bob", "dave"])
        # now and then a colleague finishes part of the change in their own session
        helper = rng.choice([u for u in ("alice", "bob", "dave") if u != author]) if rng.random() < 0.3 else None
        cmds = _config_commands(st.platform, before, st.render())
        ingest_lines(db, tid, _acct_lines(st, devices[host].management_ip, author, when, why, cmds, helper))
        snapshot([host], when)
        stats["changes"] += 1

    def compliance(when: datetime) -> None:
        marker = utcnow()
        run = run_compliance(db, tid)
        run.started_at, run.finished_at = when, when + timedelta(seconds=42)
        _backdate(db, tid, marker, when)
        stats["compliance_runs"] += 1

    # Everything below is scheduled on a plan and executed in time order, so Git history, author
    # correlation (accounting "since the last change") and change-request snapshots line up.
    plan: list[tuple[datetime, int, Callable[[], object]]] = []

    def at(when: datetime, fn: Callable[[], object]) -> None:
        plan.append((when, len(plan), fn))

    start = now - timedelta(days=30)
    at(start, partial(snapshot, list(devices), start, reason="Initial backup"))
    at(start + timedelta(hours=1), partial(compliance, start + timedelta(hours=1)))
    hosts = [h for h in devices if h != UNREACHABLE]
    days = sorted(rng.sample(range(1, 29), 16))
    for day in days:
        for host in rng.sample(hosts, rng.choice([1, 1, 2])):
            when = start + timedelta(days=day, hours=rng.randint(8, 18), minutes=rng.randint(0, 59))
            at(when, partial(change, host, when))
        if day in (days[3], days[8], days[12]):
            when = start + timedelta(days=day, hours=23)
            at(when, partial(compliance, when))

    # --- change requests ------------------------------------------------------------------
    alice, carol = users["alice"], users["carol"]
    perms = {"changes:write", "changes:approve"}
    crs: dict[str, ChangeRequest] = {}

    def new_cr(key: str, title: str, hosts_: list[str], risk: str, created: datetime, **kw) -> None:
        cr = ChangeRequest(
            tenant_id=tid,
            number=len(crs) + 1,
            title=title,
            risk=risk,
            requested_by=alice.id,
            device_ids=[ids[h] for h in hosts_],
            created_at=created,
            implementation_plan="1. Pre-checks\n2. Apply configuration\n3. Verify BGP sessions / ports",
            rollback_plan="Restore the pre-change backup from NetworkOps Manager.",
            **kw,
        )
        db.add(cr)
        db.flush()
        crs[key] = cr

    def step(key: str, name: str, actor: User, when: datetime, comment: str = "") -> None:
        cr = crs[key]
        before = cr.state
        apply_transition(cr, name, actor, perms)
        for attr in ("approved_at", "implemented_at", "closed_at"):
            if getattr(cr, attr) and abs((getattr(cr, attr) - when).total_seconds()) > 60:
                setattr(cr, attr, when)
        db.add(
            ChangeRequestComment(
                tenant_id=tid,
                change_request_id=cr.id,
                author_id=actor.id,
                body=comment,
                transition=f"{before}->{cr.state}",
                created_at=when,
            )
        )
        if name in ("approve", "implement"):
            kind = "pre" if name == "approve" else "post"
            hosts_ = [h for h in devices if ids[h] in cr.device_ids and h != UNREACHABLE]
            backups = snapshot(
                hosts_,
                when,
                trigger="change",
                reason=f"CHG-{cr.number} {kind}-change snapshot",
                change_request_id=cr.id,
            )
            attr = "pre_backup_ids" if kind == "pre" else "post_backup_ids"
            setattr(cr, attr, [*getattr(cr, attr), *(str(b.id) for b in backups)])
        db.flush()

    def cr_change(key: str, host: str, when: datetime, why: str, mutate: Callable[[DevState], object]) -> None:
        st = states[host]
        before = st.render()
        mutate(st)
        cmds = _config_commands(st.platform, before, st.render())
        ingest_lines(db, tid, _acct_lines(st, devices[host].management_ip, "alice", when, why, cmds))
        snapshot([host], when, trigger="change", change_request_id=crs[key].id)
        stats["changes"] += 1

    def script(key: str, created: datetime, title: str, hosts_: list[str], risk: str, steps: list, **kw) -> None:
        at(created, partial(new_cr, key, title, hosts_, risk, created, **kw))
        for offset, what, *rest in steps:
            when = created + offset
            if callable(what):
                at(when, partial(what, when))
            else:
                at(when, partial(step, key, what, *rest[:1], when, *rest[1:]))

    h1, d1 = timedelta(hours=1), timedelta(days=1)
    script(
        "cr1",
        now - 21 * d1,
        "Add IX VLAN 446 to the FRA peering fabric",
        ["7280r3-fra1-peer1"],
        "medium",
        [
            (h1, "submit", alice),
            (5 * h1, "approve", carol, "Approved for the Tuesday window"),
            (
                d1 + h1,
                lambda w: cr_change("cr1", "7280r3-fra1-peer1", w, "Add IX VLAN 446", lambda s: s.vlans.append(446)),
            ),
            (d1 + 2 * h1, "implement", alice, "VLAN live, members notified"),
            (2 * d1, "close", alice, "No incidents"),
        ],
        external_ticket="NOC-4711",
    )
    script(
        "cr6",
        now - 9 * d1,
        "Disable IPv6 RA guard on CE ports",
        ["asr1001x-ams1-ce", "isr4451-blr1-ce"],
        "high",
        [(h1, "submit", alice), (d1, "reject", carol, "Needs a security review first")],
    )
    unpublic = lambda s: setattr(s, "snmp_public", False)  # noqa: E731
    script(
        "cr2",
        now - 4 * d1,
        "Harden SNMP communities on AMS and BLR",
        ["mx204-ams1-core", "isr4451-blr1-ce"],
        "low",
        [
            (timedelta(minutes=20), "submit", alice),
            (3 * h1, "approve", carol, "OK - low risk"),
            (d1, lambda w: cr_change("cr2", "mx204-ams1-core", w, "Remove public SNMP community", unpublic)),
            (d1 + h1 / 4, lambda w: cr_change("cr2", "isr4451-blr1-ce", w, "Remove public SNMP community", unpublic)),
            (d1 + h1 / 2, "implement", alice, "Both devices done"),
        ],
    )
    script(
        "cr3",
        now - 2 * d1,
        "Upgrade Junos on mx204-blr1-core to 23.4R2-S2",
        ["mx204-blr1-core"],
        "high",
        [(h1 / 6, "submit", alice), (6 * h1, "approve", carol, "Make sure traffic is drained first")],
        scheduled_start=now + 5 * d1,
        scheduled_end=now + 5 * d1 + 2 * h1,
    )
    script(
        "cr4",
        now - 20 * h1,
        "New peering session with AS6939 at SIN1",
        ["7280r3-sin1-peer1"],
        "medium",
        [(h1, "submit", alice)],
    )
    script(
        "cr5",
        now - 6 * h1,
        "Migrate syslog to the new collector",
        ["mx204-fra1-core", "mx204-ams1-core", "7280r3-fra1-peer1", "fg600f-fra1-fw"],
        "low",
        [],
    )

    # --- golden config, a late change, last compliance run ---------------------------------
    def golden(_when: datetime) -> None:
        db.add(
            GoldenConfig(
                tenant_id=tid,
                name="Junos NTP + syslog baseline",
                device_group_id=dgroups["Core routers"].id,
                mode="snippet",
                content="set system ntp server 10.255.0.10\nset system ntp server 10.255.0.11\n"
                "set system syslog host 10.255.0.20 any notice\n",
            )
        )
        db.flush()

    when = now - d1 - 4 * h1
    at(when, partial(golden, when))
    at(when + h1, partial(change, "mx204-fra1-core", when + h1))
    at(now - d1, partial(compliance, now - d1))
    for _when, _, fn in sorted(plan, key=lambda x: (x[0], x[1])):
        fn()

    # --- TACACS accounting / authentication (last 7 days) + final poll ---------------------
    ops_cmds = [
        "show bgp summary",
        "show interfaces terse",
        "show log messages | last 50",
        "show route 185.1.0.0/16",
        "ping 185.1.1.10 count 5",
        "show ip bgp summary",
        "show interfaces status",
        "traceroute 8.8.8.8",
        "show system alarms",
        "show lldp neighbors",
    ]
    lines: list[str] = []
    for k in range(260):
        when = now - timedelta(minutes=rng.randint(5, 7 * 24 * 60))
        host = rng.choice(hosts)
        user = rng.choice(["alice", "bob", "bob", "carol", "dave"])
        ts = when.strftime("%Y-%m-%d %H:%M:%S +0000")
        ip, src = devices[host].management_ip, f"192.0.2.{10 + len(user)}"
        lines.append(f"{ts}\t{ip}\t{user}\tssh\t{src}\tstop\ttask_id={k}\tcmd={rng.choice(ops_cmds)}")
        if k % 4 == 0:
            lines.append(f"{ts}\t{ip}\t{user}\tssh\t{src}\tshell login succeeded")
        if k % 5 == 0:
            lines.append(f"{ts}\t{ip}\t{user}\tssh\t{src}\tpermit\tcmd={rng.choice(ops_cmds)}")
    for _ in range(6):
        ts = (now - timedelta(hours=rng.randint(1, 20))).strftime("%Y-%m-%d %H:%M:%S +0000")
        lines.append(f"{ts}\t{devices['mx204-fra1-core'].management_ip}\tadmin\tssh\t203.0.113.66\tshell login failed")
    ts = (now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S +0000")
    lines.append(
        f"{ts}\t{devices['mx204-ams1-core'].management_ip}\tbob\tssh\t192.0.2.13\tdeny\tcmd=request system reboot"
    )
    marker = utcnow()
    acct = ingest_lines(db, tid, lines)
    _backdate(db, tid, marker, now - timedelta(hours=3))
    collector.failing.add(ids[UNREACHABLE])
    snapshot(list(devices), now - timedelta(minutes=35))
    compliance(now - timedelta(minutes=30))

    # --- session recordings ---------------------------------------------------------------
    rec_root = Path(get_settings().backup_repo_root).parent / "recordings" / str(tid)
    rec_root.mkdir(parents=True, exist_ok=True)
    for user, host, cmds in [
        ("alice", "mx204-fra1-core", ["show bgp summary", "show interfaces terse ae0", "exit"]),
        ("bob", "7280r3-fra1-peer1", ["show interfaces status", "show vlan", "exit"]),
    ]:
        began = now - timedelta(hours=rng.randint(2, 30))
        events, tcur, typed = [], 0.4, []
        prompt = f"{user}@{host}> " if states[host].platform == "junos" else f"{host}#"
        events.append([tcur, "o", prompt])
        for c in cmds:
            tcur += 1.2
            events.append([round(tcur, 3), "i", c + "\r"])
            typed.append({"t": round(tcur, 3), "cmd": c})
            tcur += 0.6
            events.append([round(tcur, 3), "o", f"\r\n... output of '{c}' ...\r\n{prompt}"])
        cast = (
            "\n".join(
                [json.dumps({"version": 2, "width": 120, "height": 40, "timestamp": int(began.timestamp())})]
                + [json.dumps(e) for e in events]
            )
            + "\n"
        )
        rid = uuid.uuid4()
        path = rec_root / f"{rid}.cast"
        path.write_text(cast)
        db.add(
            SessionRecording(
                id=rid,
                tenant_id=tid,
                username=user,
                device_id=devices[host].id,
                device_address=devices[host].management_ip,
                source_address="192.0.2.50",
                started_at=began,
                ended_at=began + timedelta(seconds=tcur),
                duration_s=tcur,
                storage_uri=f"file://{path}",
                size_bytes=len(cast.encode()),
                sha256=sha256(cast),
                commands=typed,
            )
        )

    # --- IXP Manager + route server (real sync code, canned API payloads) -------------------
    class _Ixf:
        def ixf_export(self) -> dict:
            members = []
            for k, (asn, name, macro) in enumerate(PEERS):
                members.append(
                    {
                        "asnum": asn,
                        "name": name,
                        "url": f"https://www.peeringdb.com/asn/{asn}",
                        "peering_policy": rng.choice(["open", "selective", "open"]),
                        "member_type": "peering",
                        "contact_email": [f"peering@as{asn}.example"],
                        "connection_list": [
                            {
                                "state": "active",
                                "if_list": [{"switch_id": 1 + k % 2, "if_speed": rng.choice([10000, 100000, 400000])}],
                                "vlan_list": [
                                    {
                                        "vlan_id": 1,
                                        "ipv4": {
                                            "address": f"185.1.1.{10 + k}",
                                            "routeserver": k != 5,
                                            "as_macro": macro,
                                            "max_prefix": 1000 * (k + 1),
                                            "mac_addresses": [f"02:00:00:00:{k:02x}:01"],
                                        },
                                        "ipv6": {"address": f"2001:7f8:1::{asn:x}:1", "routeserver": k != 5},
                                    }
                                ],
                            }
                        ],
                    }
                )
            return {
                "ixp_list": [
                    {
                        "switch": [{"id": 1, "name": "7280r3-fra1-peer1"}, {"id": 2, "name": "7280r3-fra1-peer2"}],
                        "vlan": [{"id": 1, "name": "Peering LAN FRA"}],
                    }
                ],
                "member_list": members,
            }

        def configured_macs(self) -> dict:
            # the last peer has no MAC in IXP Manager yet: its P2P graphs stay empty (the tools say why)
            return {"1": {"100": {f"02000000{k:02x}01": 100 + k for k in range(len(PEERS) - 1)}}}

        def switches(self) -> list[dict]:
            return [
                {"id": 1, "name": "7280r3-fra1-peer1", "infrastructure": 1, "active": True},
                {"id": 2, "name": "7280r3-fra1-peer2", "infrastructure": 1, "active": True},
            ]

        def switch_detail(self, switch_id: int) -> dict:
            return {
                "id": switch_id,
                "name": f"7280r3-fra1-peer{switch_id}",
                "hostname": f"peer{switch_id}.fra1.demo.invalid",
                "ipv4addr": f"192.0.2.{switch_id}",
                "loopback_ip": f"192.0.2.{100 + switch_id}",
                "model": "QFX10008",
                "os": "JunOS",
            }

        def layer2interfaces(self, switch_id: int) -> list[dict]:
            return demo_layer2interfaces(switch_id)

    class _Birdseye:
        def bgp_protocols(self) -> dict:
            out = {}
            for k, (asn, _, _) in enumerate(PEERS):
                if k == 5:
                    continue
                out[f"pb_{k + 1:04d}_as{asn}"] = {
                    "neighbor_address": f"185.1.1.{10 + k}",
                    "neighbor_as": asn,
                    "state": "down" if k == 7 else "up",
                    "state_changed": (now - timedelta(days=rng.randint(1, 60))).strftime("%Y-%m-%d %H:%M:%S"),
                    "routes": {
                        "imported": 0 if k == 7 else rng.randint(50, 12000),
                        "filtered": [0, 3, 0, 12, 0, 0, 1, 0][k],
                        "exported": rng.randint(150000, 190000),
                    },
                }
            return out

        def filtered_routes(self, protocol: str, rs_asn: int | None = None) -> list[dict]:
            return demo_filtered_routes(protocol)

    ixp_int = Integration(
        tenant_id=tid,
        kind="ixpmanager",
        name="ixpmanager-demo",
        base_url="https://ixp.demo.invalid",
        enabled=True,  # graphs are synthetic (options.demo); scheduled syncs skip demo integrations
        options={"demo": True},
    )
    rs_int = Integration(
        tenant_id=tid,
        kind="birdseye",
        name="rs1-fra-v4-demo",
        base_url="https://rs1-fra.demo.invalid",
        enabled=False,
        options={"name": "rs1-fra-v4", "rs_asn": RS_ASN, "filter_reasons": True, "demo": True},
    )
    db.add_all([ixp_int, rs_int])
    db.flush()
    ixpmanager.sync_members(db, ixp_int, client=_Ixf())
    ixpmanager.sync_route_server(db, rs_int, client=_Birdseye())

    # --- alerting config, acknowledge old alerts -------------------------------------------
    ch = AlertChannel(
        tenant_id=tid,
        name="NOC mailbox (demo)",
        kind="email",
        target_enc=encrypt_secret("noc@example.net"),
        enabled=False,
    )
    db.add(ch)
    db.flush()
    db.add(
        AlertRule(
            tenant_id=tid,
            name="Backup failures to NOC",
            event_type="backup_failed",
            min_severity="medium",
            channel_ids=[str(ch.id)],
        )
    )
    db.add(
        ReportSchedule(
            tenant_id=tid,
            name="Weekly compliance",
            report_type="compliance",
            period="weekly",
            fmt="pdf",
            recipients=["noc@example.net"],
            enabled=False,
        )
    )
    db.execute(
        update(Alert)
        .where(Alert.tenant_id == tid, Alert.created_at < now - timedelta(days=5))
        .values(
            acknowledged_at=now - timedelta(days=4),
            acknowledged_by=db.scalar(select(User.id).where(User.tenant_id == tid, User.username == "bob")),
        )
    )
    audit.record(
        db,
        tenant_id=tid,
        action="demo.seed",
        actor_name="seed-demo",
        after={"seed": seed, **stats, "accounting": acct["accounting"], "auth": acct["auth"]},
    )
    db.flush()
    metrics.safe_refresh_device_gauge(db)
    return {
        "devices": len(devices),
        "users": len(users),
        **stats,
        "accounting_records": acct["accounting"],
        "auth_events": acct["auth"],
        "change_requests": len(crs),
        "ixp_members": len(PEERS),
        "alerts": db.scalar(select(func.count()).select_from(Alert).where(Alert.tenant_id == tid)) or 0,
    }

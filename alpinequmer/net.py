"""Port forwarding specs, free-port allocation and inter-VM LAN helpers."""
from __future__ import annotations

import hashlib
import ipaddress
import re
import socket
from dataclasses import dataclass


@dataclass(frozen=True)
class Fwd:
    proto: str
    host_addr: str
    host_port: int
    guest_port: int
    guest_addr: str = ""

    def qemu(self) -> str:
        """hostfwd value: tcp:127.0.0.1:8080-:80"""
        return f"{self.proto}:{self.host_addr}:{self.host_port}-{self.guest_addr}:{self.guest_port}"

    def remove_key(self) -> str:
        """hostfwd_remove argument: tcp:127.0.0.1:8080"""
        return f"{self.proto}:{self.host_addr}:{self.host_port}"

    def __str__(self) -> str:
        g = f"{self.guest_addr}:" if self.guest_addr else ""
        return f"{self.proto}:{self.host_addr}:{self.host_port}->{g}{self.guest_port}"

    def spec(self) -> str:
        """Canonical round-trippable spec."""
        return self.qemu()


_QEMU_RE = re.compile(r"^(tcp|udp):([^:]*):(\d+)-([^:]*):(\d+)$")


def parse_fwd(spec: str) -> Fwd:
    """Accepted forms:
        8080:80                      tcp, 127.0.0.1
        tcp:8080:80
        udp:0.0.0.0:5353:53
        tcp:127.0.0.1:8080-:80       raw QEMU hostfwd syntax
        tcp:8080:10.0.2.15:80
    """
    spec = spec.strip()
    m = _QEMU_RE.match(spec)
    if m:
        proto, ha, hp, ga, gp = m.groups()
        return Fwd(proto, ha or "127.0.0.1", int(hp), int(gp), ga)
    parts = spec.split(":")
    proto = "tcp"
    if parts[0] in ("tcp", "udp"):
        proto, parts = parts[0], parts[1:]
    ha, ga = "127.0.0.1", ""
    try:
        if len(parts) == 2:
            hp, gp = parts
        elif len(parts) == 3:
            if _is_ip(parts[0]):
                ha, hp, gp = parts
            else:
                hp, ga, gp = parts
        elif len(parts) == 4:
            ha, hp, ga, gp = parts
        else:
            raise ValueError
        f = Fwd(proto, ha, int(hp), int(gp), ga)
    except ValueError:
        raise SystemExit(f"bad forward spec '{spec}' (want [tcp|udp:][hostaddr:]hostport:guestport)")
    for p in (f.host_port, f.guest_port):
        if not 0 < p < 65536:
            raise SystemExit(f"port out of range in '{spec}'")
    return f


def _is_ip(s: str) -> bool:
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


def port_free(port: int, addr: str = "127.0.0.1", proto: str = "tcp") -> bool:
    kind = socket.SOCK_STREAM if proto == "tcp" else socket.SOCK_DGRAM
    with socket.socket(socket.AF_INET, kind) as s:
        try:
            s.bind((addr, port))
            return True
        except OSError:
            return False


def alloc_port(start: int, taken: set[int]) -> int:
    p = start
    while p < 65535:
        if p not in taken and port_free(p):
            return p
        p += 1
    raise SystemExit("no free port")


# ----------------------------------------------------------------------- LAN
MCAST_GROUP = "230.0.0.1"


def lan_id(name: str) -> int:
    """Stable 0..249 id for a LAN name (selects subnet, mcast port and MAC byte)."""
    return int(hashlib.sha1(name.encode()).hexdigest(), 16) % 250


def lan_subnet(name: str) -> str:
    return f"10.77.{lan_id(name)}"


def lan_mcast_port(name: str) -> int:
    return 23000 + lan_id(name)


def lan_mac(name: str, host: int) -> str:
    return f"52:54:00:77:{lan_id(name):02x}:{host:02x}"


def vm_mac(vm_name: str) -> str:
    h = hashlib.sha1(vm_name.encode()).digest()
    return f"52:54:00:{h[0]:02x}:{h[1]:02x}:{h[2]:02x}"

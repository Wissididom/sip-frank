"""IPv4 / IPv6 helpers shared by SIP and RTP."""

from __future__ import annotations

import ipaddress
import socket


def is_ipv6(host: str) -> bool:
    """True for IPv6 address literals (hostnames and IPv4 addresses never contain ':')."""
    return ":" in host


def uri_host(ip: str) -> str:
    """Host part for SIP URIs and Via headers: IPv6 addresses go in brackets (RFC 3261 §25.1)."""
    return f"[{ip}]" if is_ipv6(ip) and not ip.startswith("[") else ip


def sdp_addrtype(ip: str) -> str:
    return "IP6" if is_ipv6(ip) else "IP4"


def same_ip(a: str, b: str) -> bool:
    """Compare addresses, ignoring different spellings of the same IPv6 address."""
    try:
        return ipaddress.ip_address(a.strip("[]")) == ipaddress.ip_address(b.strip("[]"))
    except ValueError:
        return a == b


def udp_socket(host: str, port: int) -> socket.socket:
    """A bound, non-blocking UDP socket. IPv6 sockets are IPv6-only (no IPv4-mapped
    addresses), so IPv4 traffic always uses its own socket, whatever the OS default."""
    family = socket.AF_INET6 if is_ipv6(host) else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_DGRAM)
    try:
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.setblocking(False)
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    return sock


def detect_local_ip(listen: str, ipv6: bool = False) -> str | None:
    """The address other hosts reach us at (the one the default route uses).

    Returns `listen` if it is a specific address, None if there is no route."""
    if listen not in ("", "0.0.0.0", "::"):
        return listen
    family, probe = (socket.AF_INET6, "2001:db8::1") if ipv6 else (socket.AF_INET, "192.0.2.1")
    with socket.socket(family, socket.SOCK_DGRAM) as s:
        try:
            s.connect((probe, 9))  # no packet is sent for UDP connect
            return s.getsockname()[0]
        except OSError:
            return None

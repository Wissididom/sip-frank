"""RTP sender for a pre-encoded G.711 stream (20 ms packets)."""

from __future__ import annotations

import asyncio
import logging
import random
import struct

from .net import is_ipv6, udp_socket

log = logging.getLogger("sipfrank")

SAMPLES_PER_PACKET = 160  # 20 ms at 8 kHz
PTIME = 0.02


class RtpSession(asyncio.DatagramProtocol):
    def __init__(self, symmetric: bool) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        self.port = 0
        self.ipv6 = False
        self._remote: tuple[str, int] | None = None
        self.symmetric = symmetric
        self.latched = False
        self.closed = False
        # stream state, kept across play() calls so several clips form one continuous stream
        self._seq = random.getrandbits(16)
        self._timestamp = random.getrandbits(32)
        self._ssrc = random.getrandbits(32)
        self.on_packet = None  # callback(bytes) for every received RTP packet (bridging)

    @classmethod
    async def open(cls, host: str, port_min: int, port_max: int, symmetric: bool) -> RtpSession | None:
        """Bind a socket on `host` (IPv4 or IPv6) to a free even port of the range."""
        loop = asyncio.get_running_loop()
        ports = list(range(port_min + (port_min % 2), port_max + 1, 2))
        start = random.randrange(len(ports)) if ports else 0
        for port in ports[start:] + ports[:start]:
            try:
                sock = udp_socket(host, port)
            except OSError:
                continue
            _, proto = await loop.create_datagram_endpoint(lambda: cls(symmetric), sock=sock)
            proto.port = port
            proto.ipv6 = is_ipv6(host)
            return proto
        return None

    @property
    def remote(self) -> tuple[str, int] | None:
        return self._remote

    @remote.setter
    def remote(self, addr: tuple[str, int] | None) -> None:
        # The socket speaks one address family; an address of the other one can't be used.
        if addr is not None and is_ipv6(addr[0]) != self.ipv6:
            log.debug("ignoring RTP address %s:%d of the other IP version", *addr)
            return
        self._remote = addr

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        # Symmetric RTP / "comedia": send to where the peer's RTP comes from.
        # Helps when the caller sits behind NAT and its SDP has a private address.
        if self.symmetric and not self.latched and len(data) >= 12 and data[0] >> 6 == 2:
            self.latched = True
            addr = (addr[0], addr[1])
            if addr != self.remote:
                log.debug("RTP latched to %s:%d (SDP said %s)", *addr, self.remote)
                self.remote = addr
        if self.on_packet is not None and len(data) >= 12:
            self.on_packet(data)

    def send(self, data: bytes) -> None:
        if not self.closed and self.remote is not None and self.transport is not None:
            self.transport.sendto(data, self.remote)

    def error_received(self, exc) -> None:
        log.debug("RTP socket error: %s", exc)

    async def play(self, payload: bytes, payload_type: int, silence: int) -> None:
        """Send payload in real time; returns once the last packet has been played out."""
        if len(payload) % SAMPLES_PER_PACKET:
            payload += bytes([silence]) * (SAMPLES_PER_PACKET - len(payload) % SAMPLES_PER_PACKET)
        count = len(payload) // SAMPLES_PER_PACKET

        loop = asyncio.get_running_loop()
        start = loop.time()
        for i in range(count):
            delay = start + i * PTIME - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            if self.closed:
                return
            marker = 0x80 if i == 0 else 0
            header = struct.pack("!BBHII", 0x80, marker | payload_type, self._seq,
                                 self._timestamp, self._ssrc)
            self._seq = (self._seq + 1) & 0xFFFF
            self._timestamp = (self._timestamp + SAMPLES_PER_PACKET) & 0xFFFFFFFF
            if self.remote is None or self.transport is None:
                continue
            chunk = payload[i * SAMPLES_PER_PACKET:(i + 1) * SAMPLES_PER_PACKET]
            self.transport.sendto(header + chunk, self.remote)
        await asyncio.sleep(max(0.0, start + count * PTIME - loop.time()))

    def close(self) -> None:
        self.closed = True
        if self.transport is not None:
            self.transport.close()

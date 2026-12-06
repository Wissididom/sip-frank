"""RTP sender for a pre-encoded G.711 stream (20 ms packets)."""

from __future__ import annotations

import asyncio
import logging
import random
import struct

log = logging.getLogger("sipfrank")

SAMPLES_PER_PACKET = 160  # 20 ms at 8 kHz
PTIME = 0.02


class RtpSession(asyncio.DatagramProtocol):
    def __init__(self, symmetric: bool) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        self.port = 0
        self.remote: tuple[str, int] | None = None
        self.symmetric = symmetric
        self.latched = False
        self.closed = False
        self.on_packet = None  # callback(bytes) for every received RTP packet (bridging)

    @classmethod
    async def open(cls, host: str, port_min: int, port_max: int, symmetric: bool) -> RtpSession | None:
        loop = asyncio.get_running_loop()
        ports = list(range(port_min + (port_min % 2), port_max + 1, 2))
        start = random.randrange(len(ports)) if ports else 0
        for port in ports[start:] + ports[:start]:
            try:
                _, proto = await loop.create_datagram_endpoint(
                    lambda: cls(symmetric), local_addr=(host, port))
            except OSError:
                continue
            proto.port = port
            return proto
        return None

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
        seq = random.getrandbits(16)
        timestamp = random.getrandbits(32)
        ssrc = random.getrandbits(32)

        loop = asyncio.get_running_loop()
        start = loop.time()
        for i in range(count):
            delay = start + i * PTIME - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            if self.closed:
                return
            if self.remote is None or self.transport is None:
                continue
            marker = 0x80 if i == 0 else 0
            header = struct.pack("!BBHII", 0x80, marker | payload_type, (seq + i) & 0xFFFF,
                                 (timestamp + i * SAMPLES_PER_PACKET) & 0xFFFFFFFF, ssrc)
            chunk = payload[i * SAMPLES_PER_PACKET:(i + 1) * SAMPLES_PER_PACKET]
            self.transport.sendto(header + chunk, self.remote)
        await asyncio.sleep(max(0.0, start + count * PTIME - loop.time()))

    def close(self) -> None:
        self.closed = True
        if self.transport is not None:
            self.transport.close()

"""IPv6 support (sip.ipv6 = true): calls, registration and forwarding over ::1."""

import asyncio
import socket
import tempfile
import unittest
from pathlib import Path

from sipfrank.__main__ import build
from sipfrank.config import ConfigError, parse_config
from sipfrank.net import same_ip, uri_host
from sipfrank.sdp import build_sdp, parse_sdp
from sipfrank.server import Server
from sipfrank.sipmsg import parse_message
from tests import test_e2e
from tests.test_e2e import CLIPS, Phone, endpoint, write_clip
from tests.test_forward import TARGET, Provider, rtp_packet

registrar_response = test_e2e.RegistrationTest._resp


def ipv6_available() -> bool:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


HAS_IPV6 = ipv6_available()
needs_ipv6 = unittest.skipUnless(HAS_IPV6, "no IPv6 loopback (::1) on this machine")


def sip_config(tmp: str, ipv6: bool = True, **sip) -> dict:
    data = {
        "sip": {"listen": "127.0.0.1", "port": 0, "public_ip": "127.0.0.1", **sip},
        "rtp": {"port_min": 45000, "port_max": 45998},
        "call": {"ring_seconds": 0, "hangup_delay": 0.05},
        "audio": {"directory": tmp, "default": "default.wav", "countries": {"+43": "at.wav"}},
    }
    if ipv6:
        data["sip"].update(ipv6=True, listen6="::1", public_ip6="::1")
    return data


class HelperTest(unittest.TestCase):
    def test_uri_host_and_same_ip(self):
        self.assertEqual(uri_host("2001:db8::1"), "[2001:db8::1]")
        self.assertEqual(uri_host("[2001:db8::1]"), "[2001:db8::1]")
        self.assertEqual(uri_host("192.0.2.1"), "192.0.2.1")
        self.assertEqual(uri_host("sip.example.com"), "sip.example.com")
        self.assertTrue(same_ip("2001:db8:0:0::1", "[2001:db8::1]"))
        self.assertFalse(same_ip("2001:db8::1", "2001:db8::2"))

    def test_sdp_ipv6(self):
        sdp = build_sdp("2001:db8::5", 4000, [(8, "PCMA")], 1, 1).decode()
        self.assertIn("c=IN IP6 2001:db8::5\r\n", sdp)
        self.assertIn("o=- 1 1 IN IP6 2001:db8::5\r\n", sdp)
        media = parse_sdp(sdp.encode())
        self.assertEqual(media.address, ("2001:db8::5", 4000))
        self.assertIsNone(parse_sdp(sdp.replace("2001:db8::5", "::").encode()).address)

    def test_config_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_clip(Path(tmp) / "default.wav", 0.1)
            for sip in ({"listen6": "0.0.0.0"}, {"public_ip6": "frank.example.com"},
                        {"public_ip": "2001:db8::1"}, {"listen": "::"}):
                with self.subTest(sip=sip), self.assertRaises(ConfigError):
                    parse_config({"sip": sip, "audio": {"default": "default.wav"}}, Path(tmp))
            # a hostname in public_ip keeps working as before
            cfg = parse_config({"sip": {"public_ip": "frank.example.com"},
                                "audio": {"default": "default.wav"}}, Path(tmp))
            self.assertFalse(cfg.ipv6)


class IPv6Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        for name in ("at.wav", "default.wav"):
            write_clip(Path(self.tmp.name) / name, CLIPS[name])
        self.servers, self.closers = [], []

    async def start(self, data: dict) -> Server:
        cfg = parse_config(data, Path(self.tmp.name))
        server = Server(cfg, *build(cfg))
        await server.start()
        self.servers.append(server)
        return server

    async def phone(self, server: Server, host: str) -> Phone:
        phone = await Phone(server.port, host).open()
        self.closers.append(phone.close)
        return phone

    async def asyncTearDown(self):
        for close in self.closers:
            close()
        for server in self.servers:
            await server.stop()
        self.tmp.cleanup()

    async def call(self, p: Phone, to_user="+43123456"):
        p.invite(to_user, "+4917012345")
        ok = await p.expect_status(200)
        p.ack(ok)
        bye = await p.wait_for_bye()
        p.respond(bye)
        return ok, bye, p.rtp_packets()


@needs_ipv6
class IPv6CallTest(IPv6Base):
    async def test_call_over_ipv6(self):
        server = await self.start(sip_config(self.tmp.name))
        p = await self.phone(server, "::1")
        ok, bye, packets = await self.call(p)
        self.assertEqual(ok.get("Contact"), f"<sip:frank@[::1]:{server.port}>")
        self.assertIn("c=IN IP6 ::1\r\n", ok.body.decode())
        self.assertTrue(bye.get("Via").startswith(f"SIP/2.0/UDP [::1]:{server.port};"))
        self.assertEqual(len(packets), round(CLIPS["default.wav"] / 0.02))   # +49 caller

    async def test_ipv4_keeps_working_with_ipv6_enabled(self):
        server = await self.start(sip_config(self.tmp.name))
        p4 = await self.phone(server, "127.0.0.1")
        p6 = await self.phone(server, "::1")
        (ok4, _, packets4), (ok6, _, packets6) = await asyncio.gather(self.call(p4), self.call(p6))
        self.assertIn("c=IN IP4 127.0.0.1\r\n", ok4.body.decode())
        self.assertEqual(ok4.get("Contact"), f"<sip:frank@127.0.0.1:{server.port}>")
        self.assertIn("c=IN IP6 ::1\r\n", ok6.body.decode())
        self.assertEqual(len(packets4), len(packets6))

    async def test_ipv6_allowed_sources(self):
        server = await self.start(sip_config(self.tmp.name, allowed_sources=["2001:db8::/32"]))
        p = await self.phone(server, "::1")
        p.invite("+43123456", "+4917012345")
        await p.expect_status(403)

    async def test_ipv6_disabled_by_default(self):
        server = await self.start(sip_config(self.tmp.name, ipv6=False))
        self.assertIsNone(server.transport6)
        # nothing listens on IPv6, so an INVITE there goes unanswered
        p6 = await self.phone(server, "::1")
        p6.invite("+43123456", "+4917012345")
        with self.assertRaises(TimeoutError):
            await p6.recv(timeout=0.5)
        # an IPv4 caller offering IPv6 media is refused instead of calling into the void
        p4 = await self.phone(server, "127.0.0.1")
        p4.sdp = lambda codecs="8 0": (
            "v=0\r\no=- 1 1 IN IP6 ::1\r\ns=-\r\nc=IN IP6 ::1\r\nt=0 0\r\n"
            f"m=audio {p6.rtp.port} RTP/AVP {codecs}\r\n").encode()
        p4.invite("+43123456", "+4917012345")
        await p4.expect_status(488)


@needs_ipv6
class IPv6RegistrationTest(IPv6Base):
    async def test_register_over_ipv6(self):
        registrar = await endpoint("::1")
        self.closers.append(registrar.transport.close)
        data = sip_config(self.tmp.name)
        data["register"] = [{"registrar": f"[::1]:{registrar.port}", "domain": "voip.test",
                             "username": "frank", "password": "s3cret", "expires": 120}]
        server = await self.start(data)
        payload, addr = await asyncio.wait_for(registrar.queue.get(), 3)
        req = parse_message(payload)
        self.assertEqual(req.get("Contact"), f"<sip:frank@[::1]:{server.port};transport=udp>")
        self.assertTrue(req.get("Via").startswith(f"SIP/2.0/UDP [::1]:{server.port};"))
        # the registrar may spell our address differently: still recognised as our binding
        contact = f"<sip:frank@[0:0:0:0:0:0:0:1]:{server.port};transport=udp>;expires=77"
        registrar.transport.sendto(registrar_response(req, 200, "OK", [("Contact", contact)]), addr)
        for _ in range(20):
            if server.registrations[0].registered:
                break
            await asyncio.sleep(0.05)
        self.assertTrue(server.registrations[0].registered)
        self.assertEqual(server.registrations[0]._granted_expires(
            parse_message(registrar_response(req, 200, "OK", [("Contact", contact)]))), 77)

        stop = asyncio.create_task(server.stop())
        payload, addr = await asyncio.wait_for(registrar.queue.get(), 3)   # un-REGISTER
        registrar.transport.sendto(registrar_response(parse_message(payload), 200, "OK"), addr)
        await stop
        self.servers.remove(server)


@needs_ipv6
class IPv6ForwardTest(IPv6Base):
    async def test_bridge_ipv4_caller_to_ipv6_provider(self):
        prov = await Provider("::1").open()
        self.closers.append(prov.close)
        data = sip_config(self.tmp.name)
        data["forward"] = {"gateway": f"[::1]:{prov.port}", "countries": {"+43": TARGET}}
        server = await self.start(data)
        p = await self.phone(server, "127.0.0.1")
        p.invite("+4930999999", "+43664123456", codecs="8")

        inv, addr = await prov.recv("INVITE")
        self.assertEqual(inv.uri, f"sip:{TARGET}@[::1]")
        self.assertTrue(inv.get("Via").startswith(f"SIP/2.0/UDP [::1]:{server.port};"))
        offer = parse_sdp(inv.body)
        self.assertEqual(offer.ip, "::1")
        prov.respond(inv, addr, 200, "OK", body=prov.sdp())
        await prov.recv("ACK")
        ok = await p.expect_status(200)
        self.assertIn("c=IN IP4 127.0.0.1\r\n", ok.body.decode())   # the caller stays on IPv4
        p.ack(ok)

        for seq in range(3):
            p.rtp.transport.sendto(rtp_packet(seq), ("127.0.0.1", parse_sdp(ok.body).port))
            prov.rtp.transport.sendto(rtp_packet(100 + seq), ("::1", offer.port))
        to_target = [await asyncio.wait_for(prov.rtp.queue.get(), 2) for _ in range(3)]
        to_caller = [await asyncio.wait_for(p.rtp.queue.get(), 2) for _ in range(3)]
        self.assertEqual([d for d, _ in to_target], [rtp_packet(s) for s in range(3)])
        self.assertEqual([d for d, _ in to_caller], [rtp_packet(100 + s) for s in range(3)])

        prov.bye(inv, addr)
        self.assertEqual((await prov.recv_response()).status, 200)
        p.respond(await p.wait_for_bye())


if __name__ == "__main__":
    unittest.main()

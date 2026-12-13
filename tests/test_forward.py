"""Forwarding: sip-frank calls a target through a (fake) provider and bridges the media."""

import asyncio
import struct
import tempfile
import unittest
from pathlib import Path

from sipfrank.__main__ import build
from sipfrank.config import ConfigError, parse_config
from sipfrank.digest import build_authorization, parse_challenge
from sipfrank.net import sdp_addrtype, uri_host
from sipfrank.routing import Router
from sipfrank.sdp import parse_sdp
from sipfrank.server import Server
from sipfrank.sipmsg import SipMessage, new_branch, parse_message
from tests.test_e2e import CLIPS, Phone, endpoint, write_clip

TARGET = "+4312341668"


def rtp_packet(seq: int, pt: int = 8) -> bytes:
    return struct.pack("!BBHII", 0x80, pt, seq, seq * 160, 0x1234) + bytes([0xD5]) * 160


class Provider:
    """Fake SIP provider: answers REGISTER, plays the far end of forwarded calls."""

    def __init__(self, host: str = "127.0.0.1"):
        self.host = host                  # "::1" makes the provider talk IPv6
        self.uh = uri_host(host)

    async def open(self):
        self.sip = await endpoint(self.host)
        self.rtp = await endpoint(self.host)
        return self

    def close(self):
        self.sip.transport.close()
        self.rtp.transport.close()

    @property
    def port(self):
        return self.sip.port

    async def recv(self, method: str, timeout: float = 3.0) -> tuple[SipMessage, tuple]:
        """Next request with this method (REGISTERs are answered automatically)."""
        while True:
            data, addr = await asyncio.wait_for(self.sip.queue.get(), timeout)
            msg = parse_message(data)
            if msg.is_request and msg.method == "REGISTER":
                self.respond(msg, addr, 200, "OK", headers=[("Contact", msg.get("Contact") + ";expires=300")])
                continue
            if msg.is_request and msg.method == method:
                return msg, addr

    async def recv_response(self, timeout: float = 3.0) -> SipMessage:
        while True:
            data, _ = await asyncio.wait_for(self.sip.queue.get(), timeout)
            msg = parse_message(data)
            if not msg.is_request:
                return msg

    def respond(self, req, addr, status, reason, *, body=b"", headers=(), tag="prov"):
        resp = SipMessage(status=status, reason=reason)
        for via in req.get_all("Via"):
            resp.add("Via", via)
        resp.add("From", req.get("From"))
        to = req.get("To")
        resp.add("To", to if status == 100 or req.to_tag else f"{to};tag={tag}")
        resp.add("Call-ID", req.call_id)
        resp.add("CSeq", req.get("CSeq"))
        if 100 < status < 300 and req.method == "INVITE":
            resp.add("Contact", f"<sip:far@{self.uh}:{self.port}>")
        for header in headers:
            resp.add(*header)
        if body:
            resp.add("Content-Type", "application/sdp")
            resp.body = body
        self.sip.transport.sendto(resp.to_bytes(), addr)

    def sdp(self, pt=8):
        ip, kind = self.host, sdp_addrtype(self.host)
        return (f"v=0\r\no=- 9 9 IN {kind} {ip}\r\ns=-\r\nc=IN {kind} {ip}\r\nt=0 0\r\n"
                f"m=audio {self.rtp.port} RTP/AVP {pt}\r\n").encode()

    def bye(self, invite: SipMessage, addr):
        """Hang up a call we answered (we are the UAS of the forwarded leg)."""
        req = SipMessage(method="BYE", uri=f"sip:frank@{uri_host(addr[0])}:{addr[1]}")
        req.add("Via", f"SIP/2.0/UDP {self.uh}:{self.port};branch={new_branch()}")
        req.add("From", invite.get("To") + ";tag=prov")
        req.add("To", invite.get("From"))
        req.add("Call-ID", invite.call_id)
        req.add("CSeq", "1 BYE")
        self.sip.transport.sendto(req.to_bytes(), addr)


class ForwardTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        for name in ("at.wav", "default.wav"):
            write_clip(Path(self.tmp.name) / name, CLIPS[name])
        self.provider = await Provider().open()
        self.server = self.phone = None

    async def start(self, forward=None, register=None):
        data = {
            "sip": {"listen": "127.0.0.1", "port": 0, "public_ip": "127.0.0.1"},
            "rtp": {"port_min": 44000, "port_max": 44998},
            "call": {"ring_seconds": 0, "hangup_delay": 0.05},
            "audio": {"directory": self.tmp.name, "default": "default.wav",
                      "countries": {"+43": "at.wav"}},
            "forward": {"gateway": f"127.0.0.1:{self.provider.port}",
                        "countries": {"+43": TARGET}, **(forward or {})},
        }
        if register:
            data["register"] = [register]
            del data["forward"]["gateway"]
        cfg = parse_config(data, Path(self.tmp.name))
        router, library = build(cfg)
        self.server = Server(cfg, router, library)
        await self.server.start()
        self.phone = await Phone(self.server.port).open()

    async def asyncTearDown(self):
        if self.phone:
            self.phone.close()
        if self.server:
            stop = asyncio.create_task(self.server.stop())
            await asyncio.sleep(0.1)
            await stop
        self.provider.close()
        self.tmp.cleanup()

    async def answer(self, *, ring=True):
        """Provider side: accept the forwarded INVITE. Returns (invite, addr)."""
        inv, addr = await self.provider.recv("INVITE")
        self.provider.respond(inv, addr, 100, "Trying")
        if ring:
            self.provider.respond(inv, addr, 180, "Ringing")
        self.provider.respond(inv, addr, 200, "OK", body=self.provider.sdp())
        await self.provider.recv("ACK")
        return inv, addr

    async def test_bridge_relays_media_and_target_hangs_up(self):
        await self.start()
        p, prov = self.phone, self.provider
        p.invite("+4930999999", "+43664123456", codecs="8")

        inv, addr = await prov.recv("INVITE")
        self.assertEqual(inv.uri, f"sip:{TARGET}@127.0.0.1")
        offer = parse_sdp(inv.body)
        self.assertEqual(offer.payloads, [8])          # only the caller's codec is offered
        prov.respond(inv, addr, 180, "Ringing")
        await p.expect_status(180)                    # ringing is passed on to the caller
        prov.respond(inv, addr, 200, "OK", body=prov.sdp())
        await prov.recv("ACK")
        ok = await p.expect_status(200)
        p.ack(ok)

        caller_side = ("127.0.0.1", parse_sdp(ok.body).port)
        target_side = ("127.0.0.1", offer.port)
        for seq in range(3):
            p.rtp.transport.sendto(rtp_packet(seq), caller_side)
            prov.rtp.transport.sendto(rtp_packet(100 + seq), target_side)
        to_target = [await asyncio.wait_for(prov.rtp.queue.get(), 2) for _ in range(3)]
        to_caller = [await asyncio.wait_for(p.rtp.queue.get(), 2) for _ in range(3)]
        self.assertEqual([d for d, _ in to_target], [rtp_packet(s) for s in range(3)])
        self.assertEqual([d for d, _ in to_caller], [rtp_packet(100 + s) for s in range(3)])

        prov.bye(inv, addr)
        self.assertEqual((await prov.recv_response()).status, 200)
        p.respond(await p.wait_for_bye())

    async def test_caller_hangs_up_bridged_call(self):
        await self.start()
        p = self.phone
        p.invite("+4930999999", "+43664123456")
        await self.answer()
        ok = await p.expect_status(200)
        p.ack(ok)
        bye = SipMessage(method="BYE", uri=f"sip:frank@127.0.0.1:{self.server.port}")
        bye.add("Via", f"SIP/2.0/UDP 127.0.0.1:{p.sip.port};branch={new_branch()}")
        bye.add("From", p.invite_msg.get("From"))
        bye.add("To", ok.get("To"))
        bye.add("Call-ID", p.call_id)
        bye.add("CSeq", "2 BYE")
        p.send(bye)
        await p.expect_status(200)
        leg_bye, addr = await self.provider.recv("BYE")
        self.assertEqual(leg_bye.to_tag, "prov")
        self.provider.respond(leg_bye, addr, 200, "OK")

    async def test_shutdown_hangs_up_both_sides(self):
        await self.start()
        p, prov = self.phone, self.provider
        p.invite("+4930999999", "+43664123456")
        await self.answer()
        p.ack(await p.expect_status(200))
        stop = asyncio.create_task(self.server.stop())
        leg_bye, addr = await prov.recv("BYE")
        prov.respond(leg_bye, addr, 200, "OK")
        p.respond(await p.wait_for_bye())
        await stop
        self.server = None

    async def test_busy_target_falls_back_to_audio(self):
        await self.start()
        p = self.phone
        with self.assertLogs("sipfrank", "WARNING") as logs:
            p.invite("+4930999999", "+43664123456")
            inv, addr = await self.provider.recv("INVITE")
            self.provider.respond(inv, addr, 486, "Busy Here")
            ack, _ = await self.provider.recv("ACK")
            self.assertEqual(ack.cseq, (1, "ACK"))
            ok = await p.expect_status(200)
        self.assertIn("failed (486 Busy Here), playing at.wav instead", "\n".join(logs.output))
        p.ack(ok)
        p.respond(await p.wait_for_bye())
        self.assertEqual(len(p.rtp_packets()), round(CLIPS["at.wav"] / 0.02))

    async def test_ring_timeout_cancels_and_falls_back(self):
        await self.start(forward={"ring_timeout": 0.3})
        p, prov = self.phone, self.provider
        p.invite("+4930999999", "+43664123456")
        inv, addr = await prov.recv("INVITE")
        prov.respond(inv, addr, 180, "Ringing")
        cancel, caddr = await prov.recv("CANCEL")
        self.assertEqual(cancel.get("Via"), inv.get("Via"))   # same transaction
        prov.respond(cancel, caddr, 200, "OK")
        prov.respond(inv, addr, 487, "Request Terminated")
        await prov.recv("ACK")
        ok = await p.expect_status(200)
        p.ack(ok)
        p.respond(await p.wait_for_bye())
        self.assertEqual(len(p.rtp_packets()), round(CLIPS["at.wav"] / 0.02))

    async def test_caller_cancels_while_target_rings(self):
        await self.start()
        p, prov = self.phone, self.provider
        p.invite("+4930999999", "+43664123456")
        inv, addr = await prov.recv("INVITE")
        prov.respond(inv, addr, 180, "Ringing")
        await p.expect_status(180)
        p.cancel()
        cancel, caddr = await prov.recv("CANCEL")
        prov.respond(cancel, caddr, 200, "OK")
        prov.respond(inv, addr, 487, "Request Terminated")
        await prov.recv("ACK")
        statuses = {(await p.recv()).status, (await p.recv()).status}
        self.assertEqual(statuses, {200, 487})

    async def test_early_media_reaches_caller_before_answer(self):
        await self.start()
        p, prov = self.phone, self.provider
        p.invite("+4930999999", "+43664123456")
        inv, addr = await prov.recv("INVITE")
        prov.respond(inv, addr, 183, "Session Progress", body=prov.sdp())
        progress = await p.expect_status(183)
        self.assertIsNotNone(parse_sdp(progress.body))
        prov.rtp.transport.sendto(rtp_packet(1), ("127.0.0.1", parse_sdp(inv.body).port))
        data, _ = await asyncio.wait_for(p.rtp.queue.get(), 2)   # ringback before the answer
        self.assertEqual(data, rtp_packet(1))
        prov.respond(inv, addr, 200, "OK", body=prov.sdp())
        await prov.recv("ACK")
        p.ack(await p.expect_status(200))
        prov.bye(inv, addr)
        p.respond(await p.wait_for_bye())

    async def test_dial_out_through_account_with_proxy_auth(self):
        await self.start(register={"registrar": f"127.0.0.1:{self.provider.port}", "domain": "voip.test",
                                   "username": "frank", "password": "s3cret"})
        p, prov = self.phone, self.provider
        p.invite("+4930999999", "+43664123456")
        inv, addr = await prov.recv("INVITE")
        self.assertEqual(inv.uri, f"sip:{TARGET}@voip.test")
        self.assertIn("<sip:frank@voip.test>", inv.get("From"))
        challenge = 'Digest realm="voip.test", nonce="n0nce", qop="auth"'
        prov.respond(inv, addr, 407, "Proxy Authentication Required",
                     headers=[("Proxy-Authenticate", challenge)])
        await prov.recv("ACK")
        inv2, addr = await prov.recv("INVITE")
        self.assertEqual(inv2.cseq, (2, "INVITE"))
        auth = parse_challenge(inv2.get("Proxy-Authorization"))
        expected = build_authorization(parse_challenge(challenge), "INVITE", inv2.uri,
                                       "frank", "s3cret", cnonce=auth["cnonce"])
        self.assertEqual(parse_challenge(expected)["response"], auth["response"])
        prov.respond(inv2, addr, 200, "OK", body=prov.sdp())
        await prov.recv("ACK")
        p.ack(await p.expect_status(200))
        prov.bye(inv2, addr)
        p.respond(await p.wait_for_bye())

    async def test_original_caller_id(self):
        await self.start(forward={"caller_id": "original"})
        self.phone.invite("+4930999999", "+43664123456")
        inv, addr = await self.provider.recv("INVITE")
        self.assertIn("<sip:+43664123456@127.0.0.1>", inv.get("From"))
        self.assertEqual(inv.get("P-Preferred-Identity"), "<sip:+43664123456@127.0.0.1>")
        self.provider.respond(inv, addr, 486, "Busy Here")

    async def test_redirect_mode(self):
        await self.start(forward={"mode": "redirect"})
        self.phone.invite("+4930999999", "+43664123456")
        moved = await self.phone.expect_status(302)
        self.assertEqual(moved.get("Contact"), f"<sip:{TARGET}@127.0.0.1>")   # gateway host

    async def test_other_countries_still_get_audio(self):
        await self.start()
        p = self.phone
        p.invite("+4930999999", "+41791234567")
        ok = await p.expect_status(200)
        p.ack(ok)
        p.respond(await p.wait_for_bye())
        self.assertEqual(len(p.rtp_packets()), round(CLIPS["default.wav"] / 0.02))


class ForwardConfigTest(unittest.TestCase):
    def parse(self, forward, **extra):
        return parse_config({"audio": {"default": "x.mp3"}, "forward": forward, **extra}, Path("/"))

    def test_target_normalisation(self):
        fwd = self.parse({"gateway": "gw", "countries": {
            "+43": "0043 1 2341668", "0049": "0521 16391643", "41": "sip:frank@example.ch"}}).forward
        self.assertEqual(fwd.countries, {"43": "+4312341668", "49": "+4952116391643",
                                         "41": "sip:frank@example.ch"})

    def test_errors(self):
        with self.assertRaisesRegex(ConfigError, "needs a \\[\\[register\\]\\] account or forward.gateway"):
            self.parse({"countries": {"+43": TARGET}})
        with self.assertRaisesRegex(ConfigError, "invalid phone number"):
            self.parse({"gateway": "gw", "countries": {"+43": "frank"}})
        with self.assertRaisesRegex(ConfigError, "forward.mode"):
            self.parse({"mode": "transfer"})
        with self.assertRaisesRegex(ConfigError, "forward.account"):
            self.parse({"account": 2, "countries": {"+43": TARGET}})
        # sip: targets and redirect mode need no dial-out route
        self.parse({"countries": {"+43": "sip:frank@example.at"}})
        self.parse({"mode": "redirect", "countries": {"+43": TARGET}})

    def test_routing_precedence(self):
        router = Router({"+43": ["at"], "+4366": ["at-mobile"]}, ["default"], ["caller"], "+49",
                        country_forward={"+43": TARGET})
        sel = router.select({"caller": ["+43123456"]})
        self.assertEqual((sel.forward, sel.audio), (TARGET, "at"))        # forward, at.mp3 as fallback
        sel = router.select({"caller": ["+43664123456"]})                  # longer audio prefix wins
        self.assertEqual((sel.forward, sel.audio), (None, "at-mobile"))
        router = Router({}, ["default"], ["caller"], "+49", country_forward={"+43": TARGET})
        self.assertEqual(router.select({"caller": ["+43123456"]}).audio, "default")


if __name__ == "__main__":
    unittest.main()

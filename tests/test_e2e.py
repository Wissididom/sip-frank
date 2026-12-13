"""End-to-end tests: a fake phone calls sip-frank over real UDP sockets on localhost."""

import asyncio
import math
import shutil
import subprocess
import struct
import tempfile
import unittest
import wave
from array import array
from pathlib import Path

from sipfrank.__main__ import build
from sipfrank.config import parse_config
from sipfrank.net import sdp_addrtype, uri_host
from sipfrank.digest import build_authorization, parse_challenge
from sipfrank.server import Server
from sipfrank.sipmsg import SipMessage, new_branch, new_call_id, parse_message

# clip lengths are chosen so the RTP packet count identifies the file (20 ms per packet)
CLIPS = {"de.wav": 0.2, "at.wav": 0.4, "ch.wav": 0.3, "default.wav": 0.1}


def write_clip(path: Path, seconds: float) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        n = int(seconds * 8000)
        w.writeframes(array("h", (int(8000 * math.sin(i / 5)) for i in range(n))).tobytes())


class Endpoint(asyncio.DatagramProtocol):
    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.queue.put_nowait((data, addr))

    @property
    def port(self):
        return self.transport.get_extra_info("sockname")[1]


async def endpoint(host: str = "127.0.0.1") -> Endpoint:
    loop = asyncio.get_running_loop()
    _, proto = await loop.create_datagram_endpoint(Endpoint, local_addr=(host, 0))
    return proto


class Phone:
    """A tiny SIP user agent client."""

    def __init__(self, server_port: int, host: str = "127.0.0.1"):
        self.host = host                  # "::1" makes the phone talk IPv6
        self.uh = uri_host(host)
        self.server = (host, server_port)

    async def open(self):
        self.sip = await endpoint(self.host)
        self.rtp = await endpoint(self.host)
        return self

    def close(self):
        self.sip.transport.close()
        self.rtp.transport.close()

    async def recv(self, timeout=3.0) -> SipMessage:
        data, _ = await asyncio.wait_for(self.sip.queue.get(), timeout)
        return parse_message(data)

    async def expect_status(self, status, timeout=3.0) -> SipMessage:
        while True:
            msg = await self.recv(timeout)
            if not msg.is_request and msg.status == status:
                return msg

    def send(self, msg: SipMessage):
        self.sip.transport.sendto(msg.to_bytes(), self.server)

    def invite(self, to_user, from_user, *, sdp=True, codecs="8 0"):
        self.call_id = new_call_id("phone")
        self.branch = new_branch()
        msg = SipMessage(method="INVITE", uri=f"sip:{to_user}@{self.uh}:{self.server[1]}")
        msg.add("Via", f"SIP/2.0/UDP {self.uh}:{self.sip.port};branch={self.branch};rport")
        msg.add("Max-Forwards", "70")
        msg.add("From", f"<sip:{from_user}@phone.test>;tag=phonetag")
        msg.add("To", f"<sip:{to_user}@frank.test>")
        msg.add("Call-ID", self.call_id)
        msg.add("CSeq", "1 INVITE")
        msg.add("Contact", f"<sip:phone@{self.uh}:{self.sip.port}>")
        if sdp:
            msg.body = self.sdp(codecs)
        self.invite_msg = msg
        self.send(msg)

    def sdp(self, codecs="8 0"):
        ip, kind = self.host, sdp_addrtype(self.host)
        return (f"v=0\r\no=- 1 1 IN {kind} {ip}\r\ns=-\r\nc=IN {kind} {ip}\r\nt=0 0\r\n"
                f"m=audio {self.rtp.port} RTP/AVP {codecs}\r\n").encode()

    def ack(self, ok: SipMessage, body=b""):
        msg = SipMessage(method="ACK", uri=f"sip:frank@{self.uh}:{self.server[1]}")
        msg.add("Via", f"SIP/2.0/UDP {self.uh}:{self.sip.port};branch={new_branch()};rport")
        msg.add("Max-Forwards", "70")
        msg.add("From", self.invite_msg.get("From"))
        msg.add("To", ok.get("To"))
        msg.add("Call-ID", self.call_id)
        msg.add("CSeq", "1 ACK")
        msg.body = body
        self.send(msg)

    def cancel(self):
        msg = SipMessage(method="CANCEL", uri=self.invite_msg.uri)
        msg.add("Via", f"SIP/2.0/UDP {self.uh}:{self.sip.port};branch={self.branch};rport")
        msg.add("Max-Forwards", "70")
        msg.add("From", self.invite_msg.get("From"))
        msg.add("To", self.invite_msg.get("To"))
        msg.add("Call-ID", self.call_id)
        msg.add("CSeq", "1 CANCEL")
        self.send(msg)

    def respond(self, req: SipMessage, status=200, reason="OK"):
        resp = SipMessage(status=status, reason=reason)
        for v in req.get_all("Via"):
            resp.add("Via", v)
        for h in ("From", "To", "Call-ID", "CSeq"):
            resp.add(h, req.get(h))
        self.send(resp)

    async def wait_for_bye(self, timeout=5.0) -> SipMessage:
        while True:
            msg = await self.recv(timeout)
            if msg.is_request and msg.method == "BYE":
                return msg

    def rtp_packets(self):
        packets = []
        while not self.rtp.queue.empty():
            packets.append(self.rtp.queue.get_nowait()[0])
        return packets


class E2ETest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        audio_dir = Path(self.tmp.name)
        for name, seconds in CLIPS.items():
            write_clip(audio_dir / name, seconds)
        self.config_data = {
            "sip": {"listen": "127.0.0.1", "port": 0, "public_ip": "127.0.0.1"},
            "rtp": {"port_min": 41000, "port_max": 41998},
            "call": {"ring_seconds": 0.1, "hangup_delay": 0.05, "default_country": "+49",
                     "route_by": ["called", "caller"]},
            "audio": {"directory": str(audio_dir), "default": "default.wav",
                      "countries": {"+49": "de.wav", "+43": "at.wav", "0041": "ch.wav"}},
        }
        await self.start_server()

    async def start_server(self):
        cfg = parse_config(self.config_data, Path(self.tmp.name))
        router, library = build(cfg)
        self.server = Server(cfg, router, library)
        await self.server.start()
        self.phone = await Phone(self.server.port).open()

    async def asyncTearDown(self):
        self.phone.close()
        await self.server.stop()
        self.tmp.cleanup()

    async def call(self, to_user, from_user="+4917012345", **kw):
        p = self.phone
        p.invite(to_user, from_user, **kw)
        self.assertEqual((await p.recv()).status, 100)
        self.assertEqual((await p.recv()).status, 180)
        ok = await p.expect_status(200)
        self.assertEqual(ok.get("Content-Type"), "application/sdp")
        self.assertIsNotNone(ok.to_tag)
        p.ack(ok)
        bye = await p.wait_for_bye()
        p.respond(bye)
        self.assertEqual(bye.call_id, p.call_id)
        self.assertEqual(bye.to_tag, "phonetag")
        self.assertEqual(bye.from_tag, ok.to_tag)
        packets = p.rtp_packets()
        return ok, packets

    async def test_country_routing_by_called_number(self):
        for to_user, clip in (("+4930123456", "de.wav"), ("+43123456", "at.wav"),
                              ("0041441234567", "ch.wav"), ("030123456", "de.wav"),
                              ("+15551234", "default.wav")):
            with self.subTest(to=to_user):
                _, packets = await self.call(to_user, from_user="anonymous")
                self.assertEqual(len(packets), round(CLIPS[clip] / 0.02))
                self.assertTrue(all(len(pk) == 12 + 160 for pk in packets))

    async def test_default_routing_single_german_number_by_caller(self):
        del self.config_data["call"]["route_by"]   # use the default: ["caller"]
        self.phone.close()
        await self.server.stop()
        await self.start_server()
        for caller, clip in (("+43664123456", "at.wav"), ("0041791234567", "ch.wav"),
                             ("01701234567", "de.wav"), ("anonymous", "default.wav"),
                             ("+15551234567", "default.wav")):
            with self.subTest(caller=caller):
                _, packets = await self.call("+4930999999", from_user=caller)
                self.assertEqual(len(packets), round(CLIPS[clip] / 0.02))

    async def test_routing_by_caller_when_called_not_a_number(self):
        _, packets = await self.call("frank", from_user="+43664123456")
        self.assertEqual(len(packets), round(CLIPS["at.wav"] / 0.02))

    async def test_rtp_stream_is_well_formed(self):
        ok, packets = await self.call("+4930123", codecs="0 8")  # offer PCMU first
        self.assertIn(b"m=audio", ok.body)
        self.assertIn(b"RTP/AVP 0\r\n", ok.body)
        headers = [struct.unpack("!BBHII", pk[:12]) for pk in packets]
        self.assertEqual(headers[0][1], 0x80 | 0)            # marker + PCMU
        self.assertTrue(all(h[1] & 0x7F == 0 for h in headers))
        self.assertTrue(all((b[2] - a[2]) & 0xFFFF == 1 for a, b in zip(headers, headers[1:])))
        self.assertTrue(all(b[3] - a[3] == 160 for a, b in zip(headers, headers[1:])))
        self.assertEqual(len({h[4] for h in headers}), 1)

    async def test_late_offer(self):
        p = self.phone
        p.invite("+4930123", "+4917012345", sdp=False)
        ok = await p.expect_status(200)
        self.assertIn(b"RTP/AVP 8 0", ok.body)             # we make the offer
        p.ack(ok, body=p.sdp("8"))
        bye = await p.wait_for_bye()
        p.respond(bye)
        self.assertEqual(len(p.rtp_packets()), round(CLIPS["de.wav"] / 0.02))

    async def test_cancel_while_ringing(self):
        p = self.phone
        p.invite("+4930123", "+4917012345")
        await p.expect_status(180)
        p.cancel()
        statuses = {(await p.recv()).status, (await p.recv()).status}
        self.assertEqual(statuses, {200, 487})
        await asyncio.sleep(0.2)
        self.assertEqual(self.server.active_calls, 0)

    async def test_caller_hangs_up_first(self):
        p = self.phone
        p.invite("+43123", "+4917012345")
        ok = await p.expect_status(200)
        p.ack(ok)
        await asyncio.sleep(0.1)
        bye = SipMessage(method="BYE", uri=f"sip:frank@127.0.0.1:{self.server.port}")
        bye.add("Via", f"SIP/2.0/UDP 127.0.0.1:{p.sip.port};branch={new_branch()};rport")
        bye.add("From", p.invite_msg.get("From"))
        bye.add("To", ok.get("To"))
        bye.add("Call-ID", p.call_id)
        bye.add("CSeq", "2 BYE")
        p.send(bye)
        self.assertEqual((await p.expect_status(200)).cseq, (2, "BYE"))
        await asyncio.sleep(0.5)
        self.assertLess(len(p.rtp_packets()), round(CLIPS["at.wav"] / 0.02))
        with self.assertRaises(TimeoutError):
            await p.wait_for_bye(timeout=0.5)  # we must not send our own BYE

    async def test_unsupported_codec_rejected(self):
        p = self.phone
        p.invite("+4930123", "+4917012345", codecs="9 18")
        await p.expect_status(488)

    async def test_options_ping(self):
        p = self.phone
        msg = SipMessage(method="OPTIONS", uri=f"sip:127.0.0.1:{self.server.port}")
        msg.add("Via", f"SIP/2.0/UDP 127.0.0.1:{p.sip.port};branch={new_branch()}")
        msg.add("From", "<sip:monitor@test>;tag=1")
        msg.add("To", "<sip:frank@test>")
        msg.add("Call-ID", "options-1")
        msg.add("CSeq", "1 OPTIONS")
        p.send(msg)
        resp = await p.expect_status(200)
        self.assertIn("INVITE", resp.get("Allow"))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    async def test_mp3_clip(self):
        mp3 = Path(self.tmp.name) / "ch.mp3"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(Path(self.tmp.name) / "at.wav"),
                        "-b:a", "32k", str(mp3)], check=True)
        self.config_data["audio"]["countries"]["+41"] = "ch.mp3"
        self.phone.close()
        await self.server.stop()
        await self.start_server()
        _, packets = await self.call("+41441234567")
        # MP3 adds ~70 ms of encoder delay / frame padding (silence); irrelevant on a call
        self.assertAlmostEqual(len(packets), round(CLIPS["at.wav"] / 0.02), delta=5)

    async def test_source_allowlist(self):
        self.config_data["sip"]["allowed_sources"] = ["10.0.0.0/8"]
        self.phone.close()
        await self.server.stop()
        await self.start_server()
        self.phone.invite("+4930123", "+4917012345")
        await self.phone.expect_status(403)


class RegistrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_register_with_digest_auth(self):
        registrar = await endpoint()
        tmp = tempfile.TemporaryDirectory()
        write_clip(Path(tmp.name) / "default.wav", 0.1)
        cfg = parse_config({
            "sip": {"listen": "127.0.0.1", "port": 0, "public_ip": "127.0.0.1"},
            "audio": {"directory": tmp.name, "default": "default.wav"},
            "register": [{"registrar": f"127.0.0.1:{registrar.port}", "domain": "voip.test",
                          "username": "frank", "password": "s3cret", "expires": 120}],
        }, Path(tmp.name))
        router, library = build(cfg)
        server = Server(cfg, router, library)
        await server.start()
        try:
            data, addr = await asyncio.wait_for(registrar.queue.get(), 3)
            req = parse_message(data)
            self.assertEqual(req.method, "REGISTER")
            self.assertEqual(req.get("Contact"), f"<sip:frank@127.0.0.1:{server.port};transport=udp>")
            challenge = 'Digest realm="voip.test", nonce="abc123", qop="auth", algorithm=MD5'
            registrar.transport.sendto(self._resp(req, 401, "Unauthorized",
                                                  [("WWW-Authenticate", challenge)]), addr)

            data, addr = await asyncio.wait_for(registrar.queue.get(), 3)
            req = parse_message(data)
            auth = parse_challenge(req.get("Authorization"))
            expected = build_authorization(parse_challenge(challenge), "REGISTER", "sip:voip.test",
                                           "frank", "s3cret", cnonce=auth["cnonce"])
            self.assertEqual(parse_challenge(expected)["response"], auth["response"])
            registrar.transport.sendto(self._resp(req, 200, "OK", [
                ("Contact", req.get("Contact") + ";expires=120")]), addr)
            for _ in range(20):
                if server.registrations[0].registered:
                    break
                await asyncio.sleep(0.05)
            self.assertTrue(server.registrations[0].registered)
        finally:
            stop = asyncio.create_task(server.stop())
            # answer the un-REGISTER sent on shutdown
            data, addr = await asyncio.wait_for(registrar.queue.get(), 3)
            req = parse_message(data)
            self.assertEqual(req.get("Expires"), "0")
            registrar.transport.sendto(self._resp(req, 200, "OK"), addr)
            await stop
            registrar.transport.close()
            tmp.cleanup()

    @staticmethod
    def _resp(req, status, reason, headers=()):
        resp = SipMessage(status=status, reason=reason)
        for v in req.get_all("Via"):
            resp.add("Via", v)
        for h in ("From", "To", "Call-ID", "CSeq"):
            resp.add(h, req.get(h))
        resp.set("To", req.get("To") + ";tag=reg")
        for h in headers:
            resp.add(*h)
        return resp.to_bytes()


if __name__ == "__main__":
    unittest.main()

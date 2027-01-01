"""Language menu (IVR): key presses via RTP telephone events and SIP INFO."""

import asyncio
import struct
import unittest
from pathlib import Path

from sipfrank.config import ConfigError, parse_config
from sipfrank.dtmf import parse_info, parse_rtp_event
from sipfrank.sdp import parse_sdp
from sipfrank.sipmsg import SipMessage, new_branch

from . import test_e2e
from .test_e2e import CLIPS, write_clip

EVENT_RTPMAP = b"a=rtpmap:96 telephone-event/8000\r\n"
PROMPT = 0.6


def event_packet(key: int, pt=96, seq=1, timestamp=1000, end=False) -> bytes:
    return struct.pack("!BBHII", 0x80, pt, seq, timestamp, 42) + bytes([key, 0x8A if end else 0x0A, 0, 160])


class DtmfUnitTest(unittest.TestCase):
    def test_rtp_event(self):
        self.assertEqual(parse_rtp_event(event_packet(1), 96), (1000, "1"))
        self.assertEqual(parse_rtp_event(event_packet(11), 96), (1000, "#"))
        self.assertIsNone(parse_rtp_event(event_packet(1), 101))
        self.assertIsNone(parse_rtp_event(event_packet(12), 96))       # "A"
        self.assertIsNone(parse_rtp_event(event_packet(1)[:13], 96))   # truncated

    def test_rtp_event_with_csrc_and_extension(self):
        plain = event_packet(5)
        packet = bytes([0x91]) + plain[1:12] + b"CSRC" + b"\xbe\xde\x00\x01" + b"EXTN" + plain[12:]
        self.assertEqual(parse_rtp_event(packet, 96), (1000, "5"))
        self.assertIsNone(parse_rtp_event(packet[:18], 96))

    def test_info(self):
        self.assertEqual(parse_info("application/dtmf-relay", b"Signal= 2\r\nDuration=160\r\n"), "2")
        self.assertEqual(parse_info("application/dtmf-relay", b"Signal=10\r\n"), "*")
        self.assertEqual(parse_info("Application/DTMF; x=y", b"#\r\n"), "#")
        for kind, body in ((None, b"1"), ("text/plain", b"1"), ("application/dtmf", b""),
                           ("application/dtmf-relay", b"Duration=1"), ("application/dtmf", b"12")):
            self.assertIsNone(parse_info(kind, body))


class IvrConfigTest(unittest.TestCase):
    def parse(self, **ivr):
        return parse_config({"audio": {"default": "x.wav"}, "ivr": ivr}, Path("/cfg"))

    def test_disabled_menu_needs_no_files(self):
        cfg = self.parse(prompt="menu.wav", options={"1": "de.wav"})
        self.assertFalse(cfg.ivr.enabled)
        self.assertEqual(cfg.all_audio_files(), {"/cfg/audio/x.wav"})

    def test_enabled(self):
        cfg = self.parse(enabled=True, prompt="menu.wav", options={"1": "de.wav", "#": ["a.wav", "b.wav"]})
        self.assertEqual(cfg.all_audio_files(),
                         {f"/cfg/audio/{n}.wav" for n in ("x", "menu", "de", "a", "b")})

    def test_errors(self):
        good = {"enabled": True, "prompt": "m.wav", "options": {"1": "a.wav"}}
        for bad in ({"prompt": []}, {"options": {}}, {"options": {"12": "a.wav"}},
                    {"options": {"A": "a.wav"}}, {"timeout": 0}, {"repeat": 0}, {"enabled": "yes"}):
            with self.subTest(bad), self.assertRaises(ConfigError):
                self.parse(**(good | bad))


class IvrCallTest(unittest.IsolatedAsyncioTestCase):
    """Without a key, the German caller would hear de.wav."""

    start_server = test_e2e.E2ETest.start_server
    asyncTearDown = test_e2e.E2ETest.asyncTearDown

    async def asyncSetUp(self):
        await test_e2e.E2ETest.asyncSetUp(self)
        write_clip(Path(self.tmp.name) / "menu.wav", PROMPT)
        self.config_data["ivr"] = {"enabled": True, "prompt": "menu.wav", "timeout": 0.2, "repeat": 2,
                                   "options": {"1": "at.wav", "2": "ch.wav"}}
        await self.restart()

    async def restart(self):
        self.phone.close()
        await self.server.stop()
        await self.start_server()

    async def answer(self, events=True):
        p = self.phone
        p.invite("+4930123", "+4917012345", sdp=False)
        ok = await p.expect_status(200)
        self.assertIn(b"a=rtpmap:101 telephone-event/8000", ok.body)
        p.ack(ok, body=p.sdp("8 96") + EVENT_RTPMAP if events else p.sdp("8"))
        self.media = ("127.0.0.1", parse_sdp(ok.body).port)
        return ok

    async def finish(self):
        """Wait for the BYE; returns the packets of the prompt(s) and of the message."""
        p = self.phone
        p.respond(await p.wait_for_bye())
        packets = p.rtp_packets()
        headers = [struct.unpack("!BBHII", pk[:12]) for pk in packets]
        self.assertEqual(len({h[4] for h in headers}), 1)  # one continuous stream
        for a, b in zip(headers, headers[1:]):
            self.assertEqual((b[2] - a[2]) & 0xFFFF, 1)
            self.assertEqual((b[3] - a[3]) & 0xFFFFFFFF, 160)
        last = max(i for i, h in enumerate(headers) if h[1] & 0x80)  # marker = start of a clip
        return last, len(packets) - last

    async def test_key_interrupts_prompt(self):
        await self.answer()
        await asyncio.sleep(0.1)
        for seq, end in ((1, False), (2, True), (3, True)):
            self.phone.rtp.transport.sendto(event_packet(1, seq=seq, end=end), self.media)
        prompt, message = await self.finish()
        self.assertLess(prompt, PROMPT / 0.02)
        self.assertEqual(message, round(CLIPS["at.wav"] / 0.02))

    async def test_key_after_prompt_and_unknown_key(self):
        await self.answer()
        await asyncio.sleep(0.1)
        self.phone.rtp.transport.sendto(event_packet(9, timestamp=1), self.media)
        await asyncio.sleep(PROMPT)
        self.phone.rtp.transport.sendto(event_packet(2, timestamp=2), self.media)
        prompt, message = await self.finish()
        self.assertGreater(prompt, PROMPT / 0.02)
        self.assertEqual(message, round(CLIPS["ch.wav"] / 0.02))

    async def test_no_key_plays_country_audio(self):
        await self.answer(events=False)
        prompt, message = await self.finish()
        self.assertEqual(prompt, round(2 * (PROMPT + 0.2) / 0.02))
        self.assertEqual(message, round(CLIPS["de.wav"] / 0.02))

    async def test_sip_info(self):
        p = self.phone
        ok = await self.answer(events=False)
        info = SipMessage(method="INFO", uri=f"sip:frank@127.0.0.1:{self.server.port}")
        info.add("Via", f"SIP/2.0/UDP 127.0.0.1:{p.sip.port};branch={new_branch()};rport")
        info.add("From", p.invite_msg.get("From"))
        info.add("To", ok.get("To"))
        info.add("Call-ID", p.call_id)
        info.add("CSeq", "2 INFO")
        info.add("Content-Type", "application/dtmf-relay")
        info.body = b"Signal=1\r\nDuration=160\r\n"
        p.send(info)
        self.assertEqual((await p.expect_status(200)).cseq, (2, "INFO"))
        _, message = await self.finish()
        self.assertEqual(message, round(CLIPS["at.wav"] / 0.02))

    async def test_sdp_answer_uses_offered_payload_type(self):
        p = self.phone
        sdp = p.sdp
        p.sdp = lambda codecs: sdp(codecs) + EVENT_RTPMAP
        p.invite("+4930123", "+4917012345", codecs="8 96")
        ok = await p.expect_status(200)
        self.assertIn(b"RTP/AVP 8 96\r\n", ok.body)
        self.assertIn(EVENT_RTPMAP, ok.body)
        p.ack(ok)
        p.rtp.transport.sendto(event_packet(2), ("127.0.0.1", parse_sdp(ok.body).port))
        _, message = await self.finish()
        self.assertEqual(message, round(CLIPS["ch.wav"] / 0.02))

    async def test_unavailable_prompt_skips_menu(self):
        self.config_data["ivr"]["prompt"] = "http://127.0.0.1:1/menu.wav"
        await self.restart()
        p = self.phone
        p.invite("+4930123", "+4917012345")
        p.ack(await p.expect_status(200))
        prompt, message = await self.finish()
        self.assertEqual((prompt, message), (0, round(CLIPS["de.wav"] / 0.02)))


if __name__ == "__main__":
    unittest.main()

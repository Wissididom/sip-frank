import math
import shutil
import subprocess
import tempfile
import unittest
import wave
from array import array
from pathlib import Path
from unittest import mock

from sipfrank import g711
from sipfrank.audio import AudioError, AudioLibrary, load_pcm
from sipfrank.digest import build_authorization, parse_challenge
from sipfrank.routing import Router, extract_numbers, normalize_number
from sipfrank.sdp import choose_codec, parse_sdp
from sipfrank.sipmsg import parse_message, parse_name_addr, parse_uri, set_via_received


class RoutingTest(unittest.TestCase):
    def test_normalize(self):
        cases = {
            "+4930123456": "4930123456",
            "004930123456": "4930123456",
            "030123456": "4930123456",
            "4930123456": "4930123456",
            "+49 (30) 123-456": "4930123456",
            "+43;phone-context=x": "43",
            "+41": "41",
            "anonymous": None,
            "100": None,
            "": None,
        }
        for raw, expected in cases.items():
            self.assertEqual(normalize_number(raw, "49"), expected, raw)

    def test_longest_prefix_and_fallback(self):
        router = Router({"+49": ["de"], "4930": ["berlin"], "0043": ["at"]},
                        ["default"], ["called", "caller"], "+49")

        def sel(called, caller):
            return router.select({"called": called, "caller": caller}).audio

        self.assertEqual(sel(["+4989123"], []), "de")
        self.assertEqual(sel(["+4930123"], []), "berlin")
        self.assertEqual(sel(["030123"], []), "berlin")
        self.assertEqual(sel(["+431234"], []), "at")
        self.assertEqual(sel(["frank"], ["+43664123"]), "at")       # called not numeric -> caller
        self.assertEqual(sel(["+1555123"], ["+43664123"]), "at")    # called unmatched -> caller
        self.assertEqual(sel(["+1555123"], ["anonymous"]), "default")

    def test_unavailable_audio_falls_back_to_default(self):
        down = {"at-url", "ch-url", "default-url"}
        router = Router({"+43": ["at-url"], "+41": ["ch-url", "ch.mp3"]}, ["default-url", "default.mp3"],
                        ["caller"], "+49", available=lambda a: a not in down)
        sel = router.select({"caller": ["+43664123"]})
        self.assertEqual((sel.audio, sel.prefix, sel.fallback), ("default.mp3", "43", True))
        self.assertIn("unavailable, using default", sel.describe())
        for _ in range(10):  # an unavailable entry in a list is skipped, no fallback
            sel = router.select({"caller": ["+41791234"]})
            self.assertEqual((sel.audio, sel.fallback), ("ch.mp3", False))
        down.add("default.mp3")
        self.assertIsNone(router.select({"caller": ["+43664123"]}))

    def test_extract_numbers(self):
        msg = parse_message(
            b"INVITE sip:12345e0@10.0.0.1 SIP/2.0\r\n"
            b"Via: SIP/2.0/UDP 1.2.3.4;branch=z9hG4bKx\r\n"
            b'From: "Bob" <sip:+4917012345@example.com>;tag=1\r\n'
            b"To: <sip:%2B43123456@example.com>\r\n"
            b"P-Asserted-Identity: <sip:+4917099999@example.com>, <tel:+4917099999>\r\n"
            b"Call-ID: a\r\nCSeq: 1 INVITE\r\n\r\n")
        nums = extract_numbers(msg)
        self.assertEqual(nums["called"], ["+43123456", "12345e0"])
        self.assertEqual(nums["caller"], ["+4917099999", "+4917099999", "+4917012345"])


class SipTest(unittest.TestCase):
    def test_parse(self):
        msg = parse_message(
            b"INVITE sip:a@b SIP/2.0\r\n"
            b"v: SIP/2.0/UDP 1.1.1.1:5060;branch=z9hG4bK1, SIP/2.0/UDP 2.2.2.2;branch=z9hG4bK2\r\n"
            b"f: <sip:x@y>;tag=abc\r\nt: <sip:a@b>\r\ni: cid\r\nCSeq: 7 INVITE\r\n"
            b"Subject: folded\r\n line\r\nl: 4\r\n\r\nbodyEXTRA")
        self.assertEqual(len(msg.get_all("Via")), 2)
        self.assertEqual(msg.from_tag, "abc")
        self.assertIsNone(msg.to_tag)
        self.assertEqual(msg.cseq, (7, "INVITE"))
        self.assertEqual(msg.get("Subject"), "folded line")
        self.assertEqual(msg.body, b"body")
        self.assertEqual(parse_message(msg.to_bytes()).get_all("Via"), msg.get_all("Via"))

    def test_name_addr_and_uri(self):
        na = parse_name_addr('"Frank, the \\"one\\"" <sip:+49301@host:5070;transport=udp>;tag=x')
        self.assertEqual(na.params["tag"], "x")
        uri = parse_uri(na.uri)
        self.assertEqual((uri.user, uri.host, uri.port), ("+49301", "host", 5070))
        self.assertEqual(parse_name_addr("sip:a@b;tag=1").params, {"tag": "1"})

    def test_via_received(self):
        self.assertEqual(set_via_received("SIP/2.0/UDP 10.0.0.1:5060;rport;branch=z9hG4bKx", "1.2.3.4", 4444),
                         "SIP/2.0/UDP 10.0.0.1:5060;rport=4444;branch=z9hG4bKx;received=1.2.3.4")

    def test_digest_rfc2617_vector(self):
        chal = parse_challenge('Digest realm="testrealm@host.com", qop="auth,auth-int", '
                               'nonce="dcd98b7102dd2f0e8b11d0f600bfb0c093", '
                               'opaque="5ccc069c403ebaf9f0171e9517f40e41"')
        auth = build_authorization(chal, "GET", "/dir/index.html", "Mufasa", "Circle Of Life",
                                   cnonce="0a4f113b")
        self.assertIn('response="6629fae49393a05397450978507c4ef1"', auth)


class SdpTest(unittest.TestCase):
    OFFER = (b"v=0\r\no=- 1 1 IN IP4 1.1.1.1\r\ns=-\r\nc=IN IP4 1.1.1.1\r\nt=0 0\r\n"
             b"m=audio 4000 RTP/AVP 9 0 8 101\r\nc=IN IP4 2.2.2.2\r\n"
             b"a=rtpmap:101 telephone-event/8000\r\nm=video 5000 RTP/AVP 96\r\n")

    def test_parse_and_choose(self):
        media = parse_sdp(self.OFFER)
        self.assertEqual(media.address, ("2.2.2.2", 4000))
        self.assertEqual(choose_codec(media, ["PCMA", "PCMU"]), (0, "PCMU"))  # offerer's order
        self.assertEqual(choose_codec(media, ["PCMA"]), (8, "PCMA"))
        media.payloads = [9, 101]
        self.assertIsNone(choose_codec(media, ["PCMA", "PCMU"]))


class G711Test(unittest.TestCase):
    def test_known_values(self):
        self.assertEqual(g711.linear_to_alaw(0), 0xD5)
        self.assertEqual(g711.linear_to_ulaw(0), 0xFF)
        self.assertEqual(g711.linear_to_ulaw(32767), 0x80)
        self.assertEqual(g711.linear_to_ulaw(-32768), 0x00)
        self.assertEqual(g711.linear_to_alaw(32767), 0xAA)
        self.assertEqual(g711.linear_to_alaw(-32768), 0x2A)

    def test_roundtrip_error_small(self):
        for enc, dec in ((g711.linear_to_alaw, g711.alaw_to_linear),
                         (g711.linear_to_ulaw, g711.ulaw_to_linear)):
            for x in range(-32768, 32768, 37):
                err = abs(dec(enc(x)) - x)
                self.assertLessEqual(err, max(16, abs(x) // 16 + 16), (enc.__name__, x))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_ffmpeg_decodes_our_encoding(self):
        samples = array("h", (int(12000 * math.sin(2 * math.pi * 440 * i / 8000)) for i in range(8000)))
        for codec, fmt in (("PCMA", "alaw"), ("PCMU", "mulaw")):
            out = subprocess.run(["ffmpeg", "-v", "error", "-f", fmt, "-ar", "8000", "-ac", "1", "-i", "-",
                                  "-f", "s16le", "-"], input=g711.encode(samples, codec),
                                 capture_output=True, check=True).stdout
            decoded = array("h")
            decoded.frombytes(out)
            signal = sum(s * s for s in samples)
            noise = sum((a - b) ** 2 for a, b in zip(samples, decoded))
            self.assertGreater(10 * math.log10(signal / noise), 30, codec)


class AudioTest(unittest.TestCase):
    def test_resample_stereo_44k(self):
        self._resample_stereo_44k()

    def test_resample_stereo_44k_without_ffmpeg(self):
        with mock.patch("sipfrank.audio.shutil.which", return_value=None), self.assertLogs("sipfrank"):
            self._resample_stereo_44k()

    def _resample_stereo_44k(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "x.wav"
            with wave.open(str(path), "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(44100)
                w.writeframes(array("h", [1000, 3000] * 44100).tobytes())
            samples = load_pcm(path)
            self.assertAlmostEqual(len(samples), 8000, delta=10)
            self.assertAlmostEqual(samples[4000], 2000, delta=5)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_mp3(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "tone.mp3"
            # 2 s of 440 Hz at 44.1 kHz stereo -> must come out as 8 kHz mono
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "sine=frequency=440:sample_rate=44100:duration=2", "-ac", "2",
                            "-b:a", "64k", str(path)], check=True)
            samples = load_pcm(path)
            self.assertAlmostEqual(len(samples), 16000, delta=200)
            # dominant frequency survives: count zero crossings in the middle second
            mid = samples[4000:12000]
            crossings = sum(1 for a, b in zip(mid, mid[1:]) if (a < 0) != (b < 0))
            self.assertAlmostEqual(crossings, 880, delta=10)
            self.assertAlmostEqual(AudioLibrary().load(str(path)).duration, 2.0, delta=0.05)

    def test_mp3_without_ffmpeg_gives_clear_error(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "x.mp3"
            path.write_bytes(b"\xff\xfb" + bytes(500))
            with mock.patch("sipfrank.audio.shutil.which", return_value=None), \
                    self.assertRaisesRegex(AudioError, r"needs ffmpeg"):
                AudioLibrary().load(str(path))


if __name__ == "__main__":
    unittest.main()

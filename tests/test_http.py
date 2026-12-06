"""Audio from http(s) URLs: download, conditional refresh, errors and a full call."""

import asyncio
import hashlib
import io
import shutil
import subprocess
import tempfile
import threading
import unittest
import wave
from array import array
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from sipfrank.__main__ import build, main
from sipfrank.audio import AudioError, AudioLibrary
from sipfrank.config import ConfigError, parse_config
from sipfrank.server import Server
from tests.test_e2e import Phone


def wav_bytes(seconds: float, rate: int = 8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(array("h", ((i % 100) * 100 for i in range(int(seconds * rate)))).tobytes())
    return buf.getvalue()


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        srv = self.server
        srv.requests.append((self.path, self.headers.get("If-None-Match")))
        if srv.fail:
            self.send_error(503)
            return
        body = srv.files.get(self.path)
        if body is None:
            self.send_error(404)
            return
        etag = f'"{hashlib.sha1(body).hexdigest()}"'
        if srv.use_etag and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        if srv.use_etag:
            self.send_header("ETag", etag)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class HttpServerMixin:
    def start_http(self):
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.http.files, self.http.requests = {}, []
        self.http.fail, self.http.use_etag = False, True
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.http.server_address[1]}"

    def stop_http(self):
        self.http.shutdown()
        self.http.server_close()


class LibraryTest(HttpServerMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.start_http()

    def tearDown(self):
        self.stop_http()

    def test_wav_download(self):
        self.http.files["/a.wav"] = wav_bytes(0.5)
        clip = AudioLibrary().load(self.base + "/a.wav")
        self.assertAlmostEqual(clip.duration, 0.5, places=2)
        self.assertIsNotNone(clip.etag)

    def test_wav_download_other_rate_without_extension(self):
        self.http.files["/stream?id=7"] = wav_bytes(1.0, rate=16000)
        self.assertAlmostEqual(AudioLibrary().load(self.base + "/stream?id=7").duration, 1.0, places=2)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_mp3_download(self):
        with tempfile.TemporaryDirectory() as d:
            src, mp3 = Path(d) / "a.wav", Path(d) / "a.mp3"
            src.write_bytes(wav_bytes(1.0))
            subprocess.run(["ffmpeg", "-v", "error", "-i", str(src), "-b:a", "32k", str(mp3)], check=True)
            self.http.files["/a.mp3"] = mp3.read_bytes()
        self.assertAlmostEqual(AudioLibrary().load(self.base + "/a.mp3").duration, 1.0, delta=0.1)

    def test_errors(self):
        with self.assertRaisesRegex(AudioError, "HTTP 404"):
            AudioLibrary().load(self.base + "/missing.mp3")
        self.http.files["/big.wav"] = wav_bytes(1.0)
        with self.assertRaisesRegex(AudioError, "too large"):
            AudioLibrary(max_bytes=1000).load(self.base + "/big.wav")
        with self.assertRaises(AudioError):
            AudioLibrary(timeout=2).load("http://127.0.0.1:9/nothing-listens-here.wav")

    async def test_refresh(self):
        url = self.base + "/a.wav"
        self.http.files["/a.wav"] = wav_bytes(0.5)
        lib = AudioLibrary()
        lib.preload([url])

        self.assertEqual(await lib.refresh(), 0)                      # unchanged -> 304
        self.assertIsNotNone(self.http.requests[-1][1])                # sent If-None-Match

        self.http.files["/a.wav"] = wav_bytes(0.8)
        self.assertEqual(await lib.refresh(), 1)
        self.assertAlmostEqual(lib.get(url).duration, 0.8, places=2)

        self.http.fail = True                                          # outage keeps last good copy
        with self.assertLogs("sipfrank", "WARNING"):
            self.assertEqual(await lib.refresh(), 0)
        self.assertAlmostEqual(lib.get(url).duration, 0.8, places=2)

    async def test_refresh_without_etag_support(self):
        self.http.use_etag = False
        url = self.base + "/a.wav"
        self.http.files["/a.wav"] = wav_bytes(0.5)
        lib = AudioLibrary()
        lib.preload([url])
        self.assertEqual(await lib.refresh(), 0)                      # same bytes -> no update
        self.http.files["/a.wav"] = wav_bytes(0.3)
        self.assertEqual(await lib.refresh(), 1)


class UnavailableUrlTest(HttpServerMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.start_http()

    def tearDown(self):
        self.stop_http()

    async def test_unreachable_url_warns_and_recovers(self):
        url = self.base + "/at.wav"
        lib = AudioLibrary()
        with self.assertLogs("sipfrank", "WARNING") as logs:
            lib.preload([url])                                         # must not raise
        self.assertIn("HTTP 404", logs.output[0])
        self.assertIn("default audio", logs.output[0])
        self.assertFalse(lib.available(url))
        self.assertIn(url, lib.unavailable)

        self.assertEqual(await lib.retry_unavailable(), 0)             # still missing
        self.http.files["/at.wav"] = wav_bytes(0.3)
        with self.assertLogs("sipfrank", "INFO") as logs:
            self.assertEqual(await lib.retry_unavailable(), 1)
        self.assertIn("using it from now on", logs.output[0])
        self.assertTrue(lib.available(url))
        self.assertEqual(lib.unavailable, {})
        self.assertEqual(lib.url_sources, [url])                       # now checked for updates

    def test_missing_local_file_is_still_fatal(self):
        with self.assertRaisesRegex(AudioError, "not found"):
            AudioLibrary().preload(["/nonexistent/at.mp3"])

    async def test_background_task_retries_and_stops_when_done(self):
        url = self.base + "/at.wav"
        lib = AudioLibrary()
        with self.assertLogs("sipfrank", "WARNING"):
            lib.preload([url])
        task = asyncio.create_task(lib.maintain(refresh_interval=0, retry_interval=0.05))
        await asyncio.sleep(0.2)
        self.assertFalse(lib.available(url))
        self.http.files["/at.wav"] = wav_bytes(0.3)
        await asyncio.wait_for(task, 2)     # refresh disabled + nothing missing -> task ends
        self.assertTrue(lib.available(url))

    def test_check_fails_but_server_config_loads(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "default.wav").write_bytes(wav_bytes(0.1))
            cfg = Path(d) / "config.toml"
            cfg.write_text(f'[audio]\ndirectory = "."\ndefault = "default.wav"\n'
                           f'[audio.countries]\n"+43" = "{self.base}/at.mp3"\n')
            with self.assertLogs("sipfrank", "WARNING"):
                self.assertEqual(main(["-c", str(cfg), "--check"]), 1)


class ConfigTest(unittest.TestCase):
    def test_sources(self):
        cfg = parse_config({"audio": {"default": "https://example.com/x.mp3",
                                      "countries": {"+43": ["at.mp3", "http://h/at2.wav"]}}}, Path("/srv"))
        self.assertEqual(cfg.default_audio, ["https://example.com/x.mp3"])
        self.assertEqual(cfg.country_audio["43"], ["/srv/audio/at.mp3", "http://h/at2.wav"])
        for bad in ("ftp://example.com/x.mp3", "https:///nohost.mp3"):
            with self.assertRaises(ConfigError, msg=bad):
                parse_config({"audio": {"default": bad}}, Path("/srv"))


class CallWithUrlAudioTest(HttpServerMixin, unittest.IsolatedAsyncioTestCase):
    async def test_call_plays_url_audio_and_picks_up_updates(self):
        self.start_http()
        self.http.files["/at.wav"] = wav_bytes(0.4)
        cfg = parse_config({
            "sip": {"listen": "127.0.0.1", "port": 0, "public_ip": "127.0.0.1"},
            "rtp": {"port_min": 42000, "port_max": 42998},
            "call": {"ring_seconds": 0, "hangup_delay": 0.05},
            "audio": {"default": f"{self.base}/at.wav", "refresh_interval": 0},
        }, Path("/"))
        router, library = build(cfg)
        server = Server(cfg, router, library)
        await server.start()
        phone = await Phone(server.port).open()
        try:
            for seconds in (0.4, 0.2):
                self.http.files["/at.wav"] = wav_bytes(seconds)
                await library.refresh()
                phone.invite("+43664123456", "+43664123456")
                ok = await phone.expect_status(200)
                phone.ack(ok)
                phone.respond(await phone.wait_for_bye())
                self.assertEqual(len(phone.rtp_packets()), round(seconds / 0.02))
        finally:
            phone.close()
            await server.stop()
            self.stop_http()
            await asyncio.sleep(0)

    async def test_unavailable_prefix_falls_back_to_default(self):
        self.start_http()
        tmp = tempfile.TemporaryDirectory()
        (Path(tmp.name) / "default.wav").write_bytes(wav_bytes(0.1))
        cfg = parse_config({
            "sip": {"listen": "127.0.0.1", "port": 0, "public_ip": "127.0.0.1"},
            "rtp": {"port_min": 43000, "port_max": 43998},
            "call": {"ring_seconds": 0, "hangup_delay": 0.05},
            "audio": {"directory": tmp.name, "default": "default.wav", "refresh_interval": 0,
                      "countries": {"+43": f"{self.base}/at.wav"}},
        }, Path(tmp.name))
        with self.assertLogs("sipfrank", "WARNING"):
            router, library = build(cfg)                               # starts despite the 404
        server = Server(cfg, router, library)
        await server.start()
        phone = await Phone(server.port).open()
        try:
            async def call():
                phone.invite("+4930123", "+43664123456")
                ok = await phone.expect_status(200)
                phone.ack(ok)
                phone.respond(await phone.wait_for_bye())
                return len(phone.rtp_packets())

            with self.assertLogs("sipfrank", "WARNING") as logs:
                self.assertEqual(await call(), 5)                      # default.wav (0.1 s)
            self.assertIn("matched +43, but its audio is unavailable, using default", logs.output[0])

            self.http.files["/at.wav"] = wav_bytes(0.4)
            await library.retry_unavailable()
            self.assertEqual(await call(), 20)                         # at.wav (0.4 s)
        finally:
            phone.close()
            await server.stop()
            self.stop_http()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()

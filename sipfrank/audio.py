"""Load audio (local files or http(s) URLs; WAV natively, MP3 & co. via ffmpeg) and
pre-encode it to G.711."""

from __future__ import annotations

import asyncio
import io
import logging
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import wave
from array import array
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

from . import __version__, g711

log = logging.getLogger("sipfrank")

RATE = 8000
DEFAULT_TIMEOUT = 15.0
DEFAULT_MAX_BYTES = 20 * 1024 * 1024
HLS_TIMEOUT_FACTOR = 4  # an HLS stream is many requests, so allow more than one timeout in total
RETRY_INTERVAL = 60.0  # seconds between download attempts for unavailable URLs


class AudioError(Exception):
    pass


def is_url(source: str) -> bool:
    return source.lower().startswith(("http://", "https://"))


def source_name(source: str) -> str:
    """Short name for logs: the file name for local files, the full URL otherwise."""
    return source if is_url(source) else Path(source).name


@dataclass
class Clip:
    source: str
    duration: float
    payloads: dict[str, bytes]
    etag: str | None = None
    last_modified: str | None = None

    def payload(self, codec: str) -> bytes:
        return self.payloads[codec]


# ---------------------------------------------------------------------- decoding
def _read_wav(fileobj, label: str) -> tuple[array, int]:
    with wave.open(fileobj, "rb") as w:
        channels, width, rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
        raw = w.readframes(w.getnframes())

    if width == 1:
        samples = array("h", ((b - 128) << 8 for b in raw))
    elif width == 2:
        samples = array("h")
        samples.frombytes(raw)
        if sys.byteorder == "big":
            samples.byteswap()
    elif width == 3:
        samples = array("h", (int.from_bytes(raw[i + 1:i + 3], "little", signed=True)
                              for i in range(0, len(raw), 3)))
    elif width == 4:
        wide = array("i")
        wide.frombytes(raw)
        if sys.byteorder == "big":
            wide.byteswap()
        samples = array("h", (v >> 16 for v in wide))
    else:
        raise AudioError(f"{label}: unsupported sample width {width}")

    if channels > 1:
        samples = array("h", (sum(samples[i:i + channels]) // channels
                              for i in range(0, len(samples) - channels + 1, channels)))
    return samples, rate


def _run_ffmpeg(input_args: list[str], label: str, *, timeout: float | None = None,
                max_bytes: int | None = None, loglevel: str = "error") -> array:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise AudioError(f"{label}: decoding this format needs ffmpeg; install it "
                         f"(e.g. apt install ffmpeg / pacman -S ffmpeg) or use a PCM .wav")
    limit = ["-fs", str(max_bytes + 1)] if max_bytes else []
    try:
        proc = subprocess.run(
            [ffmpeg, "-nostdin", "-v", loglevel, *input_args, "-vn", "-f", "s16le",
             "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(RATE), *limit, "-"],
            capture_output=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise AudioError(f"{label}: ffmpeg did not finish within {timeout:g} s") from None
    if proc.returncode != 0:
        raise AudioError(f"{label}: ffmpeg failed: {proc.stderr.decode(errors='replace').strip()}")
    if b"failed too many times, skipping" in proc.stderr:  # ffmpeg still exits with 0
        raise AudioError(f"{label}: incomplete HLS stream: {proc.stderr.decode(errors='replace').strip()}")
    if max_bytes and len(proc.stdout) > max_bytes:
        raise AudioError(f"{label}: audio too long (limit {max_bytes} bytes decoded)")
    samples = array("h")
    samples.frombytes(proc.stdout[: len(proc.stdout) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def _read_ffmpeg(path: Path, label: str) -> array:
    return _run_ffmpeg(["-i", str(path)], label)


def _is_hls(data: bytes) -> bool:
    return data.removeprefix(b"\xef\xbb\xbf").startswith(b"#EXTM3U")


def _read_hls(playlist: bytes, url: str, timeout: float, max_bytes: int) -> array:
    """Decode an HLS stream. ffmpeg gets the URL, not the downloaded playlist, because the
    segments are usually listed relative to it."""
    if b"#EXTINF" in playlist and b"#EXT-X-ENDLIST" not in playlist:
        raise AudioError(f"{url}: live HLS streams are not supported (playlist has no end)")
    return _run_ffmpeg(
        # the whitelist keeps a remote playlist from pulling in local files
        ["-protocol_whitelist", "http,https,tcp,tls,crypto", "-rw_timeout", str(int(timeout * 1e6)),
         "-user_agent", f"sip-frank/{__version__}", "-f", "hls", "-i", url],
        # skipped segments are only reported as warnings
        url, timeout=timeout * HLS_TIMEOUT_FACTOR, max_bytes=max_bytes, loglevel="warning")


def _resample(samples: array, src_rate: int) -> array:
    """Basic resampler (box low-pass + linear interpolation). Use ffmpeg for best quality."""
    ratio = src_rate / RATE
    if ratio > 1:
        width = max(1, round(ratio))
        sums = [0, *accumulate(samples)]
        n = len(samples)
        samples = [(sums[min(n, i + width)] - sums[i]) / (min(n, i + width) - i) for i in range(n)]
    out_len = int(len(samples) / ratio)
    out = array("h", bytes(2 * out_len))
    last = len(samples) - 1
    for i in range(out_len):
        pos = i * ratio
        j = int(pos)
        frac = pos - j
        a = samples[j]
        b = samples[min(j + 1, last)]
        out[i] = max(-32768, min(32767, int(a + (b - a) * frac)))
    return out


def _is_wav(head: bytes) -> bool:
    return head[:4] == b"RIFF" and head[8:12] == b"WAVE"


def load_pcm(path: Path, label: str | None = None) -> array:
    """Return 8 kHz mono signed 16-bit samples for any supported file."""
    label = label or str(path)
    with open(path, "rb") as fh:
        head = fh.read(12)
    if not _is_wav(head):
        return _read_ffmpeg(path, label)
    try:
        with open(path, "rb") as fh:
            samples, rate = _read_wav(fh, label)
    except (wave.Error, EOFError) as exc:
        log.debug("%s: wave module could not read it (%s), trying ffmpeg", label, exc)
        return _read_ffmpeg(path, label)
    if rate == RATE:
        return samples
    if shutil.which("ffmpeg"):
        return _read_ffmpeg(path, label)
    log.warning("%s is %d Hz; resampling in Python (convert it to 8 kHz with "
                "scripts/convert-audio.sh for better quality)", label, rate)
    return _resample(samples, rate)


def _decode_bytes(data: bytes, source: str) -> array:
    if _is_wav(data):
        try:
            samples, rate = _read_wav(io.BytesIO(data), source)
            if rate == RATE:
                return samples
        except (wave.Error, EOFError):
            pass
    # ffmpeg needs a seekable input for some containers (e.g. m4a), so use a temp file
    suffix = ".wav" if _is_wav(data) else PurePosixPath(urlparse(source).path).suffix
    with tempfile.TemporaryDirectory(prefix="sip-frank-") as tmp:
        path = Path(tmp) / f"download{suffix[:10]}"
        path.write_bytes(data)
        return load_pcm(path, label=source)


def _make_clip(source: str, samples: array, **meta) -> Clip:
    if not samples:
        raise AudioError(f"{source}: contains no audio")
    return Clip(source=source, duration=len(samples) / RATE,
                payloads={codec: g711.encode(samples, codec) for codec in ("PCMA", "PCMU")}, **meta)


# ---------------------------------------------------------------------- downloading
@dataclass
class Download:
    data: bytes
    etag: str | None
    last_modified: str | None


def fetch(url: str, *, etag: str | None = None, last_modified: str | None = None,
          timeout: float = DEFAULT_TIMEOUT, max_bytes: int = DEFAULT_MAX_BYTES) -> Download | None:
    """GET url; returns None when the server answers 304 Not Modified."""
    req = urllib.request.Request(url, headers={"User-Agent": f"sip-frank/{__version__}"})
    if etag:
        req.add_header("If-None-Match", etag)
    if last_modified:
        req.add_header("If-Modified-Since", last_modified)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            length = resp.headers.get("Content-Length", "")
            if length.isdigit() and int(length) > max_bytes:
                raise AudioError(f"{url}: file too large ({int(length)} bytes, limit {max_bytes})")
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise AudioError(f"{url}: file too large (limit {max_bytes} bytes)")
            return Download(data, resp.headers.get("ETag"), resp.headers.get("Last-Modified"))
    except urllib.error.HTTPError as exc:
        exc.close()  # HTTPError carries the open response
        if exc.code == 304:
            return None
        raise AudioError(f"{url}: HTTP {exc.code} {exc.reason}") from None
    except urllib.error.URLError as exc:
        raise AudioError(f"{url}: {exc.reason}") from None
    except (TimeoutError, OSError) as exc:
        raise AudioError(f"{url}: {exc}") from None


# ---------------------------------------------------------------------- library
class AudioLibrary:
    """Decoded clips, keyed by source (absolute file path or URL)."""

    def __init__(self, *, timeout: float = DEFAULT_TIMEOUT, max_bytes: int = DEFAULT_MAX_BYTES):
        self.timeout = timeout
        self.max_bytes = max_bytes
        self._clips: dict[str, Clip] = {}
        self.unavailable: dict[str, str] = {}  # URL -> last error; retried in the background

    def available(self, source: str) -> bool:
        return source in self._clips

    def _decode(self, data: bytes, url: str) -> array:
        if _is_hls(data):
            return _read_hls(data, url, self.timeout, self.max_bytes)
        return _decode_bytes(data, url)

    def load(self, source: str) -> Clip:
        if is_url(source):
            dl = fetch(source, timeout=self.timeout, max_bytes=self.max_bytes)
            return _make_clip(source, self._decode(dl.data, source),
                              etag=dl.etag, last_modified=dl.last_modified)
        path = Path(source)
        if not path.is_file():
            raise AudioError(f"audio file not found: {path}")
        return _make_clip(source, load_pcm(path))

    def get(self, source: str) -> Clip:
        clip = self._clips.get(source)
        if clip is None:
            clip = self._clips[source] = self.load(source)
        return clip

    def preload(self, sources) -> None:
        """Load everything. Missing local files are fatal; unreachable URLs only warn."""
        for source in sources:
            try:
                clip = self.get(source)
            except AudioError as exc:
                if not is_url(source):
                    raise
                self.unavailable[source] = str(exc)
                log.warning("%s -- calls for it get the default audio until the download succeeds", exc)
                continue
            log.debug("loaded %s (%.1fs)", source, clip.duration)

    @property
    def url_sources(self) -> list[str]:
        """Successfully downloaded URLs (the ones that can be checked for updates)."""
        return [s for s in self._clips if is_url(s)]

    async def retry_unavailable(self) -> int:
        """Try to download URLs that failed so far. Returns how many succeeded."""
        recovered = 0
        for source in list(self.unavailable):
            try:
                clip = await asyncio.to_thread(self.load, source)
            except AudioError as exc:
                if str(exc) != self.unavailable[source]:
                    log.warning("still unavailable: %s", exc)
                self.unavailable[source] = str(exc)
                continue
            self._clips[source] = clip
            del self.unavailable[source]
            recovered += 1
            log.info("downloaded %s (%.1fs), using it from now on", source, clip.duration)
        return recovered

    def _check_for_update(self, source: str) -> Clip | None:
        old = self._clips[source]
        dl = fetch(source, etag=old.etag, last_modified=old.last_modified,
                   timeout=self.timeout, max_bytes=self.max_bytes)
        if dl is None:
            return None
        new = _make_clip(source, self._decode(dl.data, source),
                         etag=dl.etag, last_modified=dl.last_modified)
        if new.payloads == old.payloads:  # server without ETag/Last-Modified support
            old.etag, old.last_modified = new.etag, new.last_modified
            return None
        return new

    async def refresh(self) -> int:
        """Re-download changed URL sources. Keeps the old clip on errors. Returns #updated."""
        updated = 0
        for source in self.url_sources:
            try:
                new = await asyncio.to_thread(self._check_for_update, source)
            except AudioError as exc:
                log.warning("refresh failed, keeping previous version: %s", exc)
                continue
            if new is not None:
                self._clips[source] = new
                updated += 1
                log.info("updated %s (%.1fs)", source, new.duration)
        return updated

    async def maintain(self, refresh_interval: float, retry_interval: float = RETRY_INTERVAL) -> None:
        """Background task: retry unavailable URLs often, check the others for updates."""
        loop = asyncio.get_running_loop()
        inf = float("inf")
        next_refresh = loop.time() + refresh_interval if refresh_interval > 0 else inf
        while self.unavailable or (next_refresh < inf and self.url_sources):
            wake = min(next_refresh, loop.time() + retry_interval if self.unavailable else inf)
            await asyncio.sleep(max(0.0, wake - loop.time()))
            if self.unavailable:
                await self.retry_unavailable()
            if loop.time() >= next_refresh:
                await self.refresh()
                next_refresh = loop.time() + refresh_interval

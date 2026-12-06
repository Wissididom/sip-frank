"""Load audio files (WAV natively, MP3 & co. via ffmpeg) and pre-encode them to G.711."""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import wave
from array import array
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path

from . import g711

log = logging.getLogger("sipfrank")

RATE = 8000


class AudioError(Exception):
    pass


@dataclass
class Clip:
    path: Path
    duration: float
    payloads: dict[str, bytes]

    def payload(self, codec: str) -> bytes:
        return self.payloads[codec]


def _read_wav(path: Path) -> tuple[array, int]:
    with wave.open(str(path), "rb") as w:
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
        raise AudioError(f"{path}: unsupported sample width {width}")

    if channels > 1:
        samples = array("h", (sum(samples[i:i + channels]) // channels
                              for i in range(0, len(samples) - channels + 1, channels)))
    return samples, rate


def _read_ffmpeg(path: Path) -> array:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        kind = f"{path.suffix} files" if path.suffix.lower() != ".wav" else "this WAV file (not PCM)"
        raise AudioError(f"{path}: decoding {kind} needs ffmpeg; install it "
                         f"(e.g. apt install ffmpeg / pacman -S ffmpeg) or convert to a PCM .wav")
    proc = subprocess.run(
        [ffmpeg, "-nostdin", "-v", "error", "-i", str(path), "-f", "s16le",
         "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(RATE), "-"],
        capture_output=True, check=False)
    if proc.returncode != 0:
        raise AudioError(f"{path}: ffmpeg failed: {proc.stderr.decode(errors='replace').strip()}")
    samples = array("h")
    samples.frombytes(proc.stdout[: len(proc.stdout) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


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


def load_pcm(path: Path) -> array:
    """Return 8 kHz mono signed 16-bit samples for any supported file."""
    if path.suffix.lower() == ".wav":
        try:
            samples, rate = _read_wav(path)
        except (wave.Error, EOFError) as exc:
            log.debug("%s: wave module could not read it (%s), trying ffmpeg", path, exc)
            return _read_ffmpeg(path)
        if rate == RATE:
            return samples
        if shutil.which("ffmpeg"):
            return _read_ffmpeg(path)
        log.warning("%s is %d Hz; resampling in Python (convert it to 8 kHz with "
                    "scripts/convert-audio.sh for better quality)", path, rate)
        return _resample(samples, rate)
    return _read_ffmpeg(path)


def load_clip(path: Path) -> Clip:
    if not path.is_file():
        raise AudioError(f"audio file not found: {path}")
    samples = load_pcm(path)
    if not samples:
        raise AudioError(f"{path}: contains no audio")
    return Clip(path=path, duration=len(samples) / RATE,
                payloads={codec: g711.encode(samples, codec) for codec in ("PCMA", "PCMU")})


class AudioLibrary:
    def __init__(self) -> None:
        self._clips: dict[Path, Clip] = {}

    def get(self, path: Path) -> Clip:
        clip = self._clips.get(path)
        if clip is None:
            clip = self._clips[path] = load_clip(path)
        return clip

    def preload(self, paths) -> None:
        for path in paths:
            clip = self.get(path)
            log.debug("loaded %s (%.1fs)", path, clip.duration)

"""Just enough SDP (RFC 4566) for a single G.711 audio stream."""

from __future__ import annotations

from dataclasses import dataclass, field

from .net import sdp_addrtype

NAME_TO_PT = {"PCMU": 0, "PCMA": 8}
DTMF_PT = 101  # payload type for telephone events when we make the offer
_STATIC = {0: "PCMU", 8: "PCMA"}


@dataclass
class AudioMedia:
    ip: str | None
    port: int
    payloads: list[int]
    rtpmap: dict[int, str] = field(default_factory=dict)

    @property
    def address(self) -> tuple[str, int] | None:
        if not self.ip or self.ip in ("0.0.0.0", "::") or not self.port:
            return None
        return self.ip, self.port


def parse_sdp(body: bytes) -> AudioMedia | None:
    """Return the first audio stream of an SDP body (IPv4 or IPv6)."""
    session_ip = None
    media: AudioMedia | None = None
    in_audio = False
    for line in body.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if len(line) < 2 or line[1] != "=":
            continue
        key, value = line[0], line[2:]
        if key == "m":
            parts = value.split()
            in_audio = media is None and len(parts) >= 3 and parts[0] == "audio" and parts[1].isdigit()
            if in_audio:
                media = AudioMedia(None, int(parts[1]), [int(p) for p in parts[3:] if p.isdigit()])
        elif key == "c":
            parts = value.split()
            if len(parts) >= 3 and parts[1] in ("IP4", "IP6"):
                ip = parts[2].split("/")[0]
                if media is None:
                    session_ip = ip
                elif in_audio:
                    media.ip = ip
        elif key == "a" and in_audio and value.startswith("rtpmap:"):
            pt, _, encoding = value[7:].partition(" ")
            if pt.strip().isdigit():
                media.rtpmap[int(pt)] = encoding.strip().upper()
    if media is not None and media.ip is None:
        media.ip = session_ip
    return media


def choose_codec(media: AudioMedia, supported: list[str]) -> tuple[int, str] | None:
    """Pick the first codec of the offer (offerer's preference) that we support."""
    for pt in media.payloads:
        encoding = media.rtpmap.get(pt)
        if encoding:
            name, _, rate = encoding.partition("/")
            if rate and rate.split("/")[0] != "8000":
                continue
        else:
            name = _STATIC.get(pt, "")
        if name in supported:
            return pt, name
    return None


def dtmf_payload_type(media: AudioMedia) -> int | None:
    """The payload type used for key presses (telephone-event, RFC 4733), if supported."""
    for pt in media.payloads:
        if media.rtpmap.get(pt, "").split("/")[:2] == ["TELEPHONE-EVENT", "8000"]:
            return pt
    return None


def build_sdp(ip: str, port: int, codecs: list[tuple[int, str]], session_id: int, version: int,
              dtmf_pt: int | None = None) -> bytes:
    payloads = [pt for pt, _ in codecs]
    dtmf = []
    if dtmf_pt is not None:
        payloads.append(dtmf_pt)
        dtmf = [f"a=rtpmap:{dtmf_pt} telephone-event/8000", f"a=fmtp:{dtmf_pt} 0-11"]
    lines = [
        "v=0",
        f"o=- {session_id} {version} IN {sdp_addrtype(ip)} {ip}",
        "s=sip-frank",
        f"c=IN {sdp_addrtype(ip)} {ip}",
        "t=0 0",
        f"m=audio {port} RTP/AVP {' '.join(map(str, payloads))}",
        *(f"a=rtpmap:{pt} {name}/8000" for pt, name in codecs),
        *dtmf,
        "a=ptime:20",
        "a=sendrecv",
    ]
    return ("\r\n".join(lines) + "\r\n").encode()

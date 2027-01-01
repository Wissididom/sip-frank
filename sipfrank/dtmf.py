"""Receive key presses (DTMF): RTP telephone events (RFC 4733) and SIP INFO."""

from __future__ import annotations

import struct

KEYS = "0123456789*#"  # index = telephone-event code


def parse_rtp_event(data: bytes, payload_type: int) -> tuple[int, str] | None:
    """(RTP timestamp, key) of a telephone-event packet, else None.

    All packets of one key press carry the same timestamp, so it identifies the press.
    """
    if len(data) < 12 or data[0] >> 6 != 2 or data[1] & 0x7F != payload_type:
        return None
    offset = 12 + 4 * (data[0] & 0x0F)  # skip CSRCs
    if data[0] & 0x10:  # header extension
        if len(data) < offset + 4:
            return None
        offset += 4 + 4 * struct.unpack_from("!H", data, offset + 2)[0]
    if len(data) < offset + 4 or data[offset] >= len(KEYS):
        return None
    return struct.unpack_from("!I", data, 4)[0], KEYS[data[offset]]


def parse_info(content_type: str | None, body: bytes) -> str | None:
    """The key in a SIP INFO body (application/dtmf-relay or application/dtmf), else None."""
    kind = (content_type or "").split(";", 1)[0].strip().lower()
    text = body.decode("utf-8", errors="replace")
    if kind == "application/dtmf-relay":
        for line in text.splitlines():
            name, _, value = line.partition("=")
            if name.strip().lower() == "signal":
                key = value.strip()
                break
        else:
            return None
    elif kind == "application/dtmf":
        key = text.strip()
    else:
        return None
    key = {"10": "*", "11": "#"}.get(key, key)  # some devices send the event code
    return key if len(key) == 1 and key in KEYS else None

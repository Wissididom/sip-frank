"""Minimal SIP message parsing and serialisation (RFC 3261, UDP only)."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from urllib.parse import unquote

# RFC 3261 timer values (seconds)
T1 = 0.5
T2 = 4.0
TIMER_B = 64 * T1

ALLOW = "INVITE, ACK, BYE, CANCEL, OPTIONS, UPDATE, INFO"

_COMPACT = {
    "v": "via", "f": "from", "t": "to", "i": "call-id", "m": "contact",
    "l": "content-length", "c": "content-type", "k": "supported",
    "s": "subject", "e": "content-encoding", "o": "event", "x": "session-expires",
}
_CANONICAL = {name.lower(): name for name in (
    "Via", "From", "To", "Call-ID", "CSeq", "Contact", "Content-Length",
    "Content-Type", "Max-Forwards", "Record-Route", "Route", "User-Agent",
    "Server", "Allow", "Supported", "Require", "Unsupported", "Expires",
    "WWW-Authenticate", "Proxy-Authenticate", "Authorization",
    "Proxy-Authorization", "P-Asserted-Identity", "P-Called-Party-ID",
    "Remote-Party-ID", "Session-Expires", "Subject", "Content-Encoding",
    "Event", "Accept", "Warning", "Reason", "Retry-After",
)}
# Headers whose comma-separated values are split into separate entries.
_LIST_HEADERS = {"via", "route", "record-route", "contact", "p-asserted-identity"}


class SipParseError(ValueError):
    pass


def canonical_name(name: str) -> str:
    lower = name.strip().lower()
    lower = _COMPACT.get(lower, lower)
    return _CANONICAL.get(lower) or "-".join(p.capitalize() for p in lower.split("-"))


def split_list(value: str) -> list[str]:
    """Split a comma separated header value, respecting quotes and <...>."""
    parts, buf = [], []
    in_quotes = escaped = False
    depth = 0
    for ch in value:
        if in_quotes:
            buf.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quotes = False
            continue
        if ch == '"':
            in_quotes = True
        elif ch == "<":
            depth += 1
        elif ch == ">":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf).strip())
    return [p for p in parts if p]


def parse_params(text: str) -> dict[str, str | None]:
    params: dict[str, str | None] = {}
    for item in text.split(";"):
        item = item.strip()
        if not item:
            continue
        key, sep, val = item.partition("=")
        params[key.strip().lower()] = val.strip() if sep else None
    return params


class SipMessage:
    def __init__(self, *, method: str | None = None, uri: str | None = None,
                 status: int | None = None, reason: str = ""):
        self.method = method
        self.uri = uri
        self.status = status
        self.reason = reason
        self.headers: list[tuple[str, str]] = []
        self.body = b""

    @property
    def is_request(self) -> bool:
        return self.method is not None

    def get(self, name: str, default: str | None = None) -> str | None:
        key = canonical_name(name).lower()
        for n, v in self.headers:
            if n.lower() == key:
                return v
        return default

    def get_all(self, name: str) -> list[str]:
        key = canonical_name(name).lower()
        return [v for n, v in self.headers if n.lower() == key]

    def add(self, name: str, value) -> None:
        self.headers.append((canonical_name(name), str(value)))

    def remove(self, name: str) -> None:
        key = canonical_name(name).lower()
        self.headers = [(n, v) for n, v in self.headers if n.lower() != key]

    def set(self, name: str, value) -> None:
        self.remove(name)
        self.add(name, value)

    @property
    def call_id(self) -> str:
        return self.get("Call-ID", "") or ""

    @property
    def cseq(self) -> tuple[int, str]:
        raw = (self.get("CSeq") or "").split()
        if len(raw) != 2 or not raw[0].isdigit():
            raise SipParseError(f"bad CSeq: {self.get('CSeq')!r}")
        return int(raw[0]), raw[1].upper()

    @property
    def from_tag(self) -> str | None:
        return _tag(self.get("From"))

    @property
    def to_tag(self) -> str | None:
        return _tag(self.get("To"))

    def to_bytes(self) -> bytes:
        if self.is_request:
            lines = [f"{self.method} {self.uri} SIP/2.0"]
        else:
            lines = [f"SIP/2.0 {self.status} {self.reason}"]
        lines += [f"{n}: {v}" for n, v in self.headers if n.lower() != "content-length"]
        lines.append(f"Content-Length: {len(self.body)}")
        return ("\r\n".join(lines) + "\r\n\r\n").encode() + self.body


def parse_message(data: bytes) -> SipMessage:
    sep = data.find(b"\r\n\r\n")
    if sep >= 0:
        head, body = data[:sep], data[sep + 4:]
    else:
        sep = data.find(b"\n\n")
        head, body = (data, b"") if sep < 0 else (data[:sep], data[sep + 2:])

    lines = re.split(r"\r?\n", head.decode("utf-8", errors="replace"))
    start = lines[0].strip()
    if start.startswith("SIP/2.0 "):
        parts = start.split(" ", 2)
        if len(parts) < 2 or not parts[1].isdigit():
            raise SipParseError(f"bad status line: {start!r}")
        msg = SipMessage(status=int(parts[1]), reason=parts[2] if len(parts) > 2 else "")
    else:
        parts = start.split(" ")
        if len(parts) != 3 or parts[2] != "SIP/2.0":
            raise SipParseError(f"bad request line: {start!r}")
        msg = SipMessage(method=parts[0].upper(), uri=parts[1])

    unfolded: list[str] = []
    for line in lines[1:]:
        if line[:1] in (" ", "\t") and unfolded:
            unfolded[-1] += " " + line.strip()
        elif line.strip():
            unfolded.append(line)
    for line in unfolded:
        name, colon, value = line.partition(":")
        if not colon:
            raise SipParseError(f"bad header line: {line!r}")
        name = canonical_name(name)
        value = value.strip()
        if name.lower() in _LIST_HEADERS and value != "*":
            for item in split_list(value):
                msg.add(name, item)
        else:
            msg.add(name, value)

    length = msg.get("Content-Length")
    if length and length.strip().isdigit():
        body = body[: int(length)]
    msg.body = body
    return msg


@dataclass
class NameAddr:
    display: str
    uri: str
    params: dict[str, str | None] = field(default_factory=dict)


_NAME_ADDR_RE = re.compile(r'^\s*(?:"((?:[^"\\]|\\.)*)"|([^<"]*?))\s*<([^>]*)>(.*)$', re.S)


def parse_name_addr(value: str | None) -> NameAddr:
    if not value:
        raise SipParseError("empty name-addr")
    m = _NAME_ADDR_RE.match(value)
    if m:
        display = m.group(1) if m.group(1) is not None else (m.group(2) or "").strip()
        return NameAddr(display, m.group(3).strip(), parse_params(m.group(4)))
    uri, _, rest = value.strip().partition(";")
    return NameAddr("", uri.strip(), parse_params(rest))


def _tag(value: str | None) -> str | None:
    try:
        return parse_name_addr(value).params.get("tag")
    except SipParseError:
        return None


@dataclass
class SipUri:
    scheme: str
    user: str | None
    host: str
    port: int | None
    params: dict[str, str | None]


def parse_uri(text: str) -> SipUri:
    scheme, colon, rest = text.strip().partition(":")
    if not colon:
        raise SipParseError(f"bad URI: {text!r}")
    scheme = scheme.lower()
    rest = rest.split("?", 1)[0]
    if scheme == "tel":
        number, _, params = rest.partition(";")
        return SipUri("tel", unquote(number), "", None, parse_params(params))
    if "@" in rest:
        userinfo, hostpart = rest.rsplit("@", 1)
        user: str | None = unquote(userinfo.split(":", 1)[0])
    else:
        user, hostpart = None, rest
    hostport, _, params = hostpart.partition(";")
    if hostport.startswith("["):
        host, _, after = hostport[1:].partition("]")
        port_s = after[1:] if after.startswith(":") else ""
    else:
        host, _, port_s = hostport.partition(":")
    port = int(port_s) if port_s.isdigit() else None
    return SipUri(scheme, user, host, port, parse_params(params))


def via_params(via: str) -> dict[str, str | None]:
    _, _, params = via.partition(";")
    return parse_params(params)


def via_branch(via: str | None) -> str | None:
    return via_params(via).get("branch") if via else None


def set_via_received(via: str, ip: str, port: int) -> str:
    """Add received= and fill rport= (RFC 3581) on a Via value."""
    head, sep, params = via.partition(";")
    out = []
    for item in params.split(";") if sep else []:
        key = item.split("=", 1)[0].strip().lower()
        if not item.strip() or key == "received":
            continue
        out.append(f"rport={port}" if key == "rport" else item.strip())
    out.append(f"received={ip}")
    return head.strip() + "".join(";" + p for p in out)


def new_branch() -> str:
    return "z9hG4bK" + secrets.token_hex(8)


def new_tag() -> str:
    return secrets.token_hex(6)


def new_call_id(host: str) -> str:
    return f"{secrets.token_hex(12)}@{host}"

"""Map phone numbers to audio files by (longest) country-code prefix."""

from __future__ import annotations

import random
import re
from dataclasses import dataclass
from pathlib import Path

from .sipmsg import SipMessage, SipParseError, parse_name_addr, parse_uri

_SEPARATORS = re.compile(r"[\s\-().\/]")


def normalize_prefix(prefix: str) -> str:
    """'+49', '0049' and '49' all become '49'."""
    p = _SEPARATORS.sub("", str(prefix))
    if p.startswith("+"):
        return p[1:]
    if p.startswith("00"):
        return p[2:]
    return p


def normalize_number(raw: str | None, default_country: str | None = None) -> str | None:
    """Turn a SIP user part into international digits without '+', or None.

    '+4930123' / '004930123' -> '4930123'
    '030123' (national)      -> default_country + '30123'
    '4930123456' (bare)      -> unchanged (many trunks send numbers like this)
    """
    if not raw:
        return None
    s = _SEPARATORS.sub("", raw.split(";", 1)[0])
    if s.startswith("+"):
        digits = s[1:]
    elif s.startswith("00"):
        digits = s[2:]
    elif s.startswith("0"):
        if not default_country:
            return None
        digits = default_country + s[1:]
    else:
        digits = s
        if len(digits) < 6:  # short internal extensions are not international numbers
            return None
    if not digits or not (digits.isascii() and digits.isdigit()):
        return None
    return digits


def _uri_user(value: str | None) -> str | None:
    try:
        return parse_uri(parse_name_addr(value).uri).user
    except SipParseError:
        return None


def extract_numbers(invite: SipMessage) -> dict[str, list[str]]:
    """Candidate numbers for 'called' and 'caller', most trustworthy header first."""
    called = [_uri_user(v) for v in invite.get_all("P-Called-Party-ID")]
    called.append(_uri_user(invite.get("To")))
    try:
        called.append(parse_uri(invite.uri or "").user)
    except SipParseError:
        pass
    caller = [_uri_user(v) for v in invite.get_all("P-Asserted-Identity")]
    caller += [_uri_user(v) for v in invite.get_all("Remote-Party-ID")]
    caller.append(_uri_user(invite.get("From")))
    return {"called": [c for c in called if c], "caller": [c for c in caller if c]}


@dataclass
class Selection:
    path: Path
    source: str | None = None   # "called" / "caller" / None for the default
    number: str | None = None
    prefix: str | None = None

    def describe(self) -> str:
        if self.prefix is None:
            return "no prefix matched, using default"
        return f"{self.source} number +{self.number} matched +{self.prefix}"


class Router:
    def __init__(self, country_audio: dict[str, list[Path]], default_audio: list[Path],
                 route_by: list[str], default_country: str | None):
        self.country_audio = {normalize_prefix(k): v for k, v in country_audio.items()}
        self.default_audio = default_audio
        self.route_by = route_by
        self.default_country = normalize_prefix(default_country) if default_country else None
        self._max_len = max((len(k) for k in self.country_audio), default=0)

    def match(self, number: str) -> str | None:
        for length in range(min(len(number), self._max_len), 0, -1):
            if number[:length] in self.country_audio:
                return number[:length]
        return None

    def select(self, numbers: dict[str, list[str]]) -> Selection | None:
        for source in self.route_by:
            for raw in numbers.get(source, []):
                number = normalize_number(raw, self.default_country)
                if number is None:
                    continue
                prefix = self.match(number)
                if prefix is not None:
                    return Selection(random.choice(self.country_audio[prefix]), source, number, prefix)
                break  # first valid number of this source decides; try next source
        if self.default_audio:
            return Selection(random.choice(self.default_audio))
        return None

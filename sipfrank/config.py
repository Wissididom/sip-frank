"""Configuration loading (TOML)."""

from __future__ import annotations

import ipaddress
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .audio import is_url
from .dtmf import KEYS
from .routing import normalize_number, normalize_prefix

CODECS = ("PCMA", "PCMU")
FORWARD_MODES = ("bridge", "redirect")
CALLER_ID_MODES = ("account", "original")
ROUTE_SOURCES = ("called", "caller")


class ConfigError(Exception):
    pass


@dataclass
class RegisterConfig:
    registrar: str
    username: str
    password: str
    auth_username: str | None = None
    domain: str | None = None
    proxy: str | None = None
    expires: int = 300
    contact_user: str | None = None


@dataclass
class ForwardConfig:
    # prefix -> target: "+4952116391643" (dialled through the provider) or a full "sip:" URI
    countries: dict[str, str] = field(default_factory=dict)
    mode: str = "bridge"            # "bridge" = call the target and connect; "redirect" = 302
    account: int | None = None      # 1-based index of the [[register]] block to dial out with
    gateway: str | None = None      # host[:port] to send forwarded calls to (instead of an account)
    domain: str | None = None       # domain for the target URI (default: account domain / gateway host)
    caller_id: str = "account"      # "account" = your number, "original" = try to show the caller's
    ring_timeout: float = 45.0      # give up (and play the audio instead) after this many seconds
    max_duration: float = 3600.0    # hang up forwarded calls after this many seconds (cost limit)


@dataclass
class IvrConfig:
    enabled: bool = False
    prompt: list[str] = field(default_factory=list)              # the menu announcement
    options: dict[str, list[str]] = field(default_factory=dict)  # key -> audio sources
    timeout: float = 5.0            # seconds to wait for a key after the prompt
    repeat: int = 2                 # how often the prompt is played in total


@dataclass
class Config:
    listen: str = "0.0.0.0"
    port: int = 5060
    public_ip: str | None = None
    ipv6: bool = False              # also serve SIP/RTP over IPv6 (off by default)
    listen6: str = "::"
    public_ip6: str | None = None
    user_agent: str = "sip-frank"
    contact_user: str = "frank"
    max_calls: int = 50
    allowed_sources: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = field(default_factory=list)
    rtp_port_min: int = 10000
    rtp_port_max: int = 10999
    symmetric_rtp: bool = True
    ring_seconds: float = 1.0
    hangup_delay: float = 0.5
    route_by: list[str] = field(default_factory=lambda: ["caller"])
    default_country: str | None = "49"
    codecs: list[str] = field(default_factory=lambda: ["PCMA", "PCMU"])
    # audio sources: absolute local paths or http(s) URLs
    country_audio: dict[str, list[str]] = field(default_factory=dict)
    default_audio: list[str] = field(default_factory=list)
    refresh_interval: float = 3600.0   # re-check URL sources; 0 = only at startup
    http_timeout: float = 15.0
    max_download_mb: float = 20.0
    registrations: list[RegisterConfig] = field(default_factory=list)
    forward: ForwardConfig = field(default_factory=ForwardConfig)
    ivr: IvrConfig = field(default_factory=IvrConfig)

    def all_audio_files(self) -> set[str]:
        files = set(self.default_audio)
        for paths in self.country_audio.values():
            files.update(paths)
        if self.ivr.enabled:
            files.update(self.ivr.prompt, *self.ivr.options.values())
        return files


def load_config(path: str | Path) -> Config:
    path = Path(path)
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from None
    return parse_config(data, base_dir=path.resolve().parent)


def _get(section: dict, key: str, typ, default):
    value = section.get(key, default)
    if value is None or isinstance(value, typ):
        return value
    if typ is float and isinstance(value, int):
        return float(value)
    raise ConfigError(f"'{key}' must be of type {typ.__name__}, got {value!r}")


def _check_ip(key: str, value: str | None, version: int) -> None:
    """IPv4 keys only reject IPv6 literals (a hostname in public_ip stays allowed);
    IPv6 keys must be IPv6 addresses."""
    if value is None:
        return
    if version == 4:
        if ":" in value:
            raise ConfigError(f"{key} must be an IPv4 address, got {value!r} "
                              "(use sip.ipv6 = true with listen6 / public_ip6 for IPv6)")
        return
    try:
        ok = ipaddress.ip_address(value).version == 6
    except ValueError:
        ok = False
    if not ok:
        raise ConfigError(f"{key} must be an IPv6 address, got {value!r}")


def parse_config(data: dict, base_dir: Path) -> Config:
    cfg = Config()
    sip, rtp, call, audio = (data.get(k, {}) for k in ("sip", "rtp", "call", "audio"))

    cfg.listen = _get(sip, "listen", str, cfg.listen)
    cfg.port = _get(sip, "port", int, cfg.port)
    cfg.public_ip = _get(sip, "public_ip", str, None) or None
    cfg.ipv6 = _get(sip, "ipv6", bool, cfg.ipv6)
    cfg.listen6 = _get(sip, "listen6", str, cfg.listen6)
    cfg.public_ip6 = _get(sip, "public_ip6", str, None) or None
    _check_ip("sip.listen", cfg.listen, 4)
    _check_ip("sip.public_ip", cfg.public_ip, 4)
    _check_ip("sip.listen6", cfg.listen6, 6)
    _check_ip("sip.public_ip6", cfg.public_ip6, 6)
    cfg.user_agent = _get(sip, "user_agent", str, cfg.user_agent)
    cfg.contact_user = _get(sip, "contact_user", str, cfg.contact_user)
    cfg.max_calls = _get(sip, "max_calls", int, cfg.max_calls)
    try:
        cfg.allowed_sources = [ipaddress.ip_network(n, strict=False)
                               for n in _get(sip, "allowed_sources", list, [])]
    except ValueError as exc:
        raise ConfigError(f"allowed_sources: {exc}") from None

    cfg.rtp_port_min = _get(rtp, "port_min", int, cfg.rtp_port_min)
    cfg.rtp_port_max = _get(rtp, "port_max", int, cfg.rtp_port_max)
    cfg.symmetric_rtp = _get(rtp, "symmetric", bool, cfg.symmetric_rtp)
    if not 1024 <= cfg.rtp_port_min < cfg.rtp_port_max <= 65535:
        raise ConfigError("rtp.port_min/port_max must be 1024 <= min < max <= 65535")

    cfg.ring_seconds = _get(call, "ring_seconds", float, cfg.ring_seconds)
    cfg.hangup_delay = _get(call, "hangup_delay", float, cfg.hangup_delay)
    cfg.route_by = _get(call, "route_by", list, cfg.route_by)
    for source in cfg.route_by:
        if source not in ROUTE_SOURCES:
            raise ConfigError(f"call.route_by: unknown source {source!r} (use {ROUTE_SOURCES})")
    dc = _get(call, "default_country", str, cfg.default_country)
    cfg.default_country = normalize_prefix(dc) if dc else None
    cfg.codecs = [c.upper() for c in _get(call, "codecs", list, cfg.codecs)]
    for codec in cfg.codecs:
        if codec not in CODECS:
            raise ConfigError(f"call.codecs: unsupported codec {codec!r} (use {CODECS})")

    audio_dir = base_dir / _get(audio, "directory", str, "audio")

    cfg.refresh_interval = _get(audio, "refresh_interval", float, cfg.refresh_interval)
    cfg.http_timeout = _get(audio, "http_timeout", float, cfg.http_timeout)
    cfg.max_download_mb = _get(audio, "max_download_mb", float, cfg.max_download_mb)
    if cfg.refresh_interval < 0 or cfg.http_timeout <= 0 or cfg.max_download_mb <= 0:
        raise ConfigError("audio.refresh_interval must be >= 0, http_timeout and max_download_mb > 0")

    def source(key: str, name: str) -> str:
        if is_url(name):
            if not urlparse(name).hostname:
                raise ConfigError(f"audio {key}: invalid URL {name!r}")
            return name
        if "://" in name:
            raise ConfigError(f"audio {key}: only http:// and https:// URLs are supported, got {name!r}")
        return str((audio_dir / name).resolve())

    def files(key: str, value) -> list[str]:
        names = [value] if isinstance(value, str) else value
        if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
            raise ConfigError(f"audio {key}: expected a file name / URL or a list of them")
        return [source(key, n) for n in names]

    if "default" in audio:
        cfg.default_audio = files("default", audio["default"])
    for key, value in audio.get("countries", {}).items():
        prefix = normalize_prefix(key)
        if not prefix.isdigit():
            raise ConfigError(f"audio.countries: invalid prefix {key!r}")
        cfg.country_audio[prefix] = files(f"countries.{key}", value)
    if not cfg.default_audio and not cfg.country_audio:
        raise ConfigError("no audio configured: set audio.default and/or audio.countries")

    cfg.ivr = _parse_ivr(data.get("ivr", {}), files)

    regs = data.get("register", [])
    if isinstance(regs, dict):
        regs = [regs]
    for i, reg in enumerate(regs):
        missing = [k for k in ("registrar", "username", "password") if not reg.get(k)]
        if missing:
            raise ConfigError(f"register #{i + 1}: missing {', '.join(missing)}")
        cfg.registrations.append(RegisterConfig(
            registrar=reg["registrar"], username=str(reg["username"]), password=str(reg["password"]),
            auth_username=reg.get("auth_username") or None, domain=reg.get("domain") or None,
            proxy=reg.get("proxy") or None, expires=int(reg.get("expires", 300)),
            contact_user=reg.get("contact_user") or None))
    cfg.forward = _parse_forward(data.get("forward", {}), cfg)
    return cfg


def _parse_ivr(section: dict, files: Callable[[str, object], list[str]]) -> IvrConfig:
    ivr = IvrConfig()
    ivr.enabled = _get(section, "enabled", bool, ivr.enabled)
    ivr.timeout = _get(section, "timeout", float, ivr.timeout)
    ivr.repeat = _get(section, "repeat", int, ivr.repeat)
    if not 0 < ivr.timeout <= 60 or not 1 <= ivr.repeat <= 10:
        raise ConfigError("ivr.timeout must be > 0 and <= 60, ivr.repeat 1 to 10")
    if "prompt" in section:
        ivr.prompt = files("ivr.prompt", section["prompt"])
    for key, value in _get(section, "options", dict, {}).items():
        if len(key) != 1 or key not in KEYS:
            raise ConfigError(f"ivr.options: invalid key {key!r} (use one of 0-9, *, #)")
        ivr.options[key] = files(f"ivr.options.{key}", value)
    if ivr.enabled and not (ivr.prompt and ivr.options):
        raise ConfigError("ivr.enabled needs ivr.prompt and at least one entry in ivr.options")
    return ivr


def _parse_forward(section: dict, cfg: Config) -> ForwardConfig:
    fwd = ForwardConfig()
    fwd.mode = _get(section, "mode", str, fwd.mode)
    if fwd.mode not in FORWARD_MODES:
        raise ConfigError(f"forward.mode must be one of {FORWARD_MODES}, got {fwd.mode!r}")
    fwd.caller_id = _get(section, "caller_id", str, fwd.caller_id)
    if fwd.caller_id not in CALLER_ID_MODES:
        raise ConfigError(f"forward.caller_id must be one of {CALLER_ID_MODES}, got {fwd.caller_id!r}")
    fwd.account = _get(section, "account", int, None)
    fwd.gateway = _get(section, "gateway", str, None) or None
    fwd.domain = _get(section, "domain", str, None) or None
    fwd.ring_timeout = _get(section, "ring_timeout", float, fwd.ring_timeout)
    fwd.max_duration = _get(section, "max_duration", float, fwd.max_duration)
    if fwd.ring_timeout <= 0 or fwd.max_duration <= 0:
        raise ConfigError("forward.ring_timeout and forward.max_duration must be > 0")

    for key, value in section.get("countries", {}).items():
        prefix = normalize_prefix(key)
        if not prefix.isdigit():
            raise ConfigError(f"forward.countries: invalid prefix {key!r}")
        if not isinstance(value, str):
            raise ConfigError(f"forward.countries.{key}: expected a phone number or sip: URI")
        if value.lower().startswith(("sip:", "sips:")):
            target = value
        else:
            number = normalize_number(value, cfg.default_country)
            if number is None:
                raise ConfigError(f"forward.countries.{key}: invalid phone number {value!r}")
            target = "+" + number
        fwd.countries[prefix] = target

    if fwd.account is not None and not 1 <= fwd.account <= len(cfg.registrations):
        raise ConfigError(f"forward.account = {fwd.account}, but there are "
                          f"{len(cfg.registrations)} [[register]] block(s)")
    if fwd.mode == "bridge" and fwd.countries and fwd.gateway is None and not cfg.registrations:
        needs_route = [t for t in fwd.countries.values() if not t.lower().startswith(("sip:", "sips:"))]
        if needs_route:
            raise ConfigError("forwarding to phone numbers needs a [[register]] account or "
                              "forward.gateway to dial out through")
    return fwd

"""Configuration loading (TOML)."""

from __future__ import annotations

import ipaddress
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .audio import is_url
from .routing import normalize_prefix

CODECS = ("PCMA", "PCMU")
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
class Config:
    listen: str = "0.0.0.0"
    port: int = 5060
    public_ip: str | None = None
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

    def all_audio_files(self) -> set[str]:
        files = set(self.default_audio)
        for paths in self.country_audio.values():
            files.update(paths)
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


def parse_config(data: dict, base_dir: Path) -> Config:
    cfg = Config()
    sip, rtp, call, audio = (data.get(k, {}) for k in ("sip", "rtp", "call", "audio"))

    cfg.listen = _get(sip, "listen", str, cfg.listen)
    cfg.port = _get(sip, "port", int, cfg.port)
    cfg.public_ip = _get(sip, "public_ip", str, None) or None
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
    return cfg

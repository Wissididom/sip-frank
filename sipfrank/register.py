"""Optional registration at a SIP provider / trunk so it routes calls to us."""

from __future__ import annotations

import asyncio
import logging
import random
import socket
from contextlib import suppress
from typing import TYPE_CHECKING

from .config import RegisterConfig
from .sipmsg import ALLOW, SipMessage, SipParseError, new_call_id, new_tag, parse_name_addr, parse_uri

if TYPE_CHECKING:
    from .server import Server

log = logging.getLogger("sipfrank")

KEEPALIVE_INTERVAL = 25  # seconds; keeps NAT bindings towards the provider open
RETRY_INTERVAL = 30


def split_hostport(text: str, default_port: int = 5060) -> tuple[str, int]:
    text = text.strip().removeprefix("sip:")
    if text.startswith("["):
        host, _, rest = text[1:].partition("]")
        return host, int(rest[1:]) if rest.startswith(":") else default_port
    host, _, port = text.partition(":")
    return host, int(port) if port else default_port


class Registration:
    def __init__(self, server: Server, cfg: RegisterConfig):
        self.server = server
        self.cfg = cfg
        self.domain = cfg.domain or split_hostport(cfg.registrar)[0]
        self.aor = f"sip:{cfg.username}@{self.domain}"
        self.call_id = new_call_id(self.domain)
        self.from_tag = new_tag()
        self.cseq = random.randint(1, 10_000)
        self.addr: tuple[str, int] | None = None
        self.registered = False
        self.realm: str | None = None
        self._tasks: list[asyncio.Task] = []

    @property
    def credentials(self) -> tuple[str, str]:
        return self.cfg.auth_username or self.cfg.username, self.cfg.password

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._run()), asyncio.create_task(self._keepalive())]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self.registered:
            with suppress(Exception):
                await asyncio.wait_for(self._register(0), 3)
                log.info("unregistered %s", self.aor)

    async def _resolve(self) -> tuple[str, int]:
        host, port = split_hostport(self.cfg.proxy or self.cfg.registrar)
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=socket.AF_INET, type=socket.SOCK_DGRAM)
        return infos[0][4][0], infos[0][4][1]

    async def _run(self) -> None:
        while True:
            granted = None
            try:
                self.addr = await self._resolve()
                granted = await self._register(self.cfg.expires)
            except OSError as exc:
                log.warning("registration of %s failed: %s", self.aor, exc)
            except Exception:
                log.exception("registration of %s failed", self.aor)
            if granted:
                if not self.registered:
                    log.info("registered %s at %s:%d (expires %ds)", self.aor, *self.addr, granted)
                self.registered = True
                delay = max(10, granted * 0.8)
            else:
                if self.registered:
                    log.warning("lost registration of %s", self.aor)
                self.registered = False
                delay = RETRY_INTERVAL
            await asyncio.sleep(delay)

    async def _keepalive(self) -> None:
        while True:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            if self.addr:
                self.server.send_bytes(b"\r\n\r\n", self.addr, trace=False)

    def _contact(self) -> str:
        user = self.cfg.contact_user or self.cfg.username
        return f"<sip:{user}@{self.server.ip}:{self.server.port};transport=udp>"

    async def _register(self, expires: int) -> int | None:
        def build(auth: tuple[str, str] | None) -> SipMessage:
            self.cseq += 1
            req = SipMessage(method="REGISTER", uri=f"sip:{self.domain}")
            req.add("Via", self.server.via())
            req.add("Max-Forwards", "70")
            req.add("From", f"<{self.aor}>;tag={self.from_tag}")
            req.add("To", f"<{self.aor}>")
            req.add("Call-ID", self.call_id)
            req.add("CSeq", f"{self.cseq} REGISTER")
            req.add("Contact", self._contact())
            req.add("Expires", str(expires))
            req.add("Allow", ALLOW)
            req.add("User-Agent", self.server.cfg.user_agent)
            if auth:
                req.add(*auth)
            return req

        def creds(realm: str) -> tuple[str, str]:
            self.realm = realm
            return self.credentials

        resp = await self.server.request_with_auth(build, self.addr, creds)
        if resp is None:
            log.warning("registration of %s: no response from %s:%d", self.aor, *self.addr)
            return None
        if not 200 <= resp.status < 300:
            log.warning("registration of %s rejected: %d %s", self.aor, resp.status, resp.reason)
            return None
        if expires == 0:
            return 0
        return self._granted_expires(resp) or expires

    def _granted_expires(self, resp: SipMessage) -> int | None:
        for contact in resp.get_all("Contact"):
            try:
                na = parse_name_addr(contact)
                uri = parse_uri(na.uri)
            except SipParseError:
                continue
            value = na.params.get("expires")
            if value and value.isdigit() and uri.host == self.server.ip and \
                    (uri.port or 5060) == self.server.port:
                return int(value)
        value = (resp.get("Expires") or "").strip()
        return int(value) if value.isdigit() else None

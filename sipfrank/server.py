"""SIP UDP endpoint: transaction handling and request dispatch."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from typing import Callable

from .audio import RETRY_INTERVAL, AudioLibrary
from .call import Call
from .forward import OutboundCall
from .config import Config
from .digest import build_authorization, parse_challenge
from .net import detect_local_ip, is_ipv6, udp_socket, uri_host
from .register import Registration, split_hostport
from .routing import Router
from .sipmsg import (ALLOW, T1, T2, TIMER_B, SipMessage, SipParseError, new_branch, new_tag,
                     parse_message, parse_uri, set_via_received, via_branch)

log = logging.getLogger("sipfrank")
trace_log = logging.getLogger("sipfrank.trace")

Builder = Callable[[tuple[str, str] | None], SipMessage]


class _SipProtocol(asyncio.DatagramProtocol):
    def __init__(self, server: Server):
        self.server = server

    def datagram_received(self, data: bytes, addr) -> None:
        self.server.datagram_received(data, (addr[0], addr[1]))

    def error_received(self, exc) -> None:
        log.debug("SIP socket error: %s", exc)


class Server:
    def __init__(self, config: Config, router: Router, library: AudioLibrary):
        self.cfg = config
        self.router = router
        self.library = library
        self.transport: asyncio.DatagramTransport | None = None
        self.transport6: asyncio.DatagramTransport | None = None   # only with sip.ipv6
        self.ip = config.public_ip or ""
        self.ip6: str | None = None
        self.port = config.port
        self.calls: dict[str, Call] = {}
        self.client_transactions: dict[str, asyncio.Future] = {}
        self.invite_clients: dict[str, OutboundCall] = {}   # our INVITEs (forwarding), by branch
        self.rejected: dict[str, tuple[bytes, float]] = {}
        self.registrations = [Registration(self, r) for r in config.registrations]
        self._refresh_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(
            lambda: _SipProtocol(self), sock=udp_socket(self.cfg.listen or "0.0.0.0", self.cfg.port))
        self.port = self.transport.get_extra_info("sockname")[1]
        self.ip = self.cfg.public_ip or detect_local_ip(self.cfg.listen) or "127.0.0.1"
        log.info("listening on %s:%d/udp, advertising %s:%d", self.cfg.listen, self.port, self.ip, self.port)
        if self.cfg.ipv6:
            await self._start_ipv6()
        for reg in self.registrations:
            reg.start()
        lib = self.library
        if lib.url_sources and self.cfg.refresh_interval > 0:
            log.info("checking %d audio URL(s) for updates every %gs",
                     len(lib.url_sources), self.cfg.refresh_interval)
        if lib.unavailable:
            log.warning("%d audio URL(s) unavailable, retrying every %gs: %s",
                        len(lib.unavailable), RETRY_INTERVAL, ", ".join(lib.unavailable))
        if lib.unavailable or (lib.url_sources and self.cfg.refresh_interval > 0):
            self._refresh_task = asyncio.create_task(lib.maintain(self.cfg.refresh_interval))

    async def _start_ipv6(self) -> None:
        listen6 = self.cfg.listen6
        try:
            sock = udp_socket(listen6, self.port)   # same port as IPv4
        except OSError as exc:
            raise OSError(f"cannot open IPv6 SIP socket on [{listen6}]:{self.port}: {exc} "
                          "(set sip.ipv6 = false if this host has no IPv6)") from None
        self.transport6, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _SipProtocol(self), sock=sock)
        self.ip6 = self.cfg.public_ip6 or detect_local_ip(listen6, ipv6=True)
        if self.ip6 is None:
            self.ip6 = "::1"
            log.warning("no IPv6 route found: advertising ::1, set sip.public_ip6 to your IPv6 address")
        log.info("listening on [%s]:%d/udp, advertising [%s]:%d", listen6, self.port, self.ip6, self.port)

    async def stop(self) -> None:
        if self._refresh_task is not None:
            self._refresh_task.cancel()
        tasks = [asyncio.create_task(c.shutdown()) for c in self.calls.values() if c.active]
        tasks += [asyncio.create_task(r.stop()) for r in self.registrations]
        if tasks:
            await asyncio.wait(tasks, timeout=5)
        for transport in (self.transport, self.transport6):
            if transport:
                transport.close()

    @property
    def active_calls(self) -> int:
        return sum(1 for c in self.calls.values() if c.active)

    def forget_call(self, call: Call) -> None:
        if self.calls.get(call.call_id) is call:
            del self.calls[call.call_id]

    # ------------------------------------------------------------------ sending
    def local_ip(self, peer: str) -> str:
        """Our address as seen by `peer`: the IPv6 one for IPv6 peers, else the IPv4 one."""
        return self.ip6 if self.ip6 and is_ipv6(peer) else self.ip

    def rtp_listen(self, peer: str) -> str:
        """Where to bind the RTP socket for media exchanged with `peer`."""
        return self.cfg.listen6 if self.ip6 and is_ipv6(peer) else (self.cfg.listen or "0.0.0.0")

    def via(self, peer: str) -> str:
        return f"SIP/2.0/UDP {uri_host(self.local_ip(peer))}:{self.port};branch={new_branch()};rport"

    def contact(self, peer: str) -> str:
        return f"<sip:{self.cfg.contact_user}@{uri_host(self.local_ip(peer))}:{self.port}>"

    async def resolve(self, host: str, port: int) -> tuple[str, int]:
        """Look up a SIP host; IPv6 addresses are only used when sip.ipv6 is enabled
        (then the system's address preference decides, usually IPv6 first)."""
        family = socket.AF_UNSPEC if self.ip6 else socket.AF_INET
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=family, type=socket.SOCK_DGRAM)
        if not infos:
            raise OSError(f"cannot resolve {host}")
        return infos[0][4][0], infos[0][4][1]

    def send_bytes(self, data: bytes, addr: tuple[str, int], trace: bool = True) -> None:
        if trace and trace_log.isEnabledFor(logging.DEBUG):
            trace_log.debug(">>> to %s:%d\n%s", *addr, data.decode(errors="replace"))
        transport = self.transport6 if is_ipv6(addr[0]) else self.transport
        if transport is not None:
            transport.sendto(data, addr)
        else:
            log.debug("not sending to %s:%d: IPv6 is disabled (sip.ipv6)", *addr)

    def send(self, msg: SipMessage, addr: tuple[str, int]) -> None:
        self.send_bytes(msg.to_bytes(), addr)

    def make_response(self, req: SipMessage, addr: tuple[str, int], status: int, reason: str, *,
                      to_tag: str | None = None, body: bytes = b"", headers=()) -> SipMessage:
        resp = SipMessage(status=status, reason=reason)
        for i, via in enumerate(req.get_all("Via")):
            resp.add("Via", set_via_received(via, *addr) if i == 0 else via)
        resp.add("From", req.get("From", ""))
        to = req.get("To", "")
        if to_tag and req.to_tag is None:
            to += f";tag={to_tag}"
        resp.add("To", to)
        resp.add("Call-ID", req.call_id)
        resp.add("CSeq", req.get("CSeq", ""))
        if req.method == "INVITE" and 100 < status < 300:
            for rr in req.get_all("Record-Route"):
                resp.add("Record-Route", rr)
        resp.add("Server", self.cfg.user_agent)
        for name, value in headers:
            resp.add(name, value)
        if body:
            resp.add("Content-Type", "application/sdp")
            resp.body = body
        return resp

    def reply(self, req: SipMessage, addr, status: int, reason: str, *, to_tag: str | None = None,
              body: bytes = b"", headers=()) -> bytes:
        resp = self.make_response(req, addr, status, reason, to_tag=to_tag or new_tag(),
                                  body=body, headers=headers)
        data = resp.to_bytes()
        self.send_bytes(data, addr)
        return data

    # ------------------------------------------------------------------ client transactions
    async def request(self, msg: SipMessage, addr: tuple[str, int]) -> SipMessage | None:
        """Send a non-INVITE request with UDP retransmissions; return the final response."""
        loop = asyncio.get_running_loop()
        branch = via_branch(msg.get("Via"))
        future: asyncio.Future = loop.create_future()
        self.client_transactions[branch] = future
        data = msg.to_bytes()
        deadline = loop.time() + TIMER_B
        interval = T1
        try:
            while True:
                self.send_bytes(data, addr)
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return None
                try:
                    return await asyncio.wait_for(asyncio.shield(future), min(interval, remaining))
                except TimeoutError:
                    interval = min(interval * 2, T2)
        finally:
            self.client_transactions.pop(branch, None)

    async def request_with_auth(self, build: Builder, addr: tuple[str, int],
                                creds: Callable[[str], tuple[str, str] | None] | None = None,
                                ) -> SipMessage | None:
        """Send a request, answering up to two digest challenges (401/407)."""
        auth = None
        for attempt in range(3):
            req = build(auth)
            resp = await self.request(req, addr)
            if resp is None or resp.status not in (401, 407) or attempt == 2:
                return resp
            header = "WWW-Authenticate" if resp.status == 401 else "Proxy-Authenticate"
            challenge = parse_challenge(resp.get(header))
            if challenge is None:
                return resp
            if auth is not None and challenge.get("stale", "").lower() != "true":
                return resp  # our credentials were rejected
            realm = challenge.get("realm", "")
            credentials = creds(realm) if creds else self.find_credentials(realm)
            if credentials is None:
                return resp
            try:
                value = build_authorization(challenge, req.method, req.uri, *credentials)
            except ValueError as exc:
                log.warning("cannot authenticate %s: %s", req.method, exc)
                return resp
            auth = ("Authorization" if resp.status == 401 else "Proxy-Authorization", value)
        return None

    async def retransmit(self, data: bytes, addr, until: asyncio.Event) -> None:
        """Resend a final INVITE response until it is ACKed (RFC 3261 timer G/H)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TIMER_B
        interval = T1
        while not until.is_set():
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(until.wait(), min(interval, remaining))
                return
            except TimeoutError:
                pass
            if loop.time() < deadline:
                self.send_bytes(data, addr)
            interval = min(interval * 2, T2)

    async def dial_out_route(self, target: str) -> tuple[str, tuple[str, int], tuple[str, str] | None, str]:
        """Where to send a forwarded call: (request URI, address, credentials, From URI).

        Phone numbers go through forward.gateway or the [[register]] account;
        sip: URIs are called directly.
        """
        fwd = self.cfg.forward
        reg = None
        if fwd.account is not None:
            reg = self.registrations[fwd.account - 1]
        elif fwd.gateway is None and self.registrations:
            reg = self.registrations[0]
        creds = reg.credentials if reg else None
        from_uri = reg.aor if reg else f"sip:{self.cfg.contact_user}@{uri_host(self.ip)}"

        if target.lower().startswith(("sip:", "sips:")):
            uri = parse_uri(target)
            host, port, ruri = uri.host, uri.port or 5060, target
        else:
            if fwd.gateway is not None:
                host, port = split_hostport(fwd.gateway)
                domain = fwd.domain or uri_host(host)
            elif reg is not None:
                host, port = split_hostport(reg.cfg.proxy or reg.cfg.registrar)
                domain = fwd.domain or reg.domain
            else:
                raise OSError("no [[register]] account or forward.gateway to dial out through")
            ruri = f"sip:{target}@{domain}"
        return ruri, await self.resolve(host, port), creds, from_uri

    def find_credentials(self, realm: str) -> tuple[str, str] | None:
        if not self.registrations:
            return None
        for reg in self.registrations:
            if reg.realm == realm:
                return reg.credentials
        return self.registrations[0].credentials

    # ------------------------------------------------------------------ receiving
    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if not data.strip(b"\r\n\t \x00"):
            return  # keep-alive
        try:
            msg = parse_message(data)
        except (SipParseError, ValueError) as exc:
            log.debug("dropping unparsable datagram from %s:%d: %s", *addr, exc)
            return
        if trace_log.isEnabledFor(logging.DEBUG):
            trace_log.debug("<<< from %s:%d\n%s", *addr, data.decode(errors="replace"))
        try:
            if msg.is_request:
                self._on_request(msg, addr)
            else:
                self._on_response(msg, addr)
        except SipParseError as exc:
            log.debug("bad SIP message from %s:%d: %s", *addr, exc)
        except Exception:
            log.exception("error while handling SIP message from %s:%d", *addr)

    def _on_response(self, msg: SipMessage, addr) -> None:
        branch = via_branch(msg.get("Via")) or ""
        leg = self.invite_clients.get(branch)
        if leg is not None:
            leg.on_response(msg, addr)
            return
        future = self.client_transactions.get(branch)
        if future is not None and not future.done() and msg.status >= 200:
            future.set_result(msg)

    def _on_request(self, msg: SipMessage, addr: tuple[str, int]) -> None:
        if not all(msg.get(h) for h in ("Via", "From", "To", "Call-ID", "CSeq")):
            log.debug("dropping request without mandatory headers from %s:%d", *addr)
            return
        method = msg.method
        if msg.cseq[1] != method:  # msg.cseq raises SipParseError if malformed
            self.reply(msg, addr, 400, "Bad Request (CSeq method mismatch)")
            return
        call = self.calls.get(msg.call_id)

        if method == "INVITE":
            self._on_invite(msg, addr, call)
        elif method == "ACK":
            if call is not None:
                call.on_ack(msg)
        elif method == "CANCEL":
            if call is not None:
                call.on_cancel(msg, addr)
            else:
                self.reply(msg, addr, 481, "Call/Transaction Does Not Exist")
        elif method == "BYE":
            if call is not None:
                call.on_bye(msg, addr)
            else:
                self.reply(msg, addr, 481, "Call/Transaction Does Not Exist")
        elif method == "OPTIONS":
            self.reply(msg, addr, 200, "OK", headers=[("Allow", ALLOW), ("Accept", "application/sdp")])
        elif method == "UPDATE" and call is not None:
            call.on_update(msg, addr)
        elif method == "INFO" and call is not None:
            self.reply(msg, addr, 200, "OK", to_tag=call.local_tag)
        elif method in ("UPDATE", "INFO"):
            self.reply(msg, addr, 481, "Call/Transaction Does Not Exist")
        else:
            self.reply(msg, addr, 405, "Method Not Allowed", headers=[("Allow", ALLOW)])

    def _on_invite(self, msg: SipMessage, addr: tuple[str, int], call: Call | None) -> None:
        to_tag = msg.to_tag
        if call is not None:
            if to_tag and to_tag == call.local_tag:
                call.on_reinvite(msg, addr)
            elif not to_tag:
                call.on_invite_retransmission(msg)
            else:
                self.reply(msg, addr, 481, "Call/Transaction Does Not Exist")
            return
        if to_tag:
            self.reply(msg, addr, 481, "Call/Transaction Does Not Exist")
            return

        now = asyncio.get_running_loop().time()
        cached = self.rejected.get(msg.call_id)
        if cached and cached[1] > now:
            self.send_bytes(cached[0], addr)
            return

        if not self._source_allowed(addr[0]):
            log.warning("rejecting INVITE from non-allowed source %s:%d", *addr)
            self._reject(msg, addr, 403, "Forbidden", now)
        elif self.active_calls >= self.cfg.max_calls:
            log.warning("rejecting INVITE from %s:%d: max_calls (%d) reached", *addr, self.cfg.max_calls)
            self._reject(msg, addr, 486, "Busy Here", now)
        else:
            call = Call(self, msg, addr)
            self.calls[call.call_id] = call
            call.start()

    def _reject(self, msg: SipMessage, addr, status: int, reason: str, now: float) -> None:
        self.rejected = {k: v for k, v in self.rejected.items() if v[1] > now}
        self.rejected[msg.call_id] = (self.reply(msg, addr, status, reason), now + TIMER_B)

    def _source_allowed(self, ip: str) -> bool:
        if not self.cfg.allowed_sources:
            return True
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(addr in net for net in self.cfg.allowed_sources)

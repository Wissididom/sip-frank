"""Outgoing call leg used to forward (bridge) a call to another number."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import TYPE_CHECKING, Callable

from .digest import build_authorization, parse_challenge
from .sipmsg import (ALLOW, T1, T2, TIMER_B, SipMessage, SipParseError, new_call_id, new_tag,
                     parse_name_addr, via_branch)

if TYPE_CHECKING:
    from .server import Server

log = logging.getLogger("sipfrank")


class OutboundCall:
    """A UAC INVITE dialog towards the forward target (through the provider / gateway).

    Registered in server.calls (by Call-ID) for in-dialog requests from the far end and in
    server.invite_clients (by Via branch) for responses to our INVITE.
    """

    def __init__(self, server: Server, *, ruri: str, from_uri: str, sdp: bytes,
                 addr: tuple[str, int], creds: tuple[str, str] | None, log_id: str,
                 extra_headers=(), display: str = ""):
        self.server = server
        self.ruri = ruri
        self.addr = addr
        self.creds = creds
        self.sdp = sdp
        self.log_id = log_id
        self.extra_headers = list(extra_headers)
        self.local_tag = new_tag()
        self.from_hdr = (f'"{display}" ' if display else "") + f"<{from_uri}>;tag={self.local_tag}"
        self.to_hdr = f"<{ruri}>"
        self.call_id = new_call_id(server.ip)
        self.cseq = 0
        self.active = False                      # never counts towards max_calls

        self.invites: dict[int, SipMessage] = {}  # cseq -> INVITE (for ACKing retransmitted errors)
        self.final: asyncio.Future | None = None
        self.got_response = asyncio.Event()
        self.ringing = False                      # a provisional response arrived (CANCEL allowed)
        self.cancel_answered = asyncio.Event()
        self.on_provisional: Callable[[SipMessage], None] | None = None

        self.established = False
        self.remote_party: str | None = None      # To header (with tag) of the 2xx
        self.remote_target = ruri
        self.route_set: list[str] = []
        self.ack_bytes: bytes | None = None
        self.hangup = asyncio.Event()
        self.remote_hungup = False
        self.bye_sent = False
        self.dialog_responses: dict[int, tuple[bytes, asyncio.Event]] = {}
        self._background: set[asyncio.Task] = set()
        self._branches: list[str] = []
        server.calls[self.call_id] = self

    # ------------------------------------------------------------------ INVITE transaction
    def _build_invite(self, auth: tuple[str, str] | None) -> SipMessage:
        self.cseq += 1
        req = SipMessage(method="INVITE", uri=self.ruri)
        via = self.server.via(self.addr[0])
        req.add("Via", via)
        req.add("Max-Forwards", "70")
        req.add("From", self.from_hdr)
        req.add("To", self.to_hdr)
        req.add("Call-ID", self.call_id)
        req.add("CSeq", f"{self.cseq} INVITE")
        req.add("Contact", self.server.contact(self.addr[0]))
        req.add("Allow", ALLOW)
        req.add("User-Agent", self.server.cfg.user_agent)
        for name, value in self.extra_headers:
            req.add(name, value)
        if auth:
            req.add(*auth)
        req.add("Content-Type", "application/sdp")
        req.body = self.sdp
        branch = via_branch(via)
        self._branches.append(branch)
        self.server.invite_clients[branch] = self
        self.invites[self.cseq] = req
        return req

    async def invite(self, ring_timeout: float) -> SipMessage | None:
        """Call the target. Returns the final response, or None on timeout / no answer."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ring_timeout
        auth = None
        for attempt in range(3):
            resp = await self._invite_once(auth, deadline)
            if resp is None or resp.status not in (401, 407) or attempt == 2 or self.creds is None:
                return resp
            header = "WWW-Authenticate" if resp.status == 401 else "Proxy-Authenticate"
            challenge = parse_challenge(resp.get(header))
            if challenge is None or (auth is not None and challenge.get("stale", "").lower() != "true"):
                return resp
            try:
                value = build_authorization(challenge, "INVITE", self.ruri, *self.creds)
            except ValueError as exc:
                log.warning("[%s] cannot authenticate forward: %s", self.log_id, exc)
                return resp
            auth = ("Authorization" if resp.status == 401 else "Proxy-Authorization", value)
        return None

    async def _invite_once(self, auth, deadline: float) -> SipMessage | None:
        loop = asyncio.get_running_loop()
        self.final = loop.create_future()
        self.got_response.clear()
        self.ringing = False
        data = self._build_invite(auth).to_bytes()
        retransmit = asyncio.create_task(self._retransmit_invite(data, self.final))
        try:
            return await asyncio.wait_for(asyncio.shield(self.final), max(0.0, deadline - loop.time()))
        except TimeoutError:
            log.info("[%s] forward target did not answer in time", self.log_id)
            await self.stop_ringing()
            return None
        finally:
            retransmit.cancel()

    async def _retransmit_invite(self, data: bytes, final: asyncio.Future) -> None:
        """RFC 3261 timer A/B: resend until any response; give up after 32 s of silence."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TIMER_B
        interval = T1
        self.server.send_bytes(data, self.addr)
        while loop.time() < deadline and not final.done():
            with suppress(TimeoutError):
                await asyncio.wait_for(self.got_response.wait(), min(interval, deadline - loop.time()))
                return
            if not final.done():
                self.server.send_bytes(data, self.addr)
            interval *= 2
        if not final.done():
            log.warning("[%s] no response to forward INVITE", self.log_id)
            final.set_result(None)

    def on_response(self, msg: SipMessage, addr) -> None:
        num, method = msg.cseq
        if method == "CANCEL":
            if msg.status >= 200:
                self.cancel_answered.set()
            return
        if method != "INVITE" or num not in self.invites:
            return
        current = num == self.cseq and self.final is not None
        if current:
            self.got_response.set()

        if msg.status < 200:
            if current and not self.final.done():
                self.ringing = True
                if msg.status > 100 and self.on_provisional is not None:
                    self.on_provisional(msg)
            return

        if msg.status < 300:
            if self.ack_bytes is not None:        # retransmitted 2xx: our ACK got lost
                self.server.send_bytes(self.ack_bytes, self.addr)
                return
            self.remote_party = msg.get("To")
            try:
                self.remote_target = parse_name_addr(msg.get("Contact")).uri
            except SipParseError:
                pass
            self.route_set = list(reversed(msg.get_all("Record-Route")))
            self.established = True
            self.ack_bytes = self._build_ack_2xx(num).to_bytes()
            self.server.send_bytes(self.ack_bytes, self.addr)
            if current and not self.final.done():
                self.final.set_result(msg)
            return

        # non-2xx final: ACK within the INVITE transaction (same branch)
        self.server.send_bytes(self._build_ack_error(self.invites[num], msg).to_bytes(), self.addr)
        if current and not self.final.done():
            self.final.set_result(msg)

    def _build_ack_2xx(self, num: int) -> SipMessage:
        ack = SipMessage(method="ACK", uri=self.remote_target)
        ack.add("Via", self.server.via(self.addr[0]))
        ack.add("Max-Forwards", "70")
        for route in self.route_set:
            ack.add("Route", route)
        ack.add("From", self.from_hdr)
        ack.add("To", self.remote_party)
        ack.add("Call-ID", self.call_id)
        ack.add("CSeq", f"{num} ACK")
        return ack

    def _build_ack_error(self, invite: SipMessage, resp: SipMessage) -> SipMessage:
        ack = SipMessage(method="ACK", uri=invite.uri)
        ack.add("Via", invite.get("Via"))
        ack.add("Max-Forwards", "70")
        ack.add("From", self.from_hdr)
        ack.add("To", resp.get("To"))
        ack.add("Call-ID", self.call_id)
        ack.add("CSeq", f"{invite.cseq[0]} ACK")
        return ack

    async def _send_cancel(self) -> None:
        invite = self.invites[self.cseq]
        cancel = SipMessage(method="CANCEL", uri=invite.uri)
        cancel.add("Via", invite.get("Via"))
        cancel.add("Max-Forwards", "70")
        cancel.add("From", self.from_hdr)
        cancel.add("To", self.to_hdr)
        cancel.add("Call-ID", self.call_id)
        cancel.add("CSeq", f"{self.cseq} CANCEL")
        data = cancel.to_bytes()
        self.cancel_answered.clear()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TIMER_B
        interval = T1
        while loop.time() < deadline and not self.cancel_answered.is_set() and not self.final.done():
            self.server.send_bytes(data, self.addr)
            with suppress(TimeoutError):
                await asyncio.wait_for(self.cancel_answered.wait(), interval)
            interval = min(interval * 2, T2)

    async def stop_ringing(self) -> None:
        """Abandon an unanswered INVITE (CANCEL); hang up if it was answered after all."""
        if self.final is None:
            return
        if not self.final.done():
            if not self.ringing:  # CANCEL is only allowed once a provisional response arrived
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.got_response.wait(), TIMER_B)
            if not self.final.done() and self.ringing:
                await self._send_cancel()
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(self.final), TIMER_B)
        if self.established:
            await self.bye()

    async def terminate(self) -> None:
        """End this leg in whatever state it is in."""
        if self.established:
            await self.bye()
        else:
            await self.stop_ringing()

    # ------------------------------------------------------------------ established dialog
    async def bye(self) -> None:
        if self.bye_sent or self.remote_hungup or not self.established:
            return
        self.bye_sent = True

        def build(auth):
            self.cseq += 1
            req = SipMessage(method="BYE", uri=self.remote_target)
            req.add("Via", self.server.via(self.addr[0]))
            req.add("Max-Forwards", "70")
            for route in self.route_set:
                req.add("Route", route)
            req.add("From", self.from_hdr)
            req.add("To", self.remote_party)
            req.add("Call-ID", self.call_id)
            req.add("CSeq", f"{self.cseq} BYE")
            req.add("User-Agent", self.server.cfg.user_agent)
            if auth:
                req.add(*auth)
            return req

        creds = (lambda realm: self.creds) if self.creds else None
        resp = await self.server.request_with_auth(build, self.addr, creds)
        if resp is None or resp.status >= 300:
            log.warning("[%s] BYE to forward target: %s", self.log_id,
                        "no response" if resp is None else f"{resp.status} {resp.reason}")

    def on_bye(self, msg: SipMessage, addr) -> None:
        self.server.send(self.server.make_response(msg, addr, 200, "OK"), addr)
        if not self.remote_hungup:
            self.remote_hungup = True
            self.hangup.set()

    def on_reinvite(self, msg: SipMessage, addr) -> None:
        """Session refreshes etc. from the far end: keep the media as it is."""
        cseq = msg.cseq[0]
        if cseq in self.dialog_responses:
            self.server.send_bytes(self.dialog_responses[cseq][0], addr)
            return
        if self.remote_hungup or self.bye_sent:
            self.server.reply(msg, addr, 481, "Call/Transaction Does Not Exist")
            return
        resp = self.server.make_response(msg, addr, 200, "OK", body=self.sdp,
                                         headers=[("Contact", self.server.contact(self.addr[0])),
                                                  ("Allow", ALLOW)])
        data = resp.to_bytes()
        self.server.send_bytes(data, addr)
        acked = asyncio.Event()
        self.dialog_responses[cseq] = (data, acked)
        task = asyncio.create_task(self.server.retransmit(data, addr, acked))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def on_ack(self, msg: SipMessage) -> None:
        entry = self.dialog_responses.get(msg.cseq[0])
        if entry:
            entry[1].set()

    def on_update(self, msg: SipMessage, addr) -> None:
        self.server.reply(msg, addr, 200, "OK", body=self.sdp if msg.body else b"",
                          headers=[("Contact", self.server.contact(self.addr[0]))])

    def on_cancel(self, msg: SipMessage, addr) -> None:
        self.server.reply(msg, addr, 481, "Call/Transaction Does Not Exist")

    def on_invite_retransmission(self, msg: SipMessage) -> None:
        pass

    def close(self) -> None:
        """Forget this leg once late retransmissions can no longer arrive."""
        def forget():
            for branch in self._branches:
                if self.server.invite_clients.get(branch) is self:
                    del self.server.invite_clients[branch]
            self.server.forget_call(self)
        asyncio.get_running_loop().call_later(2 * TIMER_B, forget)

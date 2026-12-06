"""One inbound call: answer, play the clip, hang up."""

from __future__ import annotations

import asyncio
import logging
import random
from contextlib import suppress
from typing import TYPE_CHECKING

from . import g711
from .audio import source_name
from .routing import extract_numbers
from .rtp import RtpSession
from .sdp import NAME_TO_PT, build_sdp, choose_codec, parse_sdp
from .sipmsg import (ALLOW, T1, T2, TIMER_B, SipMessage, SipParseError, new_tag,
                     parse_name_addr, parse_uri)

if TYPE_CHECKING:
    from .server import Server

log = logging.getLogger("sipfrank")


class Call:
    def __init__(self, server: Server, invite: SipMessage, addr: tuple[str, int]):
        self.server = server
        self.cfg = server.cfg
        self.invite = invite
        self.addr = addr
        self.call_id = invite.call_id
        self.log_id = self.call_id[:8]
        self.invite_cseq = invite.cseq[0]
        self.local_tag = new_tag()
        self.local_cseq = random.randint(1, 10_000)
        self.route_set = invite.get_all("Record-Route")
        try:
            self.remote_target = parse_name_addr(invite.get("Contact") or invite.get("From")).uri
        except SipParseError:
            self.remote_target = invite.uri

        self.active = True          # counts towards max_calls
        self.answered = False
        self.final_sent = False
        self.bye_sent = False
        self.remote_hungup = False
        self.last_response: bytes | None = None
        self.acked = asyncio.Event()
        self.hangup = asyncio.Event()

        self.rtp: RtpSession | None = None
        self.offer = None
        self.codec: tuple[int, str] | None = None
        self.sdp_id = random.randint(1, 2**31)
        self.dialog_responses: dict[int, tuple[bytes, asyncio.Event]] = {}
        self.task: asyncio.Task | None = None
        self._background: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self.task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        try:
            await self._handle()
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("[%s] call failed", self.log_id)
            if not self.final_sent:
                self._final(500, "Server Internal Error")
            elif self.answered:
                await self._send_bye()
        finally:
            self._cleanup()

    async def _handle(self) -> None:
        inv = self.invite
        self._send_invite_response(100, "Trying", tag=False)

        if require := inv.get("Require"):
            self._final(420, "Bad Extension", headers=[("Unsupported", require)])
            return

        numbers = extract_numbers(inv)
        caller = next(iter(numbers["caller"]), "anonymous")
        called = next(iter(numbers["called"]), "?")
        selection = self.server.router.select(numbers)
        if selection is None:
            log.warning("[%s] %s -> %s: no audio available, rejecting", self.log_id, caller, called)
            self._final(404, "Not Found")
            return
        clip = self.server.library.get(selection.audio)
        log.log(logging.WARNING if selection.fallback else logging.INFO,
                "[%s] %s -> %s from %s:%d: %s (%s)", self.log_id, caller, called,
                 *self.addr, source_name(selection.audio), selection.describe())

        if inv.body:
            self.offer = parse_sdp(inv.body)
            if self.offer is None or self.offer.port == 0:
                self._final(488, "Not Acceptable Here")
                return
            self.codec = choose_codec(self.offer, self.cfg.codecs)
            if self.codec is None:
                log.warning("[%s] no common codec in offer %s", self.log_id, self.offer.payloads)
                self._final(488, "Not Acceptable Here",
                            headers=[("Warning", '305 sip-frank "Incompatible media format"')])
                return

        self.rtp = await RtpSession.open(self.cfg.listen, self.cfg.rtp_port_min,
                                         self.cfg.rtp_port_max, self.cfg.symmetric_rtp)
        if self.rtp is None:
            log.error("[%s] no free RTP port in %d-%d", self.log_id,
                      self.cfg.rtp_port_min, self.cfg.rtp_port_max)
            self._final(503, "Service Unavailable")
            return

        if self.cfg.ring_seconds > 0:
            self._send_invite_response(180, "Ringing")
            await asyncio.sleep(self.cfg.ring_seconds)

        self.answered = True
        self._final(200, "OK", body=self._local_sdp(), headers=[("Allow", ALLOW)])

        if self.offer is not None:
            self.rtp.remote = self.offer.address
        else:  # late offer: the answer comes with the ACK
            try:
                await asyncio.wait_for(self.acked.wait(), TIMER_B)
            except TimeoutError:
                log.warning("[%s] no ACK received, hanging up", self.log_id)
                await self._send_bye()
                return
            if self.codec is None:
                log.warning("[%s] ACK carried no usable SDP answer, hanging up", self.log_id)
                await self._send_bye()
                return

        pt, codec = self.codec
        play = asyncio.create_task(self.rtp.play(clip.payload(codec), pt, g711.SILENCE[codec]))
        hangup = asyncio.create_task(self.hangup.wait())
        ack_watch = asyncio.create_task(self._watch_ack())
        try:
            await asyncio.wait({play, hangup}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (play, hangup, ack_watch):
                task.cancel()
        if play.done() and not play.cancelled() and play.exception():
            raise play.exception()

        if self.remote_hungup:
            log.info("[%s] caller hung up during playback", self.log_id)
            return
        if not self.hangup.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(self.hangup.wait(), self.cfg.hangup_delay)
            if self.remote_hungup:
                log.info("[%s] caller hung up", self.log_id)
                return
        await self._send_bye()

    async def _watch_ack(self) -> None:
        try:
            await asyncio.wait_for(self.acked.wait(), TIMER_B)
        except TimeoutError:
            log.warning("[%s] no ACK for 200 OK, hanging up", self.log_id)
            self.hangup.set()

    def _cleanup(self) -> None:
        self.active = False
        if self.rtp is not None:
            self.rtp.close()
        # keep the call around a little to absorb retransmissions
        asyncio.get_running_loop().call_later(TIMER_B, self.server.forget_call, self)

    async def shutdown(self) -> None:
        """Server is stopping: end the call politely."""
        if self.task and not self.task.done():
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
        if self.answered and not self.remote_hungup:
            await self._send_bye()
        elif not self.final_sent:
            self._final(503, "Service Unavailable")

    # ------------------------------------------------------------------ helpers
    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _local_sdp(self) -> bytes:
        codecs = [self.codec] if self.codec else [(NAME_TO_PT[c], c) for c in self.cfg.codecs]
        return build_sdp(self.server.ip, self.rtp.port, codecs, self.sdp_id, self.sdp_id)

    def _local_party(self) -> str:
        to = self.invite.get("To", "")
        return to if self.invite.to_tag else f"{to};tag={self.local_tag}"

    def _send_invite_response(self, status: int, reason: str, *, body: bytes = b"",
                              headers=(), tag: bool = True) -> bytes:
        headers = list(headers)
        if 100 < status < 300:
            headers.append(("Contact", self.server.contact()))
        resp = self.server.make_response(self.invite, self.addr, status, reason,
                                         to_tag=self.local_tag if tag else None,
                                         body=body, headers=headers)
        data = resp.to_bytes()
        self.server.send_bytes(data, self.addr)
        self.last_response = data
        return data

    def _final(self, status: int, reason: str, *, body: bytes = b"", headers=()) -> None:
        if self.final_sent:
            return
        self.final_sent = True
        data = self._send_invite_response(status, reason, body=body, headers=headers)
        self._spawn(self._retransmit(data, self.acked))
        if status >= 300:
            self.active = False

    async def _retransmit(self, data: bytes, until: asyncio.Event) -> None:
        """Resend a final INVITE response until it is ACKed (RFC 3261 timer G/H)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TIMER_B
        interval = T1
        while not until.is_set():
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            with suppress(TimeoutError):
                await asyncio.wait_for(until.wait(), min(interval, remaining))
                return
            if loop.time() < deadline:
                self.server.send_bytes(data, self.addr)
            interval = min(interval * 2, T2)

    async def _send_bye(self) -> None:
        if self.bye_sent:
            return
        self.bye_sent = True
        self.active = False
        if self.rtp is not None:
            self.rtp.close()

        def build(auth: tuple[str, str] | None) -> SipMessage:
            self.local_cseq += 1
            ruri, routes = self.remote_target, list(self.route_set)
            if routes:
                try:
                    first = parse_uri(parse_name_addr(routes[0]).uri)
                except SipParseError:
                    first = None
                if first is not None and "lr" not in first.params:  # strict routing (RFC 2543)
                    ruri = parse_name_addr(routes[0]).uri
                    routes = routes[1:] + [f"<{self.remote_target}>"]
            req = SipMessage(method="BYE", uri=ruri)
            req.add("Via", self.server.via())
            req.add("Max-Forwards", "70")
            for route in routes:
                req.add("Route", route)
            req.add("From", self._local_party())
            req.add("To", self.invite.get("From"))
            req.add("Call-ID", self.call_id)
            req.add("CSeq", f"{self.local_cseq} BYE")
            req.add("User-Agent", self.cfg.user_agent)
            if auth:
                req.add(*auth)
            return req

        # Send in-dialog requests to where the INVITE came from: robust behind NAT
        # and correct for record-routing proxies, which are the INVITE's sender.
        resp = await self.server.request_with_auth(build, self.addr)
        if resp is None:
            log.warning("[%s] BYE got no response", self.log_id)
        elif resp.status >= 300:
            log.warning("[%s] BYE rejected: %d %s", self.log_id, resp.status, resp.reason)
        else:
            log.info("[%s] hung up", self.log_id)

    # ------------------------------------------------------------------ incoming
    def on_invite_retransmission(self, msg: SipMessage) -> None:
        if msg.cseq[0] == self.invite_cseq and self.last_response:
            self.server.send_bytes(self.last_response, self.addr)

    def on_ack(self, msg: SipMessage) -> None:
        cseq = msg.cseq[0]
        if cseq == self.invite_cseq:
            if self.acked.is_set():
                return
            self.acked.set()
            if self.answered and self.offer is None and msg.body:
                answer = parse_sdp(msg.body)
                if answer is not None:
                    self.codec = choose_codec(answer, self.cfg.codecs)
                    if self.rtp is not None:
                        self.rtp.remote = answer.address
        elif cseq in self.dialog_responses:
            self.dialog_responses[cseq][1].set()
            if msg.body:
                self._update_remote(msg.body)

    def on_cancel(self, msg: SipMessage, addr) -> None:
        self.server.send(self.server.make_response(msg, addr, 200, "OK", to_tag=self.local_tag), addr)
        if self.final_sent:
            return
        log.info("[%s] caller cancelled", self.log_id)
        if self.task:
            self.task.cancel()
        self._final(487, "Request Terminated")

    def on_bye(self, msg: SipMessage, addr) -> None:
        self.server.send(self.server.make_response(msg, addr, 200, "OK"), addr)
        if not self.final_sent:
            if self.task:
                self.task.cancel()
            self._final(487, "Request Terminated")
        if not self.remote_hungup:
            self.remote_hungup = True
            self.active = False
            self.hangup.set()
            if self.rtp is not None:
                self.rtp.close()

    def on_reinvite(self, msg: SipMessage, addr) -> None:
        cseq = msg.cseq[0]
        if cseq in self.dialog_responses:
            self.server.send_bytes(self.dialog_responses[cseq][0], addr)
            return
        if self.bye_sent or self.remote_hungup:
            self.server.reply(msg, addr, 481, "Call/Transaction Does Not Exist", to_tag=self.local_tag)
            return
        if not self.answered or self.rtp is None:
            self.server.reply(msg, addr, 491, "Request Pending", to_tag=self.local_tag)
            return
        if msg.body and not self._update_remote(msg.body):
            self.server.reply(msg, addr, 488, "Not Acceptable Here", to_tag=self.local_tag)
            return
        resp = self.server.make_response(msg, addr, 200, "OK", to_tag=self.local_tag,
                                         body=self._local_sdp(),
                                         headers=[("Contact", self.server.contact()), ("Allow", ALLOW)])
        data = resp.to_bytes()
        self.server.send_bytes(data, addr)
        acked = asyncio.Event()
        self.dialog_responses[cseq] = (data, acked)
        self._spawn(self._retransmit(data, acked))

    def on_update(self, msg: SipMessage, addr) -> None:
        if msg.body and self.rtp is not None:
            if not self._update_remote(msg.body):
                self.server.reply(msg, addr, 488, "Not Acceptable Here", to_tag=self.local_tag)
                return
            self.server.reply(msg, addr, 200, "OK", to_tag=self.local_tag, body=self._local_sdp(),
                              headers=[("Contact", self.server.contact())])
        else:
            self.server.reply(msg, addr, 200, "OK", to_tag=self.local_tag)

    def _update_remote(self, body: bytes) -> bool:
        """Apply a new offer/answer mid-call; the codec must stay the same."""
        media = parse_sdp(body)
        if media is None or self.codec is None or self.codec[0] not in media.payloads:
            return False
        if self.rtp is not None and media.address and not self.rtp.latched:
            self.rtp.remote = media.address
        return True

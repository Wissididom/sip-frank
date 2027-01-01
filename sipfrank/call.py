"""One inbound call: answer, play the clip (or forward the call), hang up."""

from __future__ import annotations

import asyncio
import logging
import random
from contextlib import suppress
from typing import TYPE_CHECKING

from . import g711
from .audio import RATE, Clip, source_name
from .dtmf import parse_info, parse_rtp_event
from .forward import OutboundCall
from .net import is_ipv6, uri_host
from .register import split_hostport
from .routing import extract_numbers, normalize_number
from .rtp import RtpSession
from .sdp import DTMF_PT, NAME_TO_PT, build_sdp, choose_codec, dtmf_payload_type, parse_sdp
from .sipmsg import (ALLOW, TIMER_B, SipMessage, SipParseError, new_tag,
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
        self.rtp_b: RtpSession | None = None      # media towards the forward target
        self.leg: OutboundCall | None = None       # outgoing call when forwarding
        self._ringing_sent = False
        self._early_media = False
        self.offer = None
        self.codec: tuple[int, str] | None = None
        self.menu_prompt: Clip | None = None       # set when this call gets the language menu
        self.menu_key: str | None = None           # the option the caller chose
        self.menu_chosen = asyncio.Event()
        self.dtmf_pt: int | None = None            # RTP payload type of key presses
        self._last_event: int | None = None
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
        if selection.forward:
            log.info("[%s] %s -> %s from %s:%d: forwarding to %s (%s)", self.log_id, caller, called,
                     *self.addr, selection.forward, selection.describe())
        else:
            log.log(logging.WARNING if selection.fallback else logging.INFO,
                    "[%s] %s -> %s from %s:%d: %s (%s)", self.log_id, caller, called,
                    *self.addr, source_name(selection.audio), selection.describe())

        if inv.body:
            self.offer = parse_sdp(inv.body)
            if self.offer is None or self.offer.port == 0:
                self._final(488, "Not Acceptable Here")
                return
            if self.offer.ip and is_ipv6(self.offer.ip) and self.server.ip6 is None:
                log.warning("[%s] caller offered IPv6 media, but sip.ipv6 is disabled", self.log_id)
                self._final(488, "Not Acceptable Here",
                            headers=[("Warning", '300 sip-frank "Incompatible network protocol"')])
                return
            self.codec = choose_codec(self.offer, self.cfg.codecs)
            if self.codec is None:
                log.warning("[%s] no common codec in offer %s", self.log_id, self.offer.payloads)
                self._final(488, "Not Acceptable Here",
                            headers=[("Warning", '305 sip-frank "Incompatible media format"')])
                return

        self.rtp = await RtpSession.open(self.server.rtp_listen(self._media_peer()), self.cfg.rtp_port_min,
                                         self.cfg.rtp_port_max, self.cfg.symmetric_rtp)
        if self.rtp is None:
            log.error("[%s] no free RTP port in %d-%d", self.log_id,
                      self.cfg.rtp_port_min, self.cfg.rtp_port_max)
            self._final(503, "Service Unavailable")
            return

        if selection.forward:
            failure = await self._forward(selection.forward, caller)
            if failure is None:
                return  # bridged and finished, or redirected
            if selection.audio is None:
                log.warning("[%s] forward to %s failed (%d %s), no audio to play instead",
                            self.log_id, selection.forward, *failure)
                self._final(*failure)
                return
            log.warning("[%s] forward to %s failed (%d %s), playing %s instead", self.log_id,
                        selection.forward, *failure, source_name(selection.audio))
        else:
            self._prepare_menu()
        clip = self.server.library.get(selection.audio)

        if self.cfg.ring_seconds > 0 and not self._ringing_sent:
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

        codec = self.codec[1]
        ack_watch = asyncio.create_task(self._watch_ack())
        try:
            if self.menu_prompt is not None:
                clip = await self._run_menu(self.menu_prompt, codec) or clip
            if not self.hangup.is_set():
                await self._play(clip.payload(codec), self.hangup)
        finally:
            ack_watch.cancel()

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

    async def _play(self, payload: bytes, *stop: asyncio.Event) -> None:
        """Play payload to its end, or until one of the events is set."""
        pt, codec = self.codec
        play = asyncio.create_task(self.rtp.play(payload, pt, g711.SILENCE[codec]))
        waiters = [asyncio.create_task(event.wait()) for event in stop]
        try:
            await asyncio.wait({play, *waiters}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (play, *waiters):
                task.cancel()
        if play.done() and not play.cancelled() and play.exception():
            raise play.exception()

    # ------------------------------------------------------------------ language menu
    def _pick_clip(self, sources: list[str]) -> Clip | None:
        choices = [s for s in sources if self.server.library.available(s)]
        return self.server.library.get(random.choice(choices)) if choices else None

    def _prepare_menu(self) -> None:
        """Decide (before answering) whether this call gets the menu, and listen for keys."""
        if not self.cfg.ivr.enabled:
            return
        self.menu_prompt = self._pick_clip(self.cfg.ivr.prompt)
        if self.menu_prompt is None:
            log.warning("[%s] the menu prompt is unavailable, skipping the menu", self.log_id)
            return
        self.dtmf_pt = dtmf_payload_type(self.offer) if self.offer is not None else DTMF_PT
        self.rtp.on_packet = self._on_rtp

    async def _run_menu(self, prompt: Clip, codec: str) -> Clip | None:
        """Play the menu until a key is chosen. None = no choice, use the country's audio."""
        ivr = self.cfg.ivr
        # waiting = sending silence, which keeps the RTP stream (and NAT bindings) alive
        payload = prompt.payload(codec) + bytes([g711.SILENCE[codec]]) * round(ivr.timeout * RATE)
        for _ in range(ivr.repeat):
            if self.hangup.is_set() or self.menu_chosen.is_set():
                break
            await self._play(payload, self.hangup, self.menu_chosen)
        if self.hangup.is_set():
            return None
        if self.menu_key is None:
            log.info("[%s] no key pressed in the menu, using the country's audio%s", self.log_id,
                     "" if self.dtmf_pt is not None else " (caller did not offer telephone-event)")
            return None
        clip = self._pick_clip(ivr.options[self.menu_key])
        if clip is None:
            log.warning("[%s] caller pressed %s, but its audio is unavailable, using the country's audio",
                        self.log_id, self.menu_key)
        else:
            log.info("[%s] caller pressed %s: %s", self.log_id, self.menu_key, source_name(clip.source))
        return clip

    def _on_rtp(self, data: bytes) -> None:
        event = parse_rtp_event(data, self.dtmf_pt) if self.dtmf_pt is not None else None
        if event is not None and event[0] != self._last_event:
            self._last_event = event[0]
            self._on_key(event[1])

    def _on_key(self, key: str) -> None:
        if self.menu_prompt is None or self.menu_chosen.is_set():
            return
        if key not in self.cfg.ivr.options:
            log.info("[%s] ignoring key %s, it is not in the menu", self.log_id, key)
            return
        self.menu_key = key
        self.menu_chosen.set()

    # ------------------------------------------------------------------ forwarding
    async def _forward(self, target: str, caller: str) -> tuple[int, str] | None:
        """Forward the call to target. Returns None when done, else (status, reason) of the failure."""
        fwd = self.cfg.forward
        if fwd.mode == "redirect":
            contact = target if target.lower().startswith(("sip:", "sips:")) \
                else f"sip:{target}@{self._redirect_domain()}"
            log.info("[%s] redirecting caller to %s", self.log_id, contact)
            self._final(302, "Moved Temporarily", headers=[("Contact", f"<{contact}>")])
            return None
        if self.offer is None or self.codec is None:
            log.warning("[%s] cannot bridge a call without SDP offer", self.log_id)
            return 488, "Not Acceptable Here"
        try:
            ruri, addr, creds, from_uri = await self.server.dial_out_route(target)
        except OSError as exc:
            log.warning("[%s] cannot reach forward route for %s: %s", self.log_id, target, exc)
            return 503, "Service Unavailable"
        self.rtp_b = await RtpSession.open(self.server.rtp_listen(addr[0]), self.cfg.rtp_port_min,
                                           self.cfg.rtp_port_max, self.cfg.symmetric_rtp)
        if self.rtp_b is None:
            log.error("[%s] no free RTP port for forwarding", self.log_id)
            return 503, "Service Unavailable"

        headers, display = [], ""
        number = normalize_number(caller, self.cfg.default_country)
        if fwd.caller_id == "original" and number:
            domain = uri_host(parse_uri(ruri).host or self.server.ip)
            from_uri = f"sip:+{number}@{domain}"
            headers.append(("P-Preferred-Identity", f"<{from_uri}>"))
            display = f"+{number}"
        sdp = build_sdp(self.server.local_ip(addr[0]), self.rtp_b.port, [self.codec],
                        self.sdp_id + 1, self.sdp_id + 1)
        leg = self.leg = OutboundCall(self.server, ruri=ruri, from_uri=from_uri, sdp=sdp, addr=addr,
                                      creds=creds, log_id=self.log_id, extra_headers=headers,
                                      display=display)
        leg.on_provisional = self._on_leg_provisional
        try:
            resp = await leg.invite(fwd.ring_timeout)
        except asyncio.CancelledError:   # caller gave up while it was ringing
            self._spawn(leg.terminate())
            raise
        if resp is None or resp.status >= 300:
            self._disconnect_media()
            leg.close()
            return (480, "Temporarily Unavailable") if resp is None else (resp.status, resp.reason)
        answer = parse_sdp(resp.body) if resp.body else None
        if answer is None or answer.address is None or self.codec[0] not in answer.payloads:
            log.warning("[%s] forward target answered with unusable SDP", self.log_id)
            self._disconnect_media()
            await leg.bye()
            leg.close()
            return 488, "Not Acceptable Here"

        self._connect_media(answer)
        self.answered = True
        self._final(200, "OK", body=self._local_sdp(), headers=[("Allow", ALLOW)])
        log.info("[%s] connected to %s", self.log_id, target)

        a_hangup = asyncio.create_task(self.hangup.wait())
        b_hangup = asyncio.create_task(leg.hangup.wait())
        ack_watch = asyncio.create_task(self._watch_ack())
        try:
            done, _ = await asyncio.wait({a_hangup, b_hangup}, timeout=fwd.max_duration,
                                         return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (a_hangup, b_hangup, ack_watch):
                task.cancel()
        if leg.remote_hungup:
            log.info("[%s] forward target hung up", self.log_id)
            await self._send_bye()
        elif self.remote_hungup:
            log.info("[%s] caller hung up", self.log_id)
            await leg.bye()
        else:
            if not done:
                log.warning("[%s] forwarded call reached max_duration (%gs), hanging up",
                            self.log_id, fwd.max_duration)
            await asyncio.gather(self._send_bye(), leg.bye())
        leg.close()
        return None

    def _on_leg_provisional(self, msg: SipMessage) -> None:
        """Pass ringing / early media (ringback, announcements) on to the caller."""
        if self.final_sent:
            return
        if msg.status == 183 and msg.body and not self._early_media:
            answer = parse_sdp(msg.body)
            if answer is not None and answer.address and self.codec[0] in answer.payloads:
                self._early_media = True
                self._connect_media(answer)
                self._send_invite_response(183, "Session Progress", body=self._local_sdp())
                return
        if msg.status == 180 and not self._ringing_sent and not self._early_media:
            self._send_invite_response(180, "Ringing")

    def _connect_media(self, answer) -> None:
        """Relay RTP between the caller and the forward target (no transcoding needed:
        the target was only offered the codec the caller chose)."""
        self.rtp_b.remote = answer.address
        if not self.rtp.latched:
            self.rtp.remote = self.offer.address
        self.rtp.on_packet = self.rtp_b.send
        self.rtp_b.on_packet = self.rtp.send

    def _disconnect_media(self) -> None:
        if self.rtp is not None:
            self.rtp.on_packet = None
        if self.rtp_b is not None:
            self.rtp_b.close()

    def _redirect_domain(self) -> str:
        fwd = self.cfg.forward
        if fwd.domain:
            return fwd.domain
        if self.server.registrations:
            reg = self.server.registrations[(fwd.account or 1) - 1]
            return reg.domain
        if fwd.gateway:
            return uri_host(split_hostport(fwd.gateway)[0])
        try:
            return uri_host(parse_uri(parse_name_addr(self.invite.get("To")).uri).host or self.server.ip)
        except SipParseError:
            return uri_host(self.server.ip)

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
        if self.rtp_b is not None:
            self.rtp_b.close()
        # keep the call around a little to absorb retransmissions
        asyncio.get_running_loop().call_later(TIMER_B, self.server.forget_call, self)

    async def shutdown(self) -> None:
        """Server is stopping: end the call politely."""
        if self.task and not self.task.done():
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
        if self.leg is not None:
            await self.leg.terminate()
        if self.answered and not self.remote_hungup:
            await self._send_bye()
        elif not self.final_sent:
            self._final(503, "Service Unavailable")

    # ------------------------------------------------------------------ helpers
    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _media_peer(self) -> str:
        """The address the caller's media comes from: the SDP offer's, else the SIP sender's."""
        return self.offer.ip if self.offer is not None and self.offer.ip else self.addr[0]

    def _local_sdp(self) -> bytes:
        codecs = [self.codec] if self.codec else [(NAME_TO_PT[c], c) for c in self.cfg.codecs]
        ip = self.server.ip6 if self.rtp.ipv6 else self.server.ip
        return build_sdp(ip, self.rtp.port, codecs, self.sdp_id, self.sdp_id, self.dtmf_pt)

    def _local_party(self) -> str:
        to = self.invite.get("To", "")
        return to if self.invite.to_tag else f"{to};tag={self.local_tag}"

    def _send_invite_response(self, status: int, reason: str, *, body: bytes = b"",
                              headers=(), tag: bool = True) -> bytes:
        headers = list(headers)
        if status == 180:
            self._ringing_sent = True
        if 100 < status < 300:
            headers.append(("Contact", self.server.contact(self.addr[0])))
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
        self._spawn(self.server.retransmit(data, self.addr, self.acked))
        if status >= 300:
            self.active = False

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
            req.add("Via", self.server.via(self.addr[0]))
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
                    if self.menu_prompt is not None:
                        self.dtmf_pt = dtmf_payload_type(answer)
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
                                         headers=[("Contact", self.server.contact(self.addr[0])),
                                                  ("Allow", ALLOW)])
        data = resp.to_bytes()
        self.server.send_bytes(data, addr)
        acked = asyncio.Event()
        self.dialog_responses[cseq] = (data, acked)
        self._spawn(self.server.retransmit(data, addr, acked))

    def on_info(self, msg: SipMessage, addr) -> None:
        self.server.reply(msg, addr, 200, "OK", to_tag=self.local_tag)
        key = parse_info(msg.get("Content-Type"), msg.body)
        if key is not None:
            self._on_key(key)

    def on_update(self, msg: SipMessage, addr) -> None:
        if msg.body and self.rtp is not None:
            if not self._update_remote(msg.body):
                self.server.reply(msg, addr, 488, "Not Acceptable Here", to_tag=self.local_tag)
                return
            self.server.reply(msg, addr, 200, "OK", to_tag=self.local_tag, body=self._local_sdp(),
                              headers=[("Contact", self.server.contact(self.addr[0]))])
        else:
            self.server.reply(msg, addr, 200, "OK", to_tag=self.local_tag)

    def _update_remote(self, body: bytes) -> bool:
        """Apply a new offer/answer mid-call; the codec must stay the same."""
        media = parse_sdp(body)
        if media is None or self.codec is None or self.codec[0] not in media.payloads:
            return False
        if self.menu_prompt is not None:
            self.dtmf_pt = dtmf_payload_type(media)
        if self.rtp is not None and media.address and not self.rtp.latched:
            self.rtp.remote = media.address
        return True

"""Bounded RFC 6455 carrier for authenticated pairing and receipt control."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
import math
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any, cast

from wsproto import ConnectionType, WSConnection, events
from wsproto.utilities import LocalProtocolError, RemoteProtocolError

from .limits import NativeTransportLimitsConfig
from .native_stream import CarrierCredits, StreamCredits
from .pairing import PairingLease, PairingResponder, PairingSession, ReplayedHandshake

if TYPE_CHECKING:
    from .live_authority import Token

PAIRING_PATH = "/api/v1/enrollment/requests/"
NATIVE_PREFIX = "/api/v1/native/"
CONTROL_PATH = NATIVE_PREFIX + "control"
_NATIVE_PATHS = (NATIVE_PREFIX, PAIRING_PATH)
_TARGET = re.compile(re.escape(PAIRING_PATH) + r"([A-Za-z0-9_-]{22})/pair\Z")
# Canonical base64 of 16 bytes: the last character carries only two data bits.
_KEY = re.compile(rb"[A-Za-z0-9+/]{21}[AQgw]==")
_REFUSED_HEADERS = frozenset(
    {
        b"content-length",
        b"transfer-encoding",
        b"sec-websocket-extensions",
        b"sec-websocket-protocol",
    }
)


# A large delivery of normal frames has fewer than this many.
MAX_FRAMES_PER_TURN = 256

# Fixed control, and an ordinary stream that answered before it read everything.
EXCHANGE_TIMEOUT = 10.0


def _projected_wire_size(event: events.Event) -> int:
    """Server-side (unmasked) wsproto frame size, before building the frame."""
    if isinstance(event, events.BytesMessage):
        size = len(event.data)
    elif isinstance(event, events.Pong):
        size = len(event.payload)
    else:
        return 0
    return size + (2 if size < 126 else 4 if size < 65536 else 10)


class PairingChannel:
    def __init__(self, carrier: PairingProtocol, session: PairingSession) -> None:
        self._carrier = carrier
        self.session = session

    async def prove(
        self, root: Path, accounts: Callable[[], set[tuple[str, str]]]
    ) -> None:
        """Commit only after mutual proof and durable client readiness."""
        proof = await self._carrier.responder.prove_server_from_authority(
            self.session, root, datetime.now(timezone.utc)
        )
        await self._carrier.send(proof)
        await self._carrier.responder.prove_client(
            self.session, await self._carrier.receive()
        )
        result = await self._carrier.responder.prepare(self.session, root)
        await self.send(result)
        await self._carrier.responder.ready(self.session, await self.receive())
        receipt = await self._carrier.responder.activate(self.session, root, accounts)
        await self._carrier.send(receipt)

    async def receive(self) -> bytes:
        return await self._carrier.responder.message(
            self.session, await self._carrier.receive()
        )

    async def send(self, plaintext: bytes) -> None:
        encrypted = await self._carrier.responder.message(
            self.session, plaintext, encrypt=True
        )
        await self._carrier.send(encrypted)


class PairingProtocol(asyncio.Protocol):
    def __init__(
        self,
        config: Any,
        server_state: Any,
        app_state: dict[str, Any],
        *,
        responder: PairingResponder,
        limits: NativeTransportLimitsConfig,
        continue_pairing: Callable[[PairingChannel], Awaitable[None]] | None = None,
        continue_control: Callable[[PairingProtocol], Awaitable[None]] | None = None,
        continue_stream: Callable[[PairingProtocol], Awaitable[None]] | None = None,
        lease: PairingLease | None = None,
        header_bytes: int = 0,
        initial_header: bytes = b"",
        _loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self.responder = responder
        # A copy: one carrier can lower its own limits, as ``NativeTLS`` does.
        self.limits = replace(limits)
        self.continue_pairing = continue_pairing
        self.continue_control = continue_control
        self.continue_stream = continue_stream
        self.loop = _loop or asyncio.get_running_loop()
        self.connections, self.tasks = server_state.connections, server_state.tasks
        self.transport: asyncio.Transport | None = None
        self.lease = lease
        self.task: asyncio.Task[None] | None = None
        self.timer: asyncio.TimerHandle | None = None
        self.conn = WSConnection(ConnectionType.SERVER)
        self.queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=1)
        self.closed_event = asyncio.Event()
        self.writable = asyncio.Event()
        self.writable.set()
        self.buffer = bytearray()
        self.initial_header, self.received = initial_header, header_bytes
        self.sent = 0
        self.control_started = self.loop.time()
        self.control_count = self.control_bytes = 0
        self.accepted = self.closed = False
        # Set when a stream ends before its peer has sent everything.
        self.discard_input = self.discarding = False
        self.control = False
        self.control_started_once = False
        # TLS keeps a copy of accepted ciphertext while it may also retain
        # decoded plaintext.  Keep a conservative half-budget owner for that
        # input so both native sides fit inside the inclusive carrier budget.
        self.credits = CarrierCredits(limits.max_buffered_bytes, responder._lock)
        # An ordinary stream stages input here instead of in ``queue``. It
        # holds at most one delivery that does not fit yet.
        self.stream: StreamCredits | None = None
        self.staged = bytearray()
        self.held, self.held_offset = b"", 0
        self.readable = asyncio.Event()
        self.message_bytes = 0
        # Live permission to send. A denial revokes it; see ``Token``.
        self.token: Token | None = None
        self.drain_turn: asyncio.Handle | None = None
        self.frame_limit = min(
            limits.max_noise_frame_bytes,
            limits.max_websocket_message_bytes,
            limits.max_buffered_bytes // 4,
        )

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = cast(asyncio.Transport, transport)
        self.connections.add(self)
        try:
            self.lease = self.lease or self.responder.reserve()
            if self.lease.remaining_seconds <= 0:
                raise ValueError("Pairing deadline expired")
        except Exception:
            self.transport.write(
                b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n"
                b"Content-Length: 0\r\n\r\n"
            )
            self.abort()
            return
        self.transport.set_write_buffer_limits(
            high=self.limits.max_buffered_bytes // 4, low=0
        )
        self.timer = self.loop.call_later(
            self.lease.remaining_seconds, cast(Callable[..., object], self.abort)
        )

    def connection_lost(self, exc: Exception | None) -> None:
        self.abort()
        if self.lease is not None:
            self.lease.close()
        if self.token is not None:
            self.token.end()
        self.connections.discard(self)

    def eof_received(self) -> None:
        self.abort()

    shutdown = eof_received

    def pause_writing(self) -> None:
        self.writable.clear()

    def resume_writing(self) -> None:
        self.writable.set()

    def abort(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.closed_event.set()
        if self.timer is not None:
            self.timer.cancel()
        if self.task is not None and not self.task.done():
            self.task.cancel()
        self.buffer.clear()
        if not self.queue.empty():
            self.queue.get_nowait()
        self.staged.clear()
        self.held, self.held_offset = b"", 0
        if self.drain_turn is not None:
            self.drain_turn.cancel()
        self.readable.set()
        self.credits.clear_carrier_buffers()
        self.writable.set()
        if self.transport is not None:
            self.transport.abort()

    def data_received(self, data: bytes) -> None:
        self.take_delivery(data, 0)

    def take_delivery(self, data: bytes, start: int) -> None:
        """Parse one delivery; ``start`` skips bytes the HTTP guard consumed."""
        if self.closed or self.discarding:
            return
        if self.stream is not None:
            if self.held:
                self.abort()
            else:
                self.held, self.held_offset = data, start
                self._drain(self.stream)
            return
        if self.initial_header:
            data, self.initial_header = self.initial_header, b""
            chunk = len(data)
        else:
            self.received += len(data) - start
            chunk = max(1, min(4096, self.limits.max_buffered_bytes // 4))
        if len(data) - start > self.limits.max_buffered_bytes:
            self.abort()
            return
        if self.received > self.limits.max_handshake_bytes or (
            not self.accepted and self.received > self.limits.max_headers_bytes
        ):
            self.abort()
            return
        try:
            for offset in range(start, len(data), chunk):
                if self.closed:
                    break
                self.conn.receive_data(data[offset : offset + chunk])
                for event in self.conn.events():
                    if self.closed:
                        break
                    self._event(event)
        except (RemoteProtocolError, LocalProtocolError, ValueError):
            self.abort()

    def _drain(self, credits: StreamCredits) -> None:
        """Stage the held delivery while it fits. Read more only after all of it."""
        if self.drain_turn is not None:
            return
        assert self.transport is not None
        frames = 0
        try:
            while self.held_offset < len(self.held):
                if not credits.can_stage() or frames >= MAX_FRAMES_PER_TURN:
                    self.transport.pause_reading()
                    if credits.can_stage():
                        # Tiny frames cost far more than their bytes. Let the
                        # other connections run before the next part.
                        self.drain_turn = self.loop.call_soon(self._next_turn, credits)
                    return
                part = self.held[self.held_offset : self.held_offset + credits.parse]
                self.held_offset += len(part)
                staged = len(self.staged)
                self.conn.receive_data(part)
                for event in self.conn.events():
                    self._event(event)
                    if self.closed:
                        return
                    frames += 1
                # The payload counts when TLS takes it, all other bytes now.
                self._charge_handshake(len(part) - (len(self.staged) - staged))
        except (RemoteProtocolError, LocalProtocolError, ValueError):
            self.abort()
            return
        self.held, self.held_offset = b"", 0
        if credits.can_stage():
            self.transport.resume_reading()
        else:
            self.transport.pause_reading()

    def _next_turn(self, credits: StreamCredits) -> None:
        self.drain_turn = None
        self._drain(credits)

    def _charge_handshake(self, size: int) -> None:
        if not self.control_started_once:
            self.received += size
            if self.received > self.limits.max_handshake_bytes:
                raise ValueError("Pairing carrier byte limit exceeded")

    async def _take_staged(self, credits: StreamCredits) -> bytes:
        while not self.staged and not self.closed:
            self.readable.clear()
            await self.readable.wait()
        if self.closed:
            raise ValueError("Pairing carrier is closed")
        with memoryview(self.staged) as view:
            chunk = bytes(view[: credits.take])
        # Staged bytes count only now. A client can send its first data right
        # behind its last flight, and TLS takes that after the handshake.
        self._charge_handshake(len(chunk))
        del self.staged[: len(chunk)]
        credits.set_adapter(len(chunk))
        credits.set_staged(len(self.staged))
        self._drain(credits)
        return chunk

    def _event(self, event: events.Event) -> None:
        if isinstance(event, events.Request):
            match = _TARGET.fullmatch(event.target)
            streaming = (
                event.target == CONTROL_PATH and self.continue_stream is not None
            )
            control = streaming or (
                event.target == CONTROL_PATH and self.continue_control is not None
            )
            if (
                (match is None and not control)
                or event.extensions
                or event.subprotocols
            ):
                self.abort()
                return
            self._write(events.AcceptConnection())
            self.accepted = True
            self.control = control
            if streaming:
                self.credits = self.stream = StreamCredits(
                    self.limits.max_buffered_bytes, self.responder._lock
                )
            if control:
                self.frame_limit = min(
                    self.limits.max_websocket_message_bytes,
                    self.limits.max_buffered_bytes // 4,
                )
            selector = match[1] if match is not None else None
            self.task = self.loop.create_task(
                self._exchange(None if control else selector)
            )
            self.tasks.add(self.task)
            self.task.add_done_callback(self.tasks.discard)
        elif isinstance(event, events.BytesMessage) and self.stream is not None:
            # TLS needs only the byte order, so no whole message is assembled.
            if not event.data and not (event.message_finished and self.message_bytes):
                # It carries nothing, so it is limited like a control frame.
                self._limit_control(0)
                if self.closed:
                    return
            self.message_bytes += len(event.data)
            if self.message_bytes > self.limits.max_websocket_message_bytes:
                self.abort()
                return
            if event.message_finished:
                self.message_bytes = 0
            self.staged += event.data
            self.stream.set_staged(len(self.staged))
            if self.staged:
                self.readable.set()
        elif isinstance(event, events.BytesMessage):
            if (not self.control and not self.queue.empty()) or len(self.buffer) + len(
                event.data
            ) > self.frame_limit:
                self.abort()
                return
            if self.control:
                if not self.credits.extend_fragment(
                    self.buffer, event.data, outbound=self._control_outbound_bytes()
                ):
                    self.abort()
                    return
            else:
                self.buffer.extend(event.data)
            if event.message_finished:
                pending = self.queue.get_nowait() if not self.queue.empty() else b""
                # pending + buffer + bytes(buffer) + pending+buffer remain
                # live during coalescing alongside TLS, adapter, worker, and
                # outbound write-buffer bytes; reserve before copying.
                combined: bytes | None
                if self.control:
                    combined = self.credits.coalesce_frame(
                        pending, self.buffer, outbound=self._control_outbound_bytes()
                    )
                elif self.credits.can_accept_frame(
                    len(self.buffer), queued=len(pending)
                ):
                    combined = pending + bytes(self.buffer)
                else:
                    combined = None
                if combined is None:
                    self.abort()
                    return
                self.queue.put_nowait(combined)
                self.buffer.clear()
                assert self.transport is not None
                self.transport.pause_reading()
        elif isinstance(event, (events.Ping, events.Pong)):
            self._limit_control(len(event.payload))
            if isinstance(event, events.Ping) and not self.closed:
                self._write(event.response())
        else:
            self.abort()

    def _limit_control(self, size: int) -> None:
        now = self.loop.time()
        if now - self.control_started >= 1:
            self.control_started, self.control_count, self.control_bytes = now, 0, 0
        self.control_count += 1
        self.control_bytes += size + 6
        if (
            self.control_count > self.limits.max_control_frames_per_second
            or self.control_bytes > self.limits.max_control_bytes_per_second
        ):
            self.abort()

    def _write(self, event: events.Event) -> None:
        if self.closed or self.transport is None:
            raise ValueError("Pairing carrier is closed")
        if self.control:
            # Reserve the wire object and the transport's copy before building it.
            self.credits.check(
                self._control_outbound_bytes() + 2 * _projected_wire_size(event)
            )
        wire = self.conn.send(event)
        if (
            not (self.stream is not None and self.control_started_once)
            and self.sent + len(wire) > self.limits.max_handshake_bytes
            or self.transport.get_write_buffer_size() + len(wire)
            > self.limits.max_buffered_bytes
        ):
            raise ValueError("Pairing carrier byte limit exceeded")
        if self.control:
            self.credits.check(self._control_outbound_bytes() + 2 * len(wire))
        if self.token is not None:
            self.token.check()
        self.sent += len(wire)
        self.transport.write(wire)
        del wire
        if self.control:
            self.credits.check(self._control_outbound_bytes())

    async def receive(self) -> bytes:
        if self.closed or self.transport is None:
            raise ValueError("Pairing carrier is closed")
        if self.stream is not None:
            return await self._take_staged(self.stream)
        if self.control and self.queue.empty():
            self.transport.resume_reading()
        if self.queue.empty():
            queue_task = self.loop.create_task(self.queue.get())
            closed_task = self.loop.create_task(self.closed_event.wait())
            try:
                done, _ = await asyncio.wait(
                    (queue_task, closed_task), return_when=asyncio.FIRST_COMPLETED
                )
                if queue_task not in done:
                    raise ValueError("Pairing carrier is closed")
                result = queue_task.result()
            finally:
                for task in (queue_task, closed_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(queue_task, closed_task, return_exceptions=True)
        else:
            result = await self.queue.get()
        if self.control:
            self.credits.release_queued(len(result))
        if not self.control:
            self.transport.resume_reading()
        return result

    async def send(self, wire: bytes) -> None:
        if not 1 <= len(wire) <= self.frame_limit:
            raise ValueError("Pairing frame exceeds limit")
        await self.writable.wait()
        self._write(events.BytesMessage(data=wire))
        await self.writable.wait()

    def begin_control(self) -> None:
        """Start exactly one fixed exchange budget after authenticated TLS."""
        if (
            self.stream is not None
            or not self.control
            or self.control_started_once
            or self.closed
        ):
            raise ValueError("Control is unavailable")
        if self.credits.queued > self._control_tls_budget:
            raise ValueError("Control TLS input exceeded limit")
        self._start_exchange(EXCHANGE_TIMEOUT)

    def begin_stream(self) -> None:
        """End the handshake limits after TLS and start the receipt deadline.

        The owner of the stream moves it on with ``set_deadline``. No input does.
        """
        if self.stream is None or self.control_started_once or self.closed:
            raise ValueError("Stream is unavailable")
        self._start_exchange(self.limits.request_receive_timeout)

    def _start_exchange(self, seconds: float) -> None:
        assert self.lease is not None
        self.set_deadline(seconds)
        with self.responder._lock:
            self.responder._handshakes.discard(self.lease)
        self.control_started_once = True

    def set_deadline(self, seconds: float | None) -> None:
        """Replace the lease and carrier deadlines, unless they have passed."""
        assert self.lease is not None and self.timer is not None
        with self.responder._lock:
            if self.closed:
                raise ValueError("Pairing carrier is closed")
            self.responder._check(self.lease)
            self.lease.deadline = self.responder._clock() + (
                math.inf if seconds is None else seconds
            )
        self.timer.cancel()
        if seconds is not None:
            self.timer = self.loop.call_later(
                seconds, cast(Callable[..., object], self.abort)
            )

    @property
    def _control_tls_budget(self) -> int:
        return max(1, self.limits.max_buffered_bytes // 2)

    def _control_outbound_bytes(self) -> int:
        if not self.control or self.transport is None:
            return 0
        return max(0, self.transport.get_write_buffer_size())

    def reserve_control_tls_input(self, size: int) -> None:
        if not self.control:
            raise ValueError("Control TLS input exceeded limit")
        self.credits.reserve_input(size, outbound=self._control_outbound_bytes())

    def update_control_tls_pending(
        self, size: int, *, worker: int | None = None, outbound: int = 0
    ) -> None:
        self.credits.update_pending(size, worker=worker, outbound=outbound)

    async def _exchange(self, selector: str | None) -> None:
        assert self.lease is not None
        lease = self.lease

        async def run() -> None:
            if selector is None:
                exchange = (
                    self.continue_control
                    if self.stream is None
                    else self.continue_stream
                )
                assert exchange is not None
                await exchange(self)
                return
            session = await self.responder.start(lease, selector, await self.receive())
            await self.send(session.response)
            if not isinstance(session, ReplayedHandshake) and self.continue_pairing:
                await self.continue_pairing(PairingChannel(self, session))

        try:
            if selector is None:
                # The timer covers handshake, then the independent control
                # budget. Cancellation still joins the same underlying owner.
                await run()
            else:
                await asyncio.wait_for(run(), lease.remaining_seconds)
            if not self.closed:
                self._write(events.CloseConnection(code=1000))
                assert self.transport is not None
                if self.discard_input:
                    # Closing with unread input resets the connection, and the
                    # peer can lose the end of the reply. Ignore the rest
                    # until it hangs up. The stream's last deadline bounds that.
                    self.discarding = True
                    if self.drain_turn is not None:
                        self.drain_turn.cancel()
                    self.staged.clear()
                    self.held, self.held_offset = b"", 0
                    self.transport.resume_reading()
                if self.discard_input or (
                    # Closing starts asyncio's own limit for the outer TLS
                    # shutdown. When that ends, it drops what a slow client has
                    # not taken yet. A client hangs up or answers with a
                    # WebSocket close when it has everything.
                    self.stream is not None
                    and self.transport.get_extra_info("ssl_object") is not None
                ):
                    if lease.deadline == math.inf:
                        raise ValueError("Stream ended without a deadline")
                    await self.closed_event.wait()
                self.transport.close()
        except (Exception, asyncio.CancelledError):
            self.abort()


def protocol_factory(
    responder: PairingResponder,
    limits: NativeTransportLimitsConfig,
    *,
    continue_pairing: Callable[[PairingChannel], Awaitable[None]] | None = None,
    continue_control: Callable[[PairingProtocol], Awaitable[None]] | None = None,
    continue_stream: Callable[[PairingProtocol], Awaitable[None]] | None = None,
) -> type[PairingProtocol]:
    """Bind the carrier. ``continue_stream`` serves private peers only."""

    class BoundPairingProtocol(PairingProtocol):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(
                *args,
                responder=responder,
                limits=limits,
                continue_pairing=continue_pairing,
                continue_control=continue_control,
                continue_stream=continue_stream,
                **kwargs,
            )

    return BoundPairingProtocol


def http_protocol_factory(
    responder: PairingResponder, limits: NativeTransportLimitsConfig
) -> type[Any]:
    from h11 import IDLE, SERVER, Connection, RemoteProtocolError as HTTPError, Request
    from uvicorn.protocols.http.h11_impl import H11Protocol

    def valid_upgrade(header: bytes) -> bool:
        """Accept one strict native request form and refuse everything else."""
        # Lines end with CRLF alone and none folds into the one before it.
        if (
            b"\r" in header.replace(b"\r\n", b"")
            or b"\n" in header.replace(b"\r\n", b"")
            or b"\r\n " in header
            or b"\r\n\t" in header
        ):
            return False
        parser = Connection(SERVER, limits.max_headers_bytes)
        try:
            parser.receive_data(header)
            request = parser.next_event()
        except HTTPError:
            return False
        if not isinstance(request, Request) or parser.trailing_data[0]:
            return False
        headers = request.headers
        names = [name for name, _ in headers]

        def single(name: bytes) -> bytes:
            return headers[names.index(name)][1] if names.count(name) == 1 else b""

        return (
            request.method == b"GET"
            and request.http_version == b"1.1"
            and (
                request.target == CONTROL_PATH.encode()
                or _TARGET.fullmatch(request.target.decode("latin-1")) is not None
            )
            and b"upgrade"
            in (token.strip().lower() for token in single(b"connection").split(b","))
            and single(b"upgrade").lower() == b"websocket"
            and single(b"sec-websocket-version") == b"13"
            and _KEY.fullmatch(single(b"sec-websocket-key")) is not None
            # Body framing would be read as WebSocket data after the switch.
            and not _REFUSED_HEADERS.intersection(names)
        )

    def without_native_paths(app: Any, root_path: str) -> Any:
        """Call the application only for a parsed path that starts with a slash.

        Native paths and targets such as absolute-form URLs or ``*`` get a 400.
        """

        async def guarded(scope: Any, receive: Any, send: Any) -> None:
            path = scope["path"].removeprefix(root_path)
            if path.startswith("/") and not path.startswith(_NATIVE_PATHS):
                await app(scope, receive, send)
                return
            headers = [(b"content-length", b"0")]
            await send(
                {"type": "http.response.start", "status": 400, "headers": headers}
            )
            await send({"type": "http.response.body"})

        return guarded

    class GuardedHTTP(H11Protocol):
        def connection_made(self, transport: asyncio.Transport) -> None:
            super().connection_made(transport)
            self.app = without_native_paths(self.app, self.root_path)
            self.header = bytearray()
            self.classified: bool | None = None
            self.native_lease = cast(PairingLease | None, None)
            # Not ``deadline``: Uvicorn uses that name for connection age.
            self.header_deadline = self.loop.time() + limits.handshake_timeout_seconds
            self.decision_timer = self.loop.call_later(
                limits.handshake_timeout_seconds,
                cast(Callable[..., object], self.transport.abort),
            )

        def connection_lost(self, exc: Exception | None) -> None:
            self.decision_timer.cancel()
            self.release_lease()
            super().connection_lost(exc)

        def release_lease(self) -> None:
            lease, self.native_lease = self.native_lease, None
            if lease is not None:
                lease.close()

        def reject(self, code: int = 400) -> None:
            """Try one small reply, but never wait for a peer that does not read."""
            self.decision_timer.cancel()
            self.release_lease()
            if self.transport.is_closing():
                return
            if (
                self.cycle is None or self.cycle.response_complete
            ) and not self.transport.get_write_buffer_size():
                self.transport.write(
                    f"HTTP/1.1 {code} Rejected\r\nConnection: close\r\nContent-Length: 0\r\n\r\n".encode()
                )
                # A TLS close would wait for the peer's own close notification.
                if (
                    not self.transport.get_write_buffer_size()
                    and self.transport.get_extra_info("ssl_object") is None
                ):
                    self.transport.close()
                    return
            self.transport.abort()

        def data_received(self, data: bytes) -> None:
            if self.transport.is_closing():
                return
            if self.classified is False:
                self.forward(data)
                return
            held, limit = len(self.header), limits.max_headers_bytes
            # Copy at most the header bound, never the whole delivery.
            self.header += memoryview(data)[: limit + 4 - held]
            line_end = self.header.find(b"\n", held)
            if self.classified is None and line_end >= 0:
                request_line = self.header[:line_end].rstrip(b"\r").split(b" ")
                self.classified = len(request_line) == 3 and request_line[1].decode(
                    "latin-1"
                ).startswith(_NATIVE_PATHS)
                if not self.classified:
                    first, self.header = bytes(self.header[:held]), bytearray()
                    if first:
                        self.forward(first)
                    if not self.transport.is_closing():
                        self.forward(data)
                    return
                try:
                    self.native_lease = responder.reserve()
                    self.native_lease.deadline = min(
                        self.native_lease.deadline, self.header_deadline
                    )
                    if self.native_lease.remaining_seconds <= 0:
                        raise ValueError("Pairing deadline expired")
                except Exception:
                    self.reject(503)
                    return
            end = self.header.find(b"\r\n\r\n", max(0, held - 3))
            if end < 0 and len(self.header) <= limit:
                return
            if end < 0 or end + 4 > limit:
                self.reject()
                return
            self.native_header_bytes = bytes(self.header[: end + 4])
            self.header.clear()
            if self.ws_protocol_class is None or not valid_upgrade(
                self.native_header_bytes
            ):
                self.reject()
                return
            super().data_received(self.native_header_bytes)
            if self.native_lease is not None:
                self.reject()
            elif end + 4 - held < len(data) and not self.transport.is_closing():
                carrier = cast(Any, self.transport.get_protocol())
                carrier.take_delivery(data, end + 4 - held)

        def forward(self, data: bytes) -> None:
            """Ordinary HTTP: keep the timer through the first complete header."""
            super().data_received(data)
            if self.conn.their_state is not IDLE:
                self.decision_timer.cancel()

        def handle_websocket_upgrade(self, event: Any) -> None:
            if (
                self.native_lease is None
                or self.ws_protocol_class is None
                or self.cycle is not None
            ):
                self.reject()
                return
            self.ws_protocol_class = cast(
                Any,
                partial(
                    self.ws_protocol_class,
                    lease=self.native_lease,
                    header_bytes=len(self.native_header_bytes),
                    initial_header=self.native_header_bytes,
                ),
            )
            self.decision_timer.cancel()
            try:
                super().handle_websocket_upgrade(event)
            except BaseException:
                self.release_lease()
                self.transport.abort()
                raise
            self.native_lease = cast(Any, None)

    return GuardedHTTP

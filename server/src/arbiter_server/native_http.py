"""Serve exactly one HTTP request from a verified private stream."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from h11 import (
    NEED_DATA,
    SERVER,
    Connection,
    Data,
    EndOfMessage,
    InformationalResponse,
    RemoteProtocolError,
    Request,
    Response,
)
from starlette.types import ASGIApp, Message

from .authority import AuthorityBusy
from .errors import OperationError, log_unexpected
from .http_work import AdmittedWork, HTTPWork
from .limits import NativeTransportLimitsConfig
from .live_authority import (
    Caller,
    NotPermitted,
    coordinator,
    read_permission,
    refresh_contact,
)
from .native_stream import CHUNK, NativeTLS, TLSStream
from .pairing_carrier import EXCHANGE_TIMEOUT, PairingProtocol

LOGGER = logging.getLogger(__name__)

# How long a reply may make no progress, in seconds. A running operation has its
# own timeout and is not idle.
IDLE_TIMEOUT = 300.0


class _PrivateRequest:
    """Frame one request and its reply.

    The stream carries one direction at a time, so an application reads its
    request before it replies, or does not read it at all. Once a reply has
    started, ``receive`` only waits for its end.

    The receipt deadline of the carrier runs until the whole request is here.
    After that only a reply without progress has a limit. A reply that comes
    before the whole request stays under the receipt deadline.
    """

    def __init__(self, stream: TLSStream, max_headers: int, max_body: int) -> None:
        self.stream = stream
        self.max_headers, self.max_body = max_headers, max_body
        self.parser = Connection(SERVER, max_incomplete_event_size=max_headers)
        self.body_bytes = 0
        self.has_body = self.head = self.body_complete = False
        self.failed = self.gone = self.replying = self.replied = False
        # Who ended a request without a complete reply: its connection, or an
        # unexpected failure of this server.
        self.lost = self.error = False
        self.status = 0  # Of a reply that the server has begun to send.
        self.ended = asyncio.Event()

    def _next_event(self) -> Any:
        """Name an error of the client here, so that nobody logs it as our own."""
        try:
            return self.parser.next_event()
        except RemoteProtocolError as exc:
            raise ValueError("Invalid private request framing") from exc

    async def read_header(self) -> Request:
        """Return the complete header of an acceptable request."""
        size = 0
        while (event := self._next_event()) is NEED_DATA:
            data = await self.stream.read()
            size += len(data)
            self.parser.receive_data(data)
        behind = len(self.parser.trailing_data[0])
        if not isinstance(event, Request) or size - behind > self.max_headers:
            raise ValueError("Invalid private request header")
        headers = dict(event.headers)
        length = int(headers.get(b"content-length", b"0"))
        chunked = b"transfer-encoding" in headers
        self.has_body, self.head = chunked or length > 0, event.method == b"HEAD"
        if (
            event.http_version != b"1.1"
            or event.method == b"CONNECT"
            or not event.target.startswith(b"/")
            or b"upgrade" in headers
            or (chunked and b"content-length" in headers)
            or length > self.max_body
            or (behind and not self.has_body)
        ):
            raise ValueError("Private request form is not accepted")
        if not self.has_body:
            self.stream.carrier.set_deadline(None)
        return event

    async def receive(self) -> Message:
        if self.body_complete or self.replying:
            await self.ended.wait()
            return {"type": "http.disconnect"}
        if self.gone:
            return {"type": "http.disconnect"}
        self._check()
        try:
            if self.has_body and self.parser.they_are_waiting_for_100_continue:
                await self._write(InformationalResponse(status_code=100, headers=[]))
            # One message for all that is here. A body can come in tiny chunks.
            body = bytearray()
            while True:
                event = self._next_event()
                if isinstance(event, Data):
                    body += event.data
                    self.body_bytes += len(event.data)
                    if self.body_bytes > self.max_body:
                        raise ValueError("Private request body exceeds the size limit")
                elif event is not NEED_DATA:
                    break
                elif body:
                    return {
                        "type": "http.request",
                        "body": bytes(body),
                        "more_body": True,
                    }
                elif data := await self._read_body():
                    self.parser.receive_data(data)
                else:
                    self.failed = self.gone = self.lost = True
                    return {"type": "http.disconnect"}
            # Trailers could change what was already checked. More bytes would
            # be a second request.
            if (
                not isinstance(event, EndOfMessage)
                or list(event.headers)
                or self.parser.trailing_data[0]
            ):
                raise ValueError("Invalid end of private request")
            if self.has_body:
                # This fails if the deadline has passed, even a moment ago.
                self.stream.carrier.set_deadline(None)
        except BaseException:
            self.failed = self.lost = True
            raise
        self.body_complete = True
        return {"type": "http.request", "body": bytes(body), "more_body": False}

    async def _read_body(self) -> bytes:
        """Return nothing when the client has gone, or its stream has failed."""
        try:
            return await self.stream.read()
        except Exception:
            if not self.stream.carrier.closed:
                raise
            return b""

    async def send(self, message: Message) -> None:
        if self.gone:
            return  # As in Uvicorn: nobody is left to hear it.
        self._check()
        if message["type"] == "http.response.start":
            self.replying = True
            headers = [
                (name, value)
                for name, value in message.get("headers", ())
                if name.lower() != b"connection"
            ]
            headers.append((b"connection", b"close"))
            await self._write(Response(status_code=message["status"], headers=headers))
            return
        if message["type"] != "http.response.body":
            self.failed = True
            raise ValueError("Unsupported private response message")
        body = b"" if self.head else message.get("body", b"")
        for start in range(0, len(body), CHUNK):
            await self._write(Data(data=body[start : start + CHUNK]))
        if not message.get("more_body", False):
            await self._write(EndOfMessage())
            self.replied = True
            self.ended.set()

    def _check(self) -> None:
        # A request that broke its framing gets no reply, whatever the
        # application makes of the error.
        if self.failed:
            raise ValueError("Private request failed")

    async def _write(self, event: Any) -> None:
        try:
            wire = self.parser.send(event) or b""
            if isinstance(event, Response) and len(wire) > self.max_headers:
                raise ValueError("Private response header exceeds the size limit")
            await self._put(wire, event)
        except BaseException:
            self.failed = True
            self.ended.set()
            raise

    async def _put(self, wire: bytes, event: Any) -> None:
        """Send it, or note that the connection or a change has stopped it."""
        carrier = self.stream.carrier
        timed = not self.has_body or self.body_complete
        try:
            for start in range(0, len(wire), CHUNK):
                if timed:
                    carrier.set_deadline(IDLE_TIMEOUT)
                # A reply that needs to go on during a change ends here, also if
                # the change fails before the encrypted bytes are ready.
                if carrier.token is not None:
                    carrier.token.check()
                if isinstance(event, Response):
                    # Before the write, because its header can arrive although the
                    # wait after it is cut.
                    self.status = event.status_code
                await self.stream.write(wire[start : start + CHUNK])
            if timed:
                carrier.set_deadline(None)
        except BaseException:
            self.lost = True
            carrier.abort()
            raise


async def serve_request(
    private: _PrivateRequest,
    app: ASGIApp,
    work: HTTPWork,
    *,
    admit: Callable[[AdmittedWork], Awaitable[Caller]] | None = None,
) -> None:
    """Run ``app`` for one request that already owns a worker.

    Nothing here explains a refusal to the client. An invalid request, a full
    worker pool and a failed application end the connection without a reply of
    their own. An application that handles its failure can still send one, such as
    a general ``500``.
    ``scope["arbiter.work"]`` is the worker that the application must use.
    ``admit`` checks the live enrollment on that worker, before the body, and its
    result is ``scope["arbiter.caller"]``. Nothing else can set that value.
    """
    request = await private.read_header()
    path, _, query = request.target.partition(b"?")
    stream = private.stream
    carrier, lease = stream.carrier, stream.carrier.lease
    assert lease is not None
    release = lease.hold()

    def finished() -> None:
        if carrier.token is not None:
            carrier.token.worker_ended()
        release()

    try:
        async with work.admit(on_finished=finished) as admitted:
            caller = {} if admit is None else {"arbiter.caller": await admit(admitted)}
            await app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0", "spec_version": "2.3"},
                    "http_version": "1.1",
                    "method": request.method.decode("ascii"),
                    "scheme": "https",
                    "path": unquote(path.decode("ascii")),
                    "raw_path": path,
                    "query_string": query,
                    "root_path": "",
                    "headers": list(request.headers),
                    "client": None,
                    "server": None,
                    "arbiter.work": admitted,
                    **caller,
                },
                private.receive,
                private.send,
            )
            if private.failed or not private.replied:
                raise ValueError("Private request got no complete reply")
    except (NotPermitted, AuthorityBusy):
        raise
    except Exception as exc:
        full = isinstance(exc, OperationError) and exc.code == "resource_exhausted"
        if not private.lost and not full:
            private.error = True
            log_unexpected(LOGGER, exc)
        # A framework raises the error again after its own complete ``500``. The
        # client still gets that reply to its end.
        if not private.replied:
            raise
    # The transport can still hold the end of the reply for a slow client.
    seconds = IDLE_TIMEOUT
    if private.has_body and not private.body_complete:
        stream.carrier.discard_input = True
        seconds = min(EXCHANGE_TIMEOUT, lease.remaining_seconds)
    stream.carrier.set_deadline(seconds)
    # The reply is complete here. A client that hangs up as soon as it has the
    # close notification cancels this call, which is not a failed request.
    await stream.close()


def private_requests(
    root: Path,
    app: ASGIApp,
    work: HTTPWork,
    limits: NativeTransportLimitsConfig,
    *,
    max_body: int,
) -> Callable[[PairingProtocol], Awaitable[None]]:
    """Serve ``app`` to enrolled clients. Private test peers use this only."""
    live = coordinator(root)

    async def serve(carrier: PairingProtocol) -> None:
        stream = await NativeTLS.accept(carrier, root)
        client = stream.candidate
        refusal: str | None = None
        private = _PrivateRequest(stream, limits.max_headers_bytes, max_body)

        async def admit(admitted: AdmittedWork) -> Caller:
            permission = await admitted.run(
                lambda _bridge: read_permission(root, live, client)
            )
            # No await between the snapshot's return and its token.
            token = live.admit(
                client.enrollment_id, permission.epoch, carrier, permission.grants
            )
            token.working = True  # Until the worker that just answered has ended.
            if permission.contact_due:

                def refresh(_bridge: object = None) -> bool:
                    return refresh_contact(
                        root, live, client.enrollment_id, permission.contact
                    )

                if not await admitted.run(refresh):
                    admitted.at_end = refresh  # Once more, then never.
            return Caller(
                client.server_id,
                client.agent_id,
                client.enrollment_id,
                client.certificate_sha256,
                token,
            )

        try:
            await serve_request(private, app, work, admit=admit)
        except NotPermitted:
            refusal = "not permitted"
            raise
        except (AuthorityBusy, OperationError):
            refusal = "busy"
            raise
        finally:
            # A failed write ends the carrier and cancels this task, so only the
            # token still knows the reason.
            token = carrier.token
            revoked = token is not None and token.revoked
            if revoked:
                outcome = "access removed"
            elif private.error:
                outcome = "error"
            elif refusal is not None:
                outcome = refusal
            elif token is not None and token.waited:
                outcome = "busy"
            else:
                outcome = "connection ended" if private.status else "no reply"
            if private.replied and not revoked:
                outcome = f"status {private.status}"
            elif private.status:
                # The client can have none, a part or even all of the reply.
                outcome = f"status {private.status}, then {outcome}"
            # Only these two values. A client controls neither of them.
            LOGGER.info(
                "native request: enrollment %s: %s", client.enrollment_id, outcome
            )

    return serve

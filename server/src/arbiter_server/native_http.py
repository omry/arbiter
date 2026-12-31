"""Serve exactly one HTTP request from a verified private stream."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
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
    Request,
    Response,
)
from starlette.types import ASGIApp, Message

from .http_work import HTTPWork
from .limits import NativeTransportLimitsConfig
from .native_stream import NativeTLS, TLSStream
from .pairing_carrier import PairingProtocol


class _PrivateRequest:
    """Frame one request and its reply.

    The stream carries one direction at a time, so an application reads its
    request before it replies, or does not read it at all. Once a reply has
    started, ``receive`` only waits for its end.
    """

    def __init__(self, stream: TLSStream, max_headers: int, max_body: int) -> None:
        self.stream = stream
        self.max_headers, self.max_body = max_headers, max_body
        self.parser = Connection(SERVER, max_incomplete_event_size=max_headers)
        self.body_bytes = 0
        self.has_body = self.head = self.body_complete = False
        self.failed = self.gone = self.replying = False
        self.replied = asyncio.Event()

    async def read_header(self) -> Request:
        """Return the complete header of an acceptable request."""
        size = 0
        while (event := self.parser.next_event()) is NEED_DATA:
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
        return event

    async def receive(self) -> Message:
        if self.body_complete or self.replying:
            await self.replied.wait()
            return {"type": "http.disconnect"}
        if self.gone:
            return {"type": "http.disconnect"}
        self._check()
        try:
            if self.has_body and self.parser.they_are_waiting_for_100_continue:
                await self._write(InformationalResponse(status_code=100, headers=[]))
            while (event := self.parser.next_event()) is NEED_DATA:
                if not (data := await self._read_body()):
                    self.failed = self.gone = True
                    return {"type": "http.disconnect"}
                self.parser.receive_data(data)
            if isinstance(event, Data):
                self.body_bytes += len(event.data)
                if self.body_bytes > self.max_body:
                    raise ValueError("Private request body exceeds the size limit")
                body = bytes(event.data)
                return {"type": "http.request", "body": body, "more_body": True}
            # Trailers could change what was already checked. More bytes would
            # be a second request.
            if (
                not isinstance(event, EndOfMessage)
                or list(event.headers)
                or self.parser.trailing_data[0]
            ):
                raise ValueError("Invalid end of private request")
        except BaseException:
            self.failed = True
            raise
        self.body_complete = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _read_body(self) -> bytes:
        """Return nothing when the client has gone, in whatever way."""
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
        if (body := message.get("body", b"")) and not self.head:
            await self._write(Data(data=body))
        if not message.get("more_body", False):
            await self._write(EndOfMessage())
            self.replied.set()

    def _check(self) -> None:
        # A request that broke its framing gets no reply, whatever the
        # application makes of the error.
        if self.failed:
            raise ValueError("Private request failed")

    async def _write(self, event: Any) -> None:
        try:
            if wire := self.parser.send(event):
                await self.stream.write(wire)
        except BaseException:
            self.failed = True
            raise


async def serve_request(
    stream: TLSStream,
    app: ASGIApp,
    work: HTTPWork,
    *,
    max_headers: int,
    max_body: int,
) -> None:
    """Run ``app`` for one request that already owns a worker.

    Nothing here explains a refusal to the client. An invalid request, a full
    worker pool and a failed application end the connection without a reply,
    because no check of the client's live enrollment has allowed one.
    ``scope["arbiter.work"]`` is the worker that the application must use.
    """
    private = _PrivateRequest(stream, max_headers, max_body)
    request = await private.read_header()
    path, _, query = request.target.partition(b"?")
    async with work.admit(on_finished=stream.carrier.hold()) as admitted:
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
            },
            private.receive,
            private.send,
        )
    if private.failed or not private.replied.is_set():
        raise ValueError("Private request got no complete reply")
    if private.has_body and not private.body_complete:
        stream.carrier.discard_input = True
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

    async def serve(carrier: PairingProtocol) -> None:
        await serve_request(
            await NativeTLS.accept(carrier, root),
            app,
            work,
            max_headers=limits.max_headers_bytes,
            max_body=max_body,
        )

    return serve

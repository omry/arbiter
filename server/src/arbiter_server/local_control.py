"""One bounded administrative exchange, authenticated by the local OS."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
import ctypes
from errno import ECONNABORTED, EMFILE, ENFILE, ENOBUFS, ENOMEM
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat
import struct
import sys
import time
from typing import Any, AsyncGenerator, cast

from . import authority as a
from .live_authority import (
    DENIAL_SECONDS,
    check_enrollment_id,
    coordinator,
    parse_grant,
)

MAX_MESSAGE = 64 * 1024
MAX_CONNECTIONS = 16
EXCHANGE_TIMEOUT = 10
_TRANSIENT = {ECONNABORTED, EMFILE, ENFILE, ENOBUFS, ENOMEM}
# These take access away, so they go before other work. The fields they need.
_URGENT = {"deny": {"enrollment_id"}, "grant-remove": {"enrollment_id", "grant"}}
EnrollmentDispatch = Callable[[str, dict[str, object]], dict[str, object]]


def _socket_identity(path: Path) -> tuple[int, int]:
    a._root(path.parent, create=False)
    info = path.lstat()
    if (
        not stat.S_ISSOCK(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or info.st_nlink != 1
    ):
        raise a.AuthorityError("unsafe local control endpoint")
    return info.st_dev, info.st_ino


def _peer_uid(peer: Any) -> int:
    if sys.platform.startswith("linux"):
        credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        return struct.unpack("iII", credentials)[1]
    if sys.platform.startswith(("darwin", "freebsd", "openbsd", "netbsd")):
        libc = ctypes.CDLL(None, use_errno=True)
        getpeereid = libc.getpeereid
        getpeereid.argtypes = [
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
        ]
        getpeereid.restype = ctypes.c_int
        uid, gid = ctypes.c_uint(), ctypes.c_uint()
        if getpeereid(peer.fileno(), ctypes.byref(uid), ctypes.byref(gid)):
            raise OSError(ctypes.get_errno(), "getpeereid failed")
        return uid.value
    raise a.AuthorityError("native local peer verification is unavailable")


def _frame(value: dict[str, object]) -> bytes:
    data = json.dumps(value, separators=(",", ":")).encode()
    if len(data) > MAX_MESSAGE:
        raise a.AuthorityError("local control message is too large")
    return struct.pack("!I", len(data)) + data


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise a.AuthorityError("duplicate local control field")
        result[key] = value
    return result


def _decode(data: bytes) -> dict[str, Any]:
    try:
        value = json.loads(data, object_pairs_hook=_unique)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise a.AuthorityError("invalid local control message") from exc


def _receive(peer: socket.socket, count: int, deadline: float) -> bytes:
    data = bytearray()
    while len(data) < count:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("local control exchange timed out")
        peer.settimeout(remaining)
        chunk = peer.recv(count - len(data))
        if not chunk:
            raise a.AuthorityError("local control connection closed")
        data.extend(chunk)
    return bytes(data)


def request(
    state_dir: Path, action: str, recovery_file: Path | None, reuse: bool
) -> dict[str, Any]:
    root = a._root(state_dir, create=False)
    value: dict[str, object] = {"root": str(root), "action": action}
    if action == "init":
        if recovery_file is None:
            raise a.AuthorityError(
                "select an external private --recovery-file destination"
            )
        value.update(
            recovery_file=str(recovery_file.expanduser().absolute()), reuse=reuse
        )
    return _exchange(root, value)


def enrollment_request(
    state_dir: Path, command: str, arguments: dict[str, object]
) -> dict[str, Any]:
    root = a._root(state_dir, create=False)
    return _exchange(
        root,
        {
            "root": str(root),
            "action": "enrollment",
            "command": command,
            "arguments": arguments,
        },
    )


def _exchange(root: Path, value: dict[str, object]) -> dict[str, Any]:
    if os.name == "nt":
        from .windows_control import request as windows_request

        return windows_request(root, value)
    endpoint = root / "control.sock"
    identity = _socket_identity(endpoint)
    with socket.socket(socket.AF_UNIX) as peer:
        deadline = time.monotonic() + EXCHANGE_TIMEOUT
        peer.settimeout(EXCHANGE_TIMEOUT)
        peer.connect(str(endpoint))
        if _peer_uid(peer) != os.geteuid() or _socket_identity(endpoint) != identity:
            raise a.AuthorityError("local control server identity changed")
        peer.sendall(_frame(value))
        size = struct.unpack("!I", _receive(peer, 4, deadline))[0]
        if size > MAX_MESSAGE:
            raise a.AuthorityError("local control message is too large")
        reply = _decode(_receive(peer, size, deadline))
    return _result(reply)


def _result(reply: dict[str, Any]) -> dict[str, Any]:
    if reply.get("ok") is not True:
        raise a.AuthorityError(str(reply.get("error", "local control failed")))
    result = reply.get("result")
    if not isinstance(result, dict) or type(result.get("initialized")) is not bool:
        raise a.AuthorityError("invalid local control result")
    return result


class _Listener(socket.socket):
    def __init__(self) -> None:
        super().__init__(socket.AF_UNIX, socket.SOCK_STREAM)
        self.pending: set[socket.socket] = set()

    def accept(self) -> tuple[socket.socket, Any]:
        peer, address = super().accept()
        # Own the descriptor before sock_accept's future can be cancelled.
        self.pending.add(peer)
        return peer, address


class _Protocol(asyncio.StreamReaderProtocol):
    """Keep even admission-rejected transports alive until connection_lost."""

    def __init__(self, control: LocalControl) -> None:
        self.control = control
        self.transport: asyncio.Transport | None = None
        super().__init__(asyncio.StreamReader(limit=MAX_MESSAGE), control.accept)

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = cast(asyncio.Transport, transport)
        self.control.transports.add(self.transport)
        self.control.drained.clear()
        super().connection_made(transport)

    def connection_lost(self, exc: Exception | None) -> None:
        try:
            super().connection_lost(exc)
        finally:
            if self.transport is not None:
                self.control.transports.discard(self.transport)
                self.transport = None
            if not self.control.transports:
                self.control.drained.set()


class AuthorityControl:
    """Shared dispatch and actual-work ownership for OS-authenticated controls."""

    def __init__(
        self, root: Path, enrollment_control: EnrollmentDispatch | None = None
    ) -> None:
        self.root = a._root(root, create=False)
        self.work: asyncio.Task[dict[str, Any]] | None = None
        self.enrollment_control = enrollment_control
        self.live = coordinator(self.root)

    def dispatch(self, value: dict[str, Any]) -> dict[str, Any]:
        action = value.get("action")
        if action == "owner-issuer":
            from .owner_issuers import control

            if (
                set(value) != {"root", "action", "command", "arguments"}
                or value["root"] != str(self.root)
                or not isinstance(value["command"], str)
                or not isinstance(value["arguments"], dict)
            ):
                raise a.AuthorityError("invalid owner-issuer control request")
            return control(
                self.root, value["command"], value["arguments"], running=True
            )
        if action == "enrollment":
            if (
                set(value) != {"root", "action", "command", "arguments"}
                or value["root"] != str(self.root)
                or not isinstance(value["command"], str)
                or not isinstance(value["arguments"], dict)
                or self.enrollment_control is None
            ):
                raise a.AuthorityError("invalid enrollment control request")
            if a._running_record(self.root) is None:
                raise a.AuthorityError(
                    "initialize server authority before opening enrollment"
                )
            if value["command"] == "list-enrolled":
                from .live_authority import list_enrolled

                return list_enrolled(self.root, value["arguments"])
            return self.enrollment_control(value["command"], value["arguments"])
        keys = (
            {"root", "action", "recovery_file", "reuse"}
            if action == "init"
            else {"root", "action"}
        )
        if value.get("root") != str(self.root) or set(value) != keys:
            raise a.AuthorityError("invalid local control request")
        if action == "init":
            if (
                not isinstance(value["recovery_file"], str)
                or type(value["reuse"]) is not bool
            ):
                raise a.AuthorityError("invalid local setup arguments")
            with self.live.writer():
                record = a._initialize_locked(
                    self.root, Path(value["recovery_file"]), value["reuse"]
                )
        elif action == "status":
            record = a._running_record(self.root)
        else:
            raise a.AuthorityError("unsupported local control action")
        return record.to_dict() if record else {"initialized": False}

    @property
    def busy(self) -> bool:
        return self.work is not None and not self.work.done()

    async def response(self, value: dict[str, Any]) -> dict[str, object]:
        if value.get("action") == "enrollment" and str(value.get("command")) in _URGENT:
            try:
                self.work = await self._urgent(value)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        elif self.busy or self.live.denial_waits:
            return {
                "ok": False,
                "error": "local authority work is busy; try again later",
            }
        else:
            self.work = asyncio.create_task(asyncio.to_thread(self.dispatch, value))
        self.work.add_done_callback(
            lambda done: done.exception() if not done.cancelled() else None
        )
        try:
            return {"ok": True, "result": await asyncio.shield(self.work)}
        except (OSError, ValueError, sqlite3.Error) as exc:
            return {"ok": False, "error": str(exc)}

    async def _urgent(self, value: dict[str, Any]) -> asyncio.Task[dict[str, Any]]:
        """Wait only for work that already runs, then start before anything new."""
        arguments = value.get("arguments")
        if (
            set(value) != {"root", "action", "command", "arguments"}
            or value["root"] != str(self.root)
            or not isinstance(arguments, dict)
            or set(arguments) != _URGENT[value["command"]]
        ):
            raise a.AuthorityError("invalid enrollment control request")
        enrollment = check_enrollment_id(arguments["enrollment_id"])
        grant = parse_grant(arguments["grant"]) if "grant" in arguments else None
        deadline = time.monotonic() + DENIAL_SECONDS
        with self.live.denial_place():
            while self.busy or not self.live.reserve_denial():
                if time.monotonic() >= deadline:
                    raise a.AuthorityBusy(
                        "authority work is busy; access was not changed"
                    )
                await asyncio.sleep(0.01)
            # No await between the reservation and its owner.
            return asyncio.create_task(
                self.live.take_away(self.root, enrollment, grant, deadline)
            )

    async def finish_work(self) -> bool:
        cancelled = False
        while self.work is not None and not self.work.done():
            try:
                await asyncio.shield(self.work)
            except asyncio.CancelledError:
                cancelled = True
            except (OSError, ValueError, sqlite3.Error):
                pass
        return cancelled

    @staticmethod
    def acceptor_finished(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            task.get_loop().call_exception_handler(
                {"message": "Arbiter local control listener failed", "exception": error}
            )


class LocalControl(AuthorityControl):
    def __init__(
        self, root: Path, enrollment_control: EnrollmentDispatch | None = None
    ) -> None:
        super().__init__(root, enrollment_control)
        self.path = self.root / "control.sock"
        self.identity: tuple[int, int] | None = None
        self.listener: _Listener | None = None
        self.acceptor: asyncio.Task[None] | None = None
        self.connections: set[asyncio.StreamWriter] = set()
        self.handlers: set[asyncio.Task[Any]] = set()
        self.transports: set[asyncio.Transport] = set()
        self.drained = asyncio.Event()
        self.drained.set()
        self.closed = False

    async def start(self) -> None:
        # The caller already owns the persistent authority lock, so no other
        # legitimate instance for this exact root can own this stale socket.
        if self.path.exists() or self.path.is_symlink():
            _socket_identity(self.path)
            self.path.unlink()
        self.listener = _Listener()
        try:
            self.listener.bind(str(self.path))
        except OSError as exc:
            raise a.AuthorityError(
                f"cannot bind private control socket {self.path}; use a short local "
                f"server-data path on a Unix-socket-capable filesystem: {exc}"
            ) from exc
        self.path.chmod(0o600)
        self.identity = _socket_identity(self.path)
        self.listener.listen(MAX_CONNECTIONS)
        self.listener.setblocking(False)
        self.acceptor = asyncio.create_task(self.listen())
        self.acceptor.add_done_callback(self.acceptor_finished)

    async def listen(self) -> None:
        assert self.listener is not None
        loop = asyncio.get_running_loop()
        while not self.closed:
            peer = None
            try:
                peer, _ = await loop.sock_accept(self.listener)
                if self.closed or len(self.connections) >= MAX_CONNECTIONS:
                    peer.close()
                    continue
                await loop.connect_accepted_socket(lambda: _Protocol(self), peer)
            except OSError as exc:
                if peer is not None:
                    peer.close()
                if exc.errno not in _TRANSIENT:
                    raise
                await asyncio.sleep(1)
            except BaseException:
                if peer is not None:
                    peer.close()
                raise
            finally:
                if peer is not None:
                    self.listener.pending.discard(peer)

    def accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if self.closed or len(self.connections) >= MAX_CONNECTIONS:
            # No request task or reply queue for rejected connections. The
            # protocol retains the transport until its close callback runs.
            writer.transport.abort()
            return
        self.connections.add(writer)
        task = asyncio.create_task(self.handle(reader, writer))
        self.handlers.add(task)

        def finished(done: asyncio.Task[Any]) -> None:
            self.handlers.discard(done)
            # Cancellation may arrive before handle() executes its first line.
            self.connections.discard(writer)

        task.add_done_callback(finished)

    async def exchange(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if _peer_uid(writer.get_extra_info("socket")) != os.geteuid():
            raise a.AuthorityError("local control caller is not the instance user")
        if _socket_identity(self.path) != self.identity:
            raise a.AuthorityError("local control endpoint was replaced")
        size = struct.unpack("!I", await reader.readexactly(4))[0]
        if size > MAX_MESSAGE:
            raise a.AuthorityError("local control message is too large")
        value = _decode(await reader.readexactly(size))
        response = await self.response(value)
        writer.write(_frame(response))
        await writer.drain()

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await asyncio.wait_for(self.exchange(reader, writer), EXCHANGE_TIMEOUT)
        except (
            OSError,
            ValueError,
            sqlite3.Error,
            asyncio.IncompleteReadError,
            asyncio.TimeoutError,
        ):
            # Invalid or unauthenticated callers receive no state or error text.
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, asyncio.CancelledError):
                pass

    async def close(self) -> None:
        self.closed = True
        # Own and join the accept operation as well as established transports.
        # asyncio.Server can leave an already-scheduled accept task creating a
        # transport after Server.close(), before connection_made can track it.
        if self.listener is not None:
            self.listener.close()
        if self.acceptor is not None:
            self.acceptor.cancel()
            await asyncio.gather(self.acceptor, return_exceptions=True)
        if self.listener is not None:
            for peer in self.listener.pending:
                peer.close()
            self.listener.pending.clear()
        for transport in tuple(self.transports):
            transport.abort()
        for task in tuple(self.handlers):
            task.cancel()
        if self.handlers:
            await asyncio.gather(*self.handlers, return_exceptions=True)
        await self.drained.wait()
        cancelled = await self.finish_work()
        if self.identity is not None and self.path.exists():
            if _socket_identity(self.path) == self.identity:
                self.path.unlink()
        if cancelled:
            raise asyncio.CancelledError


@asynccontextmanager
async def running(
    root: Path, enrollment_control: EnrollmentDispatch | None = None
) -> AsyncGenerator[None, None]:
    if os.name == "nt":
        from .windows_control import WindowsControl

        control = WindowsControl(root, enrollment_control)
    else:
        control = LocalControl(root, enrollment_control)
    try:
        await control.start()
        yield
    finally:
        closing = asyncio.create_task(control.close())
        cancelled = False
        while not closing.done():
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                cancelled = True
        await closing
        if cancelled:
            raise asyncio.CancelledError

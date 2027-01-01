"""A real Go peer streams over the production listener, carrier and TLS pump."""

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import ssl
import subprocess
import threading
import time
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from OpenSSL import SSL
import pytest
from starlette.applications import Starlette
from wsproto import ConnectionType, WSConnection, events

from arbiter_server import authority, enrollment_receipt, generations, local_control
from arbiter_server.control_tls import ALPN as CONTROL_ALPN
from arbiter_server.credentials import AccessCandidate, is_accepted
from arbiter_server.limits import NativeTransportLimitsConfig
from arbiter_server.live_authority import INACTIVITY
from arbiter_server.artifacts import ClosedArtifactStore
from arbiter_server.blocking import BlockingOperationPool
from arbiter_server.http_work import HTTPWork
from arbiter_server.main import (
    HEALTH_ROUTE,
    _generate_self_signed_tls_certificate,
    main,
)
from arbiter_server import live_authority, native_http, native_stream, services
from arbiter_server.native_http import private_requests
from arbiter_server.native_stream import NATIVE_ALPN, NativeTLS
from arbiter_server.pairing_carrier import CONTROL_PATH, protocol_factory
from server.tests.integration.test_cli_entrypoint import (
    ClientCommand,
    current_go_client_binary,
    packaged_arbiter_client_command,
)
from server.tests.integration.test_installed_enrollment import (
    fragmented_passthrough,
    installed_journey,
)
from server.tests.unit.conftest import private_windows_test_parent, tmp_path
from server.tests.unit.test_artifact_http_admission import live_server
from server.tests.unit.test_enrollment_live import SendPlugin
from server.tests.unit.test_native_http_protocol import FakeRuntime, _client
from server.tests.unit.test_native_stream import client_connection, issue_access

SIZE = 1 << 20


def pattern(seed):
    row = bytes(range(256))
    return b"".join(
        bytes(byte ^ (block & 255) ^ seed for byte in row)
        for block in range(SIZE // 256)
    )


@pytest.mark.parametrize("outer_tls", [False, True], ids=["tcp", "outer-tls"])
@pytest.mark.parametrize(
    "mode",
    [
        "transfer",
        "slow-server",
        "slow-client",
        "handshakes",
        "abort",
        "refused",
        "wrong-key",
        "wrong-server",
    ],
)
def test_go_peer_streams_both_ways(
    tmp_path, private_windows_test_parent, mode, outer_tls
):
    if shutil.which("go") is None:
        pytest.skip("go is not installed")
    root = tmp_path / "server" / "authority"
    authority.initialize_authority(root, recovery_file=tmp_path / "operator.json")
    # A refused client holds a portable certificate of the same owner.
    access = issue_access(root, "portable" if mode == "refused" else "ok")
    if mode == "wrong-key":
        # The right certificate in the hands of someone without its key.
        access.key = issue_access(root).key
    limits = NativeTransportLimitsConfig()
    app = cast(Starlette, _client(tmp_path, native_transport=limits)._app)
    responder = app.state.pairing_responder
    upload, download = pattern(1), pattern(2)
    finished, partial, held, candidates = [], [], [], []

    async def handler(carrier):
        stream = await NativeTLS.accept(carrier, root)
        candidates.append(stream.candidate)
        seen = bytearray()
        while part := await stream.read():
            seen.extend(part)
            held.append(len(carrier.staged))
            if mode == "slow-server" and len(held) % 8 == 0:
                await asyncio.sleep(0.02)
        assert seen == upload
        if mode == "abort":
            await stream.write(download[: SIZE // 2])
            partial.append(True)
            raise ValueError("the server gives up")
        await stream.write(download)
        # The client checks the close notification. It can hang up as soon as it
        # has that, which cancels the rest of this handler.
        finished.append(True)
        await stream.close()

    options = {}
    if outer_tls:
        cert, key = tmp_path / "outer.pem", tmp_path / "outer.key"
        _generate_self_signed_tls_certificate(
            cert_path=cert, key_path=key, names=("127.0.0.1",)
        )
        options = {"ssl_certfile": str(cert), "ssl_keyfile": str(key)}
    key = access.key.private_bytes(
        serialization.Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    server_id = str(uuid4()) if mode == "wrong-server" else access.server_id
    # The application that production builds. Only the private stream is added.
    with live_server(
        app,
        http=app.state.native_http_protocol,
        ws=protocol_factory(responder, limits, continue_stream=handler),
        **options,
    ) as port:
        fixture = tmp_path / "public.json"
        scheme = "wss" if outer_tls else "ws"
        fixture.write_text(
            json.dumps(
                {
                    "URL": f"{scheme}://127.0.0.1:{port}{CONTROL_PATH}",
                    "Mode": mode,
                    "ServerID": server_id,
                    "Authority": base64.b64encode(access.authority).decode(),
                    "Access": base64.b64encode(access.certificate).decode(),
                    "Key": base64.b64encode(key).decode(),
                }
            )
        )
        result = subprocess.run(
            [
                "go",
                "test",
                "-count=1",
                "-v",
                "-run",
                "^TestPythonStreamPeer$",
                "./internal/identity",
            ],
            cwd=Path(__file__).parents[3] / "client" / "go-cli",
            env={**os.environ, "ARBITER_TEST_STREAM": str(fixture)},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "--- PASS: TestPythonStreamPeer" in result.stdout
        deadline = time.monotonic() + 5
        while responder._leases:
            assert time.monotonic() < deadline
            time.sleep(0.01)
    assert not responder._handshakes and not responder._pool._pending
    assert finished == (
        [] if mode in {"abort", "refused", "wrong-key", "wrong-server"} else [True]
    )
    assert partial == ([True] if mode == "abort" else [])
    if mode in {"refused", "wrong-key", "wrong-server"}:
        assert not candidates
        return
    assert max(held) <= limits.max_buffered_bytes
    digest = hashlib.sha256(access.certificate).hexdigest()
    assert set(candidates) == {
        AccessCandidate(access.server_id, access.agent_id, access.enrollment_id, digest)
    }
    assert is_accepted(candidates[0], digest)


def _server_answers(port, tls):
    """Start one native TLS handshake. Say whether the server answered it."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as peer:
        client = WSConnection(ConnectionType.CLIENT)
        peer.sendall(client.send(events.Request(host="localhost", target=CONTROL_PATH)))
        # A refusal can also arrive as a reset connection.
        with contextlib.suppress(ConnectionResetError):
            while data := peer.recv(65536):
                client.receive_data(data)
                for event in client.events():
                    if isinstance(event, events.BytesMessage):
                        return True
                    assert isinstance(event, events.AcceptConnection)
                    with pytest.raises(SSL.WantReadError):
                        tls.do_handshake()
                    hello = tls.bio_read(16384)
                    peer.sendall(client.send(events.BytesMessage(data=hello)))
        return False


@pytest.mark.parametrize("kind", ["ordinary", "control"])
@pytest.mark.parametrize("expired", [False, True])
def test_expired_server_certificate_refuses_only_native_handshakes(
    tmp_path, private_windows_test_parent, monkeypatch, expired, kind
):
    """Startup does not check the date, so an operator can still work locally."""
    root = tmp_path / "server" / "authority"

    class Earlier(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return datetime.now(tz) - timedelta(days=366)

    with monkeypatch.context() as patch:
        if expired:
            patch.setattr(authority, "datetime", Earlier)
        authority.initialize_authority(root, recovery_file=tmp_path / "operator.json")
    app = cast(Starlette, _client(tmp_path)._app)

    async def handler(carrier):
        await NativeTLS.accept(carrier, root)

    protocol = app.state.native_websocket_protocol
    if kind == "ordinary":
        protocol = protocol_factory(
            app.state.pairing_responder,
            app.state.native_transport_limits,
            continue_stream=handler,
        )
    with live_server(app, http=app.state.native_http_protocol, ws=protocol) as port:
        alpn = NATIVE_ALPN if kind == "ordinary" else CONTROL_ALPN
        assert _server_answers(port, client_connection(alpn)) is not expired
        health = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        health.request("GET", HEALTH_ROUTE)
        assert health.getresponse().status == 200
        health.close()
        assert local_control.request(root, "status", None, False)


SECRET = "private operation text"
PART = b"0123456789abcdef" * 64


class Relay:
    """An outer HTTPS proxy with its own certificate. It records all it can see."""

    def __init__(self, port, cert, key):
        self.upstream = port
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(cert, key)
        self.seen = bytearray()
        self.loop: Any = asyncio.new_event_loop()
        self.tasks: list[asyncio.Task] = []
        self.client: Any = None

    async def pump(self, reader, writer):
        try:
            while data := await reader.read(65536):
                self.seen.extend(data)
                writer.write(data)
                await writer.drain()
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    async def connected(self, reader, writer):
        self.client = writer
        upstream = await asyncio.open_connection("127.0.0.1", self.upstream)
        self.tasks += [
            self.loop.create_task(self.pump(reader, upstream[1])),
            self.loop.create_task(self.pump(upstream[0], writer)),
        ]

    def inject(self, frame):
        """Send one outer WebSocket frame. The server must be silent meanwhile."""
        self.loop.call_soon_threadsafe(self.client.write, frame)

    @contextmanager
    def running(self):
        start = asyncio.start_server(
            self.connected, "127.0.0.1", 0, ssl=self.context, ssl_shutdown_timeout=1
        )
        server = self.loop.run_until_complete(start)
        thread = threading.Thread(target=self.loop.run_forever)
        thread.start()
        try:
            yield server.sockets[0].getsockname()[1]
        finally:

            async def stop():
                server.close()
                for task in self.tasks:
                    task.cancel()
                await asyncio.gather(*self.tasks, return_exceptions=True)

            asyncio.run_coroutine_threadsafe(stop(), self.loop).result(timeout=5)
            self.loop.call_soon_threadsafe(self.loop.stop)
            thread.join(timeout=5)
            assert not thread.is_alive()
            self.loop.close()


async def read_request(stream):
    raw = bytearray()
    while b"\r\n\r\n" not in raw:
        raw += await stream.read()
    head, _, body = bytes(raw).partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    headers = {
        name.lower(): value
        for name, value in (line.split(": ", 1) for line in lines[1:])
    }
    while len(body) < int(headers.get("content-length", 0)):
        body += await stream.read()
    return lines[0], headers, body


class FilePlugin(SendPlugin):
    """It can also be asked to return a file."""

    def invoke_operation(self, operation, arguments, context):
        result = super().invoke_operation(operation, arguments, context)
        if arguments["text"] != "a file":
            return result
        return context.runtimes.require("echo", FakeRuntime).artifact_store.deliver(
            content=b"bytes", filename="a", content_type="text/plain", source={}
        )


def test_enrolled_client_uses_only_its_granted_account(
    tmp_path,
    private_windows_test_parent,
    packaged_arbiter_client_command: ClientCommand,
    monkeypatch,
    capsys,
):
    """Installed enrollment, the operator's commands and real private requests."""
    journey = installed_journey(
        tmp_path, packaged_arbiter_client_command, monkeypatch, "ok"
    )
    root = tmp_path / "server" / "authority"
    limits, plugin = NativeTransportLimitsConfig(), FilePlugin()
    app = cast(
        Starlette,
        _client(
            tmp_path,
            native_transport=limits,
            plugin=plugin,
            artifact_store=ClosedArtifactStore(),
        )._app,
    )
    serve = private_requests(
        root,
        app.state.private_application,
        app.state.http_work,
        limits,
        max_body=1024 * 1024,
    )
    carriers: list[Any] = []

    async def handler(carrier):
        carriers.append(carrier)  # Every connection that the client opens.
        await serve(carrier)

    cert, key = tmp_path / "grants.pem", tmp_path / "grants.key"
    _generate_self_signed_tls_certificate(
        cert_path=cert, key_path=key, names=("127.0.0.1",)
    )

    def operator(*command):
        capsys.readouterr()
        assert main(["enrollment", *command, "--state-dir", str(root)]) == 0
        return json.loads(capsys.readouterr().out)

    with live_server(
        app,
        http=app.state.native_http_protocol,
        ws=protocol_factory(
            app.state.pairing_responder, limits, continue_stream=handler
        ),
        ssl_certfile=str(cert),
        ssl_keyfile=str(key),
    ) as port:

        def client(mode, account="primary"):
            run_http_peer(
                tmp_path,
                {
                    "URL": f"https://127.0.0.1:{port}",
                    "Mode": mode,
                    "Account": account,
                    "Directory": str(journey["directory"]),
                    "Selector": journey["selector"],
                },
            )

        (listed,) = operator("list", "--enrolled")["enrollments"]
        exact = ["--enrollment-id", listed["enrollment_id"]]
        grant = [*exact, "--grant", "echo/primary"]
        assert listed["grants"] == []
        client("hidden")
        client("nothing-shown")
        assert operator("grant", "add", *grant)["result"] == "added"
        client("shown")
        client("granted")
        client("no-file")
        client("hidden", "other")
        # Three calls run on three connections. All of them lose the access at
        # once, although the upstream still blocks. None is sent again.
        plugin.finish.clear()
        before = len(carriers)
        with ThreadPoolExecutor(1) as pool:
            several = pool.submit(client, "several-cut")
            try:
                wait_until(lambda: len(plugin.calls) == 5 or several.done())
                assert not several.done(), several.exception()
                assert operator("grant", "remove", *grant)["result"] == "removed"
                several.result()
                assert len(carriers) == before + 3
                assert len(app.state.http_work._pool._pending) == 3
            finally:
                plugin.finish.set()
        client("hidden")
        client("nothing-shown")
        operator("grant", "add", *grant)
        operator("deny", *exact)
        client("no-access")
    assert plugin.calls == [
        {"account": "primary", "text": text}
        for text in (SECRET, "a file", "blocked", "blocked", "blocked")
    ]
    assert not list(tmp_path.glob("**/artifacts"))


def enroll_access(root):
    """An issued certificate with the live row that activation writes for it."""
    access = issue_access(root)
    now = int(time.time())
    active = generations._control(root / generations.ACTIVE)
    assert active is not None
    with contextlib.closing(
        sqlite3.connect(generations._database(root, active["active"]))
    ) as db:
        db.execute(
            "INSERT INTO enrollments VALUES (?, x'00', 0, ?, ?, 'r', ?, ?, ?, 1)",
            (
                access.enrollment_id,
                now + INACTIVITY,
                access.enrollment_id,
                access.server_id,
                hashlib.sha256(access.certificate).hexdigest(),
                now,
            ),
        )
        db.execute(
            "INSERT INTO agent_enrollments VALUES (?, ?)",
            (access.agent_id, access.enrollment_id),
        )
        db.commit()
    return access


def local_grant(root, access):
    """Grant the one configured account while the server does not run yet."""
    active = generations._control(root / generations.ACTIVE)
    assert active is not None
    with contextlib.closing(
        sqlite3.connect(generations._database(root, active["active"]))
    ) as db:
        db.execute(
            "INSERT INTO enrollment_grants VALUES (?, 'echo', 'primary')",
            (access.enrollment_id,),
        )
        db.commit()


def run_http_peer(tmp_path, fields):
    fixture = tmp_path / "http.json"
    fixture.write_text(json.dumps({"Path": CONTROL_PATH, "Secret": SECRET, **fields}))
    result = subprocess.run(
        [
            "go",
            "test",
            "-count=1",
            "-v",
            "-run",
            "^TestPythonNativeHTTPPeer$",
            "./internal/identity",
        ],
        cwd=Path(__file__).parents[3] / "client" / "go-cli",
        env={**os.environ, "ARBITER_TEST_NATIVE_HTTP": str(fixture)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "--- PASS: TestPythonNativeHTTPPeer" in result.stdout


async def answer(stream, requests, delay=0):
    """Serve the one HTTP request of a private connection."""
    line, headers, body = await read_request(stream)
    requests.append((line, headers, body))
    await asyncio.sleep(delay)
    reply = json.dumps({"seen": json.loads(body)["args"]["body"]}).encode()
    await stream.write(
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        b"Connection: close\r\nContent-Length: %d\r\n\r\n%s" % (len(reply), reply)
    )
    await stream.close()


@pytest.mark.parametrize(
    "mode",
    [
        "ok",
        "large",
        "wrong-server",
        "refused",
        "notify",
        "abrupt",
        "proxy-close",
        "connect",
        "long-call",
        "cancel",
        "first-header",
        "idle",
        "progress",
        "cut-body",
    ],
)
def test_go_http_client_through_an_untrusted_proxy(
    tmp_path, private_windows_test_parent, mode
):
    if shutil.which("go") is None:
        pytest.skip("go is not installed")
    root = tmp_path / "server" / "authority"
    authority.initialize_authority(root, recovery_file=tmp_path / "operator.json")
    access = issue_access(root, "portable" if mode == "refused" else "ok")
    limits = NativeTransportLimitsConfig()
    app = cast(Starlette, _client(tmp_path, native_transport=limits)._app)
    requests: list[Any] = []
    carriers = []

    async def handler(carrier):
        carriers.append(carrier)
        if mode == "connect":
            await asyncio.sleep(30)
        stream = await NativeTLS.accept(carrier, root)
        if mode in {"ok", "large", "long-call"}:
            await answer(stream, requests, 4 if mode == "long-call" else 0)
            return
        requests.append(await read_request(stream))
        if mode == "cancel":
            await asyncio.sleep(30)
        elif mode == "notify":
            await stream.close()
        elif mode == "abrupt":
            raise ValueError("the server gives up")
        elif mode == "proxy-close":
            relay.inject(b"\x88\x02\x03\xe8")
            await asyncio.sleep(30)
        elif mode == "first-header":
            while True:  # Pings are not progress.
                relay.inject(b"\x89\x00")
                await asyncio.sleep(0.1)
        await stream.write(
            b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: %d\r\n\r\n"
            % (12 * len(PART))
        )
        for index in range(12 if mode == "progress" else 1):
            await stream.write(PART)
            await asyncio.sleep(0.4)
        if mode == "idle":
            await asyncio.sleep(30)
        if mode == "cut-body":
            raise ValueError("the server gives up")
        await stream.close()

    cert, key = tmp_path / "outer.pem", tmp_path / "outer.key"
    _generate_self_signed_tls_certificate(
        cert_path=cert, key_path=key, names=("proxy.invalid",)
    )
    server_id = str(uuid4()) if mode == "wrong-server" else access.server_id
    private = access.key.private_bytes(
        serialization.Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    with live_server(
        app,
        http=app.state.native_http_protocol,
        ws=protocol_factory(
            app.state.pairing_responder, limits, continue_stream=handler
        ),
    ) as port:
        relay = Relay(port, cert, key)
        with relay.running() as outer:
            run_http_peer(
                tmp_path,
                {
                    "URL": f"https://127.0.0.1:{outer}",
                    "Mode": "ok" if mode == "large" else mode,
                    "ServerID": server_id,
                    "Authority": base64.b64encode(access.authority).decode(),
                    "Access": base64.b64encode(access.certificate).decode(),
                    "Key": base64.b64encode(private).decode(),
                    # More than the total that an unverified peer may send.
                    "Secret": SECRET * 30_000 if mode == "large" else SECRET,
                },
            )
            # Every end of the client frees the server at once.
            deadline = time.monotonic() + 5
            while app.state.pairing_responder._leases:
                assert time.monotonic() < deadline
                time.sleep(0.01)
    # Two calls use two connections. No other call is ever repeated.
    calls = 2 if mode in {"ok", "large", "first-header"} else 1
    assert len(carriers) == calls
    assert len(requests) == (
        0 if mode in {"wrong-server", "refused", "connect"} else calls
    )
    if mode == "ok":
        for line, headers, body in requests:
            assert line == "POST /api/v1/operations/smtp:send_email HTTP/1.1"
            assert set(headers) == {
                "host",
                "user-agent",
                "content-length",
                "accept",
                "content-type",
                "accept-encoding",
                "connection",
            }
            assert json.loads(body) == {"args": {"body": SECRET}}
    seen = bytes(relay.seen)
    assert seen.count(b"Sec-WebSocket-Key") == calls
    for private in (
        access.server_id.encode(),
        access.agent_id.encode(),
        access.enrollment_id.encode(),
        access.certificate,
        SECRET.encode(),
        b"/api/v1/operations",
        b"smtp",
    ):
        assert private not in seen


def test_enrolled_client_reaches_its_server_through_passthrough(
    tmp_path,
    private_windows_test_parent,
    packaged_arbiter_client_command: ClientCommand,
    monkeypatch,
    capsys,
):
    """The installed client enrolls. Its saved record then opens the connection."""
    journey = installed_journey(
        tmp_path, packaged_arbiter_client_command, monkeypatch, "ok"
    )
    root = tmp_path / "server" / "authority"
    limits = NativeTransportLimitsConfig()
    app = cast(Starlette, _client(tmp_path, native_transport=limits)._app)
    requests: list[Any] = []
    candidates = []

    async def handler(carrier):
        stream = await NativeTLS.accept(carrier, root)
        candidates.append(stream.candidate)
        await answer(stream, requests)

    # A new outer certificate and address do not change whom the client trusts.
    cert, key = tmp_path / "new.pem", tmp_path / "new.key"
    _generate_self_signed_tls_certificate(
        cert_path=cert, key_path=key, names=("moved.invalid",)
    )
    with (
        live_server(
            app,
            http=app.state.native_http_protocol,
            ws=protocol_factory(
                app.state.pairing_responder, limits, continue_stream=handler
            ),
            ssl_certfile=str(cert),
            ssl_keyfile=str(key),
        ) as port,
        fragmented_passthrough(port) as (outer, _),
    ):
        run_http_peer(
            tmp_path,
            {
                "URL": f"https://127.0.0.1:{outer}",
                "Mode": "ok",
                "Directory": str(journey["directory"]),
                "Selector": journey["selector"],
            },
        )
        capsys.readouterr()
        command = ["enrollment", "list", "--enrolled", "--state-dir", str(root)]
        assert main(command) == 0
        (listed,) = json.loads(capsys.readouterr().out)["enrollments"]
    assert len(requests) == 2 and len(set(candidates)) == 1
    # The operator finds this client by the selector that the client printed.
    assert listed["selector"] == journey["selector"]
    assert (listed["agent_id"], listed["enrollment_id"], listed["denied"]) == (
        candidates[0].agent_id,
        candidates[0].enrollment_id,
        False,
    )
    active = generations._control(root / generations.ACTIVE)
    assert active is not None
    with contextlib.closing(
        sqlite3.connect(generations._database(root, active["active"]))
    ) as db:
        assert db.execute(
            "SELECT server_id, access_sha256 FROM enrollments"
        ).fetchall() == [(candidates[0].server_id, candidates[0].certificate_sha256)]

    # The same client fetches its receipt again and again, over real connections.
    # Denied by its listed ID, it gets none any more.
    retrieved = []
    original = enrollment_receipt.retrieve

    def retrieve(*args):
        retrieved.append(True)
        return original(*args)

    monkeypatch.setattr(enrollment_receipt, "retrieve", retrieve)
    app = cast(Starlette, _client(tmp_path)._app)
    with (
        live_server(
            app,
            http=app.state.native_http_protocol,
            ws=app.state.native_websocket_protocol,
            ssl_certfile=str(cert),
            ssl_keyfile=str(key),
        ) as port,
        fragmented_passthrough(port) as (outer, _),
        ThreadPoolExecutor(1) as pool,
    ):
        client = pool.submit(
            run_http_peer,
            tmp_path,
            {
                "URL": f"https://127.0.0.1:{outer}",
                "Mode": "receipts-until-denied",
                "Directory": str(journey["directory"]),
                "Selector": journey["selector"],
            },
        )
        while len(retrieved) < 3 and not client.done():
            time.sleep(0.01)
        capsys.readouterr()
        deny = ["enrollment", "deny", "--state-dir", str(root)]
        assert main([*deny, "--enrollment-id", str(uuid4())]) == 1
        assert "no client has this enrollment ID" in capsys.readouterr().err
        assert main([*deny, "--enrollment-id", listed["enrollment_id"]]) == 0
        reply = json.loads(capsys.readouterr().out)
        assert reply["selector"] == journey["selector"] and reply["changed"] is True
        assert "permanent" in reply["notice"] and "existing API" in reply["notice"]
        assert main(command) == 0
        assert json.loads(capsys.readouterr().out)["enrollments"] == [
            {**listed, "denied": True}
        ]
        client.result()


@pytest.mark.parametrize("outer_tls", [False, True], ids=["proxy", "outer-tls"])
@pytest.mark.parametrize(
    "mode",
    [
        "ok",
        "large",
        "early-reply",
        "full",
        "cancel",
        "silent-body",
        "drip-body",
        "slow-upload",
        "long-call",
    ],
)
def test_go_request_owns_one_worker(
    tmp_path, private_windows_test_parent, monkeypatch, mode, outer_tls
):
    """The product's client and request reader, with an application of its own."""
    if shutil.which("go") is None:
        pytest.skip("go is not installed")
    root = tmp_path / "server" / "authority"
    authority.initialize_authority(root, recovery_file=tmp_path / "operator.json")
    access = enroll_access(root)
    limits = NativeTransportLimitsConfig()
    if mode in {"silent-body", "drip-body", "long-call"}:
        # The call below runs longer than both limits. They do not cover it.
        limits.request_receive_timeout = 2
        monkeypatch.setattr(native_http, "IDLE_TIMEOUT", 2)
    app = cast(Starlette, _client(tmp_path, native_transport=limits)._app)
    pool = BlockingOperationPool(1)
    work, calls, release = HTTPWork(pool), [], threading.Event()
    finished: list[bool] = []

    async def sink(scope, receive, send):
        async def read():
            body = b""
            while True:
                message = await receive()
                body += message["body"]
                if not message["more_body"]:
                    return body

        def operation(bridge):
            calls.append(scope["path"])
            if mode == "early-reply":
                error = {"code": "not_found", "message": "n" * 60_000}
                return 404, {"error": error}
            body = json.loads(bridge.call(read()))
            finished.append(True)
            if mode == "cancel":
                release.wait(30)
            if mode == "long-call":
                time.sleep(5)
            return 200, {"seen": body["args"]["body"]}

        status, reply = await scope["arbiter.work"].run(operation)
        body = json.dumps(reply).encode()
        headers = [(b"content-length", str(len(body)).encode())]
        await send(
            {"type": "http.response.start", "status": status, "headers": headers}
        )
        await send({"type": "http.response.body", "body": body})

    cert, key = tmp_path / "outer.pem", tmp_path / "outer.key"
    _generate_self_signed_tls_certificate(
        cert_path=cert, key_path=key, names=("127.0.0.1",)
    )
    private = access.key.private_bytes(
        serialization.Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    fields = {
        "Mode": {"large": "ok", "full": "abrupt"}.get(mode, mode),
        "ServerID": access.server_id,
        "Authority": base64.b64encode(access.authority).decode(),
        "Access": base64.b64encode(access.certificate).decode(),
        "Key": base64.b64encode(private).decode(),
        "Secret": SECRET * 30_000 if mode == "large" else SECRET,
    }
    if mode == "full":
        assert pool._slots.acquire(blocking=False)
    options = {"ssl_certfile": str(cert), "ssl_keyfile": str(key)} if outer_tls else {}
    handler = private_requests(root, sink, work, limits, max_body=1024 * 1024)
    with live_server(
        app,
        http=app.state.native_http_protocol,
        ws=protocol_factory(
            app.state.pairing_responder, limits, continue_stream=handler
        ),
        **options,
    ) as port:
        if outer_tls:
            run_http_peer(tmp_path, {"URL": f"https://127.0.0.1:{port}", **fields})
        else:
            with Relay(port, cert, key).running() as outer:
                run_http_peer(tmp_path, {"URL": f"https://127.0.0.1:{outer}", **fields})
        if mode == "cancel":
            # The client is gone. Its worker still runs and keeps both slots.
            time.sleep(0.5)
            assert len(app.state.pairing_responder._leases) == len(pool._pending) == 1
            release.set()
        deadline = time.monotonic() + 5
        while app.state.pairing_responder._leases or pool._pending:
            assert time.monotonic() < deadline
            time.sleep(0.01)
    work.close()
    expected = {"early-reply": 5, "full": 0, "ok": 2, "large": 2}.get(mode, 1)
    assert calls == ["/api/v1/operations/smtp:send_email"] * expected
    # A request that missed its deadline never got past its body.
    if mode in {"silent-body", "drip-body"}:
        assert not finished


class SocketClient:
    """An enrolled client on a plain socket that stops wherever a test wants."""

    def __init__(self, port, access, opened):
        self.raw = socket.create_connection(("127.0.0.1", port), timeout=20)
        opened.callback(self.raw.close)
        self.ws = WSConnection(ConnectionType.CLIENT)
        self.tls = client_connection(NATIVE_ALPN, access=access)
        self.raw.sendall(
            self.ws.send(events.Request(host="localhost", target=CONTROL_PATH))
        )
        self.accepted = False
        while not self.accepted:
            assert not self.take()

    def take(self):
        """Read once. Return whether the server has ended the connection."""
        try:
            data = self.raw.recv(65536)
        except ConnectionError:
            return True
        self.ws.receive_data(data or None)
        for event in self.ws.events():
            if isinstance(event, events.BytesMessage):
                self.tls.bio_write(event.data)
            elif isinstance(event, events.AcceptConnection):
                self.accepted = True
            elif isinstance(event, events.CloseConnection):
                return True
        return not data

    def flush(self):
        with contextlib.suppress(SSL.WantReadError):
            while True:
                frame = events.BytesMessage(data=self.tls.bio_read(16384))
                self.raw.sendall(self.ws.send(frame))

    def hello(self):
        with contextlib.suppress(SSL.WantReadError):
            self.tls.do_handshake()
        self.flush()

    def connect(self):
        while True:
            try:
                self.tls.do_handshake()
                break
            except SSL.WantReadError:
                self.flush()
                assert not self.take()
        self.flush()
        return self

    def send(self, data):
        self.tls.send(data)
        self.flush()

    def reply(self):
        """All that the server sends until it ends the connection."""
        body, ended = b"", False
        while not ended:
            ended = self.take()
            with contextlib.suppress(SSL.WantReadError, SSL.ZeroReturnError):
                while True:
                    body += self.tls.recv(65536)
        return body


def send_request(text, account="primary"):
    """The header and the body of one call."""
    body = json.dumps({"args": {"account": account, "text": text}}).encode()
    return (
        b"POST /api/v1/operations/echo:send HTTP/1.1\r\nHost: a\r\n"
        b"Content-Length: %d\r\n\r\n" % len(body)
    ), body


def wait_until(condition):
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def take_away(root, change, access):
    """Run the operator's command against the running server."""
    arguments = {"enrollment_id": access.enrollment_id}
    if change == "grant":
        arguments["grant"] = "echo/primary"
    command = "deny" if change == "deny" else "grant-remove"
    done = local_control.enrollment_request(root, command, arguments)
    assert done["changed"] is True


@contextmanager
def private_server(tmp_path):
    """The private application behind a real listener, with live clients."""
    root = tmp_path / "server" / "authority"
    authority.initialize_authority(root, recovery_file=tmp_path / "operator.json")
    limits, plugin = NativeTransportLimitsConfig(), SendPlugin()
    limits.request_receive_timeout = 120  # A test machine can be slow.
    limits.handshake_timeout_seconds = 60
    app = cast(
        Starlette, _client(tmp_path, native_transport=limits, plugin=plugin)._app
    )
    *clients, spare = [enroll_access(root) for _ in range(3)]
    for access in clients:
        local_grant(root, access)
    handler = private_requests(
        root,
        app.state.private_application,
        app.state.http_work,
        limits,
        max_body=1024 * 1024,
    )
    with (
        live_server(
            app,
            http=app.state.native_http_protocol,
            ws=protocol_factory(
                app.state.pairing_responder, limits, continue_stream=handler
            ),
        ) as port,
        contextlib.ExitStack() as opened,  # Sockets and gates, also on failure.
    ):
        opened.callback(plugin.finish.set)
        yield SimpleNamespace(
            root=root,
            port=port,
            plugin=plugin,
            limits=limits,
            clients=clients,
            spare=spare,
            opened=opened,
            leases=app.state.pairing_responder._leases,
            pool=app.state.http_work._pool,
        )


@pytest.mark.parametrize("change", ["deny", "grant"])
@pytest.mark.parametrize("moment", ["admission", "body", "dispatch"])
def test_change_stops_a_real_connection_before_the_plugin(
    tmp_path, private_windows_test_parent, monkeypatch, moment, change
):
    """Each connection waits at one exact point while the real command commits."""
    waiting, go_on = threading.Semaphore(0), threading.Event()

    def gate(original):
        def gated(*args):
            result = original(*args)
            waiting.release()
            assert go_on.wait(60)
            return result

        return gated

    if moment == "admission":  # The snapshot is read, but it is no token yet.
        gated = gate(native_http.read_permission)
        monkeypatch.setattr(native_http, "read_permission", gated)
    elif moment == "dispatch":  # The account is bound. The last check follows.
        gated = gate(services._validate_operation_arguments)
        monkeypatch.setattr(services, "_validate_operation_arguments", gated)
    else:
        original = native_http._PrivateRequest._read_body

        async def reading(private):
            waiting.release()
            return await original(private)

        monkeypatch.setattr(native_http._PrivateRequest, "_read_body", reading)
    with private_server(tmp_path) as server:
        server.opened.callback(go_on.set)
        peers = []
        head, body = send_request(moment)
        for access in server.clients:
            peer = SocketClient(server.port, access, server.opened).connect()
            peer.send(head + (b"" if moment == "body" else body))
            peers.append(peer)
        for _ in peers:
            assert waiting.acquire(timeout=20)
        affected, bystander = peers
        take_away(server.root, change, server.clients[0])
        assert not server.plugin.calls
        # Nothing binds the first request to an account before its body is here.
        lives_on = moment == "body" and change == "grant"
        # Before its admission it is no request yet, and the old snapshot fails.
        if moment != "admission" and not lives_on:
            assert affected.reply() == b""  # At once, while its worker waits.
        go_on.set()
        if moment == "body":
            bystander.send(body)
            if lives_on:
                affected.send(body)
        if moment == "admission":
            assert affected.reply() == b""
        if lives_on:  # It learns no more than that the account is unknown.
            assert affected.reply().startswith(b"HTTP/1.1 404 ")
        assert bystander.reply().startswith(b"HTTP/1.1 200 ")
        assert [call["text"] for call in server.plugin.calls] == [moment]
        wait_until(lambda: not server.leases and not server.pool._pending)


@pytest.mark.parametrize("end", ["commit", "rollback"])
@pytest.mark.parametrize("change", ["deny", "grant"])
def test_no_call_starts_while_a_change_is_being_saved(
    tmp_path, private_windows_test_parent, monkeypatch, change, end
):
    """The last check meets the change before the database has decided."""
    waiting, go_on = threading.Semaphore(0), threading.Event()
    original = services._validate_operation_arguments

    def gated(*args):
        result = original(*args)
        if args[2]["text"] == "first":
            waiting.release()
            assert go_on.wait(60)
        return result

    monkeypatch.setattr(services, "_validate_operation_arguments", gated)
    monkeypatch.setattr(local_control, "DENIAL_SECONDS", 3 if end == "rollback" else 8)
    with private_server(tmp_path) as server, ThreadPoolExecutor(1) as pool:
        server.opened.callback(go_on.set)
        peers = [
            SocketClient(server.port, access, server.opened).connect()
            for access in server.clients
        ]
        for peer in peers:
            peer.send(b"".join(send_request("first")))
        for _ in peers:
            assert waiting.acquire(timeout=20)
        affected, bystander = peers
        owner = live_authority.coordinator(server.root)
        active = generations._control(server.root / generations.ACTIVE)
        assert active is not None
        path = generations._database(server.root, active["active"])
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as reader:
            # An open read keeps the commit waiting, but not the change before it.
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM enrollments").fetchall()
            command = pool.submit(take_away, server.root, change, server.clients[0])
            wait_until(lambda: owner.barrier is not None)
            go_on.set()
            assert affected.reply() == b""
            assert bystander.reply().startswith(b"HTTP/1.1 200 ")
            assert len(server.plugin.calls) == 1 and not command.done()
            if end == "rollback":
                with pytest.raises(authority.AuthorityError, match="not changed"):
                    command.result()
        if end == "commit":
            command.result()
        wait_until(lambda: not server.leases and not server.pool._pending)
        # The stopped call never comes back. A new one meets the final state.
        again = SocketClient(server.port, server.clients[0], server.opened).connect()
        again.send(b"".join(send_request("again")))
        expected = {"deny": b"", "grant": b"HTTP/1.1 404 "}[change]
        if end == "rollback":
            expected = b"HTTP/1.1 200 "
        assert again.reply()[:13] == expected
        texts = ["first"] + ["again"] * (end == "rollback")
        assert [call["text"] for call in server.plugin.calls] == texts


@pytest.mark.parametrize("change", ["deny", "grant", "disconnect"])
def test_eight_real_calls_keep_everything_until_they_end(
    tmp_path, private_windows_test_parent, change
):
    with private_server(tmp_path) as server:
        client, other = server.clients
        server.plugin.finish.clear()
        peers = [
            SocketClient(server.port, client, server.opened).connect() for _ in range(8)
        ]
        for peer in peers:
            peer.send(b"".join(send_request("running")))
        wait_until(lambda: len(server.plugin.calls) == 8)
        if change == "disconnect":
            for peer in peers:
                peer.raw.close()
        else:
            take_away(server.root, change, client)
            for peer in peers:
                assert peer.reply() == b""
        wait_until(lambda: all(lease._closed for lease in server.leases))
        # Another client finds no worker, so none was given back too early.
        refused = SocketClient(server.port, other, server.opened).connect()
        refused.send(b"".join(send_request("refused")))
        assert refused.reply() == b""
        wait_until(lambda: len(server.leases) == 8)
        assert len(server.pool._pending) == 8
        server.plugin.finish.set()
        wait_until(lambda: not server.leases and not server.pool._pending)
        again = SocketClient(server.port, other, server.opened).connect()
        again.send(b"".join(send_request("again")))
        assert again.reply().startswith(b"HTTP/1.1 200 ")
        texts = [call["text"] for call in server.plugin.calls]
        assert texts == ["running"] * 8 + ["again"]


@pytest.mark.parametrize("change", ["deny", "grant", "disconnect"])
def test_change_works_while_everything_is_in_use(
    tmp_path, private_windows_test_parent, monkeypatch, change
):
    """All carriers, handshakes, crypto workers and operation workers are taken."""
    hold, release, held = threading.Event(), threading.Event(), []
    original = native_stream._native_connection

    def connection(*args):
        if hold.is_set():
            held.append(True)
            assert release.wait(60)
        return original(*args)

    monkeypatch.setattr(native_stream, "_native_connection", connection)
    read_body, reading_body = native_http._PrivateRequest._read_body, []

    async def read(private):
        reading_body.append(private.body_bytes)
        return await read_body(private)

    monkeypatch.setattr(native_http._PrivateRequest, "_read_body", read)

    def health():
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=20)
        with contextlib.closing(connection):
            connection.request("GET", HEALTH_ROUTE)
            return connection.getresponse().status

    with private_server(tmp_path) as server:
        server.opened.callback(release.set)
        limits, pool, leases = server.limits, server.pool, server.leases
        assert (limits.max_connections, limits.max_handshakes) == (16, 4)
        assert pool._maximum == 8
        client, other = server.clients

        def peer(access):
            return SocketClient(server.port, access, server.opened)

        idle = [peer(other).connect() for _ in range(4)]
        server.plugin.finish.clear()
        running = [peer(client).connect() for _ in range(6)]
        bystander = peer(other).connect()
        for each in (*running, bystander):
            each.send(b"".join(send_request("running")))
        wait_until(lambda: len(server.plugin.calls) == 7)
        head, body = send_request("late body")
        reading = peer(client).connect()
        reading.send(head + body[:5])
        wait_until(lambda: reading_body[-1:] == [5])
        assert len(pool._pending) == 8
        # Only the operation workers are busy: health and a denial still work.
        assert health() == 200
        take_away(server.root, "deny", server.spare)
        hold.set()
        handshakes = [peer(other) for _ in range(4)]
        for each in handshakes:
            each.hello()
        wait_until(lambda: len(held) == 4)
        assert len(leases) == 16 and len(pool._pending) == 8
        with socket.create_connection(("127.0.0.1", server.port), timeout=20) as full:
            # The server can refuse it even before it has read anything.
            refusal = b""
            with contextlib.suppress(ConnectionError):
                upgrade = events.Request(host="localhost", target=CONTROL_PATH)
                full.sendall(WSConnection(ConnectionType.CLIENT).send(upgrade))
                while data := full.recv(64):
                    refusal += data
            assert not refusal or refusal.startswith(b"HTTP/1.1 503 ")
        if change == "disconnect":
            for each in (*running, reading):
                each.raw.close()
        else:
            take_away(server.root, change, client)
            # Nothing but the end of the connection reaches the client.
            for each in running if change == "grant" else (*running, reading):
                assert each.reply() == b""
        # The worker that only read a body is free. Those in a call are not,
        # and they keep the slots of their closed connections too.
        left = 8 if change == "grant" else 7
        wait_until(lambda: len(pool._pending) == left)
        wait_until(lambda: len(leases) == left + 8)
        assert health() == 200
        assert (len(pool._pending), len(leases)) == (left, left + 8)
        release.set()
        server.plugin.finish.set()
        assert bystander.reply().startswith(b"HTTP/1.1 200 ")
        if change == "grant":
            reading.send(body[5:])
            assert reading.reply().startswith(b"HTTP/1.1 404 ")
        for each in (*idle, *handshakes):
            each.connect().send(b"".join(send_request("after")))
            assert each.reply().startswith(b"HTTP/1.1 200 ")
        wait_until(lambda: not leases and not pool._pending)
        again = peer(client).connect()
        again.send(b"".join(send_request("again")))
        status = {"grant": b"HTTP/1.1 404 ", "disconnect": b"HTTP/1.1 200 "}
        assert again.reply()[:13] == status.get(change, b"")
    texts = ["running"] * 7 + ["after"] * 8 + ["again"] * (change == "disconnect")
    assert [call["text"] for call in server.plugin.calls] == texts


@pytest.mark.parametrize("polite", [False, True], ids=["hangs-up", "says-close"])
def test_slow_client_behind_outer_tls_gets_the_whole_reply(
    tmp_path, private_windows_test_parent, monkeypatch, polite
):
    """asyncio drops unsent data when an outer TLS shutdown takes too long."""
    monkeypatch.setattr("asyncio.constants.SSL_SHUTDOWN_TIMEOUT", 0.5)
    root = tmp_path / "server" / "authority"
    authority.initialize_authority(root, recovery_file=tmp_path / "operator.json")
    access = enroll_access(root)
    limits = NativeTransportLimitsConfig()
    app = cast(Starlette, _client(tmp_path, native_transport=limits)._app)
    work, size = HTTPWork(BlockingOperationPool(1)), 60_000

    async def sink(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"r" * size})

    serve = private_requests(root, sink, work, limits, max_body=1024)

    async def handler(carrier):
        # Small kernel buffers, so that the end of the reply waits in asyncio.
        carrier.transport.get_extra_info("socket").setsockopt(
            socket.SOL_SOCKET, socket.SO_SNDBUF, 4096
        )
        await serve(carrier)

    cert, key = tmp_path / "outer.pem", tmp_path / "outer.key"
    _generate_self_signed_tls_certificate(
        cert_path=cert, key_path=key, names=("127.0.0.1",)
    )
    tls = client_connection(NATIVE_ALPN, access=access)
    client = WSConnection(ConnectionType.CLIENT)
    body, ended = bytearray(), False
    with live_server(
        app,
        http=app.state.native_http_protocol,
        ws=protocol_factory(
            app.state.pairing_responder, limits, continue_stream=handler
        ),
        ssl_certfile=str(cert),
        ssl_keyfile=str(key),
    ) as port:
        with socket.socket() as raw:
            raw.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            raw.settimeout(10)
            raw.connect(("127.0.0.1", port))
            with ssl._create_unverified_context().wrap_socket(raw) as peer:

                def flush():
                    with contextlib.suppress(SSL.WantReadError):
                        while True:
                            frame = events.BytesMessage(data=tls.bio_read(16384))
                            peer.sendall(client.send(frame))

                def take():
                    """Read once. Return whether the server has said goodbye."""
                    data = peer.recv(65536)
                    client.receive_data(data or None)
                    for event in client.events():
                        if isinstance(event, events.BytesMessage):
                            tls.bio_write(event.data)
                        elif isinstance(event, events.CloseConnection):
                            return True
                    return not data

                peer.sendall(
                    client.send(events.Request(host="localhost", target=CONTROL_PATH))
                )
                take()
                while True:
                    try:
                        tls.do_handshake()
                        break
                    except SSL.WantReadError:
                        flush()
                        take()
                flush()
                tls.send(b"GET /one HTTP/1.1\r\nHost: a\r\n\r\n")
                flush()
                time.sleep(2)  # Much longer than the shutdown limit above.
                done = False
                while not done:
                    done = take()
                    with contextlib.suppress(SSL.WantReadError):
                        while not ended:
                            try:
                                body += tls.recv(65536)
                            except SSL.ZeroReturnError:
                                ended = True
                if polite:
                    peer.sendall(client.send(events.CloseConnection(code=1000)))
                    # The server hangs up at once. It does not wait for a limit.
                    started = time.monotonic()
                    with contextlib.suppress(OSError):
                        while peer.recv(65536):
                            pass
                    assert time.monotonic() - started < 5
        deadline = time.monotonic() + 5
        while app.state.pairing_responder._leases:
            assert time.monotonic() < deadline
            time.sleep(0.01)
    work.close()
    assert ended and body.count(b"r") >= size

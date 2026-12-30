"""A real Go peer streams over the production listener, carrier and TLS pump."""

import asyncio
import base64
from datetime import datetime, timedelta
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from typing import Any, cast
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from OpenSSL import SSL
import pytest
from starlette.applications import Starlette
from wsproto import ConnectionType, WSConnection, events

from arbiter_server import authority, local_control
from arbiter_server.control_tls import ALPN as CONTROL_ALPN
from arbiter_server.credentials import AccessCandidate, is_accepted
from arbiter_server.limits import NativeTransportLimitsConfig
from arbiter_server.main import HEALTH_ROUTE, _generate_self_signed_tls_certificate
from arbiter_server.native_stream import NATIVE_ALPN, NativeTLS
from arbiter_server.pairing_carrier import CONTROL_PATH, protocol_factory
from server.tests.unit.conftest import private_windows_test_parent, tmp_path
from server.tests.unit.test_artifact_http_admission import live_server
from server.tests.unit.test_native_http_protocol import _client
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
        await stream.close()
        finished.append(True)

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

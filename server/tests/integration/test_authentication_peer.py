"""A real Go peer streams over the production listener, carrier and TLS pump."""

import asyncio
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest
from starlette.applications import Starlette

from arbiter_server.authority import initialize_authority
from arbiter_server.control_tls import _connection
from arbiter_server.enrollment import EnrollmentRequests
from arbiter_server.limits import NativeTransportLimitsConfig
from arbiter_server.main import _generate_self_signed_tls_certificate
from arbiter_server.native_stream import TLSStream
from arbiter_server.pairing import PairingResponder
from arbiter_server.pairing_carrier import (
    CONTROL_PATH,
    http_protocol_factory,
    protocol_factory,
)
from arbiter_server.pairing_identity import load_pairing_identity
from server.tests.unit.conftest import private_windows_test_parent, tmp_path
from server.tests.unit.test_artifact_http_admission import live_server

SIZE = 1 << 20


def pattern(seed):
    row = bytes(range(256))
    return b"".join(
        bytes(byte ^ (block & 255) ^ seed for byte in row)
        for block in range(SIZE // 256)
    )


@pytest.mark.parametrize("outer_tls", [False, True], ids=["tcp", "outer-tls"])
@pytest.mark.parametrize(
    "mode", ["transfer", "slow-server", "slow-client", "handshakes", "abort"]
)
def test_go_peer_streams_both_ways(
    tmp_path, private_windows_test_parent, mode, outer_tls
):
    if shutil.which("go") is None:
        pytest.skip("go is not installed")
    root = tmp_path / "server" / "authority"
    initialize_authority(root, recovery_file=tmp_path / "operator.json")
    material = load_pairing_identity(root)
    assert material is not None
    limits = NativeTransportLimitsConfig()
    responder = PairingResponder(EnrollmentRequests(), limits)
    upload, download = pattern(1), pattern(2)
    finished, held = [], []

    async def handler(carrier):
        assert carrier.lease is not None
        connection = await responder._run(carrier.lease, lambda: _connection(root))
        stream = TLSStream(carrier, connection)
        await stream._call(connection.do_handshake)
        carrier.begin_stream()
        seen = bytearray()
        while part := await stream.read():
            seen.extend(part)
            held.append(len(carrier.staged))
            if mode == "slow-server" and len(held) % 8 == 0:
                await asyncio.sleep(0.02)
        assert seen == upload
        if mode == "abort":
            await stream.write(download[: SIZE // 2])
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
    try:
        with live_server(
            Starlette(),
            http=http_protocol_factory(responder, limits),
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
                        "Leaf": base64.b64encode(material[0].certificate_der).decode(),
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
        assert finished == ([] if mode == "abort" else [True])
        assert max(held) <= limits.max_buffered_bytes
        assert not responder._handshakes and not responder._pool._pending
    finally:
        responder.close()

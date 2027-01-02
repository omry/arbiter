"""Real Uvicorn/Noise peers and transport barriers test carrier admission."""

import asyncio
import base64
from contextlib import contextmanager
import json
import os
import socket
import ssl
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, cast

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from wsproto import ConnectionType, WSConnection, events

from arbiter_server.authority import initialize_authority
from arbiter_server.enrollment import EnrollmentRequests
from arbiter_server.limits import NativeTransportLimitsConfig as Limits
from arbiter_server.pairing import PairingResponder, first_payload
from arbiter_server.pairing_carrier import (
    CONTROL_PATH,
    NATIVE_PREFIX,
    PAIRING_PATH,
    PairingProtocol,
    http_protocol_factory,
    protocol_factory,
)
from server.tests.unit.test_artifact_http_admission import live_server, wire_request
from server.tests.unit.test_enrollment_requests import advertisement
from server.tests.unit.test_native_http_protocol import _client
from server.tests.unit.test_pairing import approved, initiator


class Peer:
    def __init__(self, port, target, *, extensions=(), tail=b""):
        self.socket = socket.create_connection(("127.0.0.1", port), timeout=2)
        self.ws = WSConnection(ConnectionType.CLIENT)
        self.socket.sendall(
            self.ws.send(
                events.Request(host="localhost", target=target, extensions=extensions)
            )
            + tail
        )

    def next(self):
        while True:
            event = next(self.ws.events(), None)
            if event is not None:
                return [event]
            try:
                data = self.socket.recv(4096)
            except ConnectionResetError:
                return []
            if not data:
                return []
            self.ws.receive_data(data)

    def send(self, event):
        self.socket.sendall(self.ws.send(event))

    def message(self):
        result = bytearray()
        while True:
            pending = self.next()
            assert pending, "closed before complete reply"
            for event in pending:
                if isinstance(event, events.BytesMessage):
                    result.extend(event.data)
                    if event.message_finished:
                        return bytes(result)
                elif isinstance(event, events.CloseConnection):
                    raise AssertionError("closed before reply")

    def close(self):
        self.socket.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def binary_frame(payload):
    return b"\x82" + bytes([0x80 | len(payload)]) + b"\0" * 4 + payload


def test_peer_preserves_coalesced_wsproto_events(monkeypatch):
    class CoalescedSocket:
        def __init__(self):
            self.server = WSConnection(ConnectionType.SERVER)
            self.data = b""

        def sendall(self, data):
            self.server.receive_data(data)
            assert isinstance(next(self.server.events()), events.Request)
            self.data = (
                self.server.send(events.AcceptConnection())
                + self.server.send(events.BytesMessage(data=b"synthetic reply"))
                + self.server.send(events.CloseConnection(code=1000))
            )

        def recv(self, size):
            part, self.data = self.data[:size], self.data[size:]
            return part

        def close(self):
            pass

    monkeypatch.setattr(
        socket, "create_connection", lambda *args, **kwargs: CoalescedSocket()
    )
    with Peer(1, "/synthetic") as peer:
        assert isinstance(peer.next()[0], events.AcceptConnection)
        assert peer.message() == b"synthetic reply"
        assert isinstance(peer.next()[0], events.CloseConnection)


@pytest.fixture
def server(tmp_path, private_windows_test_parent):
    @contextmanager
    def run(*, handler=None, **kwargs):
        app = cast(Starlette, _client(tmp_path, native_transport=Limits(**kwargs))._app)
        initialize_authority(
            tmp_path / "server" / "authority", recovery_file=tmp_path / "operator.json"
        )
        if handler is not None:
            app.state.native_websocket_protocol = protocol_factory(
                app.state.pairing_responder, Limits(**kwargs), continue_pairing=handler
            )
        with live_server(
            app,
            ws=app.state.native_websocket_protocol,
            http=app.state.native_http_protocol,
            h11_max_incomplete_event_size=32768,
        ) as port:
            requests = app.state.enrollment_requests
            requests.open_window()
            pending = requests.register(json.dumps(advertisement()).encode())
            selector = pending.advertisement.selector
            secret = os.urandom(32)
            requests.control(
                "approve",
                dict(
                    selector=selector,
                    revision=pending.revision,
                    request_digest=pending.advertisement.digest,
                    psk=base64.urlsafe_b64encode(secret).decode().rstrip("="),
                    grants=[],
                ),
                set(),
            )
            yield app, port, requests.approved(
                selector
            ), PAIRING_PATH + selector + "/pair"

    return run


@pytest.mark.parametrize(
    "fragmented,coalesced", [(False, False), (True, False), (False, True)]
)
def test_real_server_noise_reply_and_fragmented_binary(server, fragmented, coalesced):
    with server() as (app, port, context, path):
        noise, first = initiator(context)
        with Peer(port, path, tail=binary_frame(first) if coalesced else b"") as peer:
            assert isinstance(peer.next()[0], events.AcceptConnection)
            if fragmented:
                peer.send(events.BytesMessage(data=first[:20], message_finished=False))
                peer.send(events.BytesMessage(data=first[20:]))
            elif not coalesced:
                peer.send(events.BytesMessage(data=first))
            assert bytes(noise.read_message(peer.message())) == first_payload(
                context.request.advertisement, server=True
            )
            assert wire_request(port, "GET", "/_health_")[0] == 200
            assert (
                app.state.enrollment_requests.approved(
                    context.request.advertisement.selector
                )
                is context
            )


@pytest.mark.parametrize(
    "bad", ["text", "oversized", "fragmented", "control", "wrong-psk", "unknown"]
)
def test_bad_carriers_close_generically_without_charging_anonymous_attempt(server, bad):
    with server() as (app, port, context, path):
        with Peer(
            port, path if bad != "unknown" else PAIRING_PATH + "X" * 22 + "/pair"
        ) as peer:
            assert isinstance(peer.next()[0], events.AcceptConnection)
            if bad == "text":
                peer.send(events.TextMessage(data="not binary"))
            elif bad == "oversized":
                peer.send(events.BytesMessage(data=b"x" * 65536))
            elif bad == "fragmented":
                peer.send(
                    events.BytesMessage(data=b"x" * 40000, message_finished=False)
                )
                peer.send(events.BytesMessage(data=b"x" * 30000))
            elif bad == "control":
                peer.socket.sendall(
                    b"".join(peer.ws.send(events.Ping(payload=b"x")) for _ in range(40))
                )
            else:
                _, first = initiator(context, secret=os.urandom(32))
                peer.send(events.BytesMessage(data=first))
            try:
                while peer.socket.recv(65536):
                    pass
            except ConnectionResetError:
                pass
            assert wire_request(port, "GET", "/_health_")[0] == 200
            state = app.state.pairing_responder._attempts.get(
                context.request.advertisement.selector
            )
            assert state is None or not state.digests


def test_overload_rejected_before_upgrade_and_capacity_recovers(server):
    with server(max_connections=1) as (_, port, _, path):
        with Peer(port, path) as peer, Peer(port, path) as second:
            assert isinstance(peer.next()[0], events.AcceptConnection)
            rejection = second.next()[0]
            assert isinstance(rejection, events.RejectConnection)
            assert rejection.status_code == 503
            assert wire_request(port, "GET", "/_health_")[0] == 200
        deadline = time.monotonic() + 2
        while True:
            replacement = Peer(port, path)
            try:
                if isinstance(replacement.next()[0], events.AcceptConnection):
                    break
                assert time.monotonic() < deadline
            finally:
                replacement.close()


def test_absolute_deadline_pings_do_not_extend_and_health_survives(server):
    with server(handshake_timeout_seconds=0.15) as (_, port, _, path):
        with Peer(port, path) as peer:
            assert isinstance(peer.next()[0], events.AcceptConnection)
            peer.send(events.Ping(payload=b"alive"))
            assert isinstance(peer.next()[0], events.Pong)
            assert peer.socket.recv(1) == b""
            assert wire_request(port, "GET", "/_health_")[0] == 200


@pytest.mark.parametrize("case", ["extension", "near", "query"])
def test_upgrade_header_policy(server, case):
    with server() as (_, port, _, path):
        wire = (
            f"GET {path + ('?secret=no' if case == 'query' else '')} HTTP/1.1\r\n"
            "Host: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
        )
        wire += (
            "Sec-WebSocket-Extensions: permessage-deflate\r\n"
            if case == "extension"
            else ""
        )
        wire += "X-Padding: " + "x" * 30000 + "\r\n" if case == "near" else ""
        with socket.create_connection(("127.0.0.1", port), timeout=2) as peer:
            peer.sendall((wire + "\r\n").encode())
            assert peer.recv(4096).startswith(b"HTTP/1.1 101 ") == (case == "near")
        assert wire_request(port, "GET", "/_health_")[0] == 200


class Transport:
    def __init__(self):
        self.output = bytearray()
        self.closed = False
        self.buffered = 0
        self.paused = False

    def write(self, data):
        self.output.extend(data)

    def abort(self):
        self.closed = True

    def close(self):
        self.closed = True

    def get_write_buffer_size(self):
        return self.buffered

    def set_write_buffer_limits(self, **kwargs):
        pass

    def pause_reading(self):
        self.paused = True

    def resume_reading(self):
        self.paused = False


def setup_protocol(context=None, **limits):
    requests, context, _ = approved() if context is None else context
    responder = PairingResponder(requests, Limits(**limits))
    transport = Transport()
    protocol = PairingProtocol(
        None,
        SimpleNamespace(connections=set(), tasks=set()),
        {},
        responder=responder,
        limits=Limits(**limits),
    )
    protocol.connection_made(cast(Any, transport))
    client = WSConnection(ConnectionType.CLIENT)
    request = client.send(
        events.Request(
            host="localhost",
            target=PAIRING_PATH + context.request.advertisement.selector + "/pair",
        )
    )
    protocol.data_received(request)
    client.receive_data(bytes(transport.output))
    assert isinstance(next(client.events()), events.AcceptConnection)
    transport.output.clear()
    return responder, context, protocol, transport, client


def test_coalesced_messages_cannot_build_an_unbounded_receive_queue():
    async def run():
        responder, _, protocol, transport, client = setup_protocol()
        try:
            protocol.data_received(
                b"".join(
                    client.send(events.BytesMessage(data=b"x")) for _ in range(100)
                )
            )
            assert transport.closed and protocol.queue.qsize() <= 1
        finally:
            protocol.connection_lost(None)
            responder.close()
            await asyncio.sleep(0)

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind", ["outbound-budget", "backpressure", "shutdown", "inbound-budget"]
)
def test_byte_budgets_backpressure_and_shutdown_release_carriers(kind):
    async def run():
        responder, _, protocol, transport, _ = setup_protocol(
            handshake_timeout_seconds=0.05
        )
        try:
            if kind == "outbound-budget":
                transport.buffered = 256 * 1024
                with pytest.raises(ValueError):
                    await protocol.send(b"x")
            elif kind == "inbound-budget":
                protocol.data_received(b"x" * (256 * 1024))
                assert transport.closed
            elif kind == "shutdown":
                protocol.shutdown()
                assert transport.closed
            else:
                protocol.pause_writing()
                task = asyncio.create_task(protocol.send(b"x"))
                await asyncio.sleep(0)
                assert not task.done()
                await asyncio.sleep(0.08)
                with pytest.raises(ValueError):
                    await task
                assert transport.closed
            protocol.connection_lost(None)
            assert not responder._leases
        finally:
            protocol.connection_lost(None)
            responder.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_real_encrypted_continuation_and_immutable_duplicate(server):
    entered, release = threading.Event(), threading.Event()
    calls = []

    async def continuation(channel):
        calls.append(channel.session.handshake_hash)
        entered.set()
        assert await channel.receive() == b"client proof placeholder"
        await channel.send(b"server proof placeholder")
        while not release.is_set():
            await asyncio.sleep(0.001)

    with server(handler=continuation) as (_, port, context, path):
        with Peer(port, path) as peer:
            duplicate = None
            try:
                assert isinstance(peer.next()[0], events.AcceptConnection)
                noise, first = initiator(context)
                peer.send(events.BytesMessage(data=first))
                reply = peer.message()
                assert bytes(noise.read_message(reply)) == first_payload(
                    context.request.advertisement, server=True
                )
                assert entered.wait(1)
                duplicate = Peer(port, path)
                assert isinstance(duplicate.next()[0], events.AcceptConnection)
                duplicate.send(events.BytesMessage(data=first))
                assert duplicate.message() == reply
                assert len(calls) == 1
                peer.send(
                    events.BytesMessage(data=noise.encrypt(b"client proof placeholder"))
                )
                assert (
                    bytes(noise.decrypt(peer.message())) == b"server proof placeholder"
                )
                assert len(calls) == 1
            finally:
                release.set()
                if duplicate is not None:
                    duplicate.close()


def test_disconnect_during_real_crypto_retains_capacity_until_thread_finishes(
    server, monkeypatch
):
    from noise.connection import NoiseConnection

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = NoiseConnection.read_message

    def blocked(noise, data):
        if threading.current_thread().name == "arbiter-operation":
            entered.set()
            assert release.wait(3)
            try:
                return original(noise, data)
            finally:
                finished.set()
        return original(noise, data)

    monkeypatch.setattr(NoiseConnection, "read_message", blocked)
    with server(max_connections=1) as (app, port, context, path):
        peer = Peer(port, path)
        assert isinstance(peer.next()[0], events.AcceptConnection)
        try:
            _, first = initiator(context)
            peer.send(events.BytesMessage(data=first))
            assert entered.wait(1)
            peer.close()
            with Peer(port, path) as second:
                rejection = second.next()[0]
                assert isinstance(rejection, events.RejectConnection)
                assert rejection.status_code == 503
            assert wire_request(port, "GET", "/_health_")[0] == 200
            assert len(app.state.pairing_responder._leases) == 1
        finally:
            release.set()
            peer.close()
        assert finished.wait(1)
        deadline = time.monotonic() + 2
        while app.state.pairing_responder._leases:
            assert time.monotonic() < deadline
            time.sleep(0.001)


def test_real_server_shutdown_closes_idle_native_carrier(server):
    with server() as (app, port, _, path):
        peer = Peer(port, path)
        assert isinstance(peer.next()[0], events.AcceptConnection)
    try:
        assert peer.socket.recv(1) == b""
        assert not app.state.pairing_responder._leases
    finally:
        peer.close()


def test_simultaneous_expiry_shutdown_retains_two_real_workers(server, monkeypatch):
    from noise.connection import NoiseConnection

    entered = threading.Barrier(3)
    release, stopped = threading.Event(), threading.Event()
    original_read = NoiseConnection.read_message
    original_connection = PairingProtocol.connection_made
    carriers = []

    def blocked(noise, data):
        if threading.current_thread().name == "arbiter-operation":
            entered.wait(timeout=10)
            assert release.wait(20)
        return original_read(noise, data)

    def connected(protocol, transport):
        original_connection(protocol, transport)
        if not protocol.closed:
            carriers.append(protocol)

    monkeypatch.setattr(NoiseConnection, "read_message", blocked)
    monkeypatch.setattr(PairingProtocol, "connection_made", connected)
    peers = []
    with server(max_connections=2, max_handshakes=2) as (app, port, first, path):
        requests, responder = app.state.enrollment_requests, app.state.pairing_responder
        pending = requests.register(json.dumps(advertisement()).encode())
        requests.control(
            "approve",
            dict(
                selector=pending.advertisement.selector,
                revision=pending.revision,
                request_digest=pending.advertisement.digest,
                psk=base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("="),
                grants=[],
            ),
            set(),
        )
        second = requests.approved(pending.advertisement.selector)
        try:
            for context in (first, second):
                peer = Peer(
                    port,
                    PAIRING_PATH + context.request.advertisement.selector + "/pair",
                )
                peers.append(peer)
                assert isinstance(peer.next()[0], events.AcceptConnection)
                _, flight = initiator(context)
                peer.send(events.BytesMessage(data=flight))
            entered.wait(timeout=10)
            with Peer(port, path) as excess:
                rejected = excess.next()[0]
                assert isinstance(rejected, events.RejectConnection)
                assert rejected.status_code == 503
            assert wire_request(port, "GET", "/_health_")[0] == 200

            def expire_and_stop():
                requests._clock = lambda: pending.deadline + 1
                assert not requests.pending()
                for carrier in carriers:
                    carrier.shutdown()
                responder.close()
                stopped.set()

            carriers[0].loop.call_soon_threadsafe(expire_and_stop)
            assert stopped.wait(5)
            assert len(responder._leases) == len(responder._handshakes) == 2
            assert len(responder._pool._pending) == 2
            assert all(lease._busy for lease in responder._leases)
            assert wire_request(port, "GET", "/_health_")[0] == 200
            release.set()
            deadline = time.monotonic() + 5
            while responder._leases or responder._handshakes:
                assert time.monotonic() < deadline
                time.sleep(0.001)
            assert not responder._attempts and not requests.pending()
            assert not responder._pool._pending
            assert wire_request(port, "GET", "/_health_")[0] == 200
        finally:
            release.set()
            for peer in peers:
                peer.close()


def test_negative_native_framing_settings_are_rejected():
    for name in (
        "max_headers_bytes",
        "max_websocket_message_bytes",
        "max_buffered_bytes",
        "max_control_frames_per_second",
        "max_control_bytes_per_second",
    ):
        for value in (0, -1, True, 1.5):
            with pytest.raises(ValueError):
                Limits(**cast(Any, {name: value}))


def test_partial_headers_reserve_before_parse_and_transfer_original_deadline(server):
    with server(max_connections=1, handshake_timeout_seconds=0.5) as (
        app,
        port,
        _,
        path,
    ):
        with socket.create_connection(("127.0.0.1", port), timeout=2) as first:
            first.sendall(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n".encode())
            until = time.monotonic() + 1
            while not app.state.pairing_responder._leases:
                assert time.monotonic() < until
                time.sleep(0.001)
            (lease,) = app.state.pairing_responder._leases
            original = lease.deadline
            with socket.create_connection(("127.0.0.1", port), timeout=2) as second:
                second.sendall(f"GET {path} HTTP/1.1\r\n".encode())
                assert b"503" in second.recv(4096)
            assert wire_request(port, "GET", "/_health_")[0] == 200
            time.sleep(0.1)
            first.sendall(
                b"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
            )
            assert first.recv(4096).startswith(b"HTTP/1.1 101 ")
            assert tuple(app.state.pairing_responder._leases) == (lease,)
            assert lease.deadline == original
            assert first.recv(1) == b""
        replacement = Peer(port, path)
        try:
            assert isinstance(replacement.next()[0], events.AcceptConnection)
        finally:
            replacement.close()


def test_initial_incomplete_and_complete_oversized_headers_never_reach_h11(
    server, monkeypatch
):
    from uvicorn.protocols.http.h11_impl import H11Protocol

    calls = []
    original = H11Protocol.data_received

    def parsed(protocol, data):
        if PAIRING_PATH.encode() in data:
            calls.append(len(data))
        return original(protocol, data)

    monkeypatch.setattr(H11Protocol, "data_received", parsed)
    with server(handshake_timeout_seconds=0.1) as (app, port, _, path):
        for suffix in (b"", b"\r\n\r\n"):
            with socket.create_connection(("127.0.0.1", port), timeout=2) as peer:
                peer.sendall(
                    f"GET {path} HTTP/1.1\r\nX: ".encode() + b"x" * 100000 + suffix
                )
                assert b"101" not in peer.recv(4096)
        with socket.create_connection(("127.0.0.1", port), timeout=2) as peer:
            peer.sendall(b"G")
            assert peer.recv(1) == b""
        assert calls == []
        assert wire_request(port, "GET", "/_health_")[0] == 200
        ordinary = (
            f"GET {PAIRING_PATH}ordinary HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
        )
        upgrade = (
            (
                f"GET {path} HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nX-Pad: "
            ).encode()
            + b" " * 100000
            + b"\r\n\r\n"
        )
        for pipelined in (False, True):
            with socket.create_connection(("127.0.0.1", port), timeout=2) as peer:
                peer.sendall(ordinary + upgrade[:64] if pipelined else ordinary)
                if not pipelined:
                    peer.recv(4096)
                try:
                    peer.sendall(upgrade[64:] if pipelined else upgrade)
                    assert b"101" not in peer.recv(4096)
                except OSError:
                    pass
        assert max(calls, default=0) < 1024
        deadline = time.monotonic() + 1
        while app.state.pairing_responder._leases:
            assert time.monotonic() < deadline
            time.sleep(0.001)


def test_public_operation_body_outlives_native_decision_deadline(server):
    """The public application itself, while it still serves plain requests."""
    import http.client

    with server(handshake_timeout_seconds=0.05) as (_, port, _, _):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        args = {"account": "primary", "text": "ready", "times": 1}
        body = json.dumps({"args": args}).encode()
        try:
            connection.putrequest("POST", "/api/v1/operations/echo:repeat")
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Content-Length", str(len(body)))
            connection.endheaders()
            time.sleep(0.15)
            connection.send(body)
            response = connection.getresponse()
            assert response.status == 200
            assert b"ready" in response.read()
        finally:
            connection.close()


UPGRADE = (
    b"Host: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
    b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
)
CONTROL_REQUEST = f"GET {CONTROL_PATH} HTTP/1.1\r\n".encode() + UPGRADE


class GuardTransport(Transport):
    """In-memory transport that Uvicorn's own HTTP protocol accepts."""

    def __init__(self, *, reads=True):
        super().__init__()
        self.reads, self.aborted, self.protocol = reads, False, cast(Any, None)

    def write(self, data):
        if self.closed:
            return  # A real transport drops output after close or abort.
        super().write(data)
        self.buffered += 0 if self.reads else len(data)

    def abort(self):
        self.aborted = self.closed = True

    def is_closing(self):
        return self.closed

    def get_extra_info(self, name, default=None):
        return default

    def set_protocol(self, protocol):
        self.protocol = protocol

    def get_protocol(self):
        return self.protocol


async def _hold(carrier):
    await asyncio.Event().wait()


@contextmanager
def guard(*, handler=_hold, reads=True, **kwargs):
    """The deployed guard and carrier classes on an in-memory transport."""
    import uvicorn
    from uvicorn.server import ServerState

    calls: list[str] = []

    async def app(scope, receive, send):
        calls.append(scope["path"])

    limits = Limits(**kwargs)
    responder = PairingResponder(EnrollmentRequests(), limits)
    config = uvicorn.Config(
        app,
        http=http_protocol_factory(responder, limits),
        ws=protocol_factory(responder, limits, continue_control=handler),
        log_config=None,
    )
    config.load()
    state, transport = ServerState(), GuardTransport(reads=reads)
    protocol = cast(Any, config.http_protocol_class)(
        config=config,
        server_state=state,
        app_state={},
        _loop=asyncio.get_running_loop(),
    )
    transport.set_protocol(protocol)
    protocol.connection_made(transport)
    try:
        yield SimpleNamespace(
            protocol=protocol, transport=transport, responder=responder, calls=calls
        )
    finally:
        transport.protocol.connection_lost(None)
        responder.close()


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


def test_every_header_split_hands_over_the_remainder_once_without_a_copy(monkeypatch):
    original = PairingProtocol.take_delivery
    handed = []

    def spy(self, data, start):
        handed.append((data, start))
        original(self, data, start)

    monkeypatch.setattr(PairingProtocol, "take_delivery", spy)
    frames = binary_frame(b"first") + binary_frame(b"second")
    wire = CONTROL_REQUEST + frames

    async def run(split):
        received = []

        async def consume(carrier):
            while True:
                received.append(await carrier.receive())

        handed.clear()
        with guard(handler=consume) as peer:
            parts = [wire[:split], wire[split:]] if split else [wire]
            for part in parts:
                peer.transport.get_protocol().data_received(part)
            await _settle()
            assert not peer.transport.closed and not peer.calls
            assert b"".join(received) == b"firstsecond"
            assert bytes(peer.transport.output).count(b"HTTP/1.1") == 1
            # The first call replays the header; the rest is the original object.
            (data, start), *_ = handed[1:]
            assert data is parts[0 if split > len(CONTROL_REQUEST) or not split else 1]
            assert data[start:] == wire[max(split, len(CONTROL_REQUEST)) :] or (
                split > len(CONTROL_REQUEST)
                and data[start:] == wire[len(CONTROL_REQUEST) : split]
            )
        await _settle()

    async def every():
        for split in range(len(wire)):
            await run(split)

    asyncio.run(every())


def test_single_byte_headers_are_bounded_and_accepted():
    async def run():
        with guard() as peer:
            for value in CONTROL_REQUEST:
                peer.protocol.data_received(bytes([value]))
            assert peer.transport.get_protocol() is not peer.protocol
            assert bytes(peer.transport.output).startswith(b"HTTP/1.1 101 ")
        with guard(max_headers_bytes=200) as peer:
            peer.protocol.data_received(b"GET " + CONTROL_PATH.encode() + b" HTTP/1.1")
            peer.protocol.data_received(b"\r\nX: " + b"x" * 1_000_000)
            assert len(peer.protocol.header) <= 204
            assert bytes(peer.transport.output).startswith(b"HTTP/1.1 400 ")
            assert peer.transport.closed and not peer.responder._leases
            await _settle()
            assert not peer.calls

    asyncio.run(run())


@pytest.mark.parametrize("tail", [b"", binary_frame(b"early data")])
@pytest.mark.parametrize(
    "headers",
    [
        b"Host: localhost\r\n\r\n",
        b"Host: localhost\r\nConnection: Upgrade\r\nUpgrade: h2c\r\n\r\n",
        b"Host: localhost\r\nUpgrade: websocket\r\n\r\n",
        b"Host: localhost\r\nContent-Length: 5\r\n\r\n",
        b"bad header line\r\n\r\n",
        b"Host: localhost\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n",
    ],
    ids=["none", "h2c", "no-connection", "body", "malformed", "no-key"],
)
def test_invalid_native_upgrades_never_reach_asgi_and_answer_once(headers, tail):
    async def run():
        with guard() as peer:
            request = f"GET {CONTROL_PATH} HTTP/1.1\r\n".encode() + headers
            peer.protocol.data_received(request + tail)
            # A late delivery after refusal must not restart classification.
            peer.transport.get_protocol().data_received(b"GET / HTTP/1.1\r\n\r\n")
            await _settle()
            assert peer.transport.closed
            assert not peer.calls
            assert bytes(peer.transport.output).count(b"HTTP/1.1") <= 1
            assert b" 101 " not in peer.transport.output
            assert peer.transport.get_protocol() is peer.protocol
            assert bytes(peer.transport.output).startswith(b"HTTP/1.1 400 ")
            assert not peer.responder._leases

    asyncio.run(run())


def _add(line: bytes):
    return lambda request: request.replace(b"\r\n\r\n", b"\r\n" + line + b"\r\n", 1)


def _swap(old: bytes, new: bytes):
    return lambda request: request.replace(old, new, 1)


KEY_LINE = b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
VERSION_LINE = b"Sec-WebSocket-Version: 13\r\n"


@pytest.mark.parametrize(
    "change",
    [
        _add(b"Content-Length: 5\r\n"),
        _add(b"Content-Length: 0\r\n"),
        _add(b"Content-Length: 0\r\nContent-Length: 5\r\n"),
        _add(b"Content-Length: 5\r\nContent-Length: 0\r\n"),
        _add(b"Transfer-Encoding: chunked\r\n"),
        _swap(b"GET ", b"POST "),
        _swap(b"HTTP/1.1\r\n", b"HTTP/1.0\r\n"),
        _swap(KEY_LINE, b""),
        _swap(b"dGhlIHNhbXBsZSBub25jZQ==", b"bad"),
        _swap(b"dGhlIHNhbXBsZSBub25jZQ==", b"dGhlIHNhbXBsZQ=="),
        _swap(b"dGhlIHNhbXBsZSBub25jZQ==", b"dGhlIHNhbXBsZSBub25jZR=="),
        _add(KEY_LINE),
        _swap(VERSION_LINE, b""),
        _swap(b"Version: 13", b"Version: 12"),
        _add(VERSION_LINE),
        _add(b"Upgrade: websocket\r\n"),
        _add(b"Connection: Upgrade\r\n"),
        _swap(b"Host: localhost\r\n", b"Host: localhost\r\n folded\r\n"),
        _swap(b"Host: localhost\r\n", b"Host: localhost\nX-Bare: lf\r\n"),
        _add(b"Sec-WebSocket-Extensions: permessage-deflate\r\n"),
        _add(b"Sec-WebSocket-Protocol: chat\r\n"),
        _swap(f"{CONTROL_PATH} ".encode(), f"{CONTROL_PATH}/ ".encode()),
        _swap(f"{CONTROL_PATH} ".encode(), f"{PAIRING_PATH}short/pair ".encode()),
    ],
    ids=[
        "body",
        "empty-body",
        "body-after-zero",
        "body-before-zero",
        "chunked",
        "post",
        "http-1.0",
        "key-missing",
        "key-bad",
        "key-short",
        "key-non-canonical",
        "key-duplicate",
        "version-missing",
        "version-wrong",
        "version-duplicate",
        "upgrade-duplicate",
        "connection-duplicate",
        "folded-line",
        "bare-lf-line",
        "extension-offer",
        "subprotocol-offer",
        "trailing-slash",
        "pairing-bad-selector",
    ],
)
def test_native_upgrade_with_any_deviation_from_the_strict_form_is_refused(change):
    async def run():
        with guard() as peer:
            peer.protocol.data_received(
                change(CONTROL_REQUEST) + binary_frame(b"hello")
            )
            await _settle()
            assert peer.transport.get_protocol() is peer.protocol
            assert bytes(peer.transport.output) == (
                b"HTTP/1.1 400 Rejected\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
            )
            assert peer.transport.closed and not peer.calls
            assert not peer.responder._leases

    asyncio.run(run())


@pytest.mark.parametrize(
    "change",
    [
        _swap(b"Upgrade: websocket", b"upgrade: websocket"),
        _swap(b"Connection: Upgrade", b"connection: upgrade"),
        _swap(b"Sec-WebSocket-Version", b"sec-websocket-version"),
        _swap(b"Sec-WebSocket-Key", b"SEC-WEBSOCKET-KEY"),
        _swap(b"Upgrade: websocket", b"UPGRADE: WebSocket"),
        _swap(b"Connection: Upgrade", b"Connection: keep-alive, Upgrade"),
        _swap(b"Connection: Upgrade", b"Connection: UPGRADE , keep-alive"),
        _add(
            b"X-Forwarded-For: 203.0.113.9\r\nX-Forwarded-Proto: https\r\n"
            b"Via: 1.1 proxy\r\n"
        ),
        _swap(f"{CONTROL_PATH} ".encode(), f"{PAIRING_PATH}{'A' * 22}/pair ".encode()),
    ],
    ids=[
        "lower-upgrade",
        "lower-connection",
        "lower-version",
        "upper-key",
        "mixed-upgrade",
        "keep-alive-first",
        "upgrade-first",
        "proxy-headers",
        "pairing-target",
    ],
)
def test_native_upgrade_variants_within_the_strict_form_are_accepted(change):
    async def run():
        with guard() as peer:
            peer.protocol.data_received(change(CONTROL_REQUEST))
            assert peer.transport.get_protocol() is not peer.protocol
            assert bytes(peer.transport.output).startswith(b"HTTP/1.1 101 ")
            assert not peer.calls

    asyncio.run(run())


@pytest.mark.parametrize("reads", [True, False])
def test_capacity_refusal_never_waits_for_a_nonreading_peer(reads):
    async def run():
        with guard(reads=reads, max_connections=1) as peer:
            held = peer.responder.reserve()
            peer.protocol.data_received(CONTROL_REQUEST[:60])
            assert bytes(peer.transport.output).startswith(b"HTTP/1.1 503 ")
            assert peer.transport.closed
            # Drained output closes normally; undrained output aborts at once.
            assert peer.transport.aborted is not reads
            held.close()
            await _settle()
            assert not peer.calls and not peer.responder._leases

    asyncio.run(run())


def test_refusal_with_pending_output_aborts_without_a_second_reply():
    async def run():
        with guard() as peer:
            peer.transport.buffered = 10
            peer.protocol.data_received(CONTROL_REQUEST.replace(b"websocket", b"h2c"))
            assert peer.transport.aborted and not peer.transport.output

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["eof", "reset"])
def test_disconnect_during_headers_releases_the_reserved_lease(ending):
    async def run():
        with guard() as peer:
            peer.protocol.data_received(CONTROL_REQUEST[:80])
            assert len(peer.responder._leases) == 1
            if ending == "eof":
                assert not peer.protocol.eof_received()
            peer.protocol.connection_lost(
                None if ending == "eof" else ConnectionResetError()
            )
            assert not peer.responder._leases
            assert peer.protocol.decision_timer.cancelled()
            await _settle()
            assert not peer.calls and not peer.transport.output

    asyncio.run(run())


@pytest.fixture(params=["plain", "outer-tls"])
def deployed(request, tmp_path):
    """The deployed Uvicorn path with an ordinary route that counts its calls."""
    import datetime
    import ssl

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    options: dict[str, Any] = {}
    if request.param == "outer-tls":
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
        now = datetime.datetime.now(datetime.timezone.utc)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(hours=1))
            .sign(key, hashes.SHA256())
        )
        pem = serialization.Encoding.PEM
        (tmp_path / "outer.crt").write_bytes(certificate.public_bytes(pem))
        (tmp_path / "outer.key").write_bytes(
            key.private_bytes(
                pem,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        options = {
            "ssl_certfile": str(tmp_path / "outer.crt"),
            "ssl_keyfile": str(tmp_path / "outer.key"),
        }

    @contextmanager
    def run(*, handler=_hold, **kwargs):
        calls: list[str | bytes] = []

        async def ordinary(request):
            calls.append(request.url.path)
            if body := await request.body():
                calls.append(body)
            return PlainTextResponse("ordinary")

        limits = Limits(**kwargs)
        responder = PairingResponder(EnrollmentRequests(), limits)

        def connect():
            peer = socket.create_connection(("127.0.0.1", port), timeout=5)
            if not options:
                return peer
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
            return context.wrap_socket(peer)

        try:
            with live_server(
                Starlette(
                    routes=[Route("/{path:path}", ordinary, methods=["GET", "POST"])]
                ),
                http=http_protocol_factory(responder, limits),
                ws=protocol_factory(responder, limits, continue_control=handler),
                h11_max_incomplete_event_size=32768,
                **options,
            ) as port:
                yield SimpleNamespace(connect=connect, calls=calls, responder=responder)
        finally:
            responder.close()

    return run


def _until_closed(peer):
    result = bytearray()
    try:
        while data := peer.recv(65536):
            result += data
    except OSError:
        pass
    return bytes(result)


def test_slow_consumer_gets_coalesced_frames_in_order_with_reading_paused(
    deployed, monkeypatch
):
    payload = os.urandom(96 * 1024)
    received = bytearray()
    paused, original = [], PairingProtocol.take_delivery

    def spy(self, data, start):
        # The carrier paused reading, so nothing arrives over a queued message.
        paused.append(self.control and not self.queue.empty())
        original(self, data, start)

    monkeypatch.setattr(PairingProtocol, "take_delivery", spy)

    async def slow(carrier):
        while len(received) < len(payload):
            received.extend(await carrier.receive())
            await asyncio.sleep(0.01)
        await carrier.send(b"complete")

    client = WSConnection(ConnectionType.CLIENT)
    request = client.send(events.Request(host="localhost", target=CONTROL_PATH))
    frames = b"".join(
        client_frame
        for offset in range(0, len(payload), 1000)
        for client_frame in [_masked(payload[offset : offset + 1000])]
    )
    with deployed(handler=slow) as server_side, server_side.connect() as peer:
        # Split inside the header, then join its end with the first frames.
        peer.sendall(request[:50])
        time.sleep(0.05)
        peer.sendall(request[50:] + frames[:5000])
        for offset in range(5000, len(frames), 9000):
            peer.sendall(frames[offset : offset + 9000])
        assert b"complete" in _until_closed(peer)
        assert bytes(received) == payload
        assert not any(paused)
        assert not server_side.calls


def _masked(payload):
    return (
        b"\x82\xfe" + len(payload).to_bytes(2, "big") + b"\0" * 4 + payload
        if len(payload) > 125
        else binary_frame(payload)
    )


@pytest.mark.parametrize("reason", ["invalid", "capacity"])
def test_refusal_ends_without_an_answer_from_the_peer(deployed, reason):
    with deployed(max_connections=1) as server_side:
        held = server_side.responder.reserve() if reason == "capacity" else None
        peer = server_side.connect()
        request = CONTROL_REQUEST
        if reason == "invalid":
            request = request.replace(b"websocket", b"h2c")
        peer.sendall(request)
        # Drop outer TLS without its close notification: only the server can end
        # the connection now. asyncio would otherwise wait 30 seconds.
        with socket.socket(fileno=peer.detach()) as raw:
            raw.settimeout(5)
            _until_closed_or_fail(raw)
        if held is not None:
            held.close()
        assert not server_side.calls


def _until_closed_or_fail(peer):
    try:
        while peer.recv(65536):
            pass
    except TimeoutError:
        pytest.fail("the server waited for the peer")
    except OSError:
        pass


@pytest.mark.parametrize(
    "request_line",
    [
        f"GET {CONTROL_PATH}?x=1 HTTP/1.1\r\n",
        f"GET {CONTROL_PATH.replace('control', '%63ontrol')} HTTP/1.1\r\n",
        f"GET {CONTROL_PATH} HTTP/1.1\n",
        f"GET {PAIRING_PATH.replace('requests', 'reque%73ts')}x/pair HTTP/1.1\r\n",
        f"POST {CONTROL_PATH}?x=1 HTTP/1.1\r\n",
        f"GET http://localhost{CONTROL_PATH} HTTP/1.1\r\n",
        f"GET http://localhost{PAIRING_PATH}{'A' * 22}/pair HTTP/1.1\r\n",
        "GET http://localhost/ordinary HTTP/1.1\r\n",
        "OPTIONS * HTTP/1.1\r\n",
        f"GET {CONTROL_PATH}/ HTTP/1.1\r\n",
        f"GET {CONTROL_PATH}x HTTP/1.1\r\n",
        f"GET {CONTROL_PATH}%2F HTTP/1.1\r\n",
        f"GET {NATIVE_PREFIX}other HTTP/1.1\r\n",
    ],
    ids=[
        "query",
        "percent",
        "bare-lf",
        "pairing-percent",
        "post",
        "absolute-control",
        "absolute-pairing",
        "absolute-ordinary",
        "asterisk",
        "control-slash",
        "control-suffix",
        "control-encoded-slash",
        "native-other",
    ],
)
@pytest.mark.parametrize("position", ["first", "keep-alive"])
def test_native_path_variants_never_reach_the_application(
    deployed, request_line, position
):
    request = request_line.encode() + b"Host: localhost\r\nContent-Length: 0\r\n\r\n"
    ordinary = b"GET /ordinary HTTP/1.1\r\nHost: localhost\r\n\r\n"
    with deployed() as server_side, server_side.connect() as peer:
        if position == "keep-alive":
            peer.sendall(ordinary)
            reply = b""
            while not reply.endswith(b"ordinary"):
                reply += peer.recv(4096)
        peer.sendall(request)
        reply = peer.recv(4096)
        # The guard aborts a TLS connection right after its own reply so that it
        # never waits for the peer. macOS can drop that one reply.
        dropped = (
            sys.platform == "darwin"
            and position == "first"
            and request_line.split(" ")[1].startswith((NATIVE_PREFIX, PAIRING_PATH))
            and isinstance(peer, ssl.SSLSocket)
            and not reply
        )
        assert dropped or reply.startswith(b"HTTP/1.1 400 ")
        assert server_side.calls == ["/ordinary"] * (position == "keep-alive")
        assert not server_side.responder._leases


def test_paths_outside_the_native_prefixes_reach_the_application(deployed):
    with deployed() as server_side, server_side.connect() as peer:
        peer.sendall(
            b"GET /api/v1/nativex HTTP/1.1\r\nHost: localhost\r\n"
            b"Connection: close\r\n\r\n"
        )
        assert _until_closed(peer).endswith(b"ordinary")
        assert server_side.calls == ["/api/v1/nativex"]


@pytest.mark.parametrize("first", [b" ", b"\r", b"\x16\x03\x01"])
def test_a_refused_first_delivery_is_not_followed_by_the_rest_of_the_delivery(first):
    async def run():
        with guard() as peer:
            peer.protocol.data_received(first)
            peer.protocol.data_received(b"GET /ordinary HTTP/1.1\r\n\r\n")
            await _settle()
            assert bytes(peer.transport.output).count(b"HTTP/1.1 400 ") == 1
            assert peer.transport.closed and not peer.calls
            assert not peer.responder._leases

    asyncio.run(run())


def test_ordinary_http_body_outlives_native_decision_deadline(deployed):
    with deployed(handshake_timeout_seconds=0.4) as server_side:
        with server_side.connect() as peer:
            peer.sendall(
                b"POST /ordinary HTTP/1.1\r\nHost: localhost\r\n"
                b"Content-Length: 5\r\nConnection: close\r\n\r\n"
            )
            until = time.monotonic() + 5
            while not server_side.calls:  # The server has the headers.
                assert time.monotonic() < until
                time.sleep(0.01)
            time.sleep(0.6)
            peer.sendall(b"ready")
            reply = _until_closed(peer)
        assert reply.startswith(b"HTTP/1.1 200 ") and reply.endswith(b"ordinary")
        assert server_side.calls == ["/ordinary", b"ready"]


def test_bare_line_feed_clients_keep_ordinary_http(deployed):
    with deployed() as server_side, server_side.connect() as peer:
        peer.sendall(b"GET /ordinary HTTP/1.1\nHost: localhost\nConnection: close\n\n")
        assert _until_closed(peer).endswith(b"ordinary")
        assert server_side.calls == ["/ordinary"]


def test_deployed_refusals_and_header_deadline_keep_ordinary_http(deployed):
    with deployed(handshake_timeout_seconds=0.4) as server_side:
        with server_side.connect() as peer:
            peer.sendall(
                f"GET {CONTROL_PATH} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
            )
            assert _until_closed(peer).count(b"HTTP/1.1") <= 1
        for partial in (b"GET / HTTP/1.1\r\nHost: local", CONTROL_REQUEST[:70]):
            with server_side.connect() as peer:
                started = time.monotonic()
                peer.sendall(partial)
                assert _until_closed(peer) == b""
                assert time.monotonic() - started < 4
        assert not server_side.calls
        # The peer can see the close just before the server's own callback.
        until = time.monotonic() + 5
        while server_side.responder._leases:
            assert time.monotonic() < until, "native lease leaked"
            time.sleep(0.001)

        # Keep-alive must outlive the native header deadline.
        with server_side.connect() as peer:
            for _ in range(2):
                peer.sendall(b"GET /ordinary HTTP/1.1\r\nHost: localhost\r\n\r\n")
                reply = b""
                while not reply.endswith(b"ordinary"):
                    part = peer.recv(4096)
                    assert part, "ordinary keep-alive connection closed"
                    reply += part
                assert b"connection: close" not in reply.lower()
                time.sleep(0.6)
        assert server_side.calls == ["/ordinary"] * 2

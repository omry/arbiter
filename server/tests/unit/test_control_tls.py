"""Inner TLS cancellation and actual worker ownership."""

import asyncio
from contextlib import suppress
import inspect
from pathlib import Path, PureWindowsPath
import threading
import time
from typing import Callable, cast

import pytest
from starlette.applications import Starlette
from wsproto import events

from arbiter_server import control_tls
from arbiter_server.authority import initialize_authority
from arbiter_server.errors import OperationError
from arbiter_server.limits import NativeTransportLimitsConfig as Limits
from arbiter_server.pairing_carrier import PAIRING_PATH, CONTROL_PATH
from server.tests.unit.test_control_carrier import setup
from server.tests.unit.test_pairing_carrier import Peer, Transport
from server.tests.unit.test_artifact_http_admission import live_server, wire_request
from server.tests.unit.test_native_http_protocol import _client


async def _real_tls_pair(
    root: Path,
    budget: int,
    *,
    input_chunk_limit: int | None = None,
    coalesce_input: bool = False,
):
    async def waiting(_carrier):
        await asyncio.Event().wait()

    owner, carrier, transport, ws = setup(waiting, max_buffered_bytes=budget)
    context = control_tls.SSL.Context(control_tls.SSL.TLS_CLIENT_METHOD)
    context.set_min_proto_version(control_tls.SSL.TLS1_3_VERSION)
    context.set_max_proto_version(control_tls.SSL.TLS1_3_VERSION)
    context.set_verify(control_tls.SSL.VERIFY_NONE, None)
    context.set_alpn_protos([control_tls.ALPN])
    client = control_tls.SSL.Connection(context, None)
    client.set_connect_state()
    original_send, original_receive = carrier.send, carrier.receive
    outgoing = bytearray()

    async def send(wire: bytes) -> None:
        await original_send(wire)
        ws.receive_data(bytes(transport.output))
        transport.output.clear()
        for event in ws.events():
            assert isinstance(event, events.BytesMessage)
            client.bio_write(event.data)

    async def receive():
        try:
            client.do_handshake()
        except control_tls.SSL.WantReadError:
            pass
        while True:
            try:
                outgoing.extend(client.bio_read(65536))
            except control_tls.SSL.WantReadError:
                break
        assert outgoing
        chunk_limit = input_chunk_limit or carrier.frame_limit
        frames = []
        while outgoing and (coalesce_input or not frames):
            data = bytes(outgoing[:chunk_limit])
            del outgoing[:chunk_limit]
            frames.append(ws.send(events.BytesMessage(data=data)))
        carrier.loop.call_soon(carrier.data_received, b"".join(frames))
        return await original_receive()

    carrier.send, carrier.receive = send, receive
    try:
        stream = await control_tls.ControlTLS.accept(carrier, root)
    except BaseException:
        carrier.connection_lost(None)
        owner.close()
        raise
    return owner, carrier, stream, client


def _client_recv(connection, size: int) -> bytes:
    result = bytearray()
    while len(result) < size:
        result.extend(connection.recv(size - len(result)))
    return bytes(result)


def _client_send(connection, data: bytes) -> None:
    remaining = data
    while remaining:
        remaining = remaining[connection.send(remaining) :]


def test_cancelled_tls_loader_retains_slot_until_worker_exits(monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def blocked(root):
        entered.set()
        assert release.wait(5)
        raise ValueError("synthetic loader exit")

    monkeypatch.setattr(control_tls, "_connection", blocked)

    async def run():
        async def handler(carrier):
            await control_tls.ControlTLS.accept(carrier, Path("unused"))

        owner, protocol, _, _ = setup(handler, max_connections=1)
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            protocol.connection_lost(None)
            assert protocol.task is not None
            await protocol.task
            assert len(owner._leases) == 1
            with pytest.raises(OperationError):
                owner.reserve()
            release.set()

            async def settle():
                while owner._leases:
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(settle(), 2)
            replacement = owner.reserve()
            replacement.close()
        finally:
            release.set()
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_cancelled_control_payload_retains_export_until_worker_exits():
    from cffi import FFI

    entered, release = threading.Event(), threading.Event()
    ffi = FFI()

    class Connection:
        calls = 0

        def send(self, data):
            self.calls += 1
            if self.calls == 1:
                return len(data)
            exported = ffi.from_buffer(data)
            entered.set()
            try:
                assert release.wait(5)
                return len(data)
            finally:
                del exported

        def bio_read(self, size):
            raise control_tls.SSL.WantReadError()

        def pending(self):
            return 0

    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        async def wait_for_entered():
            for _ in range(2000):
                if entered.is_set():
                    return
                await asyncio.sleep(0.001)
            raise AssertionError("worker did not enter")

        owner, carrier, _, _ = setup(waiting, max_connections=1)
        stream = control_tls.ControlTLS(
            carrier, cast(control_tls.SSL.Connection, Connection())
        )
        task = asyncio.create_task(stream.send(b"payload"))
        try:
            await wait_for_entered()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            carrier.connection_lost(None)
            assert len(owner._leases) == 1
            release.set()

            async def settled():
                while owner._leases:
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(settled(), 2)
        finally:
            release.set()
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_real_tls_disconnect_retains_capacity_and_health(
    tmp_path, private_windows_test_parent, monkeypatch
):
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = control_tls._connection

    def blocked(root):
        entered.set()
        assert release.wait(5)
        try:
            return original(root)
        finally:
            finished.set()

    monkeypatch.setattr(control_tls, "_connection", blocked)
    initialize_authority(
        tmp_path / "server" / "authority", recovery_file=tmp_path / "operator.json"
    )
    app = cast(
        Starlette, _client(tmp_path, native_transport=Limits(max_connections=1))._app
    )
    with live_server(
        app, ws=app.state.native_websocket_protocol, http=app.state.native_http_protocol
    ) as port:
        peer = Peer(port, CONTROL_PATH)
        try:
            assert isinstance(peer.next()[0], events.AcceptConnection)
            assert entered.wait(2)
            peer.close()
            with Peer(port, CONTROL_PATH) as other:
                rejection = other.next()[0]
                assert isinstance(rejection, events.RejectConnection)
                assert rejection.status_code == 503
            assert wire_request(port, "GET", "/_health_")[0] == 200
            assert len(app.state.pairing_responder._leases) == 1
        finally:
            release.set()
            peer.close()
        assert finished.wait(2)
        deadline = time.monotonic() + 2
        while app.state.pairing_responder._leases:
            assert time.monotonic() < deadline
            time.sleep(0.001)


def test_consumed_bio_input_is_released_before_another_carrier_read():
    released = threading.Event()

    class Input(bytes):
        def __del__(self):
            released.set()

    class Connection:
        calls = 0

        def operation(self):
            self.calls += 1
            # Four feeds consume the first delivery. The fifth needs another read.
            if self.calls <= 5:
                raise control_tls.SSL.WantReadError()
            return b"complete"

        def bio_read(self, size):
            raise control_tls.SSL.WantReadError()

        def pending(self):
            return 0

        def bio_write(self, data):
            return len(data)

    async def run():
        async def handler(carrier):
            await asyncio.Event().wait()

        owner, carrier, _, _ = setup(handler)
        reads = 0

        async def receive():
            nonlocal reads
            reads += 1
            if reads == 1:
                return Input(b"x" * 65536)
            assert released.is_set(), "consumed input retained across next read"
            return b"next input"

        carrier.receive = receive
        connection = Connection()
        channel = control_tls.ControlTLS(
            carrier, cast(control_tls.SSL.Connection, connection)
        )
        try:
            assert await channel._call(connection.operation) == b"complete"
            assert reads == 2
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


@pytest.mark.parametrize("size", [8192, 8193])
def test_decoded_control_respects_configured_buffer_budget(size):
    class Connection:
        pending_data = bytearray(size.to_bytes(4, "big") + b"x" * size)
        written = 0

        def recv(self, count):
            data = bytes(self.pending_data[:count])
            del self.pending_data[:count]
            return data

        def send(self, data):
            self.written += len(data)
            return len(data)

        def bio_read(self, count):
            raise control_tls.SSL.WantReadError()

        def pending(self):
            return 0

    async def run():
        async def handler(carrier):
            await asyncio.Event().wait()

        owner, carrier, _, _ = setup(handler, max_buffered_bytes=32768)
        connection = Connection()
        stream = control_tls.ControlTLS(
            carrier, cast(control_tls.SSL.Connection, connection)
        )
        try:
            if size == 8192:
                assert len(await stream.receive()) == size
                await stream.send(b"x" * size)
            else:
                with pytest.raises(ValueError, match="limit"):
                    await stream.receive()
                assert len(connection.pending_data) == size
                with pytest.raises(ValueError, match="limit"):
                    await stream.send(b"x" * size)
                assert connection.written == 0
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


@pytest.mark.parametrize("budget", [32768, 65536, 262144])
def test_real_tls_send_accepts_effective_plaintext_boundary(
    tmp_path, private_windows_test_parent, budget
):
    async def run():
        root = tmp_path / f"authority-{budget}"
        initialize_authority(root, recovery_file=tmp_path / f"operator-{budget}.json")
        owner, carrier, stream, client = await _real_tls_pair(root, budget)
        try:
            limit = min(control_tls.MAX_CONTROL, carrier.frame_limit)
            for size in (limit - 1, limit):
                payload = b"x" * size
                await stream.send(payload)
                assert (
                    _client_recv(client, size + 4) == size.to_bytes(4, "big") + payload
                )
            with pytest.raises(ValueError, match="limit"):
                await stream.send(b"x" * (limit + 1))
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_real_tls_rejects_partial_record_before_native_budget_overrun(
    tmp_path, private_windows_test_parent
):
    async def run():
        root = tmp_path / "authority"
        initialize_authority(root, recovery_file=tmp_path / "operator.json")
        owner, carrier, stream, client = await _real_tls_pair(root, 8192)
        try:
            assert client.send((2048).to_bytes(4, "big") + b"x" * (16384 - 4)) == 16384
            with pytest.raises(ValueError, match="Control TLS input|Pairing carrier"):
                await stream.receive()
            assert carrier.closed
            assert carrier.credits.fed <= carrier.limits.max_buffered_bytes // 2
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_real_tls_default_boundary_request_reply(tmp_path, private_windows_test_parent):
    async def run():
        root = tmp_path / "authority"
        initialize_authority(root, recovery_file=tmp_path / "operator.json")
        owner, carrier, stream, client = await _real_tls_pair(root, 262144)
        try:
            payload = b"r" * 65536
            _client_send(client, len(payload).to_bytes(4, "big") + payload)
            assert await stream.receive() == payload
            await stream.send(payload)
            assert _client_recv(client, len(payload) + 4) == (
                len(payload).to_bytes(4, "big") + payload
            )
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


@pytest.mark.parametrize("coalesce_input", [False, True])
def test_real_tls_default_boundary_record_fragmentation(
    tmp_path, private_windows_test_parent, coalesce_input
):
    async def run():
        root = tmp_path / f"authority-{coalesce_input}"
        initialize_authority(
            root, recovery_file=tmp_path / f"operator-{coalesce_input}.json"
        )
        owner, carrier, stream, client = await _real_tls_pair(
            root, 262144, input_chunk_limit=16406, coalesce_input=coalesce_input
        )
        try:
            snapshots = []
            original_feed = stream._feed

            async def observed_feed():
                await original_feed()
                snapshots.append(
                    (len(stream._input), stream._offset, carrier.credits.adapter)
                )

            stream._feed = observed_feed
            payload = b"r" * 65536
            _client_send(client, len(payload).to_bytes(4, "big") + payload)
            assert await asyncio.wait_for(stream.receive(), 3) == payload
            assert any(
                remaining > offset > 0 and adapter == remaining
                for remaining, offset, adapter in snapshots
            )
            assert carrier.credits.fed <= carrier.limits.max_buffered_bytes // 2
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def _live_tls_bytes(*, carrier=None, stream=None, transport=None) -> int:
    objects: dict[int, int] = {}
    frame = inspect.currentframe()
    assert frame is not None
    frame = frame.f_back
    while frame is not None:
        name = frame.f_code.co_name
        filename = frame.f_code.co_filename.replace("\\", "/")
        if (
            (filename.endswith("/control_tls.py") and name == "send")
            or (
                filename.endswith("/native_stream.py")
                and name in {"_call", "_pump", "_feed"}
            )
            or (
                filename.endswith("/pairing_carrier.py")
                and name in {"send", "_write", "_event", "data_received"}
            )
        ):
            for value in frame.f_locals.values():
                if isinstance(value, (bytes, bytearray)) and value:
                    objects.setdefault(id(value), len(value))
        frame = frame.f_back
    instance_values: list[object] = []
    if carrier is not None:
        instance_values.extend(
            (carrier.buffer, carrier.initial_header, *list(carrier.queue._queue))
        )
    if stream is not None:
        instance_values.append(stream._input)
    if transport is not None:
        instance_values.append(transport.output)
    for value in instance_values:
        if isinstance(value, (bytes, bytearray)) and value:
            objects.setdefault(id(value), len(value))
    return sum(objects.values())


def _compiled_live_tls_bytes(filename: str, function_name: str) -> int:
    namespace: dict[str, object] = {"_live_tls_bytes": _live_tls_bytes}
    code = compile(
        f"def {function_name}():\n"
        "    payload = b'x' * 64\n"
        "    return _live_tls_bytes()\n",
        filename,
        "exec",
    )
    exec(code, namespace)
    function = cast(Callable[[], int], namespace[function_name])
    return function()


@pytest.mark.parametrize(
    ("filename", "function_name"),
    [
        (str(Path("arbiter_server") / "control_tls.py"), "send"),
        (str(PureWindowsPath("arbiter_server") / "control_tls.py"), "send"),
        (str(Path("arbiter_server") / "native_stream.py"), "_pump"),
        (str(PureWindowsPath("arbiter_server") / "native_stream.py"), "_pump"),
        (str(Path("arbiter_server") / "pairing_carrier.py"), "_write"),
        (str(PureWindowsPath("arbiter_server") / "pairing_carrier.py"), "_write"),
    ],
)
def test_live_tls_bytes_counts_matching_frame_payload(filename, function_name):
    assert _compiled_live_tls_bytes(filename, function_name) == 64


@pytest.mark.parametrize("budget", [8192, 32768])
def test_real_tls_output_ownership_stays_within_small_budget(
    tmp_path, private_windows_test_parent, budget
):
    async def run():
        root = tmp_path / f"authority-output-{budget}"
        initialize_authority(
            root, recovery_file=tmp_path / f"operator-output-{budget}.json"
        )
        owner, carrier, stream, _client = await _real_tls_pair(root, budget)
        assert isinstance(carrier.transport, Transport)
        transport: Transport = carrier.transport
        original_write = transport.write
        samples: list[int] = []
        writes = 0
        blocked = asyncio.Event()

        def write(data):
            nonlocal writes
            original_write(data)
            # Include stack-local and instance-held carrier/stream/transport buffers.
            samples.append(
                _live_tls_bytes(carrier=carrier, stream=stream, transport=transport)
            )
            writes += 1
            if writes == 1:
                carrier.writable.clear()
                blocked.set()

        transport.write = write
        try:
            task = asyncio.create_task(stream.send(b"x" * carrier.frame_limit))
            await asyncio.wait_for(blocked.wait(), 2)
            assert not task.done()
            carrier.writable.set()
            await asyncio.wait_for(task, 2)
            assert writes >= 2
            assert max(samples) <= budget
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_real_tls_handshake_input_respects_small_budget(
    tmp_path, private_windows_test_parent
):
    async def run():
        root = tmp_path / "authority-handshake"
        initialize_authority(root, recovery_file=tmp_path / "operator-handshake.json")

        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, _transport, ws = setup(waiting, max_buffered_bytes=8192)
        original_receive = carrier.receive
        prefix = b"\x16\x03\x03\x40\x00\x01\x00\x3f\xfc" + b"x" * (12288 - 9)
        offset = 0

        async def receive():
            nonlocal offset
            part = prefix[offset : offset + 2048]
            offset += len(part)
            carrier.loop.call_soon(
                carrier.data_received, ws.send(events.BytesMessage(data=part))
            )
            return await original_receive()

        carrier.receive = receive
        try:
            with pytest.raises(ValueError, match="Control TLS input|Pairing carrier"):
                await asyncio.wait_for(control_tls.ControlTLS.accept(carrier, root), 3)
            assert carrier.closed
            assert not carrier.control_started_once
            assert offset <= carrier.limits.max_buffered_bytes
            assert carrier.credits.fed <= carrier.limits.max_buffered_bytes // 2
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_control_input_preflight_includes_pending_tls_owner():
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, transport, ws = setup(waiting, max_buffered_bytes=8192)
        try:
            carrier.credits.fed = 2048
            carrier.credits.pending = 1024
            carrier.data_received(ws.send(events.BytesMessage(data=b"x" * 1710)))
            assert carrier.closed
            assert transport.closed
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


@pytest.mark.parametrize("target", [CONTROL_PATH, PAIRING_PATH + ("A" * 22) + "/pair"])
def test_cancelled_receive_joins_race_children(target):
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, _transport, _ws = setup(waiting, target=target)
        try:
            before = set(asyncio.all_tasks())
            reader = (
                asyncio.create_task(carrier.receive())
                if target == CONTROL_PATH
                else carrier.task
            )
            assert reader is not None
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            reader.cancel()
            with suppress(asyncio.CancelledError):
                await reader
            await asyncio.sleep(0)
            assert not (asyncio.all_tasks() - before)
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_live_tls_bytes_counts_instance_held_buffers():
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, transport, _ = setup(waiting)
        stream = control_tls.ControlTLS(
            carrier, cast(control_tls.SSL.Connection, object())
        )
        try:
            carrier.buffer.extend(b"b" * 11)
            carrier.queue.put_nowait(b"q" * 13)
            stream._input = b"a" * 17
            transport.output.extend(b"t" * 19)
            assert (
                _live_tls_bytes(carrier=carrier, stream=stream, transport=transport)
                == 11 + 13 + 17 + 19
            )
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_real_tls_input_fragment_oracle_respects_budget(
    tmp_path, private_windows_test_parent
):
    async def run():
        root = tmp_path / "authority-oracle"
        initialize_authority(root, recovery_file=tmp_path / "operator-oracle.json")
        budget = 65536
        owner, carrier, stream, client = await _real_tls_pair(
            root, budget, input_chunk_limit=4096, coalesce_input=False
        )
        assert isinstance(carrier.transport, Transport)
        transport: Transport = carrier.transport
        samples: list[int] = []
        original_feed = stream._feed
        original_data_received = carrier.data_received

        def observed_data_received(data: bytes) -> None:
            original_data_received(data)
            samples.append(
                _live_tls_bytes(carrier=carrier, stream=stream, transport=transport)
            )

        async def observed_feed() -> None:
            await original_feed()
            samples.append(
                _live_tls_bytes(carrier=carrier, stream=stream, transport=transport)
            )

        carrier.data_received = observed_data_received  # type: ignore[method-assign]
        stream._feed = observed_feed  # type: ignore[method-assign]
        try:
            payload = b"m" * 16384
            _client_send(client, len(payload).to_bytes(4, "big") + payload)
            assert await asyncio.wait_for(stream.receive(), 3) == payload
            assert samples and max(samples) <= budget
            assert carrier.credits.fed <= budget // 2
            assert carrier.credits.adapter == 0
            assert carrier.credits.worker == 0
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_live_tls_bytes_samples_during_successful_coalescing_with_blocked_send(
    tmp_path, private_windows_test_parent
):
    async def run():
        root = tmp_path / "authority-coalesce-oracle"
        initialize_authority(
            root, recovery_file=tmp_path / "operator-coalesce-oracle.json"
        )
        budget = 16384
        owner, carrier, stream, _client = await _real_tls_pair(root, budget)
        assert isinstance(carrier.transport, Transport)
        transport: Transport = carrier.transport
        original_write = transport.write
        blocked = asyncio.Event()

        def write_and_block(data: bytes) -> None:
            original_write(data)
            transport.buffered = len(transport.output)
            if not blocked.is_set():
                carrier.writable.clear()
                blocked.set()

        transport.write = write_and_block
        # Reset transport.output so transport.buffered reflects only active
        # outbound bytes written during this blocked send.
        transport.output.clear()
        transport.buffered = 0
        try:
            send_task = asyncio.create_task(stream.send(b"s" * 2048))
            await asyncio.wait_for(blocked.wait(), 2)
            assert not send_task.done()
            assert carrier.credits.worker > 0
            assert transport.buffered > 0

            # Seed one queued message, then coalesce a second frame at the
            # exact ledger boundary while send_task is blocked with live
            # worker chunk and non-empty transport write buffer.
            # Note: use fresh client WSConnection synced with carrier state by
            # exercising PairingProtocol._event directly via BytesMessage.
            carrier._event(events.BytesMessage(data=b"p" * 512, message_finished=True))
            assert not carrier.closed
            assert carrier.credits.queued == 512

            non_frame = (
                carrier.credits.fed
                + carrier.credits.pending
                + carrier.credits.adapter
                + carrier.credits.worker
            )
            outbound = carrier._control_outbound_bytes()
            headroom = budget - non_frame - 2 * carrier.credits.queued - outbound
            boundary_frame = min(carrier.frame_limit, headroom // 3)
            assert boundary_frame > 0
            assert carrier.credits.can_accept_frame(
                boundary_frame, queued=512, outbound=outbound
            )
            if boundary_frame < carrier.frame_limit:
                assert not carrier.credits.can_accept_frame(
                    boundary_frame + 1, queued=512, outbound=outbound
                )

            samples: list[int] = []
            original_coalesce = carrier.credits.coalesce_frame

            def sample_coalesce(pending, buffer, *, outbound=0):
                combined = original_coalesce(pending, buffer, outbound=outbound)
                assert combined is not None
                # The returned copy is not yet a frame local: count it here.
                samples.append(
                    _live_tls_bytes(carrier=carrier, stream=stream, transport=transport)
                    + len(combined)
                    + carrier.credits.worker
                )
                return combined

            carrier.credits.coalesce_frame = sample_coalesce  # type: ignore[method-assign]
            carrier._event(
                events.BytesMessage(data=b"c" * boundary_frame, message_finished=True)
            )
            assert not carrier.closed
            assert len(samples) == 1
            assert samples[0] <= budget
            assert carrier.credits.queued == 512 + boundary_frame

            # The exact-boundary frame leaves no room for the next TLS output
            # copy: drain it, then resume the blocked send and let it complete.
            carrier.credits.release_queued(len(carrier.queue.get_nowait()))
            assert carrier.credits.queued == 0
            carrier.writable.set()
            transport.buffered = 0
            await asyncio.wait_for(send_task, 2)
        finally:
            carrier.writable.set()
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


class _OversizedPending:
    """Real TLS connection whose pending count fills the shared ledger."""

    def __init__(self, connection, carrier, outbound: int, extra: int) -> None:
        self._connection, self._carrier = connection, carrier
        self._outbound, self._extra = outbound, extra
        self.chunk = 0
        self.pending_sizes: list[int] = []

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def bio_read(self, size):
        try:
            data = self._connection.bio_read(size)
        except control_tls.SSL.WantReadError:
            self.chunk = 0
            raise
        self.chunk = len(data)
        return data

    def pending(self) -> int:
        credits = self._carrier.credits
        other = (
            credits.fed
            + credits.adapter
            + self.chunk
            + 2 * credits.queued
            + credits.fragment
            + self._outbound
        )
        self.pending_sizes.append(credits.maximum - other + self._extra)
        return self.pending_sizes[-1]


@pytest.mark.parametrize("extra", [0, 1])
def test_real_tls_pending_update_counts_queued_adapter_fragment_worker_and_outbound(
    tmp_path, private_windows_test_parent, extra
):
    async def run():
        root = tmp_path / f"authority-pending-ledger-{extra}"
        initialize_authority(
            root, recovery_file=tmp_path / f"operator-pending-ledger-{extra}.json"
        )
        budget = 16384
        owner, carrier, stream, _client = await _real_tls_pair(root, budget)
        assert isinstance(carrier.transport, Transport)
        transport: Transport = carrier.transport
        try:
            # Coexisting owners: a queued frame, a partial fragment, adapter
            # input, and a non-empty transport write buffer.
            carrier._event(events.BytesMessage(data=b"q" * 256, message_finished=True))
            carrier._event(events.BytesMessage(data=b"f" * 128, message_finished=False))
            carrier.credits.set_adapter(64)
            transport.buffered = 512
            assert carrier.credits.queued == 256
            assert carrier.credits.fragment == 128
            assert not carrier.closed
            pending_before = carrier.credits.pending

            proxy = _OversizedPending(stream.connection, carrier, 512, extra)
            stream.connection = proxy  # type: ignore[assignment]
            output_before, sent_before = bytes(transport.output), carrier.sent
            task = asyncio.create_task(stream.send(b"s" * 1024))
            with pytest.raises(ValueError, match="pending data exceeded limit"):
                await asyncio.wait_for(task, 2)
            assert carrier.closed
            assert len(proxy.pending_sizes) == 1
            if extra:
                # Over by one: update_pending rejects before any mutation, so
                # pending is untouched and the worker owner still holds the
                # pre-step reservation, not the chunk.
                assert carrier.credits.pending == pending_before
                assert carrier.credits.worker == max(1, carrier.frame_limit // 2)
            else:
                # Exactly at the ceiling: update_pending accepts and stores the
                # chunk, then the TLS output write has no room for its wire
                # frame and is rejected before any WebSocket frame is built.
                assert carrier.credits.pending == proxy.pending_sizes[0]
                assert carrier.credits.worker == proxy.chunk > 0
                assert carrier.sent == sent_before
                assert bytes(transport.output) == output_before
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())

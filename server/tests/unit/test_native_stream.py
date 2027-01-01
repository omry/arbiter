"""Shared pump progress and credits, including actual cancelled worker owners."""

import asyncio
from contextlib import closing, suppress
from datetime import datetime, timedelta, timezone
import hashlib
import random
import sqlite3
import threading
import time
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import load_der_private_key
from OpenSSL import SSL
import pytest
from wsproto import ConnectionType, WSConnection, events

from arbiter_server import credentials
from arbiter_server.authority import AuthorityBusy, initialize_authority
from arbiter_server.enrollment import EnrollmentRequests
from arbiter_server.errors import OperationError
from arbiter_server.limits import NativeTransportLimitsConfig as Limits
from arbiter_server.native_stream import (
    CHUNK,
    NATIVE_ALPN,
    PARSE,
    CarrierCredits,
    NativeTLS,
    StreamCredits,
    TLSStream,
)
from arbiter_server.pairing import PairingResponder
from arbiter_server.pairing_carrier import (
    CONTROL_PATH,
    MAX_FRAMES_PER_TURN,
    PairingProtocol,
)
from server.tests.unit.test_control_carrier import setup
from server.tests.unit.test_credentials import dbpath
from server.tests.unit.test_pairing_carrier import Transport


class Connection:
    def __init__(self):
        self.output = []
        self.received = bytearray()
        self.attempts = 0

    def bio_read(self, size):
        if self.output:
            return self.output.pop(0)
        raise SSL.WantReadError()

    def pending(self) -> int:
        return 0

    def bio_write(self, data):
        self.received.extend(data)
        return len(data)

    def send(self, data):
        return len(data)

    def recv(self, size):
        raise SSL.WantReadError()

    def shutdown(self):
        return None


def test_want_write_drains_before_retry_and_read_feeds_bounded_chunks():
    async def run():
        async def waiting(carrier):
            await asyncio.Event().wait()

        owner, carrier, _, _ = setup(waiting)
        connection = Connection()
        stream = TLSStream(carrier, cast(SSL.Connection, connection))
        sends = []

        async def capture(wire):
            sends.append(wire)

        carrier.send = capture

        async def receive():
            return b"x" * (CHUNK + 1)

        carrier.receive = receive

        def operation():
            connection.attempts += 1
            if connection.attempts == 1:
                connection.output.append(b"drain first")
                raise SSL.WantWriteError()
            assert sends == [b"drain first"]
            if len(connection.received) < CHUNK + 1:
                raise SSL.WantReadError()
            return b"complete"

        try:
            assert await stream._call(operation) == b"complete"
            assert connection.received == b"x" * (CHUNK + 1)
            assert carrier.credits.fed == CHUNK + 1
            assert carrier.credits.adapter == 0
            assert connection.attempts == 4
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_short_writes_charge_each_input_byte_once():
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, _, _ = setup(waiting, max_buffered_bytes=8192)
        connection = Connection()
        stream = TLSStream(carrier, cast(SSL.Connection, connection))
        payload = bytes(range(256)) * 2
        received_calls = 0

        async def run_inline(lease, operation):
            return operation()

        carrier.responder._run = run_inline

        async def receive():
            nonlocal received_calls
            received_calls += 1
            return payload

        def write_one(data):
            connection.received.extend(data[:1])
            return 1

        carrier.receive = receive
        connection.bio_write = write_one

        def operation():
            if len(connection.received) < len(payload):
                raise SSL.WantReadError()
            return b"complete"

        try:
            assert await stream._call(operation) == b"complete"
            assert connection.received == payload
            assert received_calls == 1
            assert carrier.credits.fed == len(payload)
            assert carrier.credits.adapter == 0
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_varied_short_writes_charge_across_chunk_boundary():
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, _, _ = setup(waiting, max_buffered_bytes=65536)
        connection = Connection()
        stream = TLSStream(carrier, cast(SSL.Connection, connection))
        payload = bytes(index % 251 for index in range(CHUNK + 257))
        sequence = (1, 19, 4097, 2, 8191, 7, 13)
        write_calls = 0
        write_lengths = []
        received_calls = 0

        async def run_inline(lease, operation):
            return operation()

        carrier.responder._run = run_inline

        async def receive():
            nonlocal received_calls
            received_calls += 1
            return payload

        def write_varied(data):
            nonlocal write_calls
            accepted = min(sequence[write_calls % len(sequence)], len(data))
            write_calls += 1
            write_lengths.append(len(data))
            connection.received.extend(data[:accepted])
            return accepted

        carrier.receive = receive
        connection.bio_write = write_varied

        def operation():
            if len(connection.received) < len(payload):
                raise SSL.WantReadError()
            return b"complete"

        try:
            assert await stream._call(operation) == b"complete"
            assert connection.received == payload
            assert received_calls == 1
            assert max(write_lengths) == CHUNK
            assert min(write_lengths) < CHUNK
            assert carrier.credits.fed == len(payload)
            assert carrier.credits.adapter == 0
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_input_over_half_budget_still_aborts():
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, transport, _ = setup(waiting, max_buffered_bytes=8192)
        connection = Connection()
        stream = TLSStream(carrier, cast(SSL.Connection, connection))

        async def run_inline(lease, operation):
            return operation()

        async def receive():
            return b"x" * 4097

        carrier.responder._run = run_inline
        carrier.receive = receive

        def operation():
            raise SSL.WantReadError()

        try:
            with pytest.raises(ValueError, match="input exceeded limit"):
                await stream._call(operation)
            assert carrier.closed and transport.closed
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_whole_delivery_is_charged_before_any_input_reaches_tls():
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, transport, _ = setup(waiting)
        half = carrier.limits.max_buffered_bytes // 2
        connection = Connection()
        stream = TLSStream(carrier, cast(SSL.Connection, connection))
        deliveries = [b"h" * CHUNK, b"x" * (half - CHUNK + 1)]

        async def receive():
            return deliveries.pop(0)

        carrier.receive = receive

        def operation():
            # One chunk of the second delivery would be enough to finish.
            if len(connection.received) < 2 * CHUNK:
                raise SSL.WantReadError()
            return b"complete"

        try:
            with pytest.raises(ValueError, match="input exceeded limit"):
                await stream._call(operation)
            assert connection.received == b"h" * CHUNK
            assert carrier.closed and transport.closed
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_input_is_fed_without_another_copy():
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, _, _ = setup(waiting)
        connection = Connection()
        stream = TLSStream(carrier, cast(SSL.Connection, connection))
        payload = b"x" * (CHUNK + 1)
        owners = []

        async def receive():
            return payload

        def write(data):
            owners.append(memoryview(data).obj is payload)
            connection.received.extend(data)
            return len(data)

        carrier.receive = receive
        connection.bio_write = write

        def operation():
            if len(connection.received) < len(payload):
                raise SSL.WantReadError()
            return b"complete"

        try:
            assert await stream._call(operation) == b"complete"
            assert owners == [True, True]
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_output_drains_in_half_frame_messages():
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, _, _ = setup(waiting)
        connection = Connection()
        stream = TLSStream(carrier, cast(SSL.Connection, connection))
        sizes = []

        def bio_read(size):
            sizes.append(size)
            raise SSL.WantReadError()

        connection.bio_read = bio_read
        try:
            await stream._call(lambda: None)
            assert sizes == [carrier.frame_limit // 2]
            assert sizes[0] > CHUNK
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


@pytest.mark.parametrize(
    "owner", ["pending", "queued", "fragment", "adapter", "worker"]
)
def test_input_credit_counts_every_buffer_owner(owner):
    credits = CarrierCredits(100, threading.Lock())
    credits.pending, credits.queued, credits.fragment = 10, 10, 10
    credits.adapter, credits.worker = 15, 15
    credits.reserve_input(30)
    assert credits.fed == 30

    credits.fed = 0
    setattr(credits, owner, getattr(credits, owner) + 1)
    with pytest.raises(ValueError, match="pending data exceeded limit"):
        credits.reserve_input(30)
    assert credits.fed == 0


@pytest.mark.parametrize("owner", ["fed", "pending", "queued", "adapter", "worker"])
def test_frame_admission_counts_every_buffer_owner(owner):
    credits = CarrierCredits(100, threading.Lock())
    credits.fed, credits.pending, credits.queued = 10, 10, 10
    credits.adapter, credits.worker = 15, 15
    # 10 + 10 + 2*10 + 15 + 15 + 3*10 = 100
    assert credits.can_accept_frame(10)
    assert not credits.can_accept_frame(-1)
    assert not credits.can_accept_frame(10, queued=-1)

    setattr(credits, owner, getattr(credits, owner) + 1)
    assert not credits.can_accept_frame(10)


def test_worker_chunk_charged_during_blocked_send_and_retained_on_cancel():
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, transport, ws = setup(waiting, max_buffered_bytes=8192)
        connection = Connection()
        stream = TLSStream(carrier, cast(SSL.Connection, connection))
        entered = asyncio.Event()
        release = asyncio.Event()
        observed_worker = []

        async def blocked_send(wire: bytes) -> None:
            observed_worker.append(carrier.credits.worker)
            entered.set()
            await release.wait()

        carrier.send = blocked_send
        connection.output.append(b"o" * 1024)
        task = asyncio.create_task(stream._call(lambda: None))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert observed_worker == [1024]
            assert carrier.credits.worker == 1024
            # With worker=1024 and fed=4096, 3*1025 + 4096 + 1024 = 8195 > 8192
            carrier.credits.fed = 4096
            assert not carrier.credits.can_accept_frame(1025)
            assert carrier.credits.can_accept_frame(1024)
            release.set()
            await asyncio.wait_for(task, 2)
            assert carrier.credits.worker == 0

            # Cancellation during blocked send retains worker credit and aborts.
            entered.clear()
            release.clear()
            connection.output.append(b"c" * 777)
            task2 = asyncio.create_task(stream._call(lambda: None))
            await asyncio.wait_for(entered.wait(), 2)
            assert carrier.credits.worker == 777
            task2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task2
            assert carrier.closed and transport.closed
            assert carrier.credits.worker == 777
        finally:
            release.set()
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def _instance_held_bytes(carrier, stream, transport) -> int:
    objects: dict[int, int] = {}
    for value in (
        carrier.buffer,
        carrier.initial_header,
        stream._input,
        transport.output,
        *list(carrier.queue._queue),
    ):
        if isinstance(value, (bytes, bytearray)) and value:
            objects.setdefault(id(value), len(value))
    return sum(objects.values())


def test_race_second_frame_against_blocked_partial_bio_write_and_disconnect():
    entered, release = threading.Event(), threading.Event()

    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, transport, ws = setup(
            waiting, max_connections=1, max_buffered_bytes=8192
        )
        connection = Connection()
        stream = TLSStream(carrier, cast(SSL.Connection, connection))
        write_calls = 0

        def blocked_partial_write(data):
            nonlocal write_calls
            write_calls += 1
            if write_calls == 1:
                accepted = min(512, len(data))
                connection.received.extend(data[:accepted])
                return accepted
            entered.set()
            assert release.wait(5)
            connection.received.extend(data)
            return len(data)

        connection.bio_write = blocked_partial_write

        def operation():
            if len(connection.received) < 2048:
                raise SSL.WantReadError()
            return b"done"

        # Deliver first frame (2048 bytes) through the real WebSocket carrier.
        carrier.data_received(ws.send(events.BytesMessage(data=b"a" * 2048)))
        task = asyncio.create_task(stream._call(operation))
        try:

            async def wait_entered():
                while not entered.is_set():
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(wait_entered(), 2)
            assert carrier.credits.fed == 2048
            assert carrier.credits.adapter == 2048
            assert _instance_held_bytes(carrier, stream, transport) <= 8192

            # Second fragmented frame (512 + 512 = 1024) fits with adapter=2048:
            # 2048 + 2048 + 3*1024 = 7168 <= 8192.
            carrier.data_received(
                ws.send(events.BytesMessage(data=b"b" * 512, message_finished=False))
            )
            assert carrier.credits.fragment == 512
            assert _instance_held_bytes(carrier, stream, transport) <= 8192
            carrier.data_received(
                ws.send(events.BytesMessage(data=b"c" * 512, message_finished=True))
            )
            assert not carrier.closed
            assert carrier.credits.queued == 1024
            assert carrier.credits.fragment == 0
            assert _instance_held_bytes(carrier, stream, transport) <= 8192

            # Third frame (683 bytes) would fit if adapter were ignored
            # (2048 + 2*1024 + 3*683 = 6145 <= 8192), but with adapter=2048
            # total is 8193 > 8192 and must abort before buffer extension.
            carrier.data_received(
                ws.send(events.BytesMessage(data=b"d" * 683, message_finished=False))
            )
            assert carrier.closed and transport.closed
            assert len(carrier.buffer) == 0
            assert carrier.queue.empty()
            assert carrier.credits.queued == 0 and carrier.credits.fragment == 0

            # Disconnect while partial bio_write is still blocked in worker:
            # lease, capacity slot, and adapter credit survive until worker exits.
            carrier.connection_lost(None)
            assert len(owner._leases) == 1
            with pytest.raises(OperationError):
                owner.reserve()
            assert carrier.credits.adapter == 2048

            release.set()
            with pytest.raises(BaseException) as exc_info:
                await asyncio.wait_for(task, 2)
            assert isinstance(exc_info.value, (asyncio.CancelledError, ValueError))

            async def settled():
                while owner._leases:
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(settled(), 2)
            replacement = owner.reserve()
            replacement.close()
        finally:
            release.set()
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_pre_step_worker_reservation_charges_frame_checks_before_bio_read():
    """Prove pre-step worker reservation holds frame_limit//2 while step() blocks."""

    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, transport, ws = setup(waiting, max_buffered_bytes=8192)
        entered = threading.Event()
        release = threading.Event()

        class BlockingBioReadConnection(Connection):
            def bio_read(self, size: int) -> bytes:
                entered.set()
                release.wait(2)
                raise SSL.WantReadError()

        connection = BlockingBioReadConnection()
        stream = TLSStream(carrier, cast(SSL.Connection, connection))
        expected_limit = max(1, carrier.frame_limit // 2)
        assert expected_limit == 1024
        try:
            task = asyncio.create_task(stream._call(lambda: "done"))
            while not entered.is_set():
                await asyncio.sleep(0.001)
            # Worker thread is still blocked inside bio_read: pre-step
            # reservation must already be charged before any chunk is returned.
            assert carrier.credits.worker == expected_limit
            # Exact boundary with worker=1024: 1024 + 3*2389 = 8191 <= 8192.
            # One-over: 1024 + 3*2390 = 8194 > 8192.
            assert carrier.credits.can_accept_frame(2389)
            assert not carrier.credits.can_accept_frame(2390)
            # Frame of 2048 bytes (frame_limit=2048) fits: 1024 + 3*2048 = 7168 <= 8192.
            # With queued=2048, second frame of 1024 fits (1024 + 4096 + 3072 = 8192),
            # whereas 1025 overflows (8195 > 8192) and aborts at Check 1.
            carrier.data_received(
                ws.send(events.BytesMessage(data=b"a" * 2048, message_finished=True))
            )
            assert not carrier.closed
            assert carrier.credits.queued == 2048
            carrier.data_received(
                ws.send(events.BytesMessage(data=b"b" * 1025, message_finished=False))
            )
            assert carrier.closed and transport.closed
            assert len(carrier.buffer) == 0
            release.set()
            assert await asyncio.wait_for(task, 2) == "done"
            assert carrier.credits.worker == 0
        finally:
            release.set()
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure, message",
    [
        ("write-stall", "TLS write made no progress"),
        ("zero-input", "TLS input made no progress"),
        ("pending-overrun", "pending data exceeded limit"),
    ],
)
def test_pump_failure_aborts_and_rejects_later_calls(failure, message):
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, transport, _ = setup(waiting)
        connection = Connection()
        stream = TLSStream(carrier, cast(SSL.Connection, connection))

        async def receive():
            return b"input"

        carrier.receive = receive
        if failure == "zero-input":
            connection.bio_write = lambda data: 0
        if failure == "pending-overrun":
            connection.pending = lambda: carrier.limits.max_buffered_bytes + 1

        def operation():
            if failure == "write-stall":
                raise SSL.WantWriteError()
            if failure == "zero-input":
                raise SSL.WantReadError()

        try:
            with pytest.raises(ValueError, match=message):
                await asyncio.wait_for(stream._call(operation), 2)
            assert carrier.closed and transport.closed
            with pytest.raises(ValueError, match="closed"):
                await stream._call(lambda: None)
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


@pytest.mark.parametrize("direction", ["send", "receive"])
def test_cancellation_during_carrier_io_is_terminal(direction):
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, transport, _ = setup(waiting)
        connection = Connection()
        stream = TLSStream(carrier, cast(SSL.Connection, connection))
        entered = asyncio.Event()

        async def blocked_send(wire: bytes) -> None:
            entered.set()
            await asyncio.Event().wait()

        async def blocked_receive() -> bytes:
            entered.set()
            await asyncio.Event().wait()
            return b""

        if direction == "send":
            connection.output.append(b"outgoing TLS")
            carrier.send = blocked_send
            operation = lambda: None
        else:
            carrier.receive = blocked_receive
            operation = lambda: connection.recv(1)
        task = asyncio.create_task(stream._call(operation))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            with pytest.raises(ValueError, match="Concurrent"):
                await stream._call(lambda: None)
            assert not carrier.closed
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert carrier.closed and transport.closed
            with pytest.raises(ValueError, match="closed"):
                await stream._call(lambda: None)
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_cancelled_worker_keeps_lease_and_adapter_until_actual_exit():
    entered, release = threading.Event(), threading.Event()

    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, transport, _ = setup(waiting, max_connections=1)
        stream = TLSStream(carrier, cast(SSL.Connection, Connection()))
        carrier.credits.adapter = 17

        def operation():
            entered.set()
            assert release.wait(5)

        task = asyncio.create_task(stream._call(operation))
        try:

            async def entered_worker():
                while not entered.is_set():
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(entered_worker(), 2)
            with pytest.raises(ValueError, match="Concurrent"):
                await stream._call(lambda: None)
            assert not carrier.closed
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert carrier.closed and transport.closed
            assert carrier.credits.adapter == 17
            with pytest.raises(ValueError, match="Concurrent"):
                await stream._call(lambda: None)
            carrier.connection_lost(None)
            assert len(owner._leases) == 1
            release.set()

            async def settled():
                while owner._leases:
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(settled(), 2)
            with pytest.raises(ValueError, match="closed"):
                await stream._call(lambda: None)
            replacement = owner.reserve()
            replacement.close()
        finally:
            release.set()
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def _credits_with_every_owner() -> CarrierCredits:
    credits = CarrierCredits(100, threading.Lock())
    credits.fed, credits.queued, credits.fragment, credits.adapter = 10, 10, 5, 10
    credits.pending, credits.worker = 2, 3
    return credits


def test_update_pending_checks_full_ledger_at_inclusive_boundary():
    credits = _credits_with_every_owner()
    outbound = 15
    # 10 fed + 2 * 10 queued + 5 fragment + 10 adapter + 15 outbound = 60,
    # which leaves 40 bytes for the proposed pending and worker owners.
    credits.update_pending(25, worker=15, outbound=outbound)
    assert (credits.pending, credits.worker) == (25, 15)

    # An omitted worker keeps the current worker owner in the ledger.
    credits.update_pending(25, outbound=outbound)
    assert (credits.pending, credits.worker) == (25, 15)


@pytest.mark.parametrize(
    "size, worker, outbound",
    [(26, 15, 15), (25, 16, 15), (25, 15, 16), (26, None, 15)],
)
def test_update_pending_rejects_one_byte_over_and_keeps_state(size, worker, outbound):
    credits = _credits_with_every_owner()
    credits.update_pending(24, worker=15, outbound=15)
    before = (credits.pending, credits.worker, credits.fed, credits.queued)
    with pytest.raises(ValueError, match="pending data exceeded limit"):
        credits.update_pending(size, worker=worker, outbound=outbound)
    assert (credits.pending, credits.worker, credits.fed, credits.queued) == before


@pytest.mark.parametrize("owner", ["fed", "queued", "fragment", "adapter"])
def test_update_pending_counts_every_other_owner(owner):
    credits = _credits_with_every_owner()
    credits.update_pending(25, worker=15, outbound=15)
    setattr(credits, owner, getattr(credits, owner) + 1)
    with pytest.raises(ValueError, match="pending data exceeded limit"):
        credits.update_pending(25, worker=15, outbound=15)
    assert (credits.pending, credits.worker) == (25, 15)


@pytest.mark.parametrize("size, worker, outbound", [(-1, 0, 0), (0, -1, 0), (0, 0, -1)])
def test_update_pending_rejects_negative_values_and_keeps_state(size, worker, outbound):
    credits = _credits_with_every_owner()
    with pytest.raises(ValueError, match="pending data exceeded limit"):
        credits.update_pending(size, worker=worker, outbound=outbound)
    assert (credits.pending, credits.worker) == (2, 3)


def _contending_update(credits: CarrierCredits) -> tuple[threading.Thread, list[bool]]:
    """Start a TLS-worker style ledger update and report whether it stayed blocked."""
    blocked: list[bool] = []

    def update() -> None:
        credits.update_pending(0, worker=0)

    thread = threading.Thread(target=update)

    def probe() -> None:
        thread.start()
        thread.join(0.2)
        blocked.append(thread.is_alive())

    thread.probe = probe  # type: ignore[attr-defined]
    return thread, blocked


def test_extend_fragment_holds_credits_lock_across_check_copy_and_update():
    credits = CarrierCredits(100, threading.Lock())
    thread, blocked = _contending_update(credits)

    class Buffer(bytearray):
        def extend(self, data):  # type: ignore[override]
            thread.probe()  # type: ignore[attr-defined]
            super().extend(data)

    buffer = Buffer()
    assert credits.extend_fragment(buffer, b"x" * 10)
    thread.join(2)
    assert blocked == [True]
    assert bytes(buffer) == b"x" * 10
    assert credits.fragment == 10


def test_coalesce_frame_holds_credits_lock_across_check_copy_and_update():
    credits = CarrierCredits(100, threading.Lock())
    thread, blocked = _contending_update(credits)

    class Pending(bytes):
        def __add__(self, other):
            thread.probe()  # type: ignore[attr-defined]
            return bytes.__add__(self, other)

    credits.queued, credits.fragment = 10, 10
    combined = credits.coalesce_frame(Pending(b"p" * 10), bytearray(b"b" * 10))
    thread.join(2)
    assert blocked == [True]
    assert combined == b"p" * 10 + b"b" * 10
    assert (credits.queued, credits.fragment) == (20, 0)


def test_atomic_admission_matches_frame_boundary_and_keeps_state_on_rejection():
    credits = CarrierCredits(100, threading.Lock())
    credits.fed, credits.pending, credits.adapter, credits.worker = 10, 10, 10, 10
    credits.queued = 5
    # 40 non-frame bytes + 2 * 5 queued = 50; a 10-byte frame costs 30 more.
    buffer = bytearray(b"a" * 5)
    assert credits.extend_fragment(buffer, b"b" * 5, outbound=20)  # 100 exactly
    assert (bytes(buffer), credits.fragment) == (b"a" * 5 + b"b" * 5, 10)
    assert not credits.extend_fragment(buffer, b"c", outbound=20)  # 103
    assert (bytes(buffer), credits.fragment) == (b"a" * 5 + b"b" * 5, 10)

    assert credits.coalesce_frame(b"p" * 5, buffer, outbound=21) is None  # 101
    assert (credits.queued, credits.fragment) == (5, 10)
    assert credits.coalesce_frame(b"p" * 5, buffer, outbound=20) == b"p" * 5 + bytes(
        buffer
    )
    assert (credits.queued, credits.fragment) == (15, 0)


def test_pump_rechecks_outbound_growth_on_the_event_loop_when_no_chunk():
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        for growth, fits in ((8192, True), (8193, False)):
            owner, carrier, transport, _ws = setup(waiting, max_buffered_bytes=8192)

            class Growing(Connection):
                def bio_read(self, size):
                    # A Ping->Pong written on the event loop while step() runs.
                    transport.buffered = growth
                    return super().bio_read(size)

            stream = TLSStream(carrier, cast(SSL.Connection, Growing()))
            try:
                if fits:
                    assert await stream._call(lambda: "done") == "done"
                    assert not carrier.closed
                else:
                    with pytest.raises(ValueError, match="pending data exceeded limit"):
                        await stream._call(lambda: "done")
                    assert carrier.closed
            finally:
                carrier.connection_lost(None)
                owner.close()
                await asyncio.sleep(0)

    asyncio.run(run())


def _credits_with_every_owner_and_worker() -> CarrierCredits:
    credits = CarrierCredits(100, threading.Lock())
    credits.fed, credits.pending, credits.adapter = 10, 5, 10
    credits.queued, credits.fragment, credits.worker = 10, 5, 3
    return credits


def test_reserve_worker_checks_full_ledger_at_inclusive_boundary():
    credits = _credits_with_every_owner_and_worker()
    # 10 fed + 5 pending + 10 adapter + 2 * 10 queued + 5 fragment + 15 outbound
    # = 65, which leaves exactly 35 bytes for the worker owner.
    credits.reserve_worker(35, outbound=15)
    assert credits.worker == 35
    credits.reserve_worker(0, outbound=15)
    assert credits.worker == 0


@pytest.mark.parametrize("size, outbound", [(36, 15), (35, 16)])
def test_reserve_worker_rejects_one_byte_over_and_keeps_state(size, outbound):
    credits = _credits_with_every_owner_and_worker()
    before = vars(credits).copy()
    with pytest.raises(ValueError, match="worker buffer exceeded limit"):
        credits.reserve_worker(size, outbound=outbound)
    assert vars(credits) == before


@pytest.mark.parametrize("size, outbound", [(-1, 0), (0, -1)])
def test_reserve_worker_rejects_negative_values_and_keeps_state(size, outbound):
    credits = _credits_with_every_owner_and_worker()
    before = vars(credits).copy()
    with pytest.raises(ValueError, match="worker buffer exceeded limit"):
        credits.reserve_worker(size, outbound=outbound)
    assert vars(credits) == before


@pytest.mark.parametrize("over", [0, 1])
def test_pump_reserves_worker_against_full_ledger_before_bio_read(over):
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, carrier, transport, _ws = setup(waiting, max_buffered_bytes=8192)
        calls: list[str] = []

        class Recording(Connection):
            def bio_read(self, size):
                calls.append("bio_read")
                return super().bio_read(size)

        stream = TLSStream(carrier, cast(SSL.Connection, Recording()))
        limit = max(1, carrier.frame_limit // 2)
        assert limit == 1024
        # 4000 fed + 1000 pending + 2168 outbound + 1024 worker = 8192.
        carrier.credits.fed, carrier.credits.pending = 4000, 1000
        carrier.credits.worker = 7
        transport.buffered = 2168 + over
        try:

            def operation():
                calls.append("operation")
                return "done"

            if over:
                with pytest.raises(ValueError, match="worker buffer exceeded limit"):
                    await stream._call(operation)
                assert carrier.closed
                assert calls == []
                assert carrier.credits.worker == 7
            else:
                assert await stream._call(operation) == "done"
                assert calls == ["operation", "bio_read"]
                assert not carrier.closed
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def _stream(handler, **kwargs):
    """A carrier in stream mode, as a private peer composes it."""
    limits = Limits(**kwargs)
    owner = PairingResponder(EnrollmentRequests(), limits)
    transport: Any = Transport()
    transport.get_extra_info = lambda _name: None  # No outer TLS.
    carrier = PairingProtocol(
        None,
        SimpleNamespace(connections=set(), tasks=set()),
        {},
        responder=owner,
        limits=limits,
        continue_stream=handler,
    )
    carrier.connection_made(cast(Any, transport))
    client = WSConnection(ConnectionType.CLIENT)
    carrier.data_received(
        client.send(events.Request(host="localhost", target=CONTROL_PATH))
    )
    client.receive_data(bytes(transport.output))
    assert isinstance(next(client.events()), events.AcceptConnection)
    transport.output.clear()
    return owner, carrier, transport, client


async def _idle(_carrier):
    await asyncio.Event().wait()


def _frames(client, data, size=CHUNK):
    return b"".join(
        client.send(
            events.BytesMessage(data=data[start : start + size], message_finished=True)
        )
        for start in range(0, len(data), size)
    )


@pytest.mark.parametrize("size", [100_000, 224 * 1024, 480 * 1024])
def test_stream_input_pauses_at_its_bound_and_drains_one_delivery_in_order(size):
    """Below the bound reading goes on; above it one delivery waits, whole."""

    async def run():
        owner, carrier, transport, client = _stream(_idle)
        carrier.begin_stream()
        maximum = carrier.limits.max_buffered_bytes
        data = random.Random(size).randbytes(size)
        delivery = _frames(client, data)
        try:
            carrier.data_received(delivery)
            stream = carrier.stream
            assert stream is not None and not carrier.closed
            assert transport.paused == bool(carrier.held) == (size > 230_000)
            taken = bytearray()
            while len(taken) < size:
                held = len(carrier.staged) + stream.adapter
                assert held + 3 * stream.parse <= maximum
                assert stream.staged == len(carrier.staged)
                if carrier.held:
                    # The original allocation, never a copy of what is left.
                    assert carrier.held is delivery and transport.paused
                    assert not stream.can_stage()
                else:
                    assert not transport.paused
                part = await carrier.receive()
                assert 0 < len(part) <= CHUNK
                taken += part
                stream.set_adapter(0)
            assert taken == data and not carrier.held and not transport.paused
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_stream_reads_on_only_after_the_held_delivery_is_gone():
    async def run():
        owner, carrier, transport, client = _stream(_idle, max_buffered_bytes=65536)
        carrier.begin_stream()
        try:
            carrier.data_received(_frames(client, bytes(200_000)))
            assert transport.paused and carrier.held
            while carrier.held:
                assert transport.paused
                await carrier.receive()
            assert not transport.paused
            # A second delivery that cannot drain has no owner, so abort.
            carrier.data_received(_frames(client, bytes(200_000)))
            assert carrier.held and not carrier.closed
            carrier.data_received(_frames(client, b"more"))
            assert carrier.closed and not carrier.held and not carrier.staged
            with pytest.raises(ValueError, match="closed"):
                await carrier.receive()
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


@pytest.mark.parametrize("over", [False, True])
def test_stream_message_limit_spans_fragments_and_control_frames(over):
    async def run():
        owner, carrier, transport, client = _stream(_idle)
        carrier.begin_stream()
        try:
            wire = client.send(
                events.BytesMessage(data=b"a" * 65535, message_finished=False)
            )
            wire += client.send(events.Ping(payload=b"p"))
            wire += client.send(events.BytesMessage(data=b"b" * (1 + over)))
            for start in range(0, len(wire), 1000):
                carrier.data_received(wire[start : start + 1000])
            assert carrier.closed is over
            if not over:
                assert transport.output  # The Pong went out between fragments.
                taken = b""
                while len(taken) < 65536:
                    taken += await carrier.receive()
                assert taken == b"a" * 65535 + b"b"
                carrier.data_received(_frames(client, b"next message"))
                assert await carrier.receive() == b"next message"
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("shape", ["empty", "empty-fragments", "one-byte"])
def test_tiny_frames_cannot_hold_the_event_loop_or_escape_the_limits(shape, started):
    """Frames cost work even when they carry nothing."""

    def frame(client, first):
        if shape == "one-byte":
            return client.send(events.BytesMessage(data=b"x"))
        return client.send(
            events.BytesMessage(
                data=b"x" * (first and shape == "empty-fragments"),
                message_finished=shape == "empty",
            )
        )

    async def run():
        owner, carrier, transport, client = _stream(_idle)
        if started:
            carrier.begin_stream()
        flood = b"".join(frame(client, n == 0) for n in range(45_000))
        carried, longest = 0, 0
        original = carrier._event

        def count(event):
            nonlocal carried
            carried += 1
            original(event)

        carrier._event = count
        try:
            carrier.data_received(flood)
            longest = carried
            while carrier.held:
                assert transport.paused
                before = carried
                await asyncio.sleep(0)
                longest = max(longest, carried - before)
            # One turn takes one more parse step at most, then others run.
            assert longest < MAX_FRAMES_PER_TURN + PARSE
            if shape == "one-byte" and started:
                assert not carrier.closed and len(carrier.staged) == carried == 45_000
            else:
                assert carrier.closed
                assert carried <= (34 if shape != "one-byte" else 45_000)
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_an_empty_last_fragment_is_normal_traffic():
    async def run():
        owner, carrier, _, client = _stream(_idle)
        carrier.begin_stream()
        try:
            for _ in range(200):
                carrier.data_received(
                    client.send(events.BytesMessage(data=b"x", message_finished=False))
                    + client.send(events.BytesMessage(data=b""))
                )
            assert not carrier.closed and await carrier.receive() == b"x" * 200
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


@pytest.mark.parametrize("over", [0, 1])
def test_reading_pauses_exactly_when_the_next_part_would_not_fit(over):
    async def run():
        owner, carrier, transport, client = _stream(_idle, max_buffered_bytes=65536)
        carrier.begin_stream()
        stream = carrier.stream
        assert stream is not None
        room = 65536 - stream.take - 3 * stream.parse
        try:
            carrier.data_received(_frames(client, bytes(room + over), 16000))
            assert len(carrier.staged) == room + over and not carrier.held
            assert transport.paused is bool(over)
            assert not carrier.closed
            await carrier.receive()
            assert not transport.paused
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_handshake_total_counts_only_what_tls_takes():
    """Early data behind the last flight waits; it does not end the handshake."""

    async def run():
        owner, carrier, _, client = _stream(_idle, max_handshake_bytes=40_000)
        try:
            carrier.data_received(_frames(client, bytes(100_000)))
            await carrier.receive()
            await carrier.receive()
            assert not carrier.closed
            with pytest.raises(ValueError, match="limit"):
                await carrier.receive()
            carrier.begin_stream()
            for _ in range(5):
                await carrier.receive()
            with pytest.raises(ValueError):
                carrier.begin_stream()
            with pytest.raises(ValueError):
                carrier.begin_control()
        finally:
            carrier.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def client_connection(
    *protocols, access=None, chain=(), version=SSL.TLS1_3_VERSION
) -> SSL.Connection:
    """The client end of an inner handshake, in memory."""
    context = SSL.Context(SSL.TLS_CLIENT_METHOD)
    context.set_verify(SSL.VERIFY_NONE, None)
    context.set_max_proto_version(version)
    if protocols:
        context.set_alpn_protos(list(protocols))
    if access is not None:
        context.use_certificate(x509.load_der_x509_certificate(access.certificate))
        context.use_privatekey(access.key)
        for extra in chain:
            context.add_extra_chain_cert(x509.load_der_x509_certificate(extra))
    connection = SSL.Connection(context, None)
    connection.set_connect_state()
    return connection


def issue_access(root, kind="ok"):
    """Issue one client certificate from a real authority, right or wrong."""
    with closing(sqlite3.connect(dbpath(root))) as db:
        rows = db.execute(
            "SELECT role, certificate_der, private_key_der FROM credentials"
        )
        stored = {role: (certificate, key) for role, certificate, key in rows}
        owner_id, server_id = db.execute(
            "SELECT owner_id, server_id FROM authority"
        ).fetchone()

    def credential(role, subject):
        certificate, key = stored[role.value]
        return credentials.SigningCredential(
            credentials.Identity(role, subject),
            certificate,
            cast(Any, load_der_private_key(key, None)),
        )

    owner = credential(credentials.Role.OWNER, owner_id)
    issuer = credential(credentials.Role.SERVER_AUTHORITY, server_id)
    result = SimpleNamespace(
        server_id=server_id,
        agent_id=str(uuid4()),
        enrollment_id=str(uuid4()),
        authority=issuer.certificate_der,
        key=ec.generate_private_key(ec.SECP256R1()),
    )
    if kind == "server-leaf":
        leaf = credential(credentials.Role.SERVER_TLS, server_id)
        result.certificate, result.key = leaf.certificate_der, leaf.private_key
        return result
    named = server_id
    if kind in {"other-server", "other-authority"}:
        # A complete second server, or a second authority with the same ID.
        named = str(uuid4()) if kind == "other-server" else server_id
        issuer = credentials.create_issuer(
            credentials.Identity(credentials.Role.SERVER_AUTHORITY, named)
        )
    if kind == "portable":
        identity = credentials.Identity(credentials.Role.PORTABLE, result.agent_id)
        issuer = owner
    else:
        identity = credentials.Identity(
            credentials.Role.ACCESS, result.agent_id, named, result.enrollment_id
        )
    result.certificate = credentials.issue_certificate(
        identity, result.key.public_key(), issuer
    )
    return result


class Peer:
    """A real TLS client behind the client side of the WebSocket."""

    def __init__(self, carrier, transport, client, tls=None):
        self.carrier, self.transport, self.client = carrier, transport, client
        self.tls = client_connection() if tls is None else tls
        self.data, self.wire = bytearray(), b""
        self.ended = self.closed = False

    def flush(self):
        """Deliver everything at once, but never into a paused transport."""
        with suppress(SSL.WantReadError):
            while True:
                self.wire += self.client.send(
                    events.BytesMessage(data=self.tls.bio_read(CHUNK))
                )
        if self.wire and not self.transport.paused:
            wire, self.wire = self.wire, b""
            self.carrier.data_received(wire)

    def poll(self):
        output = bytes(self.transport.output)
        self.transport.output.clear()
        self.client.receive_data(output)
        for event in self.client.events():
            if isinstance(event, events.BytesMessage):
                self.tls.bio_write(event.data)
            elif isinstance(event, events.CloseConnection):
                self.closed = True
        try:
            while True:
                self.data += self.tls.recv(65536)
        except SSL.WantReadError:
            pass
        except SSL.ZeroReturnError:
            self.ended = True
        self.flush()

    async def until(self, condition):
        deadline = time.monotonic() + 8
        while not condition():
            assert time.monotonic() < deadline and not self.carrier.closed
            self.poll()
            await asyncio.sleep(0)


def _server_connection():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "inner")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=1))
        .sign(key, hashes.SHA256())
    )
    context = SSL.Context(SSL.TLS_SERVER_METHOD)
    context.use_certificate(certificate)
    context.use_privatekey(key)
    connection = SSL.Connection(context, None)
    connection.set_accept_state()
    return connection


async def _accept(carrier):
    connection = await carrier.responder._run(carrier.lease, _server_connection)
    stream = TLSStream(carrier, connection)
    await stream._call(connection.do_handshake)
    carrier.begin_stream()
    return stream


async def _finish(owner, carrier):
    task = carrier.task
    carrier.connection_lost(None)
    await asyncio.gather(task, return_exceptions=True)
    owner.close()
    deadline = time.monotonic() + 5
    while owner._leases:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.001)


def test_stream_reads_writes_and_closes_over_real_tls():
    size = 600_000
    upload, download = (random.Random(n).randbytes(size) for n in (1, 2))

    async def run():
        seen = bytearray()

        async def handler(carrier):
            stream = await _accept(carrier)
            while part := await stream.read(5000):
                assert len(part) <= 5000
                seen.extend(part)
            assert await stream.read() == b""  # The end stays the end.
            await stream.write(memoryview(download)[:7])
            await stream.write(b"")
            await stream.write(download[7:])
            await stream.close()
            for call in (stream.read(), stream.write(b"late"), stream.close()):
                with pytest.raises(ValueError, match="busy or closed"):
                    await call

        owner, carrier, transport, client = _stream(handler)
        peer = Peer(carrier, transport, client)
        with suppress(SSL.WantReadError):
            peer.tls.do_handshake()
        peer.flush()

        def connected():
            try:
                peer.tls.do_handshake()
            except SSL.WantReadError:
                return False
            return True

        try:
            await peer.until(connected)
            sent, deadline = 0, time.monotonic() + 8
            while sent < size:
                sent += peer.tls.send(upload[sent : sent + CHUNK])
                peer.flush()
                while transport.paused:
                    assert not carrier.closed and time.monotonic() < deadline
                    await asyncio.sleep(0)
            peer.tls.shutdown()
            deadline = time.monotonic() + 8
            while not peer.closed:
                assert time.monotonic() < deadline
                peer.poll()
                await asyncio.sleep(0)
            assert seen == upload and peer.data == download
            # The TLS close came before the WebSocket close.
            assert peer.ended
        finally:
            await _finish(owner, carrier)

    asyncio.run(run())


def test_next_step_starts_as_soon_as_the_last_one_has_its_result(monkeypatch):
    """A slow worker thread must not make the connection look busy to itself."""
    wrap = asyncio.wrap_future

    def late(future, **options):
        deadline = time.monotonic() + 5
        while not future.done():
            assert time.monotonic() < deadline
            time.sleep(0.001)
        return wrap(future, **options)

    async def run():
        async def handler(carrier):
            stream = await _accept(carrier)
            finished = owner._finished

            def slowly(lease):
                time.sleep(0.02)
                finished(lease)

            monkeypatch.setattr(owner, "_finished", slowly)
            monkeypatch.setattr(asyncio, "wrap_future", late)
            await stream.write(b"x" * 3 * CHUNK)
            await stream.close()

        owner, carrier, transport, client = _stream(handler)
        peer = Peer(carrier, transport, client)
        try:
            peer.poll()
            await peer.until(lambda: peer.ended)
            assert peer.data == b"x" * 3 * CHUNK
        finally:
            monkeypatch.undo()
            await _finish(owner, carrier)

    asyncio.run(run())


@pytest.mark.parametrize("wait", ["encryption", "transport", "last-step"])
def test_output_ends_if_a_change_was_pending_when_its_wait_ended(monkeypatch, wait):
    """The change is rolled back before anything else could be written."""
    pending, steps, ended = False, [], []

    def check():
        if pending:
            raise AuthorityBusy("pending")

    def change_during_the_next_turn():
        nonlocal pending
        pending = True
        asyncio.get_running_loop().call_soon(cast(Any, rolled_back))

    def rolled_back():
        nonlocal pending
        pending = False

    async def run():
        async def handler(carrier):
            stream = await _accept(carrier)
            token = SimpleNamespace(check=check, end=lambda: None)
            carrier.token = cast(Any, token)
            run_step, write = carrier.responder._run, carrier._write

            async def step(lease, operation):
                result = await run_step(lease, operation)
                steps.append(result[2])
                if len(steps) == {"encryption": 1, "last-step": 2}.get(wait):
                    change_during_the_next_turn()
                return result

            def writing(event):
                write(event)
                if wait == "transport":
                    carrier.pause_writing()

            monkeypatch.setattr(carrier.responder, "_run", step)
            monkeypatch.setattr(carrier, "_write", writing)
            with pytest.raises(AuthorityBusy):
                await stream.write(b"reply")
            ended.append(carrier.closed)

        owner, carrier, transport, client = _stream(handler)
        peer = Peer(carrier, transport, client)
        deadline = time.monotonic() + 8
        try:
            while not ended:
                assert time.monotonic() < deadline
                if not carrier.closed:
                    peer.poll()
                if steps and not carrier.writable.is_set():
                    carrier.resume_writing()
                    change_during_the_next_turn()
                await asyncio.sleep(0)
            # A reply of one frame, its bytes, and the step that finds no more.
            assert ended == [True]
            assert [step is None for step in steps] == [False, True][: len(steps)]
            assert len(steps) == (2 if wait == "last-step" else 1)
        finally:
            await _finish(owner, carrier)

    asyncio.run(run())


def test_one_large_delivery_waits_while_the_worker_is_busy():
    """A 480 KiB callback of valid frames is neither lost nor copied."""
    data = random.Random(3).randbytes(480 * 1024)

    async def run():
        ready, gate, seen = threading.Event(), threading.Event(), bytearray()

        async def handler(carrier):
            stream = await _accept(carrier)

            def busy():
                ready.set()
                assert gate.wait(5)

            await stream._call(busy)
            while len(seen) < len(data):
                seen.extend(await stream.read())

        owner, carrier, transport, client = _stream(handler)
        peer = Peer(carrier, transport, client)
        with suppress(SSL.WantReadError):
            peer.tls.do_handshake()
        peer.flush()
        try:
            await peer.until(ready.is_set)
            sent = 0
            while sent < len(data):
                sent += peer.tls.send(data[sent : sent + CHUNK])
            peer.flush()
            assert transport.paused and len(carrier.held) > len(data)
            assert len(carrier.staged) <= carrier.limits.max_buffered_bytes
            gate.set()
            await peer.until(lambda: len(seen) == len(data) or carrier.closed)
            assert seen == data and not carrier.held
        finally:
            gate.set()
            await _finish(owner, carrier)

    asyncio.run(run())


@pytest.mark.parametrize("blocked", ["read", "write"])
def test_cancelled_stream_call_is_terminal_and_excludes_others(blocked):
    async def run():
        results = []

        async def handler(carrier):
            stream = await _accept(carrier)
            if blocked == "write":
                carrier.pause_writing()
            pending: Any = (
                stream.read() if blocked == "read" else stream.write(bytes(100_000))
            )
            call = asyncio.create_task(pending)
            await asyncio.sleep(0.02)
            for other in (stream.read(), stream.write(b"x"), stream.close()):
                with pytest.raises(ValueError, match="busy or closed"):
                    await other
            assert not carrier.closed  # A refused call does not end the stream.
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            assert carrier.closed
            for late in (stream.read(), stream.write(b""), stream.close()):
                with pytest.raises(ValueError, match="closed"):
                    await late
            results.append(True)

        owner, carrier, transport, client = _stream(handler)
        peer = Peer(carrier, transport, client)
        with suppress(SSL.WantReadError):
            peer.tls.do_handshake()
        peer.flush()
        try:
            deadline = time.monotonic() + 5
            task = carrier.task
            assert task is not None
            while not task.done():
                assert time.monotonic() < deadline
                if not carrier.closed:
                    with suppress(SSL.WantReadError):
                        peer.poll()
                await asyncio.sleep(0.001)
            assert results == [True] and transport.closed
        finally:
            await _finish(owner, carrier)

    asyncio.run(run())


def test_stream_output_stays_within_its_bound():
    credits = StreamCredits(1000, threading.RLock())
    credits.reserve_worker(400, outbound=600)
    with pytest.raises(ValueError, match="output"):
        credits.check(601)
    with pytest.raises(ValueError, match="output"):
        credits.update_pending(0, worker=401, outbound=600)
    assert credits.worker == 400  # A refused reservation changes nothing.
    # Input and decoded TLS state do not use the output bound.
    credits.set_staged(1000)
    credits.update_pending(10**6, worker=400, outbound=600)


@pytest.mark.parametrize(
    "kind",
    [
        "ok",
        "portable",
        "server-leaf",
        "other-server",
        "other-authority",
        "expired",
        "early",
        "none",
        "two-certificates",
        "authority-in-chain",
        "control-alpn",
        "two-alpns",
        "no-alpn",
        "tls12",
    ],
)
def test_native_tls_accepts_only_this_servers_current_access_certificate(
    tmp_path, private_windows_test_parent, monkeypatch, kind
):
    root = tmp_path / "server" / "authority"
    initialize_authority(root, recovery_file=tmp_path / "operator.json")
    known = {"portable", "server-leaf", "other-server", "other-authority"}
    access = issue_access(root, kind if kind in known else "ok")
    protocols = {
        "control-alpn": (b"arbiter-control-v1",),
        "two-alpns": (NATIVE_ALPN, b"http/1.1"),
        "no-alpn": (),
    }.get(kind, (NATIVE_ALPN,))
    tls = client_connection(
        *protocols,
        access=None if kind == "none" else access,
        chain={
            "two-certificates": (issue_access(root).certificate,),
            "authority-in-chain": (access.authority,),
        }.get(kind, ()),
        version=SSL.TLS1_2_VERSION if kind == "tls12" else SSL.TLS1_3_VERSION,
    )
    if kind in {"expired", "early"}:
        # Move only the clock that checks the client certificate.
        shift = timedelta(days=366 if kind == "expired" else -1)

        class Moved(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> Any:
                return datetime.now(tz) + shift

        monkeypatch.setattr(credentials, "datetime", Moved)

    async def run():
        accepted, failures = [], []

        async def handler(carrier):
            try:
                stream = await NativeTLS.accept(carrier, root)
            except Exception as error:
                failures.append(error)
                raise
            accepted.append(stream.candidate)
            await stream.write(await stream.read())
            await stream.close()

        owner, carrier, transport, client = _stream(handler)
        task = carrier.task
        assert task is not None
        peer = Peer(carrier, transport, client, tls)
        with suppress(SSL.Error):
            peer.tls.do_handshake()
        peer.flush()
        try:
            deadline = time.monotonic() + 8
            sent = False
            while not task.done():
                assert time.monotonic() < deadline
                if not carrier.closed:
                    with suppress(SSL.Error):
                        peer.poll()
                        if not sent:
                            peer.tls.send(b"hello")
                            sent = True
                            peer.flush()
                await asyncio.sleep(0)
            peer.poll()
            if kind == "ok":
                digest = hashlib.sha256(access.certificate).hexdigest()
                assert accepted == [
                    credentials.AccessCandidate(
                        access.server_id, access.agent_id, access.enrollment_id, digest
                    )
                ]
                assert peer.data == b"hello" and peer.ended and not failures
            else:
                assert not accepted and len(failures) == 1 and transport.closed
                assert not peer.data and not peer.ended
        finally:
            await _finish(owner, carrier)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("extra", "early", "piece"),
    [(20, 0, 0), (60, 0, 0), (60, 0, 700), (0, 100_000, 0), (0, 100_000, 5000)],
    ids=["small-chain", "large-chain", "large-chain-pieces", "early", "early-pieces"],
)
def test_native_handshake_takes_at_most_32_kib_from_the_client(
    tmp_path, private_windows_test_parent, monkeypatch, extra, early, piece
):
    """A large chain ends before OpenSSL has all of it. Early data still fits."""
    from arbiter_server import native_stream

    root = tmp_path / "server" / "authority"
    initialize_authority(root, recovery_file=tmp_path / "operator.json")
    access = issue_access(root)
    chain = [issue_access(root).certificate for _ in range(extra)]
    large = sum(map(len, chain)) > native_stream.MAX_NATIVE_HANDSHAKE
    assert large is (extra == 60)
    checked, taken = [], []
    original = native_stream.verify_access_certificate
    monkeypatch.setattr(
        native_stream,
        "verify_access_certificate",
        lambda *args: checked.append(True) or original(*args),
    )

    async def run():
        failures, seen = [], bytearray()

        async def handler(carrier):
            receive = carrier.receive

            async def counted():
                part = await receive()
                taken.append(len(part))
                return part

            carrier.receive = counted
            try:
                stream = await NativeTLS.accept(carrier, root)
            except Exception as error:
                failures.append(error)
                raise
            while len(seen) < early:
                seen.extend(await stream.read())
            await stream.close()

        owner, carrier, transport, client = _stream(handler)
        task = carrier.task
        assert task is not None
        tls = client_connection(NATIVE_ALPN, access=access, chain=chain)
        peer = Peer(carrier, transport, client, tls)

        def handshake():
            with suppress(SSL.WantReadError):
                peer.tls.do_handshake()

        handshake()
        peer.flush()
        deliver = carrier.data_received
        if piece:

            def in_pieces(data: bytes) -> None:
                for at in range(0, len(data), piece):
                    deliver(data[at : at + piece])

            carrier.data_received = in_pieces
        try:
            deadline = time.monotonic() + 8
            while not transport.output:
                assert time.monotonic() < deadline
                await asyncio.sleep(0)
            client.receive_data(bytes(transport.output))
            transport.output.clear()
            for event in client.events():
                assert isinstance(event, events.BytesMessage)
                peer.tls.bio_write(event.data)
            # The last flight and the first data leave in one delivery.
            handshake()
            sent = 0
            while sent < early:
                sent += peer.tls.send(bytes(min(CHUNK, early - sent)))
            peer.flush()
            while not task.done():
                assert time.monotonic() < deadline
                await asyncio.sleep(0)
            if early:
                assert not failures and seen == bytes(early)
                return
            assert len(failures) == 1 and transport.closed
            assert bool(checked) is not large
            assert ("byte limit" in str(failures[0])) is large
            assert large or sum(taken) <= native_stream.MAX_NATIVE_HANDSHAKE
        finally:
            await _finish(owner, carrier)

    asyncio.run(run())


def test_native_tls_reads_the_server_certificate_for_each_connection(
    tmp_path, private_windows_test_parent, monkeypatch
):
    from arbiter_server import native_stream

    root = tmp_path / "server" / "authority"
    initialize_authority(root, recovery_file=tmp_path / "operator.json")
    loaded = []
    original = native_stream.load_pairing_identity
    monkeypatch.setattr(
        native_stream,
        "load_pairing_identity",
        lambda path: loaded.append(path) or original(path),
    )
    for _ in range(2):
        native_stream._native_connection(root, [])
    assert loaded == [root, root]
    with pytest.raises(ValueError, match="unavailable"):
        monkeypatch.setattr(native_stream, "load_pairing_identity", lambda _path: None)
        native_stream._native_connection(root, [])


def test_zero_length_read_takes_nothing():
    async def run():
        checked = []

        async def handler(carrier):
            stream = await _accept(carrier)
            assert await stream.read(0) == b""
            with pytest.raises(ValueError, match="negative"):
                await stream.read(-1)
            assert await stream.read(3) == b"abc"
            carrier.abort()
            with pytest.raises(ValueError, match="closed"):
                await stream.read(0)
            checked.append(True)

        owner, carrier, transport, client = _stream(handler)
        task = carrier.task
        assert task is not None
        peer = Peer(carrier, transport, client)
        with suppress(SSL.WantReadError):
            peer.tls.do_handshake()
        peer.flush()
        try:
            sent, deadline = False, time.monotonic() + 5
            while not task.done():
                assert time.monotonic() < deadline
                if not carrier.closed:
                    with suppress(SSL.Error):
                        peer.poll()
                        if not sent:
                            peer.tls.send(b"abc")
                            sent = True
                            peer.flush()
                await asyncio.sleep(0)
            assert checked == [True]
        finally:
            await _finish(owner, carrier)

    asyncio.run(run())

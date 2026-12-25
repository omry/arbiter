"""Shared pump progress and credits, including actual cancelled worker owners."""

import asyncio
import threading
from typing import cast

from OpenSSL import SSL
import pytest

from arbiter_server.native_stream import CHUNK, CarrierCredits, TLSStream
from server.tests.unit.test_control_carrier import setup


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


@pytest.mark.parametrize("owner", ["pending", "queued", "adapter"])
def test_input_credit_counts_every_buffer_owner(owner):
    credits = CarrierCredits(100, threading.Lock())
    credits.pending, credits.queued, credits.adapter = 20, 10, 30
    credits.reserve_input(30)
    assert credits.fed == 30

    credits.fed = 0
    setattr(credits, owner, getattr(credits, owner) + 1)
    with pytest.raises(ValueError, match="pending data exceeded limit"):
        credits.reserve_input(30)
    assert credits.fed == 0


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

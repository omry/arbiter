"""Shared native carrier bounds and lifetime handshake admission."""

import asyncio
from contextlib import suppress
from types import SimpleNamespace
import tracemalloc
from typing import Any, cast

import pytest
from wsproto import ConnectionType, WSConnection, events

from arbiter_server.enrollment import EnrollmentRequests
from arbiter_server.errors import OperationError
from arbiter_server.limits import NativeTransportLimitsConfig as Limits
from arbiter_server.pairing import PairingResponder
from arbiter_server.pairing_carrier import (
    PAIRING_PATH,
    CONTROL_PATH,
    PairingProtocol,
    _projected_wire_size,
)
from server.tests.unit.test_pairing_carrier import Transport


def setup(handler, *, target=CONTROL_PATH, **kwargs):
    limits = Limits(**kwargs)
    owner = PairingResponder(EnrollmentRequests(), limits)
    transport = Transport()
    protocol = PairingProtocol(
        None,
        SimpleNamespace(connections=set(), tasks=set()),
        {},
        responder=owner,
        limits=limits,
        continue_pairing=handler if target != CONTROL_PATH else None,
        continue_control=handler if target == CONTROL_PATH else None,
    )
    protocol.connection_made(cast(Any, transport))
    ws = WSConnection(ConnectionType.CLIENT)
    protocol.data_received(ws.send(events.Request(host="localhost", target=target)))
    ws.receive_data(bytes(transport.output))
    assert isinstance(next(ws.events()), events.AcceptConnection)
    transport.output.clear()
    return owner, protocol, transport, ws


def _spy_admission(credits, calls, *, after_extend=None, before_coalesce=None):
    """Record each atomic admission call and the outbound it was charged."""
    extend, coalesce = credits.extend_fragment, credits.coalesce_frame

    def spy_extend(buffer, data, *, outbound=0):
        calls.append(("extend", len(buffer), len(data), outbound))
        result = extend(buffer, data, outbound=outbound)
        if after_extend is not None:
            after_extend()
        return result

    def spy_coalesce(pending, buffer, *, outbound=0):
        calls.append(("coalesce", len(pending), len(buffer), outbound))
        if before_coalesce is not None:
            before_coalesce()
        return coalesce(pending, buffer, outbound=outbound)

    credits.extend_fragment = spy_extend
    credits.coalesce_frame = spy_coalesce


@pytest.mark.parametrize(
    "failure", ["coalesced", "overrun", "blocked-write", "shutdown", "idle"]
)
def test_control_bounds_and_deadline(failure):
    async def run():
        async def handler(carrier):
            if failure == "blocked-write":
                await carrier.send(b"synthetic TLS output")
            else:
                await asyncio.Event().wait()

        owner, protocol, transport, ws = setup(handler, handshake_timeout_seconds=0.05)
        try:
            if failure in {"coalesced", "overrun"}:
                number = 4 if failure == "coalesced" else 10
                protocol.data_received(
                    b"".join(
                        ws.send(events.BytesMessage(data=b"x" * 16384))
                        for _ in range(number)
                    )
                )
                if failure == "coalesced":
                    assert not transport.closed
                    assert protocol.queue.qsize() == 1
                    assert len(await protocol.receive()) == 65536
                    assert transport.paused  # TLS still owns the returned input.
                else:
                    assert transport.closed
            elif failure == "blocked-write":
                protocol.pause_writing()
            elif failure == "shutdown":
                protocol.shutdown()
            await asyncio.sleep(0.08)
            assert transport.closed
            assert protocol.task is not None
            with suppress(asyncio.CancelledError):
                await protocol.task
            protocol.connection_lost(None)
            assert not owner._leases
        finally:
            protocol.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_control_and_noise_message_boundaries():
    async def run():
        async def wait_for_input(carrier):
            await asyncio.Event().wait()

        async def exercise(target, cap, accepted, rejected):
            kwargs = {} if cap is None else {"max_websocket_message_bytes": cap}
            owner, protocol, transport, ws = setup(
                wait_for_input if target == CONTROL_PATH else None,
                target=target,
                **kwargs,
            )
            try:
                for parts in (accepted, rejected):
                    for index, size in enumerate(parts):
                        protocol.data_received(
                            ws.send(
                                events.BytesMessage(
                                    data=b"x" * size,
                                    message_finished=index == len(parts) - 1,
                                )
                            )
                        )
                    if accepted and parts == accepted:
                        assert len(await protocol.receive()) == sum(accepted)
                assert transport.closed
            finally:
                protocol.connection_lost(None)
                owner.close()

        noise = PAIRING_PATH + ("A" * 22) + "/pair"
        for target, cap, accepted, rejected in (
            (CONTROL_PATH, None, (65536,), (65537,)),
            (CONTROL_PATH, None, (32768, 32768), (65537,)),
            (noise, None, (), (65536,)),
            (noise, 1024, (1024,), (1025,)),
            (noise, 1024, (512, 512), (512, 513)),
        ):
            await exercise(target, cap, accepted, rejected)

    asyncio.run(run())


def test_control_coalescing_reserves_live_allocation_budget():
    async def run():
        async def wait_for_input(carrier):
            await asyncio.Event().wait()

        owner, protocol, transport, ws = setup(wait_for_input)
        try:
            wire = b"".join(
                ws.send(events.BytesMessage(data=b"x" * 65536)) for _ in range(2)
            )
            tracemalloc.start()
            try:
                protocol.data_received(wire)
                current, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            assert peak <= protocol.limits.max_buffered_bytes
            assert current <= protocol.limits.max_buffered_bytes
            assert transport.closed
            assert protocol.queue.empty()
        finally:
            protocol.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


@pytest.mark.parametrize("split_callbacks", [False, True])
def test_control_coalescing_preserves_framed_maximum_order(split_callbacks):
    async def run():
        async def wait_for_input(carrier):
            await asyncio.Event().wait()

        owner, protocol, transport, ws = setup(wait_for_input)
        try:
            payloads = [bytes([value]) * 16384 for value in (65, 66, 67, 68)]
            payloads.append(b"e" * 32)
            wire = [ws.send(events.BytesMessage(data=payload)) for payload in payloads]
            if split_callbacks:
                for chunk in wire:
                    protocol.data_received(chunk)
            else:
                protocol.data_received(b"".join(wire))
            expected = b"".join(payloads)
            assert not transport.closed
            assert await protocol.receive() == expected
            assert len(expected) == 65568
        finally:
            protocol.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_control_deadline_starts_once_after_handshake():
    async def run():
        async def handler(carrier):
            await asyncio.Event().wait()

        owner, protocol, _, _ = setup(handler)
        assert protocol.lease is not None
        held = [protocol.lease] + [owner.reserve() for _ in range(3)]
        tasks = [asyncio.create_task(owner._run(lease, lambda: None)) for lease in held]
        await asyncio.sleep(0.05)
        with pytest.raises(OperationError):
            await owner._run(owner.reserve(), lambda: None)
        assert not owner._pool._pending
        # Keep the fake origin integral so exact deadline checks avoid rounding.
        now = [float(int(owner._clock()))]
        owner._clock = lambda: now[0]
        now[0] += 9
        protocol.begin_control()
        assert len(owner._handshakes) == 3
        assert protocol.lease.remaining_seconds == 10
        now[0] += 9
        assert protocol.lease.remaining_seconds == 1
        with pytest.raises(ValueError):
            protocol.begin_control()
        now[0] += 1
        with pytest.raises(ValueError):
            await owner._run(protocol.lease, lambda: None)
        protocol.connection_lost(None)
        owner.close()
        await asyncio.sleep(0)

    asyncio.run(run())


@pytest.mark.parametrize("owner_field", ["adapter", "worker"])
def test_control_both_frame_checks_charge_adapter_and_worker_before_copy(owner_field):
    async def run():
        async def wait_for_input(_carrier):
            await asyncio.Event().wait()

        # Check 1 (before fragment extension): abort before extending buffer.
        owner, protocol, transport, ws = setup(wait_for_input, max_buffered_bytes=8192)
        try:
            setattr(protocol.credits, owner_field, 4096)
            calls: list[tuple] = []
            _spy_admission(protocol.credits, calls)
            # 4096 + 3*1366 = 8194 > 8192 -> rejected at check 1.
            protocol.data_received(
                ws.send(events.BytesMessage(data=b"x" * 1366, message_finished=False))
            )
            assert transport.closed and protocol.closed
            assert len(protocol.buffer) == 0
            assert calls == [("extend", 0, 1366, 0)]
        finally:
            protocol.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

        # Check 2 (before coalescing): both checks fire; rising owner right
        # before coalescing aborts without allocating combined payload.
        owner, protocol, transport, ws = setup(wait_for_input, max_buffered_bytes=8192)
        try:
            protocol.data_received(
                ws.send(events.BytesMessage(data=b"q" * 1024, message_finished=True))
            )
            assert protocol.credits.queued == 1024
            calls = []
            # Simulate concurrent worker/adapter increase between check 1 and 2.
            _spy_admission(
                protocol.credits,
                calls,
                before_coalesce=lambda: setattr(protocol.credits, owner_field, 4096),
            )
            tracemalloc.start()
            try:
                protocol.data_received(
                    ws.send(
                        events.BytesMessage(data=b"y" * 1024, message_finished=True)
                    )
                )
                current, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            assert transport.closed and protocol.closed
            assert protocol.queue.empty() and len(protocol.buffer) == 0
            assert calls == [("extend", 0, 1024, 0), ("coalesce", 1024, 1024, 0)]
            assert peak <= protocol.limits.max_buffered_bytes
            assert current <= protocol.limits.max_buffered_bytes
        finally:
            protocol.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

        # Partial fragment held in buffer is charged against reserve_input too.
        owner, protocol, transport, ws = setup(wait_for_input, max_buffered_bytes=8192)
        try:
            protocol.data_received(
                ws.send(events.BytesMessage(data=b"f" * 1024, message_finished=False))
            )
            assert protocol.credits.fragment == 1024
            protocol.credits.fed = 2048
            protocol.credits.adapter = 4096
            # fed(2048) + 1025 <= 4096 half cap, but
            # 2048 + 4096 + fragment(1024) + 1025 = 8193 > 8192.
            with pytest.raises(ValueError, match="pending data exceeded limit"):
                protocol.reserve_control_tls_input(1025)
        finally:
            protocol.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_control_frame_checks_charge_outbound_write_buffer_and_coalescing_oracle():
    async def run():
        async def wait_for_input(_carrier):
            await asyncio.Event().wait()

        # Check 1 rejects an unfinished fragment 1 byte over when worker +
        # transport write buffer leave no room (Check 2 never runs).
        owner, protocol, transport, ws = setup(wait_for_input, max_buffered_bytes=8192)
        try:
            protocol.data_received(
                ws.send(events.BytesMessage(data=b"q" * 2048, message_finished=True))
            )
            assert protocol.credits.queued == 2048
            protocol.credits.set_worker(1024)
            transport.buffered = 2056
            calls = []
            _spy_admission(protocol.credits, calls)
            # 1024 (worker) + 2056 (outbound) + 2*2048 (queued) = 7176.
            # 338 fits (7176 + 3*338 = 8190 <= 8192); 339 overflows (8193 > 8192).
            assert protocol.credits.can_accept_frame(338, outbound=2056)
            calls.clear()
            protocol.data_received(
                ws.send(events.BytesMessage(data=b"x" * 339, message_finished=False))
            )
            assert transport.closed and protocol.closed
            assert len(protocol.buffer) == 0 and protocol.queue.empty()
            assert calls == [("extend", 0, 339, 2056)]
        finally:
            protocol.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

        # Check 2 rejects if transport write buffer grows between Check 1 and 2,
        # verified with a non-overriding spy that records the carrier's argument.
        owner, protocol, transport, ws = setup(wait_for_input, max_buffered_bytes=8192)
        try:
            protocol.data_received(
                ws.send(events.BytesMessage(data=b"q" * 1024, message_finished=True))
            )
            protocol.credits.set_worker(1024)
            calls = []

            def bump_before_check2() -> None:
                # Simulate outbound write buffer growing after Check 1, before Check 2.
                transport.buffered = 2056

            _spy_admission(protocol.credits, calls, after_extend=bump_before_check2)
            # Check 1: 1024 + 2*1024 + 3*1024 + 0 = 6144 <= 8192 (passes).
            # Check 2: 1024 + 2*1024 + 3*1024 + 2056 = 8200 > 8192 (aborts).
            protocol.data_received(
                ws.send(events.BytesMessage(data=b"y" * 1024, message_finished=True))
            )
            assert transport.closed and protocol.closed
            assert len(protocol.buffer) == 0 and protocol.queue.empty()
            assert calls == [("extend", 0, 1024, 0), ("coalesce", 1024, 1024, 2056)]
        finally:
            protocol.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

        # reserve_control_tls_input also charges live outbound write buffer.
        owner, protocol, transport, _ws = setup(wait_for_input, max_buffered_bytes=8192)
        try:
            protocol.credits.fed = 2048
            protocol.credits.set_worker(1024)
            transport.buffered = 4096
            # fed(2048) + 1025 <= 4096 half cap, but
            # 2048 + 1024 + 4096 + 1025 = 8193 > 8192.
            with pytest.raises(ValueError, match="pending data exceeded limit"):
                protocol.reserve_control_tls_input(1025)
        finally:
            protocol.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

        # Successful coalescing copy at the exact inclusive ledger boundary
        # while worker + outbound write buffer are live stays within budget.
        owner, protocol, transport, ws = setup(wait_for_input, max_buffered_bytes=8192)
        try:
            protocol.data_received(
                ws.send(events.BytesMessage(data=b"q" * 1024, message_finished=True))
            )
            protocol.credits.set_worker(1024)
            transport.output.extend(b"o" * 2056)
            transport.buffered = 2056
            # Exact boundary: 1024 (worker) + 2056 (outbound) + 2*1024 + 3*1021 = 8191 <= 8192.
            # (1022 would be 8194 > 8192.)
            assert protocol.credits.can_accept_frame(1021, queued=1024, outbound=2056)
            assert not protocol.credits.can_accept_frame(
                1022, queued=1024, outbound=2056
            )
            samples: list[int] = []
            original_coalesce = protocol.credits.coalesce_frame

            def sample_on_coalesce(pending, buffer, *, outbound=0):
                combined = original_coalesce(pending, buffer, outbound=outbound)
                # Sample the coalescing owners while pending, buffer, combined,
                # worker chunk, and transport output coexist.
                live_objs: dict[int, int] = {}
                for value in (pending, combined, buffer, transport.output):
                    if isinstance(value, (bytes, bytearray)) and value:
                        live_objs.setdefault(id(value), len(value))
                samples.append(sum(live_objs.values()) + protocol.credits.worker)
                return combined

            protocol.credits.coalesce_frame = sample_on_coalesce  # type: ignore[method-assign]
            protocol.data_received(
                ws.send(events.BytesMessage(data=b"z" * 1021, message_finished=True))
            )
            assert not protocol.closed and not transport.closed
            assert protocol.credits.queued == 2045
            assert protocol.credits.fragment == 0
            assert len(samples) == 1
            # pending(1024) + buffer(1021) + combined(2045) + output(2056) + worker(1024) = 7170 <= 8192.
            assert samples[0] == 7170
            assert samples[0] <= protocol.limits.max_buffered_bytes
        finally:
            protocol.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def _ledger_with_every_owner(protocol, transport, *, wire: int) -> None:
    """Fill the ledger so ``outbound + 2 * wire`` fits exactly at 8192 bytes."""
    credits = protocol.credits
    credits.pending, credits.queued, credits.worker = 500, 500, 100
    transport.buffered = 300
    # pending + 2 * queued + worker + outbound + 2 * wire = 1900 + 2 * wire.
    credits.fed = protocol.limits.max_buffered_bytes - 1900 - 2 * wire


@pytest.mark.parametrize("size", [1, 125, 126, 2048])
def test_projected_wire_size_matches_server_frames(size):
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, protocol, _transport, _ws = setup(waiting)
        try:
            assert _projected_wire_size(events.BytesMessage(data=b"x" * size)) == len(
                protocol.conn.send(events.BytesMessage(data=b"x" * size))
            )
            if size < 126:  # control frames carry at most 125 payload bytes
                assert _projected_wire_size(events.Pong(payload=b"x" * size)) == len(
                    protocol.conn.send(events.Pong(payload=b"x" * size))
                )
            assert _projected_wire_size(events.CloseConnection(code=1000)) == 0
        finally:
            protocol.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())
    assert _projected_wire_size(events.BytesMessage(data=b"x" * 65535)) == 65535 + 4
    assert _projected_wire_size(events.BytesMessage(data=b"x" * 65536)) == 65536 + 10


def test_control_write_charges_shared_ledger_before_building_or_writing_wire():
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        # 100 payload bytes plus a 2-byte header.
        for over in (0, 1):
            owner, protocol, transport, _ws = setup(waiting, max_buffered_bytes=8192)
            try:
                _ledger_with_every_owner(protocol, transport, wire=102)
                protocol.credits.fed += over
                sent_before = protocol.sent
                built = []
                original_send = protocol.conn.send

                def spy(event):
                    built.append(event)
                    return original_send(event)

                protocol.conn.send = spy  # type: ignore[method-assign]
                if over:
                    with pytest.raises(ValueError, match="pending data exceeded limit"):
                        await protocol.send(b"x" * 100)
                    assert built == []
                    assert not transport.output and protocol.sent == sent_before
                else:
                    await protocol.send(b"x" * 100)
                    assert len(built) == 1 and len(transport.output) == 102
            finally:
                protocol.connection_lost(None)
                owner.close()
                await asyncio.sleep(0)

    asyncio.run(run())


def test_control_write_rechecks_outbound_after_transport_write():
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        owner, protocol, transport, _ws = setup(waiting, max_buffered_bytes=8192)
        try:
            original_write = transport.write

            def write(data):
                original_write(data)
                transport.buffered = 8192  # the buffer keeps the copy

            transport.write = write  # type: ignore[method-assign]
            protocol.credits.fed = 100
            with pytest.raises(ValueError, match="pending data exceeded limit"):
                await protocol.send(b"x" * 100)
            assert len(transport.output) == 102
        finally:
            protocol.connection_lost(None)
            owner.close()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_control_ping_pong_aborts_when_pong_exceeds_shared_ledger():
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        for over in (0, 1):
            owner, protocol, transport, ws = setup(waiting, max_buffered_bytes=8192)
            try:
                _ledger_with_every_owner(protocol, transport, wire=102)
                protocol.credits.fed += over
                protocol.data_received(ws.send(events.Ping(payload=b"p" * 100)))
                assert protocol.closed is bool(over)
                assert transport.closed is bool(over)
                assert (len(transport.output) == 0) is bool(over)
            finally:
                protocol.connection_lost(None)
                owner.close()
                await asyncio.sleep(0)

    asyncio.run(run())


def test_control_write_checks_exact_wire_before_transport_write():
    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        # A Ping has no projection, so only the exact post-build check can
        # reject it, and it must do so before the transport receives the copy.
        for over in (0, 1):
            owner, protocol, transport, _ws = setup(waiting, max_buffered_bytes=8192)
            try:
                _ledger_with_every_owner(protocol, transport, wire=102)
                protocol.credits.fed += over
                if over:
                    with pytest.raises(ValueError, match="pending data exceeded limit"):
                        protocol._write(events.Ping(payload=b"p" * 100))
                    assert not transport.output
                else:
                    protocol._write(events.Ping(payload=b"p" * 100))
                    assert len(transport.output) == 102
            finally:
                protocol.connection_lost(None)
                owner.close()
                await asyncio.sleep(0)

    asyncio.run(run())

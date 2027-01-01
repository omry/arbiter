import asyncio
from functools import partial
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from arbiter_server.blocking import BlockingOperationPool
from arbiter_server.errors import OperationError


def test_process_can_exit_with_a_cancelled_request_and_a_hung_operation():
    script = textwrap.dedent(
        """
        import asyncio
        import threading
        from arbiter_server.blocking import BlockingOperationPool

        async def main():
            pool = BlockingOperationPool(1)
            entered = threading.Event()
            never_released = threading.Event()

            def hung_operation():
                entered.set()
                never_released.wait()

            request = asyncio.create_task(pool.run(hung_operation))
            assert await asyncio.to_thread(entered.wait, 5)
            request.cancel()
            try:
                await request
            except asyncio.CancelledError:
                pass
            pool.close()

        asyncio.run(main())
        print("shutdown completed", flush=True)
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.stdout.strip() == "shutdown completed"


def test_failed_thread_start_does_not_execute_later_or_leak_capacity(monkeypatch):
    pool = BlockingOperationPool(1)
    executed = []

    def cannot_start(_thread):
        raise RuntimeError("thread creation failed")

    async def exercise():
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, "start", cannot_start)
            with pytest.raises(RuntimeError, match="thread creation failed"):
                await pool.run(lambda: executed.append("failed submission"))
        await pool.run(lambda: executed.append("later submission"))

    try:
        asyncio.run(exercise())
        assert executed == ["later submission"]
    finally:
        pool.close()


def test_cancellation_before_worker_start_releases_capacity_without_execution(
    monkeypatch,
):
    pool = BlockingOperationPool(1)
    executed = []

    async def exercise():
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, "start", lambda _thread: None)
            queued = asyncio.create_task(pool.run(lambda: executed.append("cancelled")))
            await asyncio.sleep(0)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
            await asyncio.sleep(0)
        await pool.run(lambda: executed.append("next"))

    try:
        asyncio.run(asyncio.wait_for(exercise(), timeout=2))
        assert executed == ["next"]
    finally:
        pool.close()


def test_closed_pool_rejects_calls_without_leaking_admission_capacity():
    pool = BlockingOperationPool(1)
    pool.close()

    async def exercise():
        for _ in range(2):
            with pytest.raises(RuntimeError, match="shut down"):
                await pool.run(lambda: pytest.fail("closed pool executed work"))

    asyncio.run(exercise())


def test_close_cancels_work_that_has_not_started(monkeypatch):
    pool = BlockingOperationPool(1)
    executed = []

    async def exercise():
        monkeypatch.setattr(threading.Thread, "start", lambda _thread: None)
        pending = asyncio.create_task(pool.run(lambda: executed.append("unexpected")))
        await asyncio.sleep(0)
        pool.close()
        with pytest.raises(asyncio.CancelledError):
            await pending

    asyncio.run(exercise())
    assert executed == []


def test_operation_exception_releases_capacity():
    pool = BlockingOperationPool(1)

    def failing_operation():
        raise ValueError("expected failure")

    async def exercise():
        with pytest.raises(ValueError, match="expected failure"):
            await pool.run(failing_operation)
        assert await pool.run(lambda: "next") == "next"

    try:
        asyncio.run(exercise())
    finally:
        pool.close()


def _hold(pool):
    """Occupy one worker until the returned event is set."""
    entered, release = threading.Event(), threading.Event()

    def held():
        entered.set()
        assert release.wait(5)

    task = asyncio.create_task(pool.run(held))
    return task, entered, release


async def _until(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.001)


def test_admitted_steps_take_a_worker_in_arrival_order_and_new_work_is_refused():
    pool = BlockingOperationPool(1)
    order = []

    async def exercise():
        held, entered, release = _hold(pool)
        await _until(entered.is_set)
        steps = []
        for number in range(3):
            steps.append(
                asyncio.create_task(pool.run(partial(order.append, number), wait=True))
            )
            await _until(lambda: len(pool._waiting) == number + 1)
        finished = []
        with pytest.raises(OperationError) as refused:
            await pool.run(
                lambda: pytest.fail("new work ran"),
                on_finished=lambda: finished.append(True),
            )
        assert refused.value.code == "resource_exhausted" and finished == [True]
        release.set()
        await asyncio.gather(held, *steps)
        assert order == [0, 1, 2]
        assert await pool.run(lambda: "free") == "free"

    try:
        asyncio.run(exercise())
    finally:
        pool.close()


def test_leaving_the_line_keeps_every_slot():
    pool = BlockingOperationPool(1)
    finished = []

    async def exercise():
        held, entered, release = _hold(pool)
        await _until(entered.is_set)

        def step(name):
            return asyncio.create_task(
                pool.run(
                    lambda: name, wait=True, on_finished=lambda: finished.append(name)
                )
            )

        # Cancelled while it still waits.
        first, second = step("first"), step("second")
        await _until(lambda: len(pool._waiting) == 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert finished == ["first"] and len(pool._waiting) == 1

        # Cancelled after the slot arrived, before the waiter could run.
        third = step("third")
        await _until(lambda: len(pool._waiting) == 2)
        release.set()
        while len(pool._waiting) == 2:
            time.sleep(0.001)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        assert await third == "third"
        await held

        # The wait itself ended before the pool looked at it.
        held, entered, release = _hold(pool)
        await _until(entered.is_set)
        fourth = step("fourth")
        await _until(lambda: len(pool._waiting) == 1)
        pool._waiting[0].cancel()
        release.set()
        while pool._waiting:
            time.sleep(0.001)
        with pytest.raises(asyncio.CancelledError):
            await fourth
        await held
        assert finished == ["first", "second", "third", "fourth"]
        assert await pool.run(lambda: "free") == "free"

    try:
        asyncio.run(exercise())
    finally:
        pool.close()


@pytest.mark.parametrize("fails", [False, True])
def test_work_gives_everything_back_before_its_caller_goes_on(monkeypatch, fails):
    """Also when the caller looks at the result before the worker thread is done."""
    pool = BlockingOperationPool(1)
    finished, wrap = [], asyncio.wrap_future

    def late(future, **options):
        deadline = time.monotonic() + 5
        while not future.done():
            assert time.monotonic() < deadline
            time.sleep(0.001)
        return wrap(future, **options)

    def work():
        if fails:
            raise ValueError("failed")
        return "done"

    def on_finished():
        time.sleep(0.05)
        finished.append(True)

    async def exercise():
        monkeypatch.setattr(asyncio, "wrap_future", late)
        for count in range(1, 4):
            if fails:
                with pytest.raises(ValueError, match="failed"):
                    await pool.run(work, on_finished=on_finished)
            else:
                assert await pool.run(work, on_finished=on_finished) == "done"
            assert finished == [True] * count

    try:
        asyncio.run(exercise())
    finally:
        pool.close()


def test_a_failed_callback_still_gives_the_caller_its_result(monkeypatch):
    pool = BlockingOperationPool(1)
    raised = []
    monkeypatch.setattr(threading, "excepthook", lambda args: raised.append(args))

    def on_finished():
        raise RuntimeError("callback")

    async def exercise():
        for _ in range(2):
            assert await pool.run(lambda: "done", on_finished=on_finished) == "done"
        await _until(lambda: len(raised) == 2)

    try:
        asyncio.run(exercise())
    finally:
        pool.close()


def test_close_ends_waiting_steps():
    pool = BlockingOperationPool(1)
    finished = []

    async def exercise():
        held, entered, release = _hold(pool)
        await _until(entered.is_set)
        waiting = asyncio.create_task(
            pool.run(
                lambda: pytest.fail("step ran after close"),
                wait=True,
                on_finished=lambda: finished.append(True),
            )
        )
        await _until(lambda: len(pool._waiting) == 1)
        pool.close()
        with pytest.raises(RuntimeError, match="shut down"):
            await waiting
        assert finished == [True] and not pool._waiting
        release.set()
        await held

    asyncio.run(exercise())

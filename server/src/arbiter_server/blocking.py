"""Bound synchronous operation work without blocking the ASGI event loop."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from functools import partial
import threading
from typing import Any, TypeVar

from .errors import OperationError

Result = TypeVar("Result")


def validate_worker_limit(maximum: int) -> None:
    if type(maximum) is not int or maximum < 1:
        raise ValueError(
            "arbiter.limits.max_blocking_workers must be a positive integer"
        )


class BlockingOperationPool:
    def __init__(self, maximum: int) -> None:
        validate_worker_limit(maximum)
        self._maximum = maximum
        self._slots = threading.BoundedSemaphore(maximum)
        self._state_lock = threading.Lock()
        self._pending: dict[Future[Any], Callable[[], None] | None] = {}
        self._waiting: deque[Future[None]] = deque()
        self._closed = False

    async def run(
        self,
        operation: Callable[[], Result],
        *,
        on_finished: Callable[[], None] | None = None,
        wait: bool = False,
    ) -> Result:
        """Run ``operation`` on a worker, or refuse it when every worker is busy.

        ``wait`` is for a later step of work that was already admitted. The
        step then takes a worker in arrival order instead of being refused.
        ``on_finished`` runs once, when the work has really ended, and before the
        caller gets its result.
        """
        try:
            await self._acquire(wait)
        except BaseException:
            if on_finished is not None:
                on_finished()
            raise
        future: Future[Result] = Future()
        future.add_done_callback(self._finished)
        try:
            with self._state_lock:
                self._pending[future] = on_finished
                if self._closed:
                    raise RuntimeError("Operation pool is shut down")
                # A blocked operation must not hold the interpreter open after
                # request cancellation and server shutdown. The semaphore
                # bounds these threads without an executor's exit-time join.
                threading.Thread(
                    target=self._execute,
                    args=(future, operation),
                    name="arbiter-operation",
                    daemon=True,
                ).start()
        except BaseException:
            # No work queue survives a failed thread start. Cancellation also
            # runs the completion callback that returns this admission slot.
            future.cancel()
            raise
        # Cancelling the ASGI waiter cannot stop a running thread. Its slot
        # belongs to the underlying future until work actually finishes (or a
        # queued future is cancelled before it starts).
        return await asyncio.wrap_future(future)

    async def _acquire(self, wait: bool) -> None:
        with self._state_lock:
            # A free slot never coexists with a waiter: _release hands it over.
            if self._slots.acquire(blocking=False):
                return
            if not wait or self._closed:
                raise OperationError(
                    "resource_exhausted",
                    "Server operation capacity is full; try again later.",
                    details={"max_blocking_workers": self._maximum},
                    transient="yes",
                    replay="safe",
                )
            turn: Future[None] = Future()
            self._waiting.append(turn)
        try:
            await asyncio.wrap_future(turn)
        except BaseException:
            with self._state_lock:
                if turn in self._waiting:
                    self._waiting.remove(turn)
                    raise
            # A slot can arrive just as the waiter leaves. Pass it on.
            if not turn.cancelled() and turn.exception() is None:
                self._release()
            raise

    def _release(self) -> None:
        """Give the slot to the longest waiter, or free it."""
        with self._state_lock:
            while self._waiting:
                turn = self._waiting.popleft()
                if turn.set_running_or_notify_cancel():
                    turn.set_result(None)
                    return
            self._slots.release()

    def _finished(self, future: Future[Any]) -> None:
        with self._state_lock:
            if future not in self._pending:
                return
            on_finished = self._pending.pop(future)
        self._release()
        if on_finished is not None:
            on_finished()

    def _execute(self, future: Future[Result], operation: Callable[[], Result]) -> None:
        if not future.set_running_or_notify_cancel():
            return
        try:
            result = operation()
        except BaseException as exc:
            publish = partial(future.set_exception, exc)
        else:
            publish = partial(future.set_result, result)
        # A completed Future can wake its waiter before its callbacks run. Return
        # all that this work used before publishing completion to that waiter.
        try:
            self._finished(future)
        finally:
            publish()

    def close(self) -> None:
        with self._state_lock:
            self._closed = True
            pending = tuple(self._pending)
            while self._waiting:
                turn = self._waiting.popleft()
                if turn.set_running_or_notify_cancel():
                    turn.set_exception(RuntimeError("Operation pool is shut down"))
        for future in pending:
            future.cancel()

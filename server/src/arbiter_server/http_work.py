"""Keep bounded HTTP work on one worker through transport backpressure."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from concurrent.futures import CancelledError, Future
from contextlib import asynccontextmanager, closing
import inspect
import queue
import threading
from typing import Any, TypeVar

from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from .blocking import BlockingOperationPool
from .errors import OperationError

Result = TypeVar("Result")


class LoopBridge:
    """One admitted worker can await one loop operation at a time."""

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._stopped = False
        self._task: asyncio.Task[Any] | None = None

    def call(self, operation: Awaitable[Result]) -> Result:
        with self._lock:
            stopped = self._stopped
        if stopped:
            if inspect.iscoroutine(operation):
                operation.close()
            raise asyncio.CancelledError

        async def on_loop() -> Result:
            with self._lock:
                if self._stopped:
                    if inspect.iscoroutine(operation):
                        operation.close()
                    raise asyncio.CancelledError
                self._task = asyncio.current_task()
            try:
                return await operation
            finally:
                with self._lock:
                    self._task = None

        coroutine = on_loop()
        try:
            future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        except RuntimeError:
            coroutine.close()
            if inspect.iscoroutine(operation):
                operation.close()
            raise
        try:
            return future.result()
        except CancelledError:
            raise asyncio.CancelledError from None

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            task = self._task
        if task is not None:
            # Cancel the actual loop task, not the cross-thread Future: its
            # cleanup must finish before the worker gives back its slot.
            self._loop.call_soon_threadsafe(task.cancel)


class AdmittedWork:
    """One worker that a request already owns. It runs the request's steps."""

    def __init__(self) -> None:
        self._steps: queue.SimpleQueue[Callable[[LoopBridge], None] | None] = (
            queue.SimpleQueue()
        )
        self._started = asyncio.Event()
        self._ended = False
        # The worker runs this itself, last, also when the request was cancelled.
        self.at_end: Callable[[], object] | None = None

    async def run(self, operation: Callable[[LoopBridge], Result]) -> Result:
        """Like ``HTTPWork.run``, but never refused for want of a worker."""
        if self._ended:
            raise RuntimeError("Admitted work has ended")
        future: Future[Result] = Future()

        def step(bridge: LoopBridge) -> None:
            if not future.set_running_or_notify_cancel():
                return
            try:
                result = operation(bridge)
            except BaseException as exc:
                future.set_exception(exc)
            else:
                future.set_result(result)

        self._steps.put(step)
        return await asyncio.wrap_future(future)

    def _serve(self, bridge: LoopBridge) -> None:
        async def start() -> None:
            self._started.set()

        bridge.call(start())
        while (step := self._steps.get()) is not None:
            step(bridge)
        if self.at_end is not None:
            self.at_end()

    def _end(self) -> None:
        self._ended = True
        self._steps.put(None)


class HTTPWork:
    def __init__(self, pool: BlockingOperationPool) -> None:
        self._pool = pool
        self._bridges: set[LoopBridge] = set()

    async def run(
        self,
        operation: Callable[[LoopBridge], Result],
        *,
        on_finished: Callable[[], None] | None = None,
    ) -> Result:
        bridge = LoopBridge()
        self._bridges.add(bridge)

        def finished() -> None:
            self._bridges.discard(bridge)
            if on_finished is not None:
                on_finished()

        try:
            return await self._pool.run(lambda: operation(bridge), on_finished=finished)
        finally:
            # Nothing goes out from now on. The worker itself can still run.
            bridge.stop()

    @asynccontextmanager
    async def admit(
        self, *, on_finished: Callable[[], None] | None = None
    ) -> AsyncGenerator[AdmittedWork, None]:
        """Take a worker now, before the request body, or refuse at once.

        ``on_finished`` runs once, when the worker has really ended. That can be
        after a cancelled request has left this context.
        """
        admitted, submitted = AdmittedWork(), False

        async def submit() -> None:
            nonlocal submitted
            submitted = True
            await self.run(admitted._serve, on_finished=on_finished)

        worker = asyncio.create_task(submit())
        started = asyncio.create_task(admitted._started.wait())
        try:
            await asyncio.wait((worker, started), return_when=asyncio.FIRST_COMPLETED)
            if worker.done():
                await worker
                raise RuntimeError("Operation worker ended early")
            yield admitted
            admitted._end()
            await worker
        finally:
            admitted._end()
            worker.cancel()
            started.cancel()
            await asyncio.gather(worker, started, return_exceptions=True)
            if not submitted and on_finished is not None:
                on_finished()  # Cancelled before the pool ever saw it.

    def close(self) -> None:
        for bridge in tuple(self._bridges):
            bridge.stop()
        self._pool.close()


class BlockingStreamingResponse(Response):
    """Own lookup, file I/O and backpressure within one admission slot."""

    def __init__(
        self,
        work: HTTPWork | AdmittedWork,
        prepare: Callable[[], tuple[Response, Generator[bytes, None, None]]],
        error_response: Callable[[Exception], Response],
    ) -> None:
        super().__init__()
        self._work = work
        self._prepare = prepare
        self._error_response = error_response

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        response_started = False

        def stream(bridge: LoopBridge) -> None:
            nonlocal response_started
            try:
                response, chunks = self._prepare()
            except Exception as exc:
                response_started = True
                bridge.call(self._error_response(exc)(scope, receive, send))
                return
            with closing(chunks):
                response_started = True
                bridge.call(
                    send(
                        {
                            "type": "http.response.start",
                            "status": response.status_code,
                            "headers": response.raw_headers,
                        }
                    )
                )
                for chunk in chunks:
                    bridge.call(
                        send(
                            {
                                "type": "http.response.body",
                                "body": chunk,
                                "more_body": True,
                            }
                        )
                    )
                bridge.call(send({"type": "http.response.body", "body": b""}))

        async def serve() -> None:
            try:
                await self._work.run(stream)
            except Exception as exc:
                # Admission can fail before a worker starts. Errors after
                # response start must propagate rather than send new headers.
                if response_started or not isinstance(exc, OperationError):
                    raise
                await self._error_response(exc)(scope, receive, send)

        async def disconnected() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass

        response_task = asyncio.create_task(serve())
        disconnect_task = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait(
                (response_task, disconnect_task), return_when=asyncio.FIRST_COMPLETED
            )
            if response_task in done:
                await response_task
        finally:
            response_task.cancel()
            disconnect_task.cancel()
            await asyncio.gather(response_task, disconnect_task, return_exceptions=True)

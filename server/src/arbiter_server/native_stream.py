"""Shared fixed-control credits and serialized memory-BIO pump.

This private module does not select credentials, authorize callers or expose a route.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from OpenSSL import SSL

if TYPE_CHECKING:
    from .pairing_carrier import PairingProtocol

CHUNK = 16384


class CarrierCredits:
    """One cumulative ledger for the existing bounded fixed-control consumer."""

    def __init__(self, maximum: int, lock: Any) -> None:
        self.maximum = maximum
        self.lock = lock
        self.fed = self.pending = self.queued = 0
        self.adapter = 0

    def check(self, extra: int = 0) -> None:
        if (
            extra < 0
            or self.fed + self.pending + 2 * self.queued + self.adapter + extra
            > self.maximum
        ):
            raise ValueError("Control TLS pending data exceeded limit")

    def reserve_input(self, size: int) -> None:
        with self.lock:
            if size < 0 or self.fed + size > max(1, self.maximum // 2):
                raise ValueError("Control TLS input exceeded limit")
            self.check(size)
            self.fed += size

    def update_pending(self, size: int) -> None:
        with self.lock:
            if size < 0 or self.fed + size > self.maximum:
                raise ValueError("Control TLS pending data exceeded limit")
            self.pending = size


class TLSStream:
    """One in-flight operation, on the carrier's existing bounded crypto pool.

    Credits are not cleared by cancellation: the actual worker still owns its
    inputs and lease. The closed carrier is discarded only after that owner
    ends. Outgoing BIO data drains before any new input or application write.
    """

    def __init__(self, carrier: PairingProtocol, connection: SSL.Connection) -> None:
        self.carrier, self.connection = carrier, connection
        self._calling = False
        self._input = b""
        self._offset = 0
        self._charged = 0

    async def _call(self, operation: Callable[[], Any]) -> Any:
        with self.carrier.credits.lock:
            if self._calling or (
                self.carrier.lease is not None and self.carrier.lease._busy
            ):
                raise ValueError("Concurrent TLS operation")
            if self.carrier.closed:
                raise ValueError("Pairing carrier is closed")
            self._calling = True
        try:
            return await self._pump(operation)
        except BaseException:
            self.carrier.abort()
            raise
        finally:
            self._calling = False

    async def _pump(self, operation: Callable[[], Any]) -> Any:
        carrier, connection = self.carrier, self.connection
        assert carrier.lease is not None
        first, drained = True, False
        result: Any = None
        wants: str | None = None
        while True:
            # Leave headroom for the encrypted WebSocket frame and the
            # transport's own write-buffer copy.
            limit = max(1, carrier.frame_limit // 2)

            def step() -> tuple[Any, str | None, bytes | None]:
                value: Any = None
                need: str | None = None
                if first:
                    try:
                        value = operation()
                    except SSL.WantReadError:
                        need = "read"
                    except SSL.WantWriteError:
                        need = "write"
                try:
                    chunk = connection.bio_read(limit)
                except SSL.WantReadError:
                    chunk = None
                carrier.update_control_tls_pending(connection.pending())
                return value, need, chunk

            value, need, chunk = await carrier.responder._run(carrier.lease, step)
            if first:
                result, wants = value, need
                first = False
            if chunk is not None:
                drained = True
                await carrier.send(chunk)
                del chunk
                continue
            if wants is None:
                return result
            if wants == "write":
                if not drained:
                    raise ValueError("TLS write made no progress")
                first, drained = True, False
                continue
            await self._feed()
            first, drained = True, False

    async def _feed(self) -> None:
        carrier = self.carrier
        assert carrier.lease is not None
        if not self._input:
            self._input = await carrier.receive()
            self._offset = 0
            self._charged = 0
            carrier.credits.adapter = len(self._input)
        part = self._input[self._offset : self._offset + CHUNK]
        charged = self._offset + len(part)
        if charged > self._charged:
            carrier.reserve_control_tls_input(charged - self._charged)
            self._charged = charged
        written = await carrier.responder._run(
            carrier.lease, lambda: self.connection.bio_write(part)
        )
        if not isinstance(written, int) or not 0 < written <= len(part):
            raise ValueError("TLS input made no progress")
        self._offset += written
        if self._offset == len(self._input):
            self._input = b""  # Drop the adapter owner before another read.
            self._charged = 0
            carrier.credits.adapter = 0

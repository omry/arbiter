"""Native carrier credits and the serialized memory-BIO pump.

This private module does not select credentials, authorize callers or expose a route.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from OpenSSL import SSL, crypto

from .credentials import AccessCandidate, verify_access_certificate
from .pairing_identity import load_pairing_identity

if TYPE_CHECKING:
    from .pairing_carrier import PairingProtocol

CHUNK = 16384
PARSE = 4096
NATIVE_ALPN = b"arbiter-native-v1"
MAX_NATIVE_HANDSHAKE = 32768


class CarrierCredits:
    """One locked ledger for fixed-control carrier and TLS byte ownership.

    Tracks cumulative TLS input, decoded TLS pending bytes, queued and
    fragmented WebSocket payloads, adapter input, and worker-held chunks so
    both carrier admission checks and TLS input reservation enforce one
    inclusive ``max_buffered_bytes`` ceiling.
    """

    def __init__(self, maximum: int, lock: Any) -> None:
        self.maximum = maximum
        self.lock = lock
        self.fed = self.pending = self.queued = 0
        self.fragment = self.adapter = self.worker = 0

    def _non_frame_bytes(
        self, *, pending: int | None = None, worker: int | None = None
    ) -> int:
        return (
            self.fed
            + (self.pending if pending is None else pending)
            + self.adapter
            + (self.worker if worker is None else worker)
        )

    def _check(self, extra: int = 0) -> None:
        if (
            extra < 0
            or self._non_frame_bytes() + 2 * self.queued + self.fragment + extra
            > self.maximum
        ):
            raise ValueError("Control TLS pending data exceeded limit")

    def check(self, extra: int = 0) -> None:
        with self.lock:
            self._check(extra)

    def _can_accept_frame(
        self, frame_size: int, *, queued: int | None = None, outbound: int = 0
    ) -> bool:
        pending_queued = self.queued if queued is None else queued
        if frame_size < 0 or pending_queued < 0 or outbound < 0:
            return False
        return (
            self._non_frame_bytes() + 2 * pending_queued + 3 * frame_size + outbound
            <= self.maximum
        )

    def can_accept_frame(
        self, frame_size: int, *, queued: int | None = None, outbound: int = 0
    ) -> bool:
        """Reserve-before-copy check shared by fragment extension and coalescing."""
        with self.lock:
            return self._can_accept_frame(frame_size, queued=queued, outbound=outbound)

    def extend_fragment(
        self, buffer: bytearray, data: bytes | bytearray, *, outbound: int = 0
    ) -> bool:
        """Admit, copy and charge one fragment under a single lock hold."""
        with self.lock:
            if not self._can_accept_frame(len(buffer) + len(data), outbound=outbound):
                return False
            buffer.extend(data)
            self.fragment = len(buffer)
            return True

    def coalesce_frame(
        self, pending: bytes, buffer: bytearray, *, outbound: int = 0
    ) -> bytes | None:
        """Admit, copy and charge one coalesced frame under a single lock hold."""
        with self.lock:
            if not self._can_accept_frame(
                len(buffer), queued=len(pending), outbound=outbound
            ):
                return None
            combined = pending + bytes(buffer)
            self.queued = len(combined)
            self.fragment = 0
            return combined

    def release_queued(self, size: int) -> None:
        with self.lock:
            self.queued = max(0, self.queued - max(0, size))

    def clear_carrier_buffers(self) -> None:
        """Release only event-loop carrier buffers; keep worker/TLS owners."""
        with self.lock:
            self.queued = 0
            self.fragment = 0

    def set_adapter(self, size: int) -> None:
        with self.lock:
            self.adapter = max(0, size)

    def set_worker(self, size: int) -> None:
        with self.lock:
            self.worker = max(0, size)

    def reserve_worker(self, size: int, *, outbound: int = 0) -> None:
        with self.lock:
            if (
                size < 0
                or outbound < 0
                or self._non_frame_bytes(worker=size)
                + 2 * self.queued
                + self.fragment
                + outbound
                > self.maximum
            ):
                raise ValueError("Control TLS worker buffer exceeded limit")
            self.worker = size

    def reserve_input(self, size: int, *, outbound: int = 0) -> None:
        with self.lock:
            if size < 0 or outbound < 0 or self.fed + size > max(1, self.maximum // 2):
                raise ValueError("Control TLS input exceeded limit")
            self._check(size + outbound)
            self.fed += size

    def update_pending(
        self, size: int, *, worker: int | None = None, outbound: int = 0
    ) -> None:
        """Replace TLS pending and worker owners after checking the full ledger.

        ``outbound`` is the transport write-buffer size, sampled by the caller
        on the event-loop thread. Nothing changes when validation fails.
        """
        with self.lock:
            next_worker = self.worker if worker is None else worker
            if (
                size < 0
                or next_worker < 0
                or outbound < 0
                or self._non_frame_bytes(pending=size, worker=next_worker)
                + 2 * self.queued
                + self.fragment
                + outbound
                > self.maximum
            ):
                raise ValueError("Control TLS pending data exceeded limit")
            self.worker = next_worker
            self.pending = size


class StreamCredits(CarrierCredits):
    """Staging bounds for one ordinary stream, each direction on its own.

    Nothing is cumulative, so a stream can move any amount. Input counts staged
    ciphertext and the chunk on its way into TLS. Output counts the worker's
    chunk and the transport's write buffer. The one framework delivery that the
    carrier holds, OpenSSL state and socket buffers are outside these bounds.
    """

    def __init__(self, maximum: int, lock: Any) -> None:
        super().__init__(maximum, lock)
        self.take = min(CHUNK, max(1, maximum // 8))
        self.parse = min(PARSE, max(1, maximum // 16))
        self.staged = 0

    def can_stage(self) -> bool:
        """Leave room for one parse step's copies and for the next TLS chunk."""
        with self.lock:
            return self.staged + self.take + 3 * self.parse <= self.maximum

    def set_staged(self, size: int) -> None:
        with self.lock:
            self.staged = size

    def clear_carrier_buffers(self) -> None:
        self.set_staged(0)

    def reserve_input(self, size: int, *, outbound: int = 0) -> None:
        """``can_stage`` already kept room for this chunk."""

    def check(self, extra: int = 0) -> None:
        with self.lock:
            if self.worker + extra > self.maximum:
                raise ValueError("Stream output exceeded limit")

    def reserve_worker(self, size: int, *, outbound: int = 0) -> None:
        with self.lock:
            if size + outbound > self.maximum:
                raise ValueError("Stream output exceeded limit")
            self.worker = size

    def update_pending(
        self, size: int, *, worker: int | None = None, outbound: int = 0
    ) -> None:
        if worker is not None:
            self.reserve_worker(worker, outbound=outbound)


class TLSStream:
    """One in-flight operation, on the carrier's existing bounded crypto pool.

    Waiter cancellation or disconnect closes the carrier while the running
    worker retains its lease, capacity slot, adapter input, and worker chunk
    credits until the worker thread actually exits. Outgoing BIO data drains
    before any new input or application write. Only one of ``read``, ``write``
    and ``close`` runs at a time, so a caller finishes reading before it writes.
    """

    def __init__(self, carrier: PairingProtocol, connection: SSL.Connection) -> None:
        self.carrier, self.connection = carrier, connection
        self._calling = self._active = self._ended = False
        self._input = b""
        self._offset = 0

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        """Cover a whole read, write or close, which can take many steps."""
        if self._active or self._ended or self.carrier.closed:
            raise ValueError("TLS stream is busy or closed")
        self._active = True
        try:
            yield
        finally:
            self._active = False

    async def read(self, size: int = CHUNK) -> bytes:
        """Return up to ``size`` bytes, or ``b""`` after the peer's TLS close."""

        def receive() -> bytes:
            try:
                return self.connection.recv(min(size, CHUNK))
            except SSL.ZeroReturnError:
                return b""

        if size < 0:
            raise ValueError("TLS read size must not be negative")
        with self._exclusive():
            return await self._call(receive) if size else b""

    async def write(self, data: bytes | bytearray | memoryview) -> None:
        """Return when the carrier has taken every byte of ``data``."""
        with self._exclusive():
            view = memoryview(data).cast("B")
            while view:
                sent = await self._call(lambda: self.connection.send(view[:CHUNK]))
                view = view[sent:]

    async def close(self) -> None:
        """Send the TLS close notification after all earlier output."""
        with self._exclusive():
            self._ended = True
            await self._call(self.connection.shutdown)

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

    def _check_access(self) -> None:
        """Call when a wait for output has ended, also if no write follows.

        Output that meets a pending change ends, even if the change is rolled
        back before the next write.
        """
        if self.carrier.token is not None:
            self.carrier.token.check()

    async def _pump(self, operation: Callable[[], Any]) -> Any:
        carrier, connection = self.carrier, self.connection
        assert carrier.lease is not None
        first, drained, sending = True, False, False
        result: Any = None
        wants: str | None = None
        while True:
            # Leave headroom for the encrypted WebSocket frame and the
            # transport's own write-buffer copy.
            limit = max(1, carrier.frame_limit // 2)
            # The transport is event-loop only; sample it before the worker runs.
            outbound = carrier._control_outbound_bytes()
            carrier.credits.reserve_worker(limit, outbound=outbound)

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
                carrier.update_control_tls_pending(
                    connection.pending(),
                    worker=len(chunk) if chunk is not None else 0,
                    outbound=outbound,
                )
                return value, need, chunk

            value, need, chunk = await carrier.responder._run(carrier.lease, step)
            # Event-loop side: catches outbound growth (a Pong) during step().
            carrier.credits.check(carrier._control_outbound_bytes())
            if first:
                result, wants = value, need
                first = False
            sending = sending or chunk is not None
            if sending:
                self._check_access()
            if chunk is not None:
                drained = True
                await carrier.send(chunk)
                self._check_access()
                del chunk
                carrier.credits.set_worker(0)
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
            carrier.credits.set_adapter(len(self._input))
            # Charge the whole delivery before any of it reaches TLS.
            carrier.reserve_control_tls_input(len(self._input))
        # A view, not a slice: the ledger has no owner for another copy.
        limit = min(CHUNK, len(self._input) - self._offset)
        part = memoryview(self._input)[self._offset : self._offset + limit]
        written = await carrier.responder._run(
            carrier.lease, lambda: self.connection.bio_write(part)
        )
        del part
        if not isinstance(written, int) or not 0 < written <= limit:
            raise ValueError("TLS input made no progress")
        self._offset += written
        if self._offset == len(self._input):
            self._input = b""  # Drop the adapter owner before another read.
            carrier.credits.set_adapter(0)


def _native_connection(root: Path, found: list[AccessCandidate]) -> SSL.Connection:
    """Load this server's certificate now, never once at startup."""
    material = load_pairing_identity(root)
    if material is None:
        raise ValueError("Native identity unavailable")
    credential, authority = material
    context = SSL.Context(SSL.TLS_SERVER_METHOD)
    context.set_min_proto_version(SSL.TLS1_3_VERSION)
    context.set_max_proto_version(SSL.TLS1_3_VERSION)
    context.set_options(SSL.OP_NO_TICKET)
    context.set_session_cache_mode(SSL.SESS_CACHE_OFF)
    context.use_certificate(x509.load_der_x509_certificate(credential.certificate_der))
    context.use_privatekey(credential.private_key)
    context.check_privatekey()

    def select(_connection: SSL.Connection, protocols: list[bytes]) -> bytes:
        if protocols != [NATIVE_ALPN]:
            raise ValueError("Invalid native protocol")
        return NATIVE_ALPN

    def verify(
        _connection: SSL.Connection,
        certificate: crypto.X509,
        _error: int,
        depth: int,
        _trusted: int,
    ) -> bool:
        # OpenSSL knows no issuer here, so its own verdict is always negative.
        # The exact access profile decides instead, and it checks the signature.
        # OpenSSL still proves that the client holds the private key.
        if depth:
            return False
        data = certificate.to_cryptography().public_bytes(Encoding.DER)
        # OpenSSL can ask more than once. Every answer is a complete check.
        found[:] = [
            verify_access_certificate(data, credential.identity.subject_id, authority)
        ]
        return True

    context.set_alpn_select_callback(select)
    context.set_verify(SSL.VERIFY_PEER | SSL.VERIFY_FAIL_IF_NO_PEER_CERT, verify)
    connection = SSL.Connection(context, None)
    connection.set_accept_state()
    return connection


class NativeTLS(TLSStream):
    """An ordinary mutual TLS stream. ``candidate`` names the client.

    The candidate is not an authorized caller yet. No HTTP header, outer TLS or
    WebSocket value takes part in it.
    """

    candidate: AccessCandidate

    @classmethod
    async def accept(cls, carrier: PairingProtocol, root: Path) -> NativeTLS:
        assert carrier.lease is not None
        found: list[AccessCandidate] = []
        connection = await carrier.responder._run(
            carrier.lease, lambda: _native_connection(root, found)
        )
        stream = cls(carrier, connection)
        # Client certificates may take 32 KiB. pyOpenSSL cannot set that limit,
        # so it covers all client bytes that TLS takes in the handshake. A valid
        # client needs far less, also with a chunk of early data right behind.
        carrier.limits.max_handshake_bytes = min(
            carrier.limits.max_handshake_bytes, carrier.received + MAX_NATIVE_HANDSHAKE
        )
        await stream._call(connection.do_handshake)
        if (
            connection.get_protocol_version() != SSL.TLS1_3_VERSION
            or connection.get_alpn_proto_negotiated() != NATIVE_ALPN
            # On the server side this list holds only certificates that the
            # client added to its own. None is allowed.
            or connection.get_peer_cert_chain()
            or len(found) != 1
        ):
            raise ValueError("Invalid native handshake")
        stream.candidate = found[0]
        carrier.begin_stream()
        return stream

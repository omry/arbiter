# Native authentication delivery status

The existing fixed-control transport uses a shared bounded TLS pump and unified
carrier byte ledger. Both WebSocket frame admission checks charge live adapter,
fragment, queued, TLS, worker-held, and outbound write-buffer bytes before
copying. Pump failure, cancellation, or disconnect closes the carrier while
running workers retain their lease, capacity slot, and byte credits until they
exit.

One deadline covers the first complete request header on every connection. The
HTTP guard reserves native capacity before an upgrade and hands the bytes that
follow the header to the carrier once, without copying the delivery. All paths
under `/api/v1/native/` and `/api/v1/enrollment/requests/` are reserved for the
native carrier. The guard accepts one strict upgrade form on them: an HTTP/1.1
`GET` with an exact native path, one valid value for each WebSocket handshake
header, no body, no extension and no subprotocol. Headers that a proxy adds are
allowed. Every other native request is refused and never reaches the ordinary
application, also when its path is written with a query string or
percent-encoding. A request whose target does not start with `/`, such as a full
URL, is refused on every path. The guard's own refusal sends at most one short
reply and does not wait for a peer that does not read or answer, with or without
outer TLS. A native request that only the ordinary HTTP parser recognizes, for
example after an ordinary request on the same connection, gets a normal 400
reply and close instead.

The carrier can also stream through the same TLS pump, for private test peers
only. Each direction stages at most `max_buffered_bytes`. When input does not
fit, the carrier stops reading, keeps the one delivery it already has and
continues in order as the consumer makes space. Frames that carry no data count
toward the control-frame limit, and many small frames are handled in short turns,
so one stream cannot hold up other connections. A successful stream ends with a
TLS close notification after all its data. Failure, cancellation or disconnect
ends the carrier without one.

When every crypto worker is busy, only a new handshake is refused. A later step
of an admitted carrier waits for a worker in arrival order, within the carrier's
deadline, so a burst of new handshakes does not end an active exchange. This also
applies to pairing and fixed control.

These internal changes add no public API route or user command.

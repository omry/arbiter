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
URL, is refused on every path. A refusal sends at most one short reply and does
not wait for a peer that does not read or answer, with or without outer TLS.

These internal changes add no public API route or user command. Streaming
transport is a later implementation cut.

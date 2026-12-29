# Native authentication delivery status

The existing fixed-control transport uses a shared bounded TLS pump and unified
carrier byte ledger. Both WebSocket frame admission checks charge live adapter,
fragment, queued, TLS, worker-held, and outbound write-buffer bytes before
copying. Pump failure, cancellation, or disconnect closes the carrier while
running workers retain their lease, capacity slot, and byte credits until they
exit. This internal change adds no public API route or user command. Streaming
transport is a later implementation cut.

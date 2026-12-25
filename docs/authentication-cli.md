# Native authentication delivery status

The existing fixed-control transport now uses a shared bounded TLS pump. Pump
failure or cancellation closes the carrier while actual workers retain their
credits and lease until they exit. This internal extraction adds no public API
route or user command. Streaming transport is a later implementation cut.

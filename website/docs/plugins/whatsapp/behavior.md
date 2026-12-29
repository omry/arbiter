# WhatsApp behavior and recovery

Use `whatsapp:receive_updates` to poll and `whatsapp:send_message` to reply
with text or uploaded media. See [configuration](configure.md) for enrollment,
private storage and credential recovery. See the [operation reference](reference.md)
for examples and permissions.

All trusted local callers share the configured account policy and its normal
cursor. Account names do not isolate callers. Only the operator can change the
account configuration or its credential binding.

## Start normal polling

Call `whatsapp:receive_updates` with a configured `account`. The first normal
call requires an explicit nonnegative signed 64-bit integer `offset`. Use zero
to request retained backlog. An omitted initial offset returns
`validation_error` with `cursor_required` before any provider request.

```json
{"account": "creator", "offset": 0}
```

The result contains `updates`, the exact provider `next_offset`, and `replay`.
`updates` is a list of projected provider envelopes. Each envelope retains the
`object`, `entry` and `changes` structure. Its value contains contacts, inbound
messages and delivered/read statuses. A message has its ID, sender, timestamp,
type, typed payload and optional quoted context. Reactions are receive-only.
Unknown additive provider fields are discarded. The inner envelope has no
`next_offset`; use the result's continuation.

After the first successful normal poll, omit `offset` to use saved continuation:

```json
{"account": "creator"}
```

The plugin sends the exact cursor with provider `limit=100` and `timeout=15`.
It never derives a cursor from a message count or timestamp. Retain integer
precision in your client, including for values above JavaScript's exact-number
range. Offsets cannot exceed `9223372036854775807`.

An explicit normal offset must equal the saved cursor. A different value returns
`conflict` with `cursor_conflict` without contacting the provider. There is no
hidden cursor reset or guaranteed initial new-traffic-only mode.

## Empty responses and failures

A provider `204` produces an empty `updates` list and retains the requested
offset, including initial zero. If the first poll uses a nonzero offset and the
response is empty, the call returns `validation_error/cursor_unverified` and saves
no cursor. Retry the same offset or start from zero. Status-only pages are valid. Status receipts do
not create replyable inbound sources.

A provider `409` returns `conflict` with `poll_replaced`. Stop competing
pollers, confirm that only one owner remains and resume from the saved cursor.
The plugin does not retry that poll inside the operation. Malformed JSON, a
malformed envelope or a different provider account fails without advancing
continuation.

One unreadable record does not block the page. An unsupported or malformed
message is returned as a placeholder with `"type": "unsupported"` and only the
ID, sender and timestamp that are valid. A malformed status uses
`"status": "unsupported"`. A malformed contact is omitted. A stored message that
the provider returns again with a different sender, timestamp or type is also
hidden this way, and its first version is kept. A message seen only as a
placeholder cannot receive a keyed reply.

If a page exceeds 4 MiB, the plugin requests the same offset with 25 entries and
then with 1. One call makes at most three requests within 90 seconds. If one
entry is still too large, the call returns `upstream_unavailable/page_too_large`
and keeps the cursor. A concurrent process that holds the account poll lock
causes `conflict/account_busy`. Polling, enrollment and
credential replacement share that lock.

Each provider request uses bounded response reads and a checked 30-second budget.
OS DNS resolution can exceed the socket timeout; this API does not promise a
hard resolver deadline. Errors use fixed safe messages and omit credentials,
raw provider bodies and signed media URLs.

## Recover with explicit replay

Every replay requires an explicit offset, including zero:

```json
{"account": "creator", "offset": 0, "replay": true}
```

Replay returns its own `next_offset` and `replay: true`. Pass that returned cursor
with `replay: true` to continue the replay. Replay records observed inbound
sources but never replaces or initializes the normal cursor.

For example, normal polling can continue from 1287 while an explicit replay
returns 200. The next normal call still starts at 1287. Provider retention limits
how far back replay can recover data.

The plugin commits inbound source identities and the normal cursor in one SQLite
transaction before returning updates. If the caller loses the response after
commit, the next normal call continues from the committed cursor. Recover the
lost batch through explicit replay from the earlier request offset. There is no
local message backlog or exactly-once inbox. Message bodies are not stored in
SQLite. Keep the earlier request offset until your caller receives the response.

## Policy and withheld media

`updates: false` denies normal polling and replay before provider I/O or cursor
mutation. Preflight uses the same account policy and inspects committed readiness
without polling or changing continuation.

When `updates: true` and `media_ingress: false`, media messages remain visible
with their identity, sender, timestamp and type. The typed media object becomes
`{"withheld": true}`. It contains no usable media ID, caption, filename, MIME
type, digest or URL. Text, contacts, receipts, reactions and quoted message
context retain their documented projected fields. Malformed media becomes an
unsupported placeholder even when ingress is denied.

Policies default to allow for omitted known fields. Removing an explicit deny
restores that default on normal configuration activation or restart. Runtime
operation arguments cannot override policy.

## Durable state and capacity

Only supported processes sharing the same private state root coordinate polling.
Do not run independent active roots for one provider account. Received messages
and replies are kept across restarts and policy changes for the account's
[`history_days`](configure.md#choose-how-long-to-keep-history).

Each poll deletes up to 5,000 expired records. The first poll after a restart
applies `history_days` to every configured account and can take longer. The
plugin measures age from the newest provider timestamp it has received, limited
to the current local time. The cutoff never moves back.

All accounts share one database of at most 256 MiB. This excludes rollback-journal
and temporary-file headroom. When it is full, a poll that must store a new message
returns `resource_exhausted/storage_exhausted` and keeps its cursor. Shorten
`history_days` for the accounts with the most history, restart the server and
poll any account. If the disk is full, free space first. Never delete history or
reset the database while retaining an active binding; follow offline recovery and
migration instructions in [configuration](configure.md).


## Reply without duplicate submission

Automation must pass the observed inbound message ID as `reply_to_message_id`
and its exact sender as `participant_id`. The plugin records sources while
polling, including explicit replay. A source that is unknown, unsupported, older
than `history_days` or from another participant returns
`validation_error/unknown_reply_source` before submission. The optional quote
context does not establish a source.

A keyed reply binds that source to the complete normalized outbound payload,
including text, URL preview, media ID, caption, filename and quote context.
Identical calls return the
retained result without submitting again. Changed payloads return
`conflict/reply_payload_conflict`; changing the key is not safe recovery.

An account send lock excludes simultaneous submissions across processes sharing
the root. A busy lock returns `conflict/reply_in_progress`; retry the same source
and payload after the current call finishes. The plugin commits a pending
reservation before starting HTTP submission. If the process dies after that
commit, the next holder of the send lock changes pending to unknown. It never
uses elapsed time or PID liveness as permission to resend.

If transport proves that no HTTP request submission began, the plugin can
remove the new reservation and return a safe-to-retry error. After possible
submission, a connection loss, malformed success or ambiguous provider failure
returns unknown and remains unknown on identical calls.

Some provider errors prove that the message was not sent: a rate limit
(`rate_limited`), a temporary refusal (`upstream_unavailable/message_refused`) and
a rejected credential (`upstream_auth_failed`). The plugin removes the reservation
for these. Repeat the identical call later, or after the operator replaces the
credential. A refusal of the content or recipient (`upstream_rejected`) is
retained and replayed as the same error. Neither a timeout
nor replaying the inbound page clears a reply reservation.

Acceptance followed by a storage failure returns `partial_failure` with known
delivery information and `retry.replay: unsafe`. Preserve that information and
do not submit again. The remaining pending record conservatively recovers to
unknown. Restart, credential replacement and policy changes preserve sources
and reply safety records. No local exactly-once delivery guarantee is made.

Omitting `reply_to_message_id` permits a proactive send without a durable source
reservation. Each call can submit again. An unknown proactive result is unsafe
to retry. Do not use proactive sends to bypass an uncertain keyed reply.

## Read receipts and typing

Read receipts require `read_receipts`. Starting typing requires both `typing`
and `read_receipts` because the provider combines those effects. Message-send
permission does not control these operations. Denied operations and explicit
typing cancellation submit nothing. Preflight checks permissions and readiness
without contacting the provider.

Each status call makes at most one provider request. A timeout or malformed
acknowledgement after possible submission has unsafe replay guidance: the
provider may already have applied the effect. The plugin never retries it
automatically and does not retain status outcomes as keyed message replies.
These operations do not change the update cursor or reply reservations.


## Media upload and artifact consumption

Upload checks the account policy, binding, declared type and known stored size
before consuming an artifact. Foreign URLs, mismatched IDs, bad nonces, expired
and already consumed capabilities return an unavailable error. Unknown types,
a declared/stored type mismatch and known oversize are rejected before
consumption or provider I/O. Preflight checks arguments, policy and readiness
without consuming or contacting the provider; it does not reserve an artifact.

The bounded reader shares the artifact store lock with HTTP consumption and
cleanup. It reads and verifies size and SHA-256 before committing the existing
one-time claim and access record. Only then does it return immutable bytes to
the plugin. A failed read or claim returns no bytes. Access-record publication
failure uses the store's existing claim rollback. Concurrent HTTP and plugin
consumers cannot both claim the same capability.

An unavailable capability requires fresh input. If access bookkeeping fails
and rollback cannot be confirmed, no bytes are returned. Treat the capability
as unavailable and obtain fresh input. Safe replay guidance means that repeating
the operation cannot duplicate a provider submission. It does not guarantee
that the same capability remains usable.

After consumption, local image validation or any provider failure requires a
fresh artifact. This includes a connection failure before provider submission.
The original capability remains consumed. Do not treat `retry.replay: unsafe`
as permission to reuse it or assume a timeout means that the provider created
nothing. The plugin submits at most one multipart request and never retries
upload automatically. A malformed or lost success response can leave an
unreported provider media object. Upload does not change polling or keyed reply
state. Artifact URLs, filenames and payloads are excluded from diagnostics.

Local image checks read only the header. They verify the format, color mode and
dimensions and never decode pixels. The provider decides whether the image data
is valid, so it can still reject a damaged image.

## Media download and deletion

Provider media expires 30 days after storage. Keep the media ID while you need
it. The provider can give the same `upstream_rejected/media_unavailable` error
for an unknown, expired, deleted or inaccessible ID. This error proves neither
ownership nor deletion. Request a fresh copy from the sender or upload again
when appropriate. The provider also uses this response for a rejected credential.
Run `config check --live` to tell them apart. Back off on `rate_limited`.

Metadata omits the provider URL. Its SHA-256 is hexadecimal. Incoming messages
encode the same digest in Base64. Decode both before comparing them.
Each download fetches fresh metadata and uses the signed URL only for that
request. The plugin accepts only the matching media path on
`lookaside.fbsbx.com` over HTTPS on port 443 and refuses redirects.

Metadata and content share a checked 30-second budget. Downloads use the same
MIME and byte limits as uploads, subject to the server artifact cap. The plugin
verifies the exact length and digest before creating an artifact. A mismatch
or exhausted storage returns no descriptor. Each successful download creates
a separate one-time capability with its own idle expiry.

Deletion affects the provider object. It cannot retract a delivered message or
revoke an existing Arbiter artifact. The plugin never retries a delete. If the
connection fails after submission or the acknowledgement is ambiguous, treat
the outcome as unknown and respect `retry.replay: unsafe`.

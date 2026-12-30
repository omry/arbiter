---
title: Behavior
---

WhatsApp operations are policy-gated before Arbiter contacts WhatsApp. The caller
selects a configured account and supplies a message or media ID. Arbiter supplies
the token, checks policy, and records received messages and replies.

## Receiving messages

The first call for an account needs an `offset`. Use `0` to start with the recent
messages that WhatsApp still keeps:

```bash
arbiter op run whatsapp:receive_updates --args '{"account": "bot", "offset": 0}'
```

After that, omit `offset`. Arbiter continues where the last call stopped:

```bash
arbiter op run whatsapp:receive_updates --args '{"account": "bot"}'
```

The `result` object contains `updates`, `next_offset`, and `replay`. Messages are in
`updates[].entry[].changes[].value`. An abbreviated `value`:

```json
{
  "contacts": [{"wa_id": "user:50972923564215", "profile": {"name": "Alice"}}],
  "messages": [{
    "id": "wamid.inbound-1",
    "from": "user:50972923564215",
    "timestamp": "1798515999",
    "type": "text",
    "text": {"body": "Can you check the build?"}
  }],
  "statuses": []
}
```

Keep a message's `id` and `from` values to reply to it. `statuses` reports when sent
messages were delivered or read. A call waits up to 15 seconds for new updates and
returns an empty list if there are none.

All callers share one position per account. If two callers receive messages from the
same account, each message goes to only one of them. An `offset` that differs from
the saved position returns `cursor_conflict`. If the first call uses an offset other
than `0` and finds nothing, it returns `cursor_unverified` and saves no position.

If another program receives updates for the same agent, WhatsApp stops one of them
and Arbiter returns `poll_replaced`. Use each agent with only one Arbiter server.

Arbiter cannot notify an agent about new messages yet. Until it can, use a script that
starts the agent when a message arrives. See [T3 Code](./integration/t3-code) or
[Vanilla Agents](./integration/vanilla-agents).

### Reading messages again

Arbiter saves its position before it returns messages. If a response is lost, read
the messages again with `replay`:

```bash
arbiter op run whatsapp:receive_updates --args '{
  "account": "bot", "offset": 0, "replay": true
}'
```

Replay always needs an `offset`. To continue, pass the returned `next_offset` with
`replay` again. Replay does not change the normal position. WhatsApp keeps updates
for 30 days. Arbiter does not store message text.

### Messages Arbiter cannot read

One unreadable message does not block the others. It is returned with
`"type": "unsupported"` and only the details that are valid. A message that WhatsApp
later returns with a different sender, time, or type is also shown this way. You
cannot send a protected reply to a message that Arbiter has seen only as unsupported.

If a response is too large, Arbiter asks for fewer messages at a time. One call makes
at most three requests in 90 seconds. A single message that is still too large returns
`page_too_large`.

## Sending messages

Send text to the agent's creator. Use the exact `from` value of a received message as
`participant_id`:

```bash
arbiter op run whatsapp:send_message --args '{
  "account": "bot",
  "participant_id": "user:50972923564215",
  "message": {"type": "text", "text": {"body": "The build passed."}}
}'
```

To send media, [upload it](#uploading-media) first and use the returned ID:

```bash
arbiter op run whatsapp:send_message --args '{
  "account": "bot",
  "participant_id": "user:50972923564215",
  "message": {
    "type": "document",
    "document": {"id": "<media id>", "filename": "report.pdf", "caption": "Report"}
  }
}'
```

See the [message types](./reference#message-types) for the fields of each type. To
show the message as a quote reply in WhatsApp, add
`"context": {"message_id": "<message id>"}` to `message`.

The result reports `delivery: accepted` when WhatsApp accepts the message. This does
not mean that it was delivered or read.

## Safe Retries

Sending a message is not reversible, so automated replies need protection against
sending twice. Provide `reply_to_message_id` with the ID of the received message:

```bash
arbiter op run whatsapp:send_message --args '{
  "account": "bot",
  "participant_id": "user:50972923564215",
  "message": {"type": "text", "text": {"body": "On it!"}},
  "reply_to_message_id": "wamid.inbound-1"
}'
```

Arbiter sends at most one reply for each received message. Repeating the same call
returns the first result with `idempotency_replayed: true` and sends nothing. A
different reply to the same message returns `reply_payload_conflict`. This also holds
after a restart or a token replacement.

| Result | Meaning | What to do |
| --- | --- | --- |
| `delivery: accepted` | WhatsApp accepted the reply. | Nothing. |
| `delivery: unknown` | The connection failed after sending started. The reply may have been sent. | Check the chat. Arbiter never sends it again. |
| `rate_limited`, `credential_rejected`, or a temporary `message_refused` | WhatsApp confirmed that it did not send the reply. | Repeat the same call later, or after the operator replaces the token. |
| Permanent `message_refused` | WhatsApp rejected the content or recipient. | Repeating the call returns the same error. |
| `reply_in_progress` | Another reply from this account is being sent. | Try again shortly. |
| `partial_failure` | The reply was sent, but Arbiter could not record it. | Do not send it again. |
| `unknown_reply_source` | Arbiter cannot protect a reply to this message. | See [message history](#message-history). |

Without `reply_to_message_id`, each call can send another message. Do not use this to
retry a reply whose result is unknown.

## Message history

Arbiter remembers which messages it received and how it replied for the account's
[`history_days`](./configure#account-fields). It deletes older records automatically,
so an account can run without a message limit.

You can still read an older message while WhatsApp keeps it. A protected reply to it
returns `unknown_reply_source`, because Arbiter no longer knows whether it was already
answered. The same error applies to a message that Arbiter never received or that came
from a different sender. This protection relies on WhatsApp keeping each message's
time unchanged.

A new `history_days` value takes effect after a restart, with the first
`whatsapp:receive_updates` call for any account. A shorter time deletes more records.
A longer time does not restore deleted records.

All accounts share up to 256 MiB of storage. When it is full, receiving stops with
`storage_exhausted` and nothing is lost. Shorten `history_days` for the busiest
accounts, restart the server, and receive messages again.

## Read receipts and typing

```bash
arbiter op run whatsapp:mark_read --args '{
  "account": "bot", "message_id": "wamid.inbound-1"
}'

arbiter op run whatsapp:typing --args '{
  "account": "bot", "message_id": "wamid.inbound-1", "active": true
}'
```

WhatsApp also marks the message as read when typing starts, so `whatsapp:typing` needs
both `typing` and `read_receipts` in the policy. The indicator ends by itself.
`"active": false` returns `typing_reset_unsupported`.

## Uploading media

Upload uses a file that is already an Arbiter artifact, such as an email attachment
from `imap:get_attachment`. Copy `id` and `url` from the artifact:

```bash
arbiter op run whatsapp:upload_media --args '{
  "account": "bot",
  "content": {"id": "<artifact id>", "url": "<artifact url>"},
  "media_type": "application/pdf"
}'
```

The result contains the `media_id` to send. `media_type` must match the artifact. See
the [supported types and sizes](./reference#media-types-and-sizes).

An artifact can be used once. Get a new one if the upload fails after Arbiter has read
it. Arbiter checks only the header of an image, so WhatsApp can still reject a damaged
file.

## Downloading and deleting media

A received media message contains a media `id`. Inspect or download it:

```bash
arbiter op run whatsapp:get_media --args '{"account": "bot", "media_id": "<media id>"}'

arbiter op run whatsapp:download_media --args '{"account": "bot", "media_id": "<media id>"}'
```

Download checks the size and digest, then returns a one-time artifact. Its
`result.artifact.url` is the address of the file. Save the file, or pass it to a
program without keeping a copy:

```bash
arbiter artifact save "<artifact url>" photo.jpg

arbiter artifact with-temp "<artifact url>" -- your-program {}
```

The URL works once. Treat it as a secret. WhatsApp keeps media for 30 days.

When the policy denies `media_ingress`, messages still arrive, but their media shows
`{"withheld": true}`.

```bash
arbiter op run whatsapp:delete_media --args '{"account": "bot", "media_id": "<media id>"}'
```

Deleting removes the file from WhatsApp's media storage. It does not remove a message
that was already sent.

`media_unavailable` means that the media is unknown, expired, deleted, or belongs to
another agent. WhatsApp reports a rejected token in the same way. The operator can run
`arbiter-server config check --live` to tell them apart.

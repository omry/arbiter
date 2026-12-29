# WhatsApp operations

Use `whatsapp:receive_updates` to obtain message IDs, participant IDs and
media references. Use the operations below to respond or manage media.
See [configuration](configure.md) for enrollment and
[behavior and recovery](behavior.md) for cursor and reply safety.

## Receive updates

Call `whatsapp:receive_updates` with a configured account and an initial
integer offset. Polling and replay both require `updates`.

```json
{"account":"creator","offset":0}
```

An empty first poll returns `{"updates":[],"next_offset":0,"replay":false}`.
For subsequent normal polls, omit `offset`. To reread retained messages
without moving normal continuation, pass both `"replay":true` and the exact
offset to revisit. See [polling and replay](behavior.md) for the update
structure, withheld fields and recovery after a lost response.

## Send a text message

Call `whatsapp:send_message` with these arguments:

```json
{
  "account": "creator",
  "participant_id": "user:creator-id-from-updates",
  "message": {
    "type": "text",
    "text": {"body": "Hello", "preview_url": false}
  },
  "reply_to_message_id": "inbound-message-id-from-updates"
}
```

Use the exact inbound sender as `participant_id`. It must have the opaque
`user:<id>` form, contain no controls and fit in 256 UTF-8 bytes. Do not convert
it to a phone number. The provider restricts the recipient to the agent creator.

Text has a nonempty `body` of at most 4096 Unicode code points and an optional
boolean `preview_url`, which defaults to false. Unknown fields and unsupported
message types fail before submission.

An optional `message.context` object contains only `message_id`, the provider
message to quote. This quote is separate from `reply_to_message_id`, which is
the local duplicate-send protection key. Quote/source IDs must be nonempty,
contain no controls and fit in 512 UTF-8 bytes.

The result contains `delivery`, `provider_message_id`, and
`idempotency_replayed`. Delivery is `accepted` with a provider message ID, or
`unknown` with a null ID. Acceptance reports provider submission, not a delivery
or read receipt. Never resend an unknown outcome through a different source
key or an unkeyed call. `idempotency_replayed: true` means the plugin returned
a retained outcome without another provider submission.

`send_messages: false` denies the operation, including preflight, before any
reservation or provider I/O. This text operation does not require media or read
permissions. All trusted local callers share the same policy and reply state.

## Send uploaded media

Call `whatsapp:send_message` with the ID from `whatsapp:upload_media`.
Both `send_messages` and `media_egress` must allow the send. Use exactly one
payload with the same name as `type`.

```json
{
  "account": "creator",
  "participant_id": "user:creator-id-from-updates",
  "message": {
    "type": "document",
    "document": {"id": "provider-media-id", "filename": "report.pdf", "caption": "Report"}
  },
  "reply_to_message_id": "inbound-message-id-from-updates"
}
```

| Type | Required field | Optional fields |
| --- | --- | --- |
| `image`, `video` | `id` | `caption` |
| `document` | `id` | `caption`, `filename` |
| `audio`, `sticker` | `id` | None |

Captions fit in 1024 Unicode code points. A filename must contain 1–255
code points. Use a plain name without control characters, slashes, backslashes
or colons. The names `.` and `..` are invalid. Reactions are receive-only.
The same quote, reply key, delivery result and replay rules apply as for text.

## Read receipts and typing

Call `whatsapp:mark_read` with `{"account":"creator","message_id":"wamid.inbound"}`
to mark a provider message read. It requires `read_receipts`, independently of
`send_messages` and `typing`.

Call `whatsapp:typing` with
`{"account":"creator","message_id":"wamid.inbound","active":true}` to start
the typing indicator. The provider also marks that message read, so both
`typing` and `read_receipts` must allow the request. It does not require
`send_messages`. Either operation returns `{"status":"accepted"}` only after
the provider confirms success. The message ID must be nonempty, contain no
control characters and fit in 512 UTF-8 bytes.

`active: false` cannot cancel an indicator. With an authorized, ready account,
it returns `upstream_rejected/typing_reset_unsupported` without submitting a
request. The indicator expires through the provider's reply or timeout behavior.
See [status recovery](behavior.md#read-receipts-and-typing).


## Upload an existing artifact

Call `whatsapp:upload_media` with an artifact ID and its complete URL from the
same Arbiter server. Artifacts from another plugin, such as IMAP, are accepted
when you hold their current one-time capability.

```json
{
  "account": "creator",
  "content": {"id": "artifact-id", "url": "https://127.0.0.1:8075/api/v1/artifacts/artifact-id?nonce=capability"},
  "media_type": "application/pdf"
}
```

Copy both fields from the artifact descriptor. Do not construct a URL or pass a
host file path. This operation does not fetch arbitrary URLs or upload files
from your client. It requires `media_egress`, independently
of `send_messages`. A successful result is `{"media_id":"provider-media-id"}`.
Use the returned ID in a separate send operation.

The declared `media_type` must match the stored artifact content type exactly.
Supported types and decimal byte ceilings are:

| Types | Maximum bytes |
| --- | ---: |
| `image/jpeg`, `image/png` | 5,000,000 |
| `image/webp` (static or animated sticker) | 500,000 |
| `video/mp4`, `video/3gpp` | 16,000,000 |
| `audio/aac`, `audio/mp4`, `audio/mpeg`, `audio/amr`, `audio/ogg`, `audio/opus` | 16,000,000 |
| `application/pdf`, `text/plain`, legacy Word/Excel/PowerPoint MIME types and their OpenXML MIME types | 16,000,000 |
| `application/octet-stream` | 16,000,000 |

The server's configured artifact byte cap also applies. JPEG/PNG images must
use RGB/RGBA with 8-bit components and at most 25 megapixels. WebP dimensions
cannot exceed 4096 by 4096. Pillow reads only the image header;
the provider still decides codec suitability. The plugin adds no transcoder.
See [consumption and retry guidance](behavior.md#media-upload-and-artifact-consumption).

## Inspect, download or delete media

Each operation takes the same two arguments. Use a provider ID from an inbound
message or an upload. Media IDs contain 1–256 ASCII letters, digits, hyphens
or underscores.

```json
{"account": "creator", "media_id": "provider-media-id"}
```

| Operation | Required permissions | Result |
| --- | --- | --- |
| `whatsapp:get_media` | `media_ingress` | `media_id`, `media_type` (MIME), `size` in bytes and `sha256` in hexadecimal |
| `whatsapp:download_media` | `media_ingress`, `media_download` | `artifact` containing a one-time Arbiter artifact descriptor |
| `whatsapp:delete_media` | `media_delete` | `{"status":"deleted"}` after provider confirmation |

The descriptor includes `id`, `url`, `content_type`, `size`, `sha256`, `created_at`,
`expires_after_idle_seconds`, `one_time: true` and `filename: null`. Treat the
complete Arbiter URL as a secret. Use it once to read the bytes or supply the
ID and URL to an upload. See [media recovery](behavior.md#media-download-and-deletion).

For stored Opus audio, the provider may report `audio/ogg; codecs=opus` in
metadata. `get_media` returns this MIME as `audio/ogg`, and `download_media`
uses `audio/ogg` as the artifact content type. The 16,000,000-byte media limit
and configured server artifact cap apply. This metadata normalization does not
add the parameter form to `upload_media`'s `media_type` allowlist.

## Interpreting errors

Inspect `error.code`, `error.domain_code` and the retry guidance. A temporary
problem can still make replay unsafe. Preserve a returned delivery outcome
even if a later step failed.

| Code | What to check |
| --- | --- |
| `validation_error` | Check the account, input schema, cursor, observed source or artifact capability. |
| `policy_denied` | Review the [account policy](index.md#operations-and-policy) with the operator. |
| `conflict` | Check the competing poller, cursor or stored reply. For `account_busy`, retry after the other call finishes. Keep the original reply key and payload. |
| `upstream_auth_failed` | Have the operator check the credential and account binding. |
| `upstream_rejected` | Inspect the bounded reason, such as unsupported typing reset or unavailable media. |
| `rate_limited`, `upstream_timeout`, `upstream_unavailable` | Back off. Retry only when replay is safe. |
| `upstream_protocol_error` | Stop using the invalid response. Check provider compatibility before continuing. |
| `resource_exhausted`, `plugin_error` | Check private storage, permissions, binding consistency and capacity. Preserve all state. |
| `partial_failure` | Preserve the known effect and follow [reply recovery](behavior.md#reply-without-duplicate-submission). |

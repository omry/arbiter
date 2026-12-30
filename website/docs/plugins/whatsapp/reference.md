---
title: Reference
---

## Config Schemas

Hydra composes WhatsApp account and policy config from these schemas, including values
supplied through command-line overrides. Arbiter then checks the types shown here and
does not convert values. For example, `"true"` is not accepted for `true`.

WhatsApp account config is registered as `arbiter/account/whatsapp/schema`:

```python
@dataclass
class WhatsAppAccount:
    credential: str = "whatsapp/default"
    policy: str = "default"
    history_days: int = 30
```

WhatsApp policy config is registered as `arbiter/policy/whatsapp/schema`:

```python
@dataclass
class WhatsAppPolicyConfig:
    updates: bool = True
    send_messages: bool = True
    read_receipts: bool = True
    typing: bool = True
    media_ingress: bool = True
    media_download: bool = True
    media_egress: bool = True
    media_delete: bool = True
```

## Message Types

`whatsapp:send_message` needs exactly one payload with the same name as `type`.

| `type` | Required | Optional |
| --- | --- | --- |
| `text` | `body`, up to 4096 characters | `preview_url` |
| `image`, `video` | `id` | `caption`, up to 1024 characters |
| `document` | `id` | `caption`, `filename` up to 255 characters |
| `audio`, `sticker` | `id` | None |

Reactions can be received but not sent.

## Media Types and Sizes

The server's artifact size limit also applies.

| Types | Maximum bytes |
| --- | ---: |
| `image/jpeg`, `image/png` | 5,000,000 |
| `image/webp` stickers | 500,000 |
| `video/mp4`, `video/3gpp` | 16,000,000 |
| `audio/aac`, `audio/mp4`, `audio/mpeg`, `audio/amr`, `audio/ogg`, `audio/opus` | 16,000,000 |
| `application/pdf`, `text/plain`, Word, Excel, and PowerPoint types | 16,000,000 |
| `application/octet-stream` | 16,000,000 |

JPEG and PNG images must be RGB or RGBA with 8 bits per channel and at most 25
megapixels. Stickers can be at most 4096 by 4096 pixels. Animated stickers can be sent
but are shown as unsupported when received.

`whatsapp:get_media` returns `sha256` in hexadecimal. Received messages contain the
same digest in Base64.

## Enforcement

The WhatsApp policy gates each operation. All listed fields must be `true`:

| Operation | Policy fields |
| --- | --- |
| `whatsapp:receive_updates` | `updates` |
| `whatsapp:send_message` | `send_messages`, and `media_egress` for media |
| `whatsapp:mark_read` | `read_receipts` |
| `whatsapp:typing` | `typing`, `read_receipts` |
| `whatsapp:get_media` | `media_ingress` |
| `whatsapp:download_media` | `media_ingress`, `media_download` |
| `whatsapp:upload_media` | `media_egress` |
| `whatsapp:delete_media` | `media_delete` |

The server also enforces:

- account existence and completed enrollment
- at most one protected reply for each received message
- no protected reply to a message older than `history_days`
- no agent access to enrollment, tokens, or policy
- one-time use of artifacts
- media downloads only from WhatsApp, with size and digest checks

WhatsApp allows 12 sends and 15 update calls per minute. Arbiter reports
`rate_limited` when WhatsApp refuses a call and does not retry it.

## Config Checks

| Command | What it checks | Contacts WhatsApp? |
| --- | --- | --- |
| `arbiter-server config check` | Static WhatsApp account and policy validity. | No |
| `arbiter-server config check --live` | Static checks plus configured account readiness. | Yes |

Static WhatsApp checks:

| Check | Failure |
| --- | --- |
| `credential` has the form `whatsapp/<name>` and is not shared between accounts | `credential must have the form whatsapp/<name>` or `another account uses this credential` |
| `policy` names a configured policy | `policy must name a configured policy` |
| `history_days` is a whole number from 1 to 3650 | `history_days must be a whole number from 1 to 3650` |
| policy fields are known and are `true` or `false` | `<field> must be true or false` or `unknown setting` |

The check reports all errors at once. It names the setting but not its value.

Live WhatsApp checks:

| Check | Notes |
| --- | --- |
| Enrollment | Verifies that the account is enrolled and its private data is intact. |
| Updates | Reads updates once with the stored token, even if the policy denies `updates` to agents. |
| Identity | Verifies that returned updates belong to the enrolled agent. |

The live check is read-only. It does not send messages, change the receiving position,
or delete history. It reports a busy account while a
`whatsapp:receive_updates` call is running.

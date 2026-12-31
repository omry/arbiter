---
title: WhatsApp
---

[![PyPI](https://img.shields.io/pypi/v/arbiter-whatsapp.svg?label=arbiter-whatsapp)](https://pypi.org/project/arbiter-whatsapp/) [![Python](https://img.shields.io/pypi/pyversions/arbiter-whatsapp.svg?label=python)](https://pypi.org/project/arbiter-whatsapp/)

:::warning[Existing agents only]
The plugin needs a WhatsApp agent that already exists, because
[WhatsApp no longer supports adding new ones](https://faq.whatsapp.com/1050934623978152).
:::

WhatsApp lets Arbiter exchange messages and media with the creator of a WhatsApp
agent. Operators own the API token, account enrollment, policy, and message
history. Agents can discover and use the allowed operations, but they do not
provide WhatsApp credentials. An agent can message only its creator, not other
numbers or groups.

The plugin needs a WhatsApp agent that already exists, because
[WhatsApp no longer supports adding new ones](https://faq.whatsapp.com/1050934623978152).

## Operations

| Operation | Use |
| --- | --- |
| [`whatsapp:receive_updates`](./behavior#receiving-messages) | Receive new messages and receipts, or read recent history again. |
| [`whatsapp:send_message`](./behavior#sending-messages) | Send text or uploaded media, or reply to a received message. |
| [`whatsapp:mark_read`](./behavior#read-receipts-and-typing) | Mark a message as read. |
| [`whatsapp:typing`](./behavior#read-receipts-and-typing) | Show the typing indicator and mark the message as read. |
| [`whatsapp:upload_media`](./behavior#uploading-media) | Upload an Arbiter artifact so that it can be sent. |
| [`whatsapp:get_media`](./behavior#downloading-and-deleting-media) | Inspect the type, size, and digest of a media file. |
| [`whatsapp:download_media`](./behavior#downloading-and-deleting-media) | Save a media file as a one-time Arbiter artifact. |
| [`whatsapp:delete_media`](./behavior#downloading-and-deleting-media) | Delete a media file from WhatsApp. |

## Use

Inspect the plugin and an operation:

```bash
arbiter plugins whatsapp
arbiter op desc whatsapp:send_message
```

Inspect an account before using it:

```bash
arbiter plugins whatsapp account bot
```

Receive messages. The first call needs a starting offset:

```bash
arbiter op run whatsapp:receive_updates --args '{
  "account": "bot",
  "offset": 0
}'
```

To start an agent when a message arrives, see [Connect an agent](./integration).

Reply to a message, using its `id` and `from` values:

```bash
arbiter op run whatsapp:send_message --args '{
  "account": "bot",
  "participant_id": "user:50972923564215",
  "message": {"type": "text", "text": {"body": "On it!"}},
  "reply_to_message_id": "wamid.inbound-1"
}'
```

## More

- [Configure](./configure): account and policy setup, enrollment, and credentials.
- [Connect an agent](./integration): let T3 Code, Codex or another agent answer.
- [Behavior](./behavior): receiving, replies, safe retries, history, and media.
- [Reference](./reference): schemas, media limits, enforcement, and config checks.

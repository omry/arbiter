---
title: SMTP
---

[![PyPI](https://img.shields.io/pypi/v/arbiter-smtp.svg?label=arbiter-smtp)](https://pypi.org/project/arbiter-smtp/) [![Python](https://img.shields.io/pypi/pyversions/arbiter-smtp.svg?label=python)](https://pypi.org/project/arbiter-smtp/) [![Downloads](https://pepy.tech/badge/arbiter-smtp/month)](https://pepy.tech/project/arbiter-smtp)

SMTP lets Arbiter send email through configured SMTP accounts. Operators own
the SMTP host, credentials, sender identity, recipient policy, rate limits,
safe retry behavior, and optional Sent-copy integration. Agents can discover
the available operations. SMTP credentials and transport settings stay on the server.

## Operations

| Operation | Use |
| --- | --- |
| `smtp:preview_email` | Inspect a new message, policy decisions and planned effects. |
| `smtp:send_email` | Send one email message from a configured account. |
| `smtp:preview_reply` | Read the original and inspect a threaded reply. |
| `smtp:reply_email` | Submit the reply and report Sent and Answered outcomes. |
| `smtp:save_email_draft` | Append a previewed new message to Drafts. |
| `smtp:save_reply_draft` | Append a previewed threaded reply to Drafts. |

Reply and draft operations appear when the matching IMAP plugin supports
composition. Use the same account name in both plugins. See the
[preview and draft workflow](./behavior#preview-and-choose-an-action).

## Use

Inspect the plugin and the send operation:

```bash
arbiter plugins smtp
arbiter op list smtp
arbiter op desc smtp:preview_reply
arbiter op desc smtp:send_email
```

Inspect an account before using it:

```bash
arbiter plugins smtp account bot
```

Send a message:

```bash
arbiter op run smtp:send_email --args '{
  "account": "bot",
  "to": ["ops@example.com"],
  "subject": "Status",
  "text_body": "The job completed."
}'
```

## More

- [Configure](./configure): account and policy setup.
- [Behavior](./behavior): sent copies, safe retries, and policy effects.
- [Reference](./reference): schemas and detailed enforcement notes.

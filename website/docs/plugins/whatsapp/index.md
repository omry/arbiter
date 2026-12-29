---
title: WhatsApp
---

The optional `arbiter-whatsapp` plugin connects an eligible WhatsApp Agent
Platform account to its creator chat. It cannot message arbitrary phone
numbers or groups. The operator enrolls the account locally. Agents use the
configured account name and the operations its policy allows.

## Install and verify

For this development build, install the matching local distributions in a
dedicated Python 3.11–3.15 environment. From the repository root, run

```sh
python -m pip install ./server ./plugins/whatsapp
python -m pip check
arbiter-server version --json
```

The version report must include `whatsapp` in `plugins`. The plugin requires
`arbiter-server>=0.9.4.dev6,<0.10.0` and `Pillow>=12,<14`. Server
`0.9.4.dev5` lacks the one-time artifact reader. The matching
`arbiter-suite` build includes the plugin and the client. Installation
alone does not activate an account. These instructions describe the
development build and do not imply a package release or live account approval.

## Set up a creator chat

1. [Configure the account and policy](configure.md), then complete the
   creator challenge in the operator terminal.
2. Start the server with the same configuration and private storage root.
   Restrict access to [trusted local callers](../../operate/security.md).
3. From a configured Arbiter client, inspect the catalog before polling.

```sh
arbiter plugins whatsapp
arbiter op desc whatsapp:receive_updates
arbiter op desc whatsapp:send_message
```

## Operations and policy

All listed permissions must be enabled for the row. An omitted policy field
defaults to `true`. The account and its history are shared by all callers.

| Operation | Required policy fields | Effect |
| --- | --- | --- |
| `whatsapp:receive_updates` | `updates` | Poll or replay. Disabling `media_ingress` withholds the media details. |
| `whatsapp:send_message` | `send_messages`, also `media_egress` for media | Send text or an uploaded media ID to the creator. |
| `whatsapp:mark_read` | `read_receipts` | Mark a message as read. |
| `whatsapp:typing` | `typing`, `read_receipts` | Show typing and mark the message as read. |
| `whatsapp:get_media` | `media_ingress` | Read metadata without exposing the provider URL. |
| `whatsapp:download_media` | `media_ingress`, `media_download` | Create a verified, one-time Arbiter artifact. |
| `whatsapp:upload_media` | `media_egress` | Consume an artifact and return a provider media ID. |
| `whatsapp:delete_media` | `media_delete` | Request deletion of the provider object. |

For automation, retain the inbound message ID and sender before replying.
See [polling, reply safety and recovery](behavior.md) and the
[operation reference](reference.md) for examples, limits and failure handling.

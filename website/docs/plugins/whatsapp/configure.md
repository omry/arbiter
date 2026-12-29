---
title: Configure
---

A WhatsApp account describes which WhatsApp agent Arbiter uses and how long it
keeps message history. The matching policy decides which operations are allowed.

The plugin needs `arbiter-server` 0.9.4.dev6 or newer and a WhatsApp account that
can create agents. Create the agent in WhatsApp first and copy its API key.
Arbiter calls this key the token.

If the server has no configuration yet, [create it first](../../get-started/quickstart).
Then bootstrap an account and starter policy:

```bash
arbiter-server bootstrap --plugin whatsapp --account bot
```

For a container deployment, bootstrap the account in the
[staged deployment](../../operate/deployment/1-docker-prepare#configure-the-deployment)
instead.

The generated policy allows **every WhatsApp operation**. You can try the account
first, then turn off what agents should not do. All callers of the Arbiter server
share the account, its policy, and its message history.

The account file contains deployment-owned settings:

```yaml title="arbiter/account/whatsapp/bot.yaml"
credential: whatsapp/bot
policy: bot_policy
history_days: 30
```

Unlike SMTP and IMAP, the account file and environment variables never contain the
API token. Arbiter stores the token privately when you
[enroll the account](#enroll-the-account).

The policy file contains the operation guardrails:

```yaml title="arbiter/policy/whatsapp/bot_policy.yaml"
updates: true
send_messages: true
read_receipts: true
typing: true
media_ingress: true
media_download: true
media_egress: true
media_delete: true
```

## Account Fields

- `credential` names the stored token. It is not the token or a file path. Use
  `whatsapp/` followed by letters, digits, `_`, or `-`. Each account needs its own.
- `policy` selects the policy for this account.
- `history_days` sets how many days of received messages and replies Arbiter
  remembers. The default is 30, the time WhatsApp keeps updates. Use 1 to 3650.
  See [message history](./behavior#message-history).

Agents do not provide or override these fields.

## Policy Fields

Each field is `true` or `false`. An omitted field is `true`.

- `updates`: receive messages and read history again.
- `send_messages`: send messages.
- `read_receipts`: mark messages as read. Typing also needs it.
- `typing`: show the typing indicator.
- `media_ingress`: show details of received media. When `false`, messages still
  arrive but their media is withheld.
- `media_download`: download media. This also needs `media_ingress`.
- `media_egress`: upload media. Sending media needs this and `send_messages`.
- `media_delete`: delete media from WhatsApp.

Restart the server after you change an active account or policy.

## Enroll the account

Enrollment activates the account, stores the token, and proves that you control the
agent's chat. Run it in a terminal:

```bash
arbiter-server config activate --plugin whatsapp --account bot --enroll
```

1. Paste the API key at the hidden prompt. You will not see it.
2. Wait while Arbiter reads the existing updates. This can take up to 25 minutes
   for a long history.
3. Arbiter shows a line like `Arbiter enrollment <code>`. Send that whole line as a
   WhatsApp message to your agent within 3 minutes. Use the WhatsApp account that
   created the agent.

In a container deployment, use the control script for this and all later `config`
commands on this page. Replace `arbiter-server` with `./appctl` and write options as
`--name=value`. The script uses the server's configuration and private data directory:

```bash
./appctl config activate --plugin=whatsapp --account=bot --enroll
```

To read the token from a protected file, add `--token-stdin` and redirect the file
to standard input. The code still appears only in your terminal.

If enrollment fails or you cancel it, your configuration stays and the account
remains unenrolled. Run the command again for a new code. If the account is already
enrolled, the command changes nothing.

Check that the account is ready, then restart the server:

```bash
arbiter-server config check --live
```

Do not restart the server while an active account is not enrolled. The startup check
can then fail and stop the server, including its other accounts. If you cannot finish
enrollment, deactivate the account first:

```bash
arbiter-server config deactivate --plugin whatsapp --account bot
```

## Replace the token

```bash
arbiter-server config activate --plugin whatsapp --account bot --replace-credential
```

Arbiter accepts the new token only if it belongs to the same WhatsApp agent. If the
check fails, the old token stays in place. History and replies are kept.

A chat with no recent updates cannot prove which agent the token belongs to. Add
`--forward-verify` in that case. Arbiter then asks you to send one new message.
Send it immediately, because Arbiter waits less than a minute.

## Remove the token

```bash
arbiter-server config activate --plugin whatsapp --account bot --unenroll
```

Agents can no longer use the account. Its configuration, history, and replies are
kept. You can enroll it again later with the same WhatsApp agent. If the token may
be exposed, also regenerate it in WhatsApp.

## When a command fails

The message names the reason in parentheses.

- `account_busy`: the running server or another command is using the account. Stop
  the server or pause polling, then try again.
- `credential_rejected`: WhatsApp did not accept the token.
- `replacement_identity_mismatch`: the token belongs to a different agent.
- `replacement_identity_unproved`: the chat has no recent updates. Use
  `--forward-verify`.
- `replacement_verification_inconclusive`: no new message arrived in time.
- `no_operator_terminal`: run the command in a terminal.
- `recovery_required`: the private data is missing, damaged, or from an older
  development build. Restore it from a backup or see the next section.

## Move or back up an account

Arbiter keeps tokens, polling positions, history, and replies together in the
WhatsApp directory under `arbiter.storage.plugin_data_dir`. Use a local disk, not a
network share, and run only one server for each WhatsApp agent.

To move it, stop the server, copy the whole directory, and keep its owner-only
permissions. Check the account at the new location before you delete the old copy.
Never copy only the token or delete only the database. An old backup can lack recent
replies, so Arbiter could send them again.

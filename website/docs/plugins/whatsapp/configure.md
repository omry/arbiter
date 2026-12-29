---
sidebar_position: 2
---

# Configure a WhatsApp account

[Install and verify the plugin](index.md) first. Replace `CONFIG` with the
same private configuration directory in every command. Use a supported
local filesystem and an operator account that owns the configuration and state.

## Prepare the account

Use a provider account eligible for the WhatsApp Agent Platform. Follow the
provider's registration instructions and obtain its API token. Keep the token
private. Each deployment and private state root must have one owner for each
provider agent. Do not run another root or external poller for the same agent.

For a new deployment, create the server configuration once. For an existing
deployment, start with the plugin bootstrap command.

```sh
arbiter-server --config-dir CONFIG bootstrap --server
arbiter-server --config-dir CONFIG bootstrap --plugin whatsapp --account creator
arbiter-server --config-dir CONFIG env bootstrap
```

Edit the generated account and policy files. The account contains an opaque
reference such as `credential: whatsapp/creator` and `policy: creator_policy`.
The reference is not a token or a file path. Names contain only ASCII letters,
digits, underscores and dashes. Never place the token in YAML, shell arguments,
environment variables or diagnostic output. Existing configuration edits survive
ordinary activation and an interrupted enrollment attempt.

All eight policy fields default to `true`: `updates`, `send_messages`,
`read_receipts`, `typing`, `media_ingress`, `media_download`, `media_egress` and
`media_delete`. Values must be actual booleans. Quoted strings and integers are
invalid. Policies apply per WhatsApp account and are shared by all callers that
can reach the trusted local Arbiter server. Account names do not isolate callers.
Deleting an explicit policy field restores its allow default on the next normal
activation/restart. Only the local operator can edit these settings.

The generated files are `CONFIG/arbiter/account/whatsapp/creator.yaml` and
`CONFIG/arbiter/policy/whatsapp/creator_policy.yaml`. Keep their package and
defaults headers. For a text-only workflow, set these fields in the policy file
and review the [full permission table](index.md#operations-and-policy).

```yaml
updates: true
send_messages: true
read_receipts: false
typing: false
media_ingress: false
media_download: false
media_egress: false
media_delete: false
```

Disabling sends alone still permits uploads. Disabling downloads alone leaves
metadata visible. Deletion is independent of both. Restart the server after
editing an active policy and inspect the composed configuration.

## Choose how long to keep history

The account setting `history_days` controls how long the plugin remembers
received messages and the replies sent to them. The default is 30, the
provider's documented retention for updates. Use an integer from 1 to 3650.

```yaml
credential: whatsapp/creator
policy: creator_policy
history_days: 30
```

The plugin deletes older records automatically, so an account has no lifetime
message limit. You can still read a message older than the window, but a keyed
reply to it is refused. This prevents duplicate replies after its record is gone.
The protection relies on the provider keeping each message's timestamp unchanged.

A change takes effect after a restart, on the first `receive_updates` call for
any account. A shorter window deletes more history. A longer window does not
restore deleted history. Configuration checks never delete history.

## Enroll and check readiness

Enroll through an operator terminal:

```sh
arbiter-server --config-dir CONFIG config activate --plugin whatsapp --account creator --enroll
```

Enter the token at the hidden prompt. To redirect a token from a protected local
file, add `--token-stdin` and redirect that file to standard input. Input is
limited to 8 KiB plus one optional line ending. A controlling operator terminal
is still required to display the enrollment challenge. The command does not
print the token or challenge to redirected stdout/stderr.

Enrollment first scans retained updates from zero, then displays
`Arbiter enrollment <code>` in that terminal. Send that exact text from the
provider creator chat. Old challenges and text with added whitespace do not
prove this attempt. The challenge expires after 180 seconds. Administrative
requests are paced at least 4.1 seconds apart and back off on provider 429s.

The scan permits at most 300 request starts and 1,500 seconds. With no retries,
this covers at most 29,900 entries and the final empty response. Larger backlogs
or provider failures can exhaust the budget. A scan can take up to 25 minutes.
OS DNS resolution can overrun its socket timeout; the request budget is checked
before submission after resolution. No hard resolver deadline is promised.

If setup is cancelled or fails before publication, configuration remains and the
account stays unbound. Reopen the same enrollment command for a fresh scan and
challenge. A valid committed binding makes repeated enrollment complete without
another provider request or credential prompt. A generic failure can occur
after the binding was written. Check readiness before trying again.

```sh
arbiter-server --config-dir CONFIG config show
arbiter-server --config-dir CONFIG config check
```

The first command shows the active configuration. The second checks it locally.
For an authorized live check, use `config check --live`. This can contact
configured services. WhatsApp checks the binding and polls at the saved offset
without advancing it. It requires `updates`. An empty response cannot establish
ownership for a replacement. Stop any competing poller before testing.

## Replace a credential

To replace a token for an enrolled account, use:

```sh
arbiter-server --config-dir CONFIG config activate --plugin whatsapp --account creator --replace-credential
```

Replacement verifies the candidate token against the existing provider identity.
One provider response from the same account is enough. If the chat has no retained
messages, the scan is empty and cannot prove identity. In that case, add
`--forward-verify`. The command asks you to send one new message from the creator
chat and waits up to 60 seconds for it. If no message arrives, the result is
`replacement_verification_inconclusive`. Failed proof preserves the committed
local bytes. Provider token regeneration may already have invalidated
the old token. Verification never changes normal cursors or observed sources.
`--enroll`, `--replace-credential` and `--unenroll` are mutually exclusive and
require one explicit plugin/account selection. `--forward-verify` works only with
`--replace-credential`. Ordinary activation, previews and live
configuration checks never enroll or replace credentials.

## Remove a credential

To remove an account's stored token, use:

```sh
arbiter-server --config-dir CONFIG config activate --plugin whatsapp --account creator --unenroll
```

This changes only the private binding. It needs no token and contacts no provider.
The account keeps its provider identity, cursor, received messages and replies.
Agents cannot use it until you enroll it again. Enrollment must then prove the
same provider account under the same credential reference. Revoke the token with
the provider as well if it may be exposed.

A failure names its reason in parentheses. `account_busy` means that the running
server or another command is using the account. Stop the server or pause polling,
then retry. `recovery_required` means that the private state is missing,
inconsistent or from an unsupported version. Follow the next section.

## Recover or migrate offline

Use the same absolute `arbiter.storage.plugin_data_dir` for the server and CLI.
Bindings, SQLite state and persistent locks belong together on a local filesystem
with working SQLite and process-lock semantics. On POSIX the private directories
and files require owner-only permissions; Windows requires the documented
operator/SYSTEM/Administrators ACL boundary. Unsafe existing objects are rejected
and are not silently repaired. A missing/mismatched database with existing
bindings is a failure, not a fresh installation. State written by an earlier
development build uses an older version and is also refused. It is not converted.

After an uncertain publication, retain state and temporary evidence for inspection.
Do not delete a database, copy just a token, or reset cursors/reply history while
retaining credentials. Recovery and migration must preserve the coherent binding,
store UUID and all durable safety rows. Stop every old owner before an offline
move. Take a consistent snapshot of the entire private plugin directory,
including bindings, database and locks. Restore it under a protected parent,
verify ownership, permissions and the matching store identity, then start only
the destination. Check readiness and resume from the saved cursor. Retire the
old root only after verification. If the destination fails, stop it before
recovery. A stale backup can lose sent-message records and allow duplicates.

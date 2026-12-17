---
title: Configure
---

An IMAP account describes how Arbiter connects to an IMAP server and which
folder metadata overlays it should apply. The matching policy decides which
folders are visible and which message actions are allowed.

Bootstrap an account and starter policy:

```bash
arbiter-server bootstrap --plugin imap --account bot
```

The generated `default-open` policy lets agents read and search **every current
and future folder**. This is convenient for initial use, but a prompt-injected
caller can read any mail that policy permits. Activation prints a warning about
this bootstrap default; it does not audit your selected policy or ask for a
confirmation. Narrow `folder_access.rules` after trying the account.

For explicit opt-in folder access, generate a separate default-closed policy:

```bash
arbiter-server bootstrap --plugin imap --policy restricted --variant default-closed
```

Set the account's `policy: restricted`, then add allow rules to that policy for
the folders agents should see. Folder metadata in the account file alone does
not narrow access. Both variants retain the same operation defaults; folder
access and permission to perform an operation are separate decisions.

The account file contains deployment-owned connection settings and credentials:

```yaml title="arbiter/account/imap/bot.yaml"
policy: bot_policy
host: ${oc.env:IMAP_BOT_ACCOUNT_HOST}
port: ${oc.env:IMAP_BOT_ACCOUNT_PORT,993}
username: ${oc.env:IMAP_BOT_ACCOUNT_USERNAME}
password: ${oc.env:IMAP_BOT_ACCOUNT_PASSWORD}
tls: implicit
verify_peer: true
default_folder: INBOX
```

Generated config uses environment variables for deployment-specific connection
details. It is still your config: edit the YAML directly when a fixed value is
clearer for your deployment.

## Message and upstream-server limits

Set the maximum whole-message size in the IMAP account file:

```yaml
limits:
  max_message_bytes: 52428800
  max_preview_bytes: 16384
  upstream_server:
    max_response_bytes: 67108864
```

The full-message default is 50 MiB, including encoded attachments.
`max_preview_bytes` defaults to 16 KiB and limits total text fetched per message
for list/search snippets. It excludes attachment content, which list/search do
not fetch. Both values must be positive integers; zero does not disable a cap.
These IMAP-owned limits do not override the core server's artifact size or
storage limits. Oversized messages remain visible in list/search; their full
content can be read only within `max_message_bytes`.

`limits.upstream_server.max_response_bytes` defaults to 64 MiB (67,108,864
bytes). Arbiter enforces this separate safety cap on each complete IMAP
command response, including unsolicited replies, literals, and protocol
framing. Responses still cached by the connection count against the next
command's available budget. The initial greeting is bounded too. This is an
operator-owned limit on data accepted from the server, not a server-advertised
quota. It must be a positive integer.

If the cap is exceeded, Arbiter closes the connection and reports IMAP
`response_too_large` with generic `upstream_protocol_error`. Raise this limit
only when the upstream response volume is expected. A larger message limit
does not automatically raise the upstream-server limit; leave room for framing
and unsolicited data when configuring both. Metadata also retains its existing
internal 50 MiB safety budget.

## Folders

Folder entries are metadata overlays. They describe known folders and patterns;
they do not create folders on the server and do not grant access by themselves.

```yaml title="arbiter/account/imap/bot.yaml"
folders:
  INBOX:
    description: Primary inbox.
    kind: INBOX
  Sent:
    description: Sent mail.
    kind: SENT
  Trash:
    description: Deleted mail.
    kind: TRASH
  "Archives.{year}":
    description: Archived mail from {year}.
    kind: ARCHIVE
```

### Types

Folder `kind` values describe mailbox roles. They are useful for
client display and service behavior such as SMTP Sent copies or IMAP
delete-to-trash. Valid kinds are `INBOX`, `ALL`, `ARCHIVE`, `ACTIVE_ARCHIVE`, `DRAFTS`,
`FLAGGED`, `JUNK`, `QUARANTINE`, `SENT`, and `TRASH`.

### Patterns

Folder keys can be literal names or metadata patterns. Named captures, such as
`{year}`, can be referenced in metadata strings.

See [Folder Pattern Syntax](./reference#folder-pattern-syntax) for the full
pattern reference.

### Allow folder creation

For a bot that starts with only INBOX and Sent, add the following to its IMAP
policy. Use a separate policy if other accounts must stay read-only.

```yaml
folder_access:
  rules:
    - deny_glob: "*"
    - allow_exact: INBOX
    - allow_exact: Sent
    - allow_exact: Drafts
    - allow_exact: Trash
    - allow_regex: '^Archives(/[0-9]{4})?$'
create_folders:
  - allow_exact: Drafts
  - allow_exact: Trash
  - allow_regex: '^Archives(/[0-9]{4})?$'
```

`create_folders` defaults to an empty list. Use one `allow_exact` or
`allow_regex` per rule. Any matching rule permits the name. A regular
expression must match the entire name. The example permits `Archives` and
children such as `Archives/2026`, but excludes `Archives/2026/Private`.
Use `'Archives/[0-9]{4}'` in the creation rule to permit only the children.
Unlike `create_folders`, `folder_access` regexes match anywhere in the
canonical folder name unless you anchor them with `^` and `$`.

Each request names one literal, printable ASCII mailbox without outer spaces,
`*`, `%` or braces. These restrictions also apply to `allow_exact`.
INBOX is reserved in every spelling. Folder access must also allow the name.
Message permissions, including append and delete, never grant this operation.
Accounts that share a policy share its creation list.

Use the provider's hierarchy delimiter for nested names. If `Archives` exists,
the bot needs access to it and creation permission only for the child.
If a parent is missing,
[create it separately](./behavior#creating-a-folder) first.
Check existing provider folders before granting creation. Creating a folder
called Trash does not set its special-use role on the server.

### Allow folder renaming

Only enable this on an account that can list the full hierarchy. Keep the
hierarchy stable during a rename, including requests from other agents.
See [rename checks and recovery](./behavior#renaming-a-folder).

For example, allow a bot to rename `Projects/Old` to `Projects/New` and
carry one child named `Notes` with it. The example uses a slash delimiter.

```yaml title="arbiter/policy/imap/bot.yaml"
folder_access:
  rules:
    - deny_glob: '*'
    - allow_exact: Projects
    - allow_regex: '^Projects/(Old|New)(/Notes)?$'
rename_folders:
  - source: {allow_exact: Projects/Old}
    destination: {allow_exact: Projects/New}
  - source: {allow_regex: 'Projects/Old/Notes'}
    destination: {allow_regex: 'Projects/New/Notes'}
```

`rename_folders` defaults to `[]`. A single rule must match both the old and
new names. Each side takes one `allow_exact` or a whole-name `allow_regex`.
A rule permits any pair matched by its two selectors. Use separate exact
pairs to limit which destinations each source can use. Each descendant
also needs a matching pair. For example, a second child called `Private`
would block this rename. The operation preserves each child's suffix.

Both names must pass folder access checks and have identical effective
message permissions, including move destinations and flag settings.
Accounts using the same policy share the rules. Neither message operations
nor folder creation enable renaming.

### Allow folder deletion

`delete_folders` defaults to `[]`. Enable it only for names where you accept
the [risk of permanent mail loss](./behavior#deleting-a-folder). IMAP can
delete a message that arrives after Arbiter checks that the folder is empty.

For example, add these rules to a policy that already grants folder access
to the intended names. This example uses a slash delimiter.

```yaml
delete_folders:
  - allow_exact: Scratch/Old
  - allow_regex: 'Scratch/Run-[0-9]+'
```

Use one `allow_exact` or whole-name `allow_regex` per rule. Each request
names one literal folder with the same [name restrictions](#allow-folder-creation)
as creation. A match never overrides folder access or permits deletion of
INBOX, the default folder, a folder with a configured kind (including
quarantine), or a folder the provider lists as special-use.

Accounts sharing a policy share these rules. Message deletion, folder creation
and renaming each have separate permissions. None enables folder deletion.

### Enable quarantine

Create a dedicated mailbox in a separate mail client. Use its exact name in
the account file. Avoid special-use folders, patterns, INBOX and the account
default. Arbiter never creates or repairs the quarantine mailbox.

```yaml title="arbiter/account/imap/bot.yaml"
quarantine_undo_seconds: 120
folders:
  Isolation:
    kind: QUARANTINE
```

Grant access to the source and set `quarantine: allow` there in the policy.
It defaults to `deny` and works with general moves and deletion disabled.
The destination stays inaccessible even with broad folder permissions.

```yaml title="arbiter/policy/imap/bot_policy.yaml"
folders:
  INBOX:
    quarantine: allow
```

Run `arbiter-server config check --live` before using this account. The
server must support native MOVE with UID mapping (MOVE and UIDPLUS, or
IMAP4rev2) and cross-folder message IDs (`OBJECTID`, `X-GM-EXT-1` or
Dovecot `X-GUID`). Arbiter verifies the mapped message after each move. Set
`quarantine_undo_seconds: 0` to allow only manual recovery.

Dovecot can support `X-GUID` without advertising it. The live check uses
read-only commands to test a message in quarantine or an accessible folder
it examines. If those folders are empty, the check cannot confirm support.
Arbiter repeats the test on the actual message before quarantine and undo.

**Configuring this folder activates filtering for the entire account**, even
when no source allows new quarantine moves. If Arbiter cannot read quarantine
membership or verify identities, affected message operations fail closed.
Resolve the mailbox or provider error before retrying. Removing the mapping
disables protection. See [quarantine and recovery](./behavior#quarantine).

### Archive destination

Set `kind: ACTIVE_ARCHIVE` on exactly one account entry to enable
[archiving](./behavior#archiving). With no active entry, archiving is
unavailable. Multiple active entries fail configuration validation.
Ordinary `ARCHIVE` entries describe stored mail and never select a destination.

For a single existing folder, set `kind: ACTIVE_ARCHIVE` on its exact name.
For yearly archives, use one `{year}` placeholder in the folder name. Use the
server's hierarchy delimiter, such as `Archives/{year}` or `Archives.{year}`.
A flat name such as `archive_{year}` also works.

```yaml title="arbiter/account/imap/bot.yaml"
folders:
  "Archives.{**:path}":
    kind: ARCHIVE
  "Archives.{year}":
    kind: ACTIVE_ARCHIVE
```

The active entry matches four ASCII digits for `{year}`. Here,
`Archives.2024` is active and `Archives.2020-2029.2024` remains an ordinary
archive. Keep the active entry last if both patterns match. A later rule
that changes the destination's kind prevents archiving there.

Grant `archive` on the source folder. The policy must also permit access to
both folders. This example limits folder access to the inbox and active archives.

```yaml title="arbiter/policy/imap/bot_policy.yaml"
folder_access:
  rules:
    - deny_glob: "*"
    - allow_exact: INBOX
    - allow_kind: ACTIVE_ARCHIVE
operation_defaults:
  move: false
  archive: deny
  unarchive: deny
folders:
  INBOX:
    archive: allow
```

### Enable unarchive

Grant `unarchive` on the archive folder. Allow access to that folder and
the intended restore destinations. The account must map the source as `ARCHIVE` or `ACTIVE_ARCHIVE`.
For the yearly example above, add this entry to the policy's `folders` map
to enable restoration from 2026 only.

```yaml
"Archives.2026":
  unarchive: allow
```

The permission defaults to `deny` and works independently of `archive` and
`move`. Leave general moves disabled if only managed messages may be restored.
Run `arbiter-server config check --live` for read-only checks. An archive
can advertise native MOVE and UID mapping while omitting persistent keyword
information during read-only inspection. Arbiter checks again during restore.
Allow INBOX for [fallback](./behavior#restore-destinations) if needed.

### Enable undelete

Set the account's Trash folder to `kind: TRASH`. Allow folder access to Trash
and the intended restore destinations, then grant `undelete` on Trash in the policy. For example,

```yaml
folders:
  Trash:
    undelete: allow
```

This permission defaults to `deny` and is independent of `delete`, `move`
and `unarchive`. The [undelete operation](./behavior#undeleting) requires
native MOVE with UID mapping and persistent keywords. Grant access to INBOX
for fallback if needed. Read-only inspection
can omit keyword support, so Arbiter checks again at execution.

The live check also reports private message annotation support for each examined
archive and Trash folder. A size limit indicates advertised write support.
The check never writes a probe. Arbiter verifies persistence by reading back
the origin after a real move. Unsupported folders use INBOX only. Read-only
folders can supply existing origins. If support is unverified, restore waits
for a conclusive check at execution. Mailbox
`METADATA` support alone does not imply message annotation support.

## Policy Shape

The policy file contains the folder access and operation guardrails:

```yaml title="arbiter/policy/imap/bot_policy.yaml"
folder_access:
  rules:
    - allow_glob: "*"

operation_defaults:
  read: allow
  search: allow
  move: false
  archive: deny
  unarchive: deny
  mark_read: deny
  delete: deny
  quarantine: deny
  undelete: deny
  folder_append: deny
```

Per-folder policy overrides can narrow or extend the defaults for matching
folders. All spellings of the mailbox `INBOX` share one policy. Literal
`inbox` and `Inbox` selectors also refer to `INBOX`. Write wildcard patterns
and regular expressions against the canonical name `INBOX`. Other folder
names, including `INBOX` subfolders, keep their original case.

System flags such as `\Seen` and `\SEEN` use the same flag policy. User
keywords retain their configured spelling.

To let agents save drafts with `imap:save_draft`, configure a `DRAFTS` folder on
the account and allow appends plus the draft flags on that folder:

```yaml title="arbiter/policy/imap/bot_policy.yaml"
folders:
  Drafts:
    folder_append: allow
    system_flags:
      SEEN: read_write
      DRAFT: read_write
```

### Managed drafts

To let Arbiter replace or remove drafts, configure the account's actual
Drafts and Trash folder names with kinds `DRAFTS` and `TRASH`. Grant access to
both. Add these fields to the existing Drafts policy above, preserving
`folder_append` and the `DRAFT` and `SEEN` permissions.

```yaml
folders:
  Drafts:
    update_draft: allow
    delete_draft: allow
    delete: deny
```

Both new permissions default to `deny`. Enable either independently.
The general `delete` permission covers unmarked messages and permits permanent
deletion, so keep it denied for managed-only access. Arbiter reserves `arbiter-managed`,
`arbiter-archived` and `arbiter-deleted` for its own operations. Omit these
keywords from `user_flags`. Append and flag updates reject all case variants.

Run `arbiter-server config check --live` to see which operations are available
on each account, how drafts are marked and where originals go. If the server
does not advertise persistent keywords or UIDPLUS, keep draft creation enabled
and leave management off. Some servers omit writable flags during read-only
checks. A save verifies the marker when the writable folder advertises support.
See [managed draft behavior](./behavior#managed-drafts) for limitations.

After editing account and policy files, activate the account:

```bash
arbiter-server config activate --plugin imap --account bot
```

If the account uses new environment variables, update the env file:

```bash
arbiter-server env bootstrap
```

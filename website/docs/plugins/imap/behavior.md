---
title: Behavior
---

IMAP operations are policy-gated before Arbiter issues upstream IMAP commands.
The caller selects a configured account, folder, and message id; Arbiter
supplies the connection settings, credentials, folder metadata, and access
decisions from deployment config.

## Command Input Validation

Message search text and folder names must not contain ASCII control characters,
including carriage returns, line feeds, NUL, tabs, or DEL. Arbiter rejects
these values before opening an IMAP session, rather than removing the controls
or sending them upstream. Quotes and backslashes are escaped within one IMAP
argument. Message ids must contain ASCII digits, and flag names must be known
system flags or valid user flag atoms.

Invalid command arguments return `validation_error` with the IMAP domain code
`invalid_arguments`. Message bodies retain their newlines and are sent as
IMAP literals when appending messages or saving drafts.

## Creating a folder

Inspect the account's `create_folders` rules without changing any folders.

```bash
arbiter plugins imap account bot
```

The following command creates the folder if the policy and server allow it.

```bash
arbiter op run imap:create_folder --args '{"account":"bot","folder":"Drafts"}'
```

The [creation list](./configure#allow-folder-creation) and folder access rules
apply together. Account summaries show accessible exact names and configured
regular expressions. The summary does not evaluate a specific request.
If the plugin's offline policy check allows the name, it returns
`server_support_pending: true`. Only execution checks the live hierarchy.
Arbiter refuses INBOX, folders mapped as INBOX, and quarantine mailboxes.
It can create a missing mapped Drafts or Trash folder. It never changes the
mapping, permissions or existing mail. Routine configuration checks stay
read-only. The operator's [repair command](./reference#repair-missing-folders)
has its own confirmation and eligibility rules.

An existing name, including a nonselectable container, returns `folder_exists`
without sending CREATE.
Arbiter checks the server delimiter and rejects empty components or missing,
inaccessible, nonselectable parents or parents that forbid children before issuing
one CREATE. A flat namespace has no parent components. Arbiter returns
`created: true` only after it lists the exact name as selectable.

Avoid renaming or removing a parent while creating a child. IMAP checks the
hierarchy and creates the folder in separate commands. If another client
removes a parent between them, the provider may recreate it even when the
bot can create only the child.

If the server rejects CREATE, check provider permissions and naming rules.
If the connection drops during CREATE or verification fails, the folder may
exist. For `folder_create_unverified`, use `imap:list_folders` with
`recursive: true` and check the provider before retrying. Arbiter does not
roll back creation.

## Renaming a folder

Inspect the account's `rename_folders` rules before choosing the two names.

```shell
arbiter plugins imap account bot
```

The following command renames the folder and its descendants if all checks pass.

```shell
arbiter op run imap:rename_folder --args '{"account":"bot","folder":"Projects/Old","destination_folder":"Projects/New"}'
```

The account summary shows configured pairs except those with inaccessible
or protected exact names. A listed pair alone does not guarantee permission.
Before sending RENAME, Arbiter checks the server inventory and applies the
[rename rules](./configure#allow-folder-renaming) to the requested pair
and every affected descendant.

Use the same literal name format as for creation. Arbiter protects INBOX,
the account default, folders with a configured kind, and mailboxes the
provider lists with a special-use role. Case-only changes are refused.
The source and destination must use the same delimiter and have existing,
accessible parents. Any existing destination or subtree blocks the rename.
A missing source returns `folder_not_found`. A collision returns `folder_exists`.

Arbiter checks the complete server listing, including folders hidden by
Arbiter policy. It rejects inaccessible, nonselectable or protected children
and any change to their message permissions. It sends one RENAME, then
checks that the original tree is gone and the expected names are selectable.

**Concurrency limit.** The provider must list every affected folder. Avoid
other hierarchy edits during this operation. IMAP cannot combine the check
and rename into one atomic step. A hidden or newly created child could move
without a policy check. A parent removed in the meantime could be recreated.
Verification can detect unexpected visible changes after the fact. It cannot
prevent them or roll them back.

For `folder_rename_rejected`, check provider support and permissions.
For `folder_rename_unverified`, inspect both trees with a recursive
`imap:list_folders` and the provider's own tools before retrying. A lost
connection can leave a completed or partial change. Check subscriptions
and saved folder references after any rename.

Static mappings and policy rules stay at their original names. To restore
a mapping, update its key in the account configuration, review the policy
for the new name and run the live configuration check. Alternatively, rename
the folder back through the provider or with a separately permitted reverse
rename. Recheck the destination before making either change.

## Deleting a folder

:::danger
Deletion is permanent. IMAP checks the message count and deletes the folder in
separate commands. A message delivered or moved into the folder between them
can be lost, even if the account cannot delete messages through Arbiter.
Arbiter cannot detect that loss or undo the deletion. Keep deletion disabled
where that risk is unacceptable.
:::

Inspect the account's [deletion rules](./configure#allow-folder-deletion)
without changing any folders.

```sh
arbiter plugins imap account bot
```

The summary omits inaccessible and protected exact names. It shows regular
expressions as configured. An offline policy preview checks the literal name
and permissions. The hierarchy, message count and server support checks
remain pending.

The following command **permanently deletes** the named folder if the live
checks pass.

```sh
arbiter op run imap:delete_folder --args '{"account":"bot","folder":"Scratch/Old"}'
```

Arbiter uses the provider's folder listing to check for a unique, selectable
folder. It refuses a special-use role reported by the provider, a child flag
or any listed descendant, including one hidden by Arbiter policy. It then
requests the total message count with `STATUS`. Messages marked `\Deleted`
still count until expunged. Only a verified zero allows one `DELETE`.
Arbiter never empties a folder or deletes children for you.

- For `folder_not_found` or `folder_hierarchy_unavailable`, check the name,
  delimiter and listing with the provider.
- For `folder_not_empty` or `folder_has_children`, inspect the contents and
  children before deciding what to keep.
- For `folder_delete_rejected`, check provider support and permissions.
- For `folder_delete_unverified`, do not retry automatically. The provider
  may have deleted the folder. Check the account directly before acting.

After a successful command, Arbiter checks that the mailbox is no longer
selectable. The provider may leave a `\Noselect` or `\NonExistent` entry.
Review subscriptions and any static mappings or access rules that still
refer to the name. Arbiter does not update them. Recreating the folder
does not recover mail. Ask the provider about backups if needed.

## Folder Metadata

Account folder entries are overlays on top of folders that already exist on the
IMAP server. They can add descriptions and `kind` metadata, and they can match
literal folder names or patterns. They do not create upstream folders and do
not grant access by themselves.

Arbiter applies every matching entry in declaration order. Each field keeps
its last supplied value. An omitted or null `kind` and an empty `description`
leave earlier values in place. Exact names and more specific patterns have
no automatic priority. Put exceptions after broader patterns.

```yaml
folders:
  "Archives.{**:path}":
    kind: ARCHIVE
    description: Archived mail
  "Archives.2026":
    description: Mail from 2026
```

Here, `Archives.2026` keeps the `ARCHIVE` kind and gets the description
`Mail from 2026`. Reversing the entries changes its description to
`Archived mail`. A literal `Archives` entry alone would match only the parent
folder. Use a pattern to cover its descendants.

`imap:list_folders` and `imap:search_folders` query the upstream server, overlay
matching account folder metadata, and hide folders denied by policy. Folder
results include `name`, `description`, `kind`, `default`, effective
operation policy, the server hierarchy `delimiter` (null for a flat namespace),
and `selectable`. Root and recursive browsing use each mailbox's advertised
delimiter. A nonselectable container remains visible when policy allows it,
so callers can browse its children. Selecting a known nonselectable container
returns `folder_not_selectable`. Folder names, including leading and trailing
spaces, are preserved for selection and policy decisions. Pass the exact
returned name as `folder`, `destination_folder`, or `root`.

`root` is an exact server folder name, not a name prefix or wildcard. When it is
provided, results contain its descendants and exclude the root itself. For
example, with a `/` delimiter, `root: "Archive"` can include `Archive/2026`
but not `Archive` or `Archived`. Omit `root` to browse from the account root.
`imap:list_folders` defaults to `recursive: false`, returning only immediate
children; `imap:search_folders` defaults to `recursive: true`, searching all
descendants. In a flat namespace (`delimiter: null`), all folders are top-level
and have no descendants.

`imap:search_folders` applies a case-insensitive substring match to the server
folder name, configured description, or configured kind. It does not search
message subjects, bodies, or other message contents. A server folder does not
need a configured metadata entry to appear or match by name.

Folder list and search return every accessible match in exact-name alphabetical order;
they have no folder-count limit or pagination. The former `limit` input and
`limit`/`truncated` response fields have been removed from these two operations.
Each call obtains a fresh upstream listing, so folder or policy changes appear
on the next call. Existing upstream response byte limits still apply: an oversized
LIST response fails explicitly instead of returning a partial folder inventory.

## Quarantine

Use [quarantine](./configure#enable-quarantine) to keep a suspicious message
for human review while hiding it from ordinary Arbiter operations.

```bash
arbiter op run imap:quarantine_message --args '{
  "account": "bot", "folder": "INBOX", "message_id": "42"
}'
```

The operation accepts one source UID and uses the account's dedicated
`QUARANTINE` folder. Omit `folder` to use the account default. Arbiter checks
source access, quarantine permission, mailbox availability and message identity.
It refuses a message already in quarantine or flagged for deletion. There is
no fallback to COPY, archive, Trash or permanent deletion.

On success, `status` is `quarantined`. If `undo_available` is true, keep the
returned `receipt` private. To reverse a mistake, supply it once on the same
account as soon as possible. The window starts when Arbiter verifies the
move (120 seconds by default). `undo_window_seconds` reports the time left
when Arbiter issues the receipt, rounded up to the next second.

```bash
arbiter op run imap:undo_quarantine --args '{
  "account": "bot", "receipt": "<receipt from quarantine_message>"
}'
```

Undo rechecks permission, both mailbox UIDVALIDITY values and the exact
quarantined UID and identity. It consumes the receipt just before attempting
MOVE. A policy preview does not consume it. Only the original folder is
eligible. A successful undo returns the new UID and UIDVALIDITY there.
Receipts live in the issuing server process. A restart invalidates them.
After expiry, or if undo is disabled, use a separate mail client to inspect
the quarantine folder and move the message out manually.

Arbiter reads the quarantine folder's current message IDs before ordinary
message operations. It compares `EMAILID`, Gmail's `X-GM-MSGID` or Dovecot's
`X-GUID` across folders, even when All Mail assigns a different UID.
Arbiter excludes matches before counting and paginating results. It blocks
direct reads, attachments, replies, flag changes, moves and deletion.
Copies with the same server ID stay hidden. Independent messages with
different IDs remain separate.
The check adds work proportional to quarantine size. Review the folder
regularly. Server response and command limits still apply.

For Dovecot, Arbiter fetches the message's GUID and checks that a search
restricted to its UID finds it by GUID and excludes it with `NOT X-GUID`.
If either check fails, Arbiter refuses the move. After the move, the mapped
UID must have the same GUID. Changing a flag cannot make a quarantined
message visible again. If independently imported messages share a GUID,
quarantining one hides all of them until that GUID leaves quarantine.

Protection applies to subsequent operations on this configured account.
It cannot recall previously delivered content or stop a request already in
progress. Other mail clients can still access the message.
If another client empties or replaces the quarantine folder, copies whose
IDs are no longer in that folder become visible again without an undo.
Check the folder and preserve its contents before replacing it.

Avoid renaming or replacing the original folder during undo. IMAP MOVE
uses the folder name. If the folder changes after the preflight check,
the message can land in a replacement folder. Arbiter checks UIDVALIDITY
again and reports an uncertain move on a mismatch. It cannot reverse that
move automatically.

A preflight refusal leaves the message in place. If the server disconnects
during MOVE or the destination mapping or identity cannot be verified,
Arbiter reports `partial_failure` with `quarantine_move_uncertain`. Do not
repeat the move. Check both folders in a separate client before taking action.

## Archiving

Use `imap:archive_message` with one UID or a nonempty list of distinct UID
strings from the same account and folder. Omit `folder` to use
the account default. Arbiter selects the [configured destination](./configure#archive-destination).
Callers cannot supply a year or a destination.

```bash
arbiter op run imap:archive_message --args '{
  "account": "bot",
  "folder": "INBOX",
  "message_id": "42"
}'
```

For example, UID `42` from 2024 and UIDs `50` and `53` from 2026 can share
one call. With the template `Archives.{year}`, Arbiter groups them into one
move to `Archives.2024` and one move to `Archives.2026`.

```bash
arbiter op run imap:archive_message --args '{
  "account": "bot",
  "folder": "INBOX",
  "message_id": ["42", "50", "53"]
}'
```

Arbiter rejects empty lists, duplicate UIDs and UID ranges before connecting.
It accepts at most 500 UIDs per request. An empty list never means all mail.
The operation uses one session, reads metadata without marking messages read
and transfers only selected UIDs. It sends one metadata FETCH for the request.
When UID mapping is supported, it sends one grouped MOVE per destination.
MOVE-only servers receive one MOVE per UID. If an IMAP server has lower
command or response limits, submit smaller batches. Arbiter does not split
requests automatically.

For an admitted list, an interruption during upstream setup before any UID is
attempted returns one `unattempted` result per UID in request order with
`replay: safe`. Invalid input and policy denial remain top-level errors.

After a connection succeeds, archiving requires native UID MOVE support. A
server qualifies when it advertises `MOVE` or `IMAP4rev2`. UIDPLUS alone is
insufficient. Without either capability, Arbiter rejects the archive before
creating a yearly folder or writing to either mailbox.

When a server advertises MOVE without UIDPLUS or IMAP4rev2, Arbiter sends one
UID MOVE per message. When it advertises MOVE with UIDPLUS, or it advertises
IMAP4rev2, Arbiter groups UID MOVE commands and uses COPYUID mappings. Without
COPYUID, Arbiter omits both destination identifiers and leaves `managed: false`.
Python's `imaplib` currently requires IMAP4rev1 or IMAP4 in the initial
capabilities, so an IMAP4rev2-only server cannot reach this routing.

Archiving never uses UID COPY followed by source deletion as a fallback. A
MOVE rejection does not trigger another transfer command for those UIDs.
Arbiter can continue independent groups while the session remains usable. A
failed MOVE can leave a newly created year folder empty. Reconcile both folders
before retrying rejected or interrupted UIDs.

For yearly archives, Arbiter reads the message's `Date` from the IMAP envelope
and uses the calendar year in the Arbiter server's local time zone. If the
date is absent or invalid, it uses IMAP `INTERNALDATE`. If neither date is
usable, that message fails and other messages can still move. Archiving a
2024 message in 2026 still selects the 2024 folder.

The source needs `archive: allow`. Check `operations.archive` on the source
folder and the account's `ACTIVE_ARCHIVE` entry. The plugin's offline policy
check verifies the source policy and configuration. For a yearly destination,
`destination_policy_pending: true` means Arbiter must read the message date
before it can check access to the exact folder. The preview reports
`message_count` and leaves `marker_verification_pending` true until execution.

Only an authorized archive operation can create a missing yearly destination.
The year must be in the final folder component and any parent must already
exist. Literal destinations must exist. Denied access, an unavailable
destination, or a rejected creation leaves the source message in place.
Archive permission grants neither general folder creation nor arbitrary moves.

### Reading archive results

A single UID returns the original `message_id` and `destination_folder`
at the top level. A list returns `results` in request order, even for one
item. Both forms include `account`, `source_folder` and `ok`. A batch has
`ok: true` only when every move is confirmed. Check each item's `status`.

A scalar request that ends uncertain raises a structured operation error. Its
`details` include the resolved `destination_folder`. They include
`destination_message_id` and `destination_uid_validity` only when one reliable
COPYUID mapping is available. Follow the error's replay guidance.

| Status | What to do |
| --- | --- |
| `moved` | The move completed. Do not submit this item again. |
| `missing` | The UID was absent from the source or disappeared before transfer. Refresh the source listing. |
| `failed` | Check the error and correct the cause before retrying that UID. |
| `unattempted` | The session stopped before this move. Recheck the source before retrying. |
| `uncertain` | Inspect both folders. The server may have completed the move. |

When `replay` is `unsafe`, never repeat the whole batch. Reconcile individual
UIDs first. A missing or ambiguous IMAP `COPYUID` response on a UIDPLUS or
IMAP4rev2 path leaves the outcome uncertain, even when the server accepted the
command. If the connection drops after the server sends a valid `COPYUID`, the
result retains those destination identifiers while reporting `uncertain`.
Arbiter omits identifiers when the mapping is missing or ambiguous. A returned
pair records the historical COPYUID response, even if the destination's
current UIDVALIDITY differs. Before using `destination_message_id`, compare
`destination_uid_validity` with the destination's current UIDVALIDITY. If they
differ, treat the pair as reconciliation evidence only.
On MOVE-only servers, an `OK` UID MOVE yields `moved`, but without COPYUID
Arbiter cannot prove that the source UID did not vanish before the server
processed the command. On grouped MOVE paths, an accepted command with a
missing or ambiguous COPYUID leaves the item `uncertain` and unmarked.

A tagged metadata rejection fails the selected UIDs because metadata is fetched
together. A tagged yearly destination setup rejection fails only that
destination. Arbiter continues independent destination groups while the
session remains usable. A transport interruption stops later transfers.

The source UID is valid only in the source folder. Use
`destination_message_id` and `destination_uid_validity` together in the
destination when returned. An uncertain status stays uncertain even when
Arbiter retained a mapping.

Arbiter tries to add the shared plaintext keyword `arbiter-archived` to
confirmed destinations with unambiguous mappings. It checks UIDVALIDITY and
persistent keyword support first. Only a verified marker gives `managed: true`. A move can
succeed with `managed: false`. Do not repeat the move to retry marking.
Other IMAP clients can copy or forge this keyword. It indicates shared
management and cannot prove which client moved the message.
`undo_available: true` means the marker was verified and current policy
permits the expected restore destination. The message or permissions can change later.

## Unarchiving

To restore one message, use the archive result's `destination_folder`,
`destination_message_id` and `destination_uid_validity` in that order.
For example, if the archive returned folder `Archives.2026`, UID `142`
and UIDVALIDITY `73`, run

```bash
arbiter op run imap:unarchive_message --args '{
  "account": "bot",
  "folder": "Archives.2026",
  "message_id": "142",
  "uid_validity": "73"
}'
```

There is no destination argument. An offline policy check verifies
[source access and unarchive permission](./configure#enable-unarchive).
The [destination check](#restore-destinations) requires the message.
At execution, Arbiter checks the archive's UIDVALIDITY and looks for
`arbiter-archived` on that UID. Unmarked messages, messages flagged for
deletion and unverifiable markers cannot be restored this way.

The server must support native MOVE and UID mapping (`MOVE` with `UIDPLUS`
or `IMAP4rev2`) and persistent archive keywords. After the move, Arbiter
checks the mapped destination UIDVALIDITY before cleanup.

## Restore destinations

Archive and move-to-Trash share the following rules. With private IMAP
[message annotations](https://www.rfc-editor.org/rfc/rfc5257), Arbiter records
the actual source folder on each mapped message after the move or completed
copy and source cleanup. The reserved entries are
`/vendor/arbiter/archive-origin` and `/vendor/arbiter/trash-origin`.
Before updating an origin, Arbiter removes the matching marker from the
mapped destination UID and verifies its absence. This prevents an inherited
marker from authorizing a previous origin if the new write fails. If the
server refuses marker removal, inspect the destination before using restore.
Only the matching operation writes its entry. Callers cannot set either
value. Other clients with access to the same account can forge or copy
origins and markers. Neither proves who moved a message.

- A verified readback gives `origin_status: verified`. If the mailbox is
  read-only for annotations, confirmed absence gives `origin_status: absent`.
  If the value exceeds the server limit, fails to persist or cannot be
  verified, Arbiter reports `origin_status: unverified` and skips marking.
  A completed move still stands. Inspect the destination before taking action.
- Restore requires a verified marker and checks access to the recorded folder.
  A malformed origin, a read failure, or a missing, unselectable or denied
  destination stops the operation before MOVE. Arbiter never creates a
  missing restore folder. On servers advertising ANNOTATE,
  ENABLE and UTF8=ACCEPT, all sessions use UTF-8 so that listed and restored
  folder names match.
- Only confirmed absence or unsupported private annotations allow fallback
  to INBOX. INBOX must also be accessible in that case. A message archived
  from Work can return to Work even if access to INBOX is denied.
- Success returns `status: moved`, `destination_folder`, the new identifiers
  and `marker_cleanup: cleared`. When there was a recorded origin, Arbiter
  also verifies `origin_cleanup: cleared`. Read status, unrelated flags and
  other annotations stay intact.
- For an uncertain move, inspect both folders. Use the destination identifiers
  when available. If `status: moved`, do not repeat the move. Check the mapped
  message for incomplete cleanup. Each cleanup can be `unattempted` when
  prerequisites fail, `failed` when data remains, or `uncertain` when Arbiter
  cannot confirm the result.

## Search and List Performance

Message search sends typed criteria to the upstream IMAP server, allowing it
to use its own index. Results remain ordered by descending UID. All supplied
criteria combine with AND; Arbiter does no local matching or accent folding.
The values are literal substrings, not an IMAP query language or whole-word /
exact-field match. Those matching modes are separate from field scoping.

| Input | Native criterion |
| --- | --- |
| `query` | `TEXT` (existing behavior) |
| `from_text` | `FROM` (display name or address) |
| `to_text` | `TO` (display name or address) |
| `cc_text` | `CC` (display name or address) |
| `subject` | `SUBJECT` |
| `body` | `BODY` |
| `since` | `SINCE` (inclusive internal calendar date) |
| `before` | `BEFORE` (exclusive internal calendar date) |
| `seen` | `UNSEEN` when `false`, `SEEN` when `true` |

Supply a query or at least one filter. Omit `query` for field-only or date-only
searches. Provided values must be nonempty and contain no control characters.
For example, the following finds sender/subject matches in calendar year 2026:

```json
{"account": "personal", "folder": "Sent", "from_text": "store@example.com", "subject": "invoice", "since": "2026-01-01", "before": "2027-01-01", "limit": 100, "offset": 0}
```

Dates must be valid `YYYY-MM-DD` values. When both are supplied, `since` must
precede `before`. These criteria compare IMAP INTERNALDATE's calendar date,
disregarding time and timezone, not the message's `Date` header. They have no
timestamp precision and Arbiter performs no client-timezone conversion.

### Read-status filter

Pass `seen: false` to find unread messages or `seen: true` to find read ones.
The upstream server applies the filter before Arbiter selects a result window,
so an unread message older than a full page of read mail is still found, and
counts, truncation and pagination reflect only matching messages. `seen` may be
the only criterion or combine with the other filters using AND. Omit it to
search regardless of read status. It works in single-folder, folder-list and
account-wide search.

`seen` takes a JSON boolean. Like other typed operation arguments, Arbiter's
[operation validation](../../extend/plugins.md#5-invoke-operations) converts the
strings `"true"` and `"false"` (and `1` and `0`) to booleans before the plugin
runs, and rejects values it cannot convert.

```json
{"account": "personal", "folder": "INBOX", "seen": false, "limit": 20}
```

Search and message inspection open the folder read-only, so they never change
read status. Marking messages read stays a separate `imap:mark_message_read`
call. A `SEEN` flag mode of `read_only` is enough to search, so an assistant can
list unread mail while `mark_read: deny` keeps the owner's unread set intact.
When a folder's `SEEN` mode is `hidden`, a search that uses `seen` is denied with
domain code `SEEN`; folder-list and account-wide search report that folder as
an error and continue with the others.

Non-ASCII search terms use UTF-8 synchronizing literals and `CHARSET UTF-8`,
including multiple literals in a combined search. If UTF8=ACCEPT is already
enabled on the session, Arbiter uses UTF-8 quoted strings without CHARSET.
A server charset rejection returns `unsupported_charset`. Authorization,
matched counts, truncation, and pagination apply to the complete native query.

### Gmail search syntax (`X-GM-RAW`)

Pass `gmail_query` to send a search string through `X-GM-RAW`. After login,
the server must advertise either `X-GM-EXT-1` (native Gmail) or
`X-GM-RAW-PROTOTYPE-4` (a limited subset). If neither is present, Arbiter
returns `gmail_search_not_supported` before selecting a folder. Ordinary
`query` still uses IMAP TEXT substring matching on both types of server.

```json
{"account": "gmail", "folder": "INBOX", "gmail_query": "+Dino from:person@example.com subject:invoice", "limit": 100}
```

The server interprets operators, Unicode, case and word boundaries. On Gmail,
see [Google's IMAP extension](https://developers.google.com/workspace/gmail/imap/imap-extensions)
and [Gmail search operators](https://support.google.com/mail/answer/7190?hl=en).
Arbiter passes the full Gmail syntax through unchanged, with one policy check:
a search cannot select by a flag that the folder's policy hides. When a folder's
`SEEN`, `FLAGGED` or `DRAFT` mode is `hidden`, a `gmail_query` that uses an
operator for that flag is denied with that flag as the domain code:

| Flag | Gmail operators |
| --- | --- |
| `SEEN` | `is:unread`, `is:read`, `label:unread`, `label:^u` |
| `FLAGGED` | `is:starred`, `label:^t`, `has:yellow-star` and the other star icons |
| `DRAFT` | `is:draft`, `in:drafts`, `label:^r` |

Gmail has no search operators for `ANSWERED` or `DELETED`. Detection also covers
the `in:`, `label:` and `l:` spellings and is deliberately broad, so a quoted
phrase such as `"is:unread"` is also denied in that folder.

Neither capability provides exact field equality. `from:` and the other address
operators are field searches, not strict parsed-address equality: they can match
a plus-tagged address or an address in a display name. `subject:` matches words in
the subject, not the entire subject.

`X-GM-RAW-PROTOTYPE-4` is an experimental server profile. As its server documents
it, `+Dino` matches a whole word and excludes `dinosaur`; `subject:`, `from:`,
`to:`, `cc:` and `bcc:` scope words to a field; and `AND`, `OR`, `NOT` and
parentheses combine predicates, for example `(+Dino OR +שלום) AND NOT subject:Dino`.
The profile rejects bare terms such as `Dino`, multi-word quoted phrases, `has:`, `in:` and
`label:`. Matching is case-insensitive but not a full Unicode casefold, and it
retains accents.

`gmail_query` accepts at most 4,096 UTF-8 bytes, rejects control characters and
preserves the supplied string, including whitespace. It is framed as one IMAP
string/literal and may be combined with ordinary typed filters using AND. Existing
account and folder policies and read-only selection still apply. Arbiter does
not search other folders based on text inside the query or filter results
locally. Rejected queries fail explicitly without a substring fallback.

Authentication uses the account's existing IMAP setup. This feature does not add
OAuth/token management or change credentials/TLS. Neither capability implies
pagination support. The first page retains complete matched counts within the
configured upstream response-byte budget. Nonzero offsets still require the
pagination extensions below. A query does not create a standing search subscription.

### Result windows

Message list and search accept `limit` (1–100, default 20) and `offset`
(nonnegative, default 0). Both use descending UID order. For example,
`limit: 100, offset: 200` requests the third 100-message window directly.
Responses include `offset`, `limit`, `matched_count`, `truncated`, and
`pagination_supported`. `truncated` means more matches follow the requested
window; increase `offset` by `limit` to continue until it is false.

### Search several folders or the account

`imap:search_messages` accepts `folder` as one exact server name or a nonempty
list of distinct exact names. Omit it to use the account default folder.
A string keeps the existing single-folder response. A list returns `results`
as a mapping keyed by each exact requested folder name:

```json
{"account": "personal", "folder": ["INBOX", "Sent"], "from_text": "store@example.com", "body": "invoice", "limit": 20}
```

```json
{"account": "personal", "results": {"INBOX": {"folder": "INBOX", "messages": [], "matched_count": 0, "truncated": false, "limit": 20, "offset": 0, "pagination_supported": true}, "Sent": {"folder": "Sent", "error": {"code": "upstream_timeout", "message": "IMAP operation timed out."}}}}
```

The example shows the response structure; ordinary pages and structured errors
also retain their existing account, filter, message, and retry metadata. A
one-element list still returns a mapping. Folder lists have no folder-count cap.
`limit` and `offset` apply independently to each folder, with the same upstream
pagination requirements. Duplicate or invalid names reject the call before any
search, so mapping entries cannot silently overwrite another requested folder.

Use `imap:search_account` to search the entire account explicitly. It accepts
the same filters and `limit_per_folder` (1–100, default 20):

```json
{"account": "personal", "from_text": "store@example.com", "body": "invoice", "limit_per_folder": 20}
```

This discovers all accessible, selectable server folders, including nested
folders, with no folder-count cap. It returns the same `results` mapping keyed
by exact folder name. Inaccessible folders and nonselectable containers are
excluded. Discovery runs afresh for every call; if it fails, the operation fails
rather than reporting an empty account. An empty account returns `results: {}`.
Policy preview performs read-only discovery but runs no searches.

Both multi-folder modes run the existing searches sequentially, including on
servers without `MULTISEARCH`. This saves client round trips, not upstream
searches. Large lists or accounts take longer and produce larger responses.
Each folder retains its authorization, messages, count, truncation, pagination
capability, or safe structured error. A denied or failed search does not prevent
the remaining searches. Check every mapped entry for errors; an error is not an
empty search result. Invalid shared inputs reject the whole call before searching.

Results keep account/folder/UID identity without merged ranking or Message-ID
deduplication. Continue a truncated folder with `search_messages`, using its
single folder name, the same filters, page size, and next `offset`. Searching
every folder does not download every matching message. There is no batch cursor,
storage, or shared snapshot across folders.

### Upstream pagination

Pagination reflects upstream capabilities. On servers advertising `ESEARCH`,
`SEARCHRES`, and `CONTEXT=SEARCH`, Arbiter counts and saves the matches within
that call's connection, then requests the native IMAP `PARTIAL` result window.
It reports `pagination_supported: true`, including for empty results. This uses
positive result positions supported by Dovecot 2.3 and does not require newer
negative-position partial search. Only the requested UID window is downloaded.

Servers without these extensions report `pagination_supported: false` for
`offset: 0`. They retain standard UID search, whose matching UID list must fit
the transport response limits. Nonzero offsets fail with
`pagination_not_supported`; Arbiter does not emulate upstream pagination.

Each call searches current mailbox contents and rechecks account/folder policy.
There is no cursor, persisted search session, expiration, or snapshot across
calls. Arrivals, deletions, moves, or a UIDVALIDITY reset can change the matches,
count, and positions between calls. Traversing a changing mailbox can therefore
repeat or miss messages; a complete traversal requires an unchanged result set.
`matched_count` comes from the successful UID search (or its last recount),
not an extra FETCH, and describes that call's results. It does not establish
historical completeness.

If concurrent expunges shrink a saved result between requests, Arbiter recounts
that same result and retries its requested window once. It does not repeat the text
query. If the result keeps shrinking, the operation fails instead of returning
an incomplete window.

List and search batch metadata for the selected UIDs. Preview requests group
messages with the same text section and remaining byte budget. Twenty messages
with a plain-text body in the same section need one metadata FETCH and one
preview FETCH. Different MIME sections or HTML fallbacks can require more
requests. Batching preserves each message's preview limit and uses `BODY.PEEK`
in a read-only mailbox session.

## Original Message Export

`imap:get_raw_message` accepts `account`, `message_id` (a folder-scoped IMAP
UID), and an optional `folder`. It exports the original RFC 822 bytes as a
one-time `message/rfc822` artifact named `message-<UID>.eml`. It requires folder
access and read permission, uses a read-only mailbox session and `BODY.PEEK`,
and does not mark the message read. Message, upstream response, and artifact
storage limits still apply. The operation is available only when the server
provides artifact storage.

The response contains source account/folder/UID, UTC `fetched_at`, and an
`artifact` descriptor with size, SHA-256, creation time, expiry, and a one-time
URL. The client also receives the standard `artifacts` entry with a
`content_url`; small messages are not inlined. Raw messages and attachments use
the same generic artifact delivery API. Process the artifact through the
existing `arbiter artifact with-temp` or `with-stdin` interfaces. Only save,
copy, or persist it locally when explicitly requested; use
`arbiter artifact save <url> <path>` to save the `.eml`.

The export preserves duplicate headers, signatures, line endings, and MIME
encoding without parsing or reserialization. The SHA-256 identifies the fetched
bytes; it does not authenticate a sender or prove earlier chain of custody.
Arbiter does not verify DKIM as part of export. Account/folder/UID identifies
the source at fetch time, not a durable identifier across mailbox UIDVALIDITY
changes. Parsed headers from `get_message` are not a substitute for raw export.

## Safe Error Context

Classified command failures include a safe `stage`, tagged `imap_status` when
available, and an allowlisted `imap_response_code` when recognized. Metadata
and preview parsing errors identify their stage and fail the operation; messages
are not silently skipped. Raw server response text, queries, mailbox names,
headers, and bodies are not included in this diagnostic context. These fields
help locate a failure; they do not diagnose a specific incident without evidence.

## Message Ids

Operations that target messages use a folder-scoped `message_id`. This is an
IMAP UID returned by `imap:list_messages` or `imap:search_messages`. A UID is
meaningful in the selected folder; pass the folder with the message id when
reading, moving, flagging, or deleting a message.

## Attachments

Each IMAP account has an operator-owned `limits.max_message_bytes`, defaulting
to 50 MiB (52,428,800 bytes). It limits the entire raw email, including encoded
attachments, before full-content retrieval and MIME parsing. The client validates
`RFC822.SIZE` metadata, requests content with bounded `BODY.PEEK`, and enforces
the cap on actual response bytes, rejecting oversized literals before reading
them. Server size estimates do not reject an otherwise valid message. Reading
does not mark the message seen.

An oversized message returns HTTP `403`, generic `policy_denied`, and IMAP
domain code `message_too_large`, with the configured maximum in error details.
Retry guidance is `transient: no` and `replay: safe`; increasing the limit is an
operator decision. Rejection does not change the mailbox. This IMAP limit is
independent of core artifact limits, which apply when storing an attachment.

`imap:list_messages` and `imap:search_messages` fetch message headers, flags, and
MIME structure without fetching full bodies or attachment content. Messages
larger than `max_message_bytes` remain visible in these results. Snippets use a
bounded `BODY.PEEK` of a text part, preferring plain text and falling back to HTML.
`limits.max_preview_bytes` defaults to 16 KiB (16,384 bytes) and bounds the total
transfer-encoded text fetched per message, including any HTML fallback.
Attachments and text nested inside attachment containers are excluded. A
normal text body marked `inline` remains eligible; inline parts with a filename
or Content-ID are excluded from previews as attachments. A
preview may end mid-character or mid-transfer-encoding sequence; it is a snippet,
not complete message content. Attachment-only messages have no snippet.

Metadata response framing and literals use a separate internal 50 MiB safety
budget. This budget is independent of `max_message_bytes` and is not a
configuration field. If an upstream response exceeds it, the operation returns
an upstream protocol error while the connection is closed before another
command is sent.

All IMAP commands, including startup, authentication, folder selection, SEARCH,
FLAGS and size queries, also have an operator-owned upstream-server response
budget. `limits.upstream_server.max_response_bytes` defaults to 64 MiB
(67,108,864 bytes). It counts complete response framing and literals before
large payload reads. Unsolicited responses retained by imaplib reduce the
available budget for subsequent commands; issuing another command cannot
replenish space occupied by those cached responses. An individual framing
read may consume one additional byte to detect overflow.

Overflow closes the connection before another command can be sent and returns
generic `upstream_protocol_error` with IMAP `response_too_large`, configured
`max_response_bytes` in details, `transient: no`, and `replay: unknown`. A command
that changes the mailbox may already have taken effect before its response
exceeds the limit; do not automatically replay it. The message and preview
limits remain independent: full-message and preview FETCHes share their
respective literal budgets. Batched preview FETCHes cap each literal at one
message's remaining preview budget and cap aggregate literals at the sum of
the requested budgets; each message's returned body is also checked separately.
Multiple matching full-body responses are rejected rather than returning an
arbitrary body.

These are transport byte budgets, not process-memory limits or a guarantee of
containment for hostile IMAP servers. Configured IMAP servers remain trusted;
sender-controlled email content remains untrusted.

List/search results include an `attachments` inventory from MIME metadata. Its
`size` is the server-reported **transfer-encoded** part size; obtaining the exact
decoded size requires explicit full-content retrieval. Part ids can be passed
to `imap:get_attachment` with the same folder and message id.

`imap:get_message` returns the message body plus an `attachments` inventory.
Each attachment entry includes a MIME-part id, filename, content type, decoded
size, disposition, content id, and the `inline` and `deleted` flags. Attachment bodies are
not returned by `imap:get_message`.

Thunderbird deleted-attachment placeholders remain in the inventory with
`deleted: true`. List/search summaries recognize the `text/x-moz-deleted` MIME
type from server metadata. Full message reads and attachment downloads also
recognize `X-Mozilla-Altered: AttachmentDeleted` (including its optional date).
Summaries do not fetch individual MIME headers, so a nonstandard placeholder
with only that header is identified when its full content is requested.
Downloading a deleted attachment fails with `code: not_found`,
`domain_code: attachment_deleted`, and a message that its original content is
unavailable. Arbiter does not deliver the placeholder bytes. A zero-byte size
alone does not mark an attachment as deleted; valid empty attachments remain
downloadable.

Fetch attachment content with `imap:get_attachment` when HTTP artifact delivery
is available. The operation materializes the attachment in the server's IMAP
plugin storage and returns a one-time HTTPS `content_url`. Use an explicit
artifact-aware client command with that returned URL to read the artifact;
request the attachment again if a new one-time URL is needed.

For a small textual artifact only, an agent can explicitly stream the artifact
to stdout:

```bash
arbiter artifact get 'https://127.0.0.1:8075/api/v1/artifacts/.../content?nonce=...' --stdout
```

For binary attachments, run an explicit reader command through the client so
the raw artifact bytes never enter stdout. Path-based tools can use a private
temp file that the client removes when the command exits:

```bash
arbiter artifact with-temp 'https://127.0.0.1:8075/api/v1/artifacts/.../content?nonce=...' -- pandoc '{}' -t plain
```

Stdin-based tools can receive the artifact bytes directly:

```bash
arbiter artifact with-stdin 'https://127.0.0.1:8075/api/v1/artifacts/.../content?nonce=...' -- pandoc -f docx -t plain -
```

When the user explicitly asks to save an attachment to a local file, use the
explicit save command:

```bash
arbiter artifact save 'https://127.0.0.1:8075/api/v1/artifacts/.../content?nonce=...' ./attachment.pdf
```

Do not use persistent saves as the default inspection path; prefer `with-temp`
or `with-stdin` for tool processing.

## Flags

`imap:mark_message_read` mutates the standard `\Seen` flag and requires
`read_write` access to that flag.

`imap:get_message_flags` shows flags that policy allows the caller to see.
`imap:update_message_flags` can add or remove flags only when policy grants
write access to those flags.

`imap:append_message` and SMTP sent-copy appends require `folder_append` on the
destination folder. Any flags supplied with the append, including the default
`\Seen` flag, also require `read_write` access in that folder's effective flag
policy.

`imap:save_draft` appends to the account's configured `DRAFTS` folder unless a
folder is supplied explicitly. It writes both `\Draft` and `\Seen`, so the
destination folder policy must grant `folder_append`, `DRAFT: read_write`, and
`SEEN: read_write`.

Static config checks warn when configured draft support is ambiguous or cannot
support `save_draft`. Live config checks also verify that the selected configured
Drafts folder exists on the upstream IMAP server.

## Managed drafts

When either [managed draft permission](./configure#managed-drafts) is enabled,
`imap:save_draft`, `smtp:save_email_draft` and `smtp:save_reply_draft` try to mark
new drafts in a `DRAFTS` folder with the plaintext IMAP keyword
`arbiter-managed`. Saving a draft does not require Trash. A verified save
returns `managed: true`, `message_id` (the IMAP UID) and `uid_validity`. If
Arbiter reports `managed: false`, the draft was saved without confirmed
management. Check the folder before saving again.

With read permission, `imap:get_message_flags` reports the current management
status and UIDVALIDITY in a managed Drafts folder. Use the exact account,
folder, message ID and UIDVALIDITY for subsequent changes. For example,
this JSON shows the arguments for `imap:update_draft`.

```json
{
  "account": "personal", "folder": "Drafts",
  "message_id": "42", "uid_validity": "73",
  "message": "Subject: Updated plans\r\n\r\nMeet at seven."
}
```

The plugin checks configuration and permissions. At execution Arbiter
requires an accessible, selectable Trash folder and checks that the specified
UID still has both `\Draft` and `arbiter-managed` in the same Drafts mailbox.
A changed UIDVALIDITY or missing marker prevents the operation.

- `imap:update_draft` takes the **complete** replacement message, including any
  headers and attachments to retain. It requires normal draft save permissions.
  Arbiter verifies the new UID and flags, rechecks the original and moves it to
  Trash. Use the new `message_id` for later changes. Nothing is sent.
- `imap:delete_draft` takes the same identifiers without `message` and moves
  the original to Trash. Neither operation falls back to permanent deletion.

Replacement is not atomic. A failed verification or move can leave two drafts.
Inspect Drafts and Trash before retrying an uncertain operation.

The keyword is shared by all callers. Other mail clients can read, copy,
remove or forge it. A human edit that preserves the marker can leave the draft
manageable. Arbiter reserves the keyword from ordinary flag operations.
Use this feature only with trusted mailbox clients.

## Delete To Trash

Non-permanent `imap:delete_message` uses an accessible configured TRASH folder
when delete is allowed. Moving a message into a folder marked `kind: TRASH` is
also treated as a delete policy decision for the source folder.

Before a generic move into configured TRASH, Arbiter fetches the exact source
UID's flags. It refuses the move if the flags cannot be verified or already
include `arbiter-deleted`. A move out of Trash preserves that marker, so a later
generic move back into Trash is refused. Use `imap:delete_message` to start a
new delete lifecycle.

On servers with UIDPLUS or IMAP4rev2, a successful MOVE needs a COPYUID mapping
for the requested UID before Arbiter reports it as moved. If COPYUID is absent,
the operation returns `partial_failure` with `delete_mapping_unknown` and
unsafe replay. The same uncertain result applies when COPYUID is malformed or
does not map the requested UID. A MOVE-only server can confirm a move with a
tagged OK response, but it cannot provide destination identifiers or undo.
An explicit MOVE BAD without COPYUID and a rejected fallback COPY are definite
rejections with safe replay. MOVE NO remains uncertain because it can follow
partial progress.

If delete is allowed but no accessible TRASH folder can be resolved, config
checks and live checks warn that `imap:delete_message` will permanently delete
messages for that account.

## Undeleting

Only `imap:delete_message` marks a moved message with `arbiter-deleted`.
For example, delete UID `42` from Work.

```bash
arbiter op run imap:delete_message --args '{"account":"bot","folder":"Work","message_id":"42"}'
```

Check `permanent` first. Permanent deletion has no undo. For a move,
`managed` means Arbiter verified the marker in Trash. If `undo_available`
is true, use the returned `destination_folder`, `destination_message_id`
and `destination_uid_validity`. The source UID can refer to unrelated mail
in Trash. For example, if the destination values are `Trash`, `142` and `73`, run

```bash
arbiter op run imap:undelete_message --args '{
  "account": "bot", "folder": "Trash", "message_id": "142", "uid_validity": "73"
}'
```

Arbiter rechecks [permission and folder access](./configure#enable-undelete),
UIDVALIDITY and the marker. Only `imap:delete_message` sets
`arbiter-deleted`. A generic move into configured Trash refuses a message that
already has this marker or whose flags cannot be verified. Discarded drafts and
older unmarked mail do not qualify. A purged message cannot be restored. Other
IMAP clients can copy or forge markers. Use this feature only with trusted
mailbox clients.

The same [restore destination and cleanup rules](#restore-destinations)
apply to Trash. For the example above, a verified Work origin sends the
message back to Work.

- If a move succeeded without reliable mapping or marker verification, inspect
  Trash and refresh its identifiers. Never guess a UID or repeat the deletion.
  A copy followed by source cleanup can succeed without native restore support.
- For an uncertain move or incomplete copy cleanup, inspect both folders before
  retrying. If restoration reports `status: moved` with incomplete
  cleanup, inspect the mapped destination message and do not repeat the move.

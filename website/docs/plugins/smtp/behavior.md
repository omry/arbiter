---
title: Behavior
---

SMTP sending is policy-gated before Arbiter opens an SMTP transaction. The
caller selects a configured account and message payload; Arbiter supplies the
transport, credentials, sender identity, recipient checks, rate limits, and
safe retry handling from deployment config.

## Preview and choose an action

Start with `arbiter op list smtp` and `arbiter op desc smtp:preview_reply`.
For example, to reply to UID `42` in the personal account's inbox, run

```bash
arbiter op run smtp:preview_reply --args '{
  "account": "personal", "folder": "INBOX", "message_id": "42",
  "text_body": "Sounds good!"
}'
```

The preview reads the original with IMAP read permission and leaves flags
unchanged. It uses no send quota or retry key. An abbreviated result might be

```json
{
  "from": "Arbiter <agent@example.com>",
  "to": ["support@example.org"],
  "cc": ["bob@example.org"],
  "bcc": [],
  "subject": "Re: Dinner",
  "text_body": "Sounds good!\n\nalice@example.org wrote:\n> Dinner at 7?",
  "html_body": null,
  "in_reply_to": "<original@example.org>",
  "references": ["<original@example.org>"],
  "attachments": [],
  "send": {"allowed": true},
  "effects": {
    "sent_copy": {"planned": true, "account": "personal", "folder": "Sent", "on_failure": "warn"},
    "mark_answered": {"planned": false, "reason": "IMAP policy does not allow marking Answered."}
  },
  "draft": {"allowed": true, "account": "personal", "folder": "Drafts", "on_repeat": "append"},
  "warnings": ["Reply-To differs from From (alice@example.org)."],
  "preview_digest": "<digest from this preview>"
}
```

Review the complete bodies and every recipient, including Bcc. The
`recipients` list explains the role and origin of each reply address.
`send.allowed` checks the current envelope, rate limit and required Sent
destination. A denial includes `why_not` and `failed_gate`. Planned effects
describe what Arbiter will attempt after successful submission. The preview
cannot predict provider-side actions or guarantee delivery.

### Choose a display format

For both `smtp:preview_email` and `smtp:preview_reply`, the client chooses
`preview_format` according to what it can display. Omit it or use `json` for
the original structured result. Each of the other formats returns only
`rendered_preview` and the same `preview_digest`. The digest covers the
complete message, including any body the selected view omits.

| Format | What the client displays |
| --- | --- |
| `text` | Plain text with labeled headers, warnings and inline quoted history. Arbiter converts HTML to text only if there is no plain text body. |
| `html` | A self-contained HTML document with basic formatting and expandable quoted history. If there is no HTML body, Arbiter escapes the plain text and preserves line breaks. |

To display a reply in a terminal, extract the text with `jq`. Keep the full JSON response if you also need the digest.

```bash
arbiter op run smtp:preview_reply --args '{
  "account": "personal", "folder": "INBOX", "message_id": "42",
  "text_body": "Sounds good!", "preview_format": "text"
}' | jq -r '.result.rendered_preview'
```

An HTML client can request a formatted preview of a new message.

```bash
arbiter op run smtp:preview_email --args '{
  "account": "personal", "to": ["alice@example.org"], "subject": "Dinner",
  "html_body": "<p>See you at <strong>7 pm</strong>.</p>",
  "preview_format": "html"
}'
```

Display the HTML `result.rendered_preview` in a separate, sandboxed document.
It omits scripts, styles and remote images and shows link targets as inactive
text. When both bodies are supplied, each view shows only its own version.
Request the other format separately or use `json` to inspect both original
bodies. Treat previews as private because they include Bcc recipients and
may include earlier mail.

### Send or save

Choose **one** action. Keep the original message arguments and the returned
`preview_digest`. Omit `preview_format` and never use the rendered view as
the outgoing body. For example, to leave final sending to a person, run

```bash
arbiter op run smtp:save_reply_draft --args '{
  "account": "personal", "folder": "INBOX", "message_id": "42",
  "text_body": "Sounds good!", "preview_digest": "<digest from this preview>"
}'
```

- **Draft** — `save_reply_draft` requires the digest. It appends the composed
  message, including Bcc and threading headers, to the matching account's
  configured `DRAFTS` folder. It requires the same access, `folder_append`,
  `DRAFT` and `SEEN` permissions as [IMAP drafts](../imap/behavior).
  SMTP recipient and count restrictions apply. Send rate and Sent-copy
  readiness do not block a draft. The result includes `status: draft_saved`,
  `submitted: false` and the destination folder. There is no SMTP submission,
  Sent copy or Answered update. Open the draft in your mail client to edit
  or send it. Each call appends another draft. Check the folder before
  repeating a save with an uncertain outcome. With managed-draft support, the
  result may also include `managed`, `message_id` and `uid_validity`. An
  unverified save includes a `warning`. See
  [managed drafts](../imap/behavior#managed-drafts) for these fields and how
  to edit a saved draft with `imap:update_draft`.
- **Send** — Use `smtp:reply_email` with the preview inputs, digest and a
  unique `idempotency_key`. The digest is optional for sending. Supply it to
  reject changes to content, source, recipients or planned effects before
  submission. On `preview_changed`, preview again and review the changes.
  Arbiter always rechecks current policy. A digest does not grant permission.

For a new message, use `smtp:preview_email` with the message fields of
`smtp:send_email` (account, To, subject, at least one body, optional Cc and
Bcc). Choose `smtp:save_email_draft` or `smtp:send_email` in the same way.
Preview operations accept neither retry keys nor digests.

## Reply rules

- `message_id` is an IMAP UID. Arbiter reads the named folder of the
  same account. The result's `source` includes the UID, folder, account,
  mailbox UID validity, original message fingerprint and RFC Message-ID.
  Static operation checks leave composition pending. Use a preview to
  check the actual recipients.
- By default, `reply_all: true` uses Reply-To or From, then original To
  and Cc in their respective roles. It excludes the sender identity and
  configured aliases and keeps the first occurrence of each address,
  ignoring case. It never infers Bcc. With `reply_all: false` only the
  direct target remains. For mail from your own identity, the direct
  targets are the original To recipients. Reply-all also includes Cc.
- `remove` drops addresses from all inferred roles. Then `add_to`, `add_cc`
  and `add_bcc` add explicit recipients in that order. Each field takes a
  list of individual addresses. To move an address, remove it and add it
  in the desired role. Keep at least one To recipient. Watch for warnings
  about redirects, lists and sharing quoted history.
- Supply `text_body`, `html_body` or both. By default Arbiter quotes the
  original below the reply with attribution. It prefers plain text and
  extracts text from HTML when needed. HTML replies escape the quoted
  text inside a block quote. Use `quote: false` to omit it. Original
  attachments are excluded. Outgoing attachments are not supported yet.
- Leading `Re:`, `AW:`, `FW:`, `Fwd:` and `WG:` markers collapse to one
  `Re:`. For example, `AW: Fwd: WG: Dinner` becomes `Re: Dinner`.
  `Forward planning` becomes `Re: Forward planning`.
- Arbiter requires one valid original Message-ID in `<local@domain>`
  dot-atom form. A missing, malformed or duplicate ID stops composition
  with `invalid_reply_message_id`. In-Reply-To uses that ID. Arbiter keeps
  distinct valid IDs from a single References header in order and appends
  the parent once. It warns and skips malformed entries, including an ID
  split across lines. A line break between IDs is fine. If References is
  absent, one valid In-Reply-To can supply the history. Duplicate headers,
  comments, quoted strings or entirely invalid history leave only the
  parent and a warning.

After submission, the reply result reports `submitted: true`, the new
`message_id`, `source`, `sent_copy` and `mark_answered`. Arbiter attempts
the Answered update only with writable `ANSWERED` permission. It checks
mailbox UID validity again before writing. A skipped or failed update does
not undo submission. A required Sent-copy failure reports both steps
separately. Reuse the same key, digest and arguments for retries. The
source must remain readable. A changed source or composed payload conflicts
with the key. A replay does not submit again or repeat the flag update.
With a digest, a retry can only append to the previously approved Sent
destination. A skipped copy in the approved plan stays skipped.

## Sent Copies

By default, SMTP attempts to save a copy of successfully submitted messages to
IMAP Sent mail when the destination can be resolved unambiguously. The SMTP
account id is reused as the IMAP account id. For example,
`smtp:send_email(account="personal")` only considers `imap.personal`.

Arbiter serializes the message once and uses those same bytes for SMTP DATA and
the IMAP append, so the Sent copy matches what was submitted to the SMTP server.

Normal configuration is to mark exactly one folder on the matching IMAP account
as `kind: SENT`:

```yaml
folders:
  Sent:
    description: Sent mail.
    kind: SENT
```

If there is no matching IMAP account, no `kind: SENT` folder, or multiple
`kind: SENT` folders, the sent copy is skipped unless a folder override is set
on the SMTP account:

```yaml
sent_copy:
  folder: "Sent Messages"
```

SMTP policy controls whether sent-copy is attempted and how failures are
reported:

```yaml
sent_copy:
  enabled: true
  on_failure: warn  # warn | fail
```

`sent_copy.enabled` authorizes only Arbiter's internal copy of a successfully
submitted SMTP message. It does not grant agents general IMAP append access.
Direct `imap:append_message` and `imap:save_draft` still require their separate
IMAP `folder_append` permission. Existing explicit append grants remain valid.

The managed copy requires access to the matching IMAP account and destination
folder, plus `SEEN: read_write` because Arbiter appends the copy as seen. It does
not require `folder_append: allow`. For example, this IMAP policy permits the
configured SMTP copy while denying direct appends to Sent:

```yaml
folders:
  Sent:
    folder_append: deny
    system_flags:
      SEEN: read_write
```

The generated IMAP policy separately allows direct append to Sent; change that
rule to `deny` if you want only managed Sent copies. SMTP's enabled default and
existing IMAP policy files are not changed by the Sent-copy switch.

Arbiter checks destination access and flag permissions before SMTP submission
and checks them again before the IMAP append. An unresolved or denied destination
is handled according to `on_failure`; disabling Sent copies skips these checks
and the copy entirely.

With `on_failure: warn`, SMTP submission success remains success and the
operation result includes `sent_copy.status: failed`, `skipped`, or `unknown`.
`unknown` means the IMAP append may have succeeded before its outcome was lost.
With `on_failure: fail`, Arbiter fails before SMTP submission when the destination
cannot be resolved. If SMTP succeeds but IMAP append fails, the operation fails
with an explicit error; the email has already been submitted and cannot be
unsent.

## Safe Retries

SMTP envelope addresses must be ASCII because the client does not request
SMTPUTF8. Unicode display names and message content remain supported. Unsupported
envelope addresses are rejected before reserving a retry key.

Sending email is not reversible, so retries need a way to avoid accidentally
sending the same message twice. Arbiter does this with a caller-provided retry
key. This is the behavior the config calls `idempotency`.

Provide `idempotency_key` when retrying a send. The SMTP plugin stores keyed
records in its plugin data directory and replays a successful result for the
same key and payload until the retry record expires.

While the original retry record remains valid, a retry with the same
`idempotency_key` and payload does not submit the message through SMTP again.
After a definitive Sent-copy failure or a skipped copy without a digest, Arbiter reuses the
stored submitted message bytes and retries only the IMAP Sent copy. Until that
retry succeeds or the record expires, the record can contain the submitted
message bytes.

Failures during connection or session setup happen before SMTP submission and
release the retry key. Transport failures during submission retain the key
because delivery may already have occurred. If repeated or case-colliding
recipient addresses produce refusals after DATA, the server response cannot prove that
every occurrence was rejected; Arbiter reports an uncertain delivery outcome
and retains the key to prevent an accidental resend.

A 421 reply during RCPT processing stops the transaction before DATA, so no
message is submitted and the retry key is released. In that error's details,
`not_submitted_count` covers the entire recipient list, while `rejected_count`
counts only distinct addresses explicitly refused before the abort. These
counts overlap: recipients not processed, or accepted at RCPT before the abort,
are also included in `not_submitted_count`.

An uncertain append has `sent_copy.status: unknown`. Keyed replay preserves
that outcome and does not repeat the append, since the copy may already exist.
Inspect the destination before attempting recovery. Arbiter does not
automatically retry operations.

Arbiter stores SMTP idempotency records under the SMTP plugin's server-managed
writable data directory. Operators control persistence by preserving plugin data;
callers only provide retry keys.

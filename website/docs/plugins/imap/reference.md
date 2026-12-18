---
title: Reference
---

## Config Schemas

Hydra validates IMAP account and policy config against these schemas during
config composition, including values supplied through command-line overrides.

IMAP account config is registered as `arbiter/account/imap/schema`:

```python
class MailTlsMode(str, Enum):
    none = "none"
    starttls = "starttls"
    implicit = "implicit"


class IMAPFolderKind(str, Enum):
    INBOX = "INBOX"
    ALL = "ALL"
    ARCHIVE = "ARCHIVE"
    ACTIVE_ARCHIVE = "ACTIVE_ARCHIVE"
    DRAFTS = "DRAFTS"
    FLAGGED = "FLAGGED"
    JUNK = "JUNK"
    QUARANTINE = "QUARANTINE"
    SENT = "SENT"
    TRASH = "TRASH"


@dataclass
class IMAPFolderConfig:
    description: str = ""
    kind: IMAPFolderKind | None = None


@dataclass
class IMAPUpstreamServerLimitsConfig:
    max_response_bytes: int = 64 * 1024 * 1024


@dataclass
class IMAPLimitsConfig:
    max_message_bytes: int = 50 * 1024 * 1024
    max_preview_bytes: int = 16 * 1024
    upstream_server: IMAPUpstreamServerLimitsConfig = field(
        default_factory=IMAPUpstreamServerLimitsConfig
    )


@dataclass
class IMAPConfig(Policy):
    policy: str = "bot"
    description: str = ""
    guidance: str = ""
    host: str = "localhost"
    port: int = 993
    username: str = ""
    password: str = ""
    tls: MailTlsMode = MailTlsMode.implicit
    verify_peer: bool = True
    timeout_seconds: float = 30.0
    limits: IMAPLimitsConfig = field(default_factory=IMAPLimitsConfig)
    quarantine_undo_seconds: int = 120
    default_folder: str | None = None
    folders: dict[str, IMAPFolderConfig] = field(default_factory=dict)
```

IMAP policy config is registered as `arbiter/policy/imap/schema`:

```python
class IMAPFlagMode(str, Enum):
    hidden = "hidden"
    read_only = "read_only"
    read_write = "read_write"


@dataclass
class IMAPFolderNameRuleConfig:
    allow_exact: str | None = None
    allow_regex: str | None = None


@dataclass
class IMAPFolderRenameRuleConfig:
    source: IMAPFolderNameRuleConfig = field(default_factory=IMAPFolderNameRuleConfig)
    destination: IMAPFolderNameRuleConfig = field(default_factory=IMAPFolderNameRuleConfig)


@dataclass
class IMAPAccessPolicyConfig(Policy):
    folder_access: IMAPFolderAccessConfig = field(default_factory=IMAPFolderAccessConfig)
    operation_defaults: IMAPFolderPolicyDefaultsConfig = field(
        default_factory=IMAPFolderPolicyDefaultsConfig
    )
    folders: dict[str, IMAPFolderOperationPolicyConfig] = field(default_factory=dict)
    create_folders: list[IMAPFolderNameRuleConfig] = field(default_factory=list)
    rename_folders: list[IMAPFolderRenameRuleConfig] = field(default_factory=list)
    delete_folders: list[IMAPFolderNameRuleConfig] = field(default_factory=list)
```

System flag fields use OmegaConf missing values so folder policy overrides can
set only the flags they change. `operation_defaults` supplies the complete
baseline policy.

## Folder Pattern Syntax

When several entries match, [declaration order](./behavior#folder-metadata)
determines which value wins for each field, even for exact folder names.

Folder keys in account metadata can be literal names or patterns. Pattern
matching covers the full folder name. `.` is a hard segment delimiter for the
default matchers:

- `*` matches zero or more non-dot characters.
- `?` matches one non-dot character.
- `[0-9]` style character classes match one character.
- `{name}` is shorthand for a named one-segment wildcard capture.
- `**` inside an explicit capture intentionally spans dots.

Named captures can be referenced in metadata strings. For example,
`Archives.{year}` matches `Archives.2026`, with `{year}` bound to `2026`.

Capture names ending in `?` are optional. When an optional capture is followed
by a literal `.`, the capture and delimiter are optional together. For example,
`Archives.{**:prefix?}.{[0-9][0-9]*:year}` matches both `Archives.2026` and
`Archives.2020-2029.2026`, with `{year}` bound to the final numeric segment.

## Enforcement

The IMAP policy gates:

- folder access
- [folder creation](./configure#allow-folder-creation) for exact names or regular expressions in `create_folders`, empty by default
- [folder renaming](./configure#allow-folder-renaming) for paired source and destination selectors in `rename_folders`, empty by default
- [folder deletion](./configure#allow-folder-deletion) for exact names or whole-name regular expressions in `delete_folders`, empty by default
- read
- search
- move
- [quarantine](./behavior#quarantine) for one message, denied by default. Undo requires the receipt and current source permission.
- [undelete](./behavior#undeleting) for one marked Trash message to its recorded folder or INBOX, denied by default
- [unarchive](./behavior#unarchiving) for one marked archive message to its recorded folder or INBOX, denied by default
- [archive](./behavior#archiving) for one UID or a list of up to 500 in the same source folder, requires native UID MOVE, denied by default
- delete
- mark read/unread
- append
- save draft
- [update and delete managed drafts](./behavior#managed-drafts), each denied by default
- standard flag visibility and mutation
- configured user flag visibility and mutation

When exposed, `imap:get_attachment` and `imap:get_raw_message` are read-only
and governed by the effective `read` decision for the selected folder.

Inspect an account and the arguments for a move without moving mail.

```bash
arbiter plugins imap account bot
arbiter op desc imap:move_message
```

These commands show account settings and the operation schema. The CLI
does not provide a dry run for a specific payload. `arbiter op run` executes
the operation if the request passes its checks.

## Config Checks

| Command | What it checks | Contacts IMAP? |
| --- | --- | --- |
| `arbiter-server config check` | Static IMAP account, folder metadata, and policy validity. | No |
| `arbiter-server config check --live` | Static checks plus configured account readiness against the server. | Yes |

Static IMAP checks:

| Check | Failure or warning |
| --- | --- |
| policy has valid folder access rules and folder policy patterns | config check issue |
| `default_folder` resolves through account metadata and policy | config check issue |
| configured folder keys resolve through metadata and policy | config check issue |
| at most one literal, dedicated `QUARANTINE` folder and a nonnegative integer `quarantine_undo_seconds` | config check issue |
| quarantine permission granted without a destination | warning |
| at most one `ACTIVE_ARCHIVE` entry, with a literal name or one `{year}` placeholder | config check issue |
| all configured folders are denied | warning |
| delete is allowed but no accessible configured TRASH folder exists | warning; `delete_message` falls back to permanent deletion |
| literal `Drafts` folder exists but is not marked `kind: DRAFTS` | warning |
| multiple configured `DRAFTS` folders exist | warning |
| selected configured `DRAFTS` folder is denied, cannot append, or cannot set `DRAFT`/`SEEN` flags | warning |

Live IMAP checks:

| Check | Notes |
| --- | --- |
| `connect` | Opens the configured IMAP connection. |
| `noop` | Verifies the authenticated session can issue a read-only command. |
| `examine` | Verifies accessible test folders can be selected read-only. |
| Quarantine | Checks the mailbox, native MOVE, UID mapping, cross-folder identity support, source permission and undo setting without moving mail. |
| `trash_destination` | Runs when delete is allowed for an accessible live folder; warns when no accessible live TRASH folder exists and deletes will be permanent. |
| `save_draft_destination` | Runs when an account has a configured `DRAFTS` folder; verifies the selected configured Drafts folder exists. |
| `draft_management` | Reports enabled operations, the plaintext marker and Trash destination, or explains missing policy, folders or server capabilities. Read-only checks cannot prove that a keyword survives a write. |

Without `--fix`, the live check is read-only. It lists
folders, probes selected folders with read-only examine behavior, and does not
move, delete, append, or flag messages.

### Repair missing folders

Start with the static check. Then check the selected account against the server.

```bash
arbiter-server config check --plugin imap --account bot
arbiter-server config check --live --plugin imap --account bot
```

The report identifies each missing literal folder, its kind and the operations
that need it. Optional folders can remain absent. Check your provider's folder
names first. For example, if the provider already stores deleted mail in
`Deleted Items`, map that folder as `TRASH` instead of creating a second Trash.
Creating an ordinary folder does not assign a provider's special-use role.

To create the missing folders, run the following command and review the account
and every folder name in the preview.

```bash
arbiter-server config check --live --plugin imap --account bot --fix
```

Type `yes` to approve the entire list. Any other response or end of input
cancels without writing. Repair requires all three options shown before
`--fix`. It cannot edit configuration, move messages, rename or delete folders,
or grant agents folder management permissions.

Only explicitly named, accessible `DRAFTS`, `TRASH`, `SENT`, `ARCHIVE`,
`ACTIVE_ARCHIVE` and `JUNK` folders are candidates. Drafts and Sent also
require `folder_append: allow`. A Trash folder can support managed drafts even
when general deletion is denied. The check skips INBOX, the default folder,
patterns, yearly templates, and listed but unselectable folders. It never
creates parents implicitly. For a nested folder, first configure and create
any missing parent separately. Repair reports non-ASCII folder names as
unsupported and continues with the other eligible folders.

The command reports each result and checks the account again. A failed
creation returns a nonzero exit status. Successful creations remain in place.
Review any remaining warnings, then rerun the command if needed. Existing
folders are left alone.

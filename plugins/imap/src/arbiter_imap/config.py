from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import re
from typing import Any, cast

from arbiter_server.config import Policy
from hydra.core.config_store import ConfigStore
from omegaconf import MISSING


class MailTlsMode(str, Enum):
    none = "none"
    starttls = "starttls"
    implicit = "implicit"


MANAGED_DRAFT_FLAG = "arbiter-managed"
ARCHIVED_FLAG = "arbiter-archived"
DELETED_FLAG = "arbiter-deleted"
RESERVED_FLAGS = {MANAGED_DRAFT_FLAG, ARCHIVED_FLAG, DELETED_FLAG}


class IMAPFlagMode(str, Enum):
    hidden = "hidden"
    read_only = "read_only"
    read_write = "read_write"


class IMAPSystemFlag(str, Enum):
    SEEN = r"\Seen"
    FLAGGED = r"\Flagged"
    ANSWERED = r"\Answered"
    DELETED = r"\Deleted"
    DRAFT = r"\Draft"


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


class IMAPOperationDecision(str, Enum):
    allow = "allow"
    deny = "deny"


@dataclass
class IMAPFolderConfig:
    description: str = field(
        default="", metadata={"help": "Summary that agents see in the folder list."}
    )
    kind: IMAPFolderKind | None = field(
        default=None, metadata={"help": "Special purpose of the folder, if any."}
    )


@dataclass
class IMAPUpstreamServerLimitsConfig:
    max_response_bytes: int = field(
        default=64 * 1024 * 1024,
        metadata={"help": "Largest response to accept from the mail server."},
    )


@dataclass
class IMAPLimitsConfig:
    max_message_bytes: int = field(
        default=50 * 1024 * 1024,
        metadata={"help": "Largest message that agents can read."},
    )
    max_preview_bytes: int = field(
        default=16 * 1024, metadata={"help": "Largest message preview."}
    )
    upstream_server: IMAPUpstreamServerLimitsConfig = field(
        default_factory=IMAPUpstreamServerLimitsConfig,
        metadata={"help": "Limits for the connection to the mail server."},
    )


def validate_imap_limits(limits: IMAPLimitsConfig) -> None:
    for name in ("max_message_bytes", "max_preview_bytes"):
        value = getattr(limits, name)
        if type(value) is not int or value < 1:
            raise ValueError(f"IMAP limits.{name} must be a positive integer")
    value = limits.upstream_server.max_response_bytes
    if type(value) is not int or value < 1:
        raise ValueError(
            "IMAP limits.upstream_server.max_response_bytes must be a positive integer"
        )


@dataclass
class IMAPConfig(Policy):
    policy: str = field(
        default="bot",
        metadata={"help": "Policy that limits what agents can do with this account."},
    )
    description: str = field(
        default="", metadata={"help": "Summary that agents see in the account list."}
    )
    guidance: str = field(
        default="", metadata={"help": "Instructions for agents that use this account."}
    )
    host: str = field(
        default="localhost", metadata={"help": "Name or address of the mail server."}
    )
    port: int = field(
        default=993,
        metadata={"help": "Usually 993 with implicit and 143 with starttls."},
    )
    username: str = field(
        default="", metadata={"help": "Login name on the mail server."}
    )
    password: str = field(
        default="",
        metadata={"help": "Login password on the mail server.", "secret": True},
    )
    tls: MailTlsMode = field(
        default=MailTlsMode.implicit,
        metadata={
            "help": "How the connection is encrypted. none sends the password in clear text."
        },
    )
    verify_peer: bool = field(
        default=True,
        metadata={"help": "Refuse a mail server whose certificate is not valid."},
    )
    timeout_seconds: float = field(
        default=30.0, metadata={"help": "Seconds to wait for the mail server."}
    )
    limits: IMAPLimitsConfig = field(
        default_factory=IMAPLimitsConfig, metadata={"help": "Largest sizes to accept."}
    )
    quarantine_undo_seconds: int = field(
        default=120,
        metadata={
            "help": "Seconds during which an agent can undo a move to quarantine."
        },
    )
    default_folder: str | None = field(
        default=None,
        metadata={"help": "Folder to use when an agent does not name one."},
    )
    folders: dict[str, IMAPFolderConfig] = field(
        default_factory=dict,
        metadata={"help": "Descriptions and special purposes of folders."},
    )


@dataclass
class IMAPSystemFlagsPolicyConfig:
    SEEN: IMAPFlagMode = field(
        default=cast(IMAPFlagMode, MISSING), metadata={"help": "The message was read."}
    )
    FLAGGED: IMAPFlagMode = field(
        default=cast(IMAPFlagMode, MISSING),
        metadata={"help": "The message is starred."},
    )
    ANSWERED: IMAPFlagMode = field(
        default=cast(IMAPFlagMode, MISSING),
        metadata={"help": "The message was answered."},
    )
    DELETED: IMAPFlagMode = field(
        default=cast(IMAPFlagMode, MISSING),
        metadata={"help": "The message is marked for deletion."},
    )
    DRAFT: IMAPFlagMode = field(
        default=cast(IMAPFlagMode, MISSING),
        metadata={"help": "The message is a draft."},
    )


def default_imap_system_flags_policy() -> IMAPSystemFlagsPolicyConfig:
    return IMAPSystemFlagsPolicyConfig(
        SEEN=IMAPFlagMode.read_only,
        FLAGGED=IMAPFlagMode.read_only,
        ANSWERED=IMAPFlagMode.read_only,
        DELETED=IMAPFlagMode.read_only,
        DRAFT=IMAPFlagMode.read_only,
    )


@dataclass
class IMAPFolderAccessRuleConfig:
    allow_exact: str | None = field(
        default=None, metadata={"help": "Allow the folder with this name."}
    )
    deny_exact: str | None = field(
        default=None, metadata={"help": "Deny the folder with this name."}
    )
    allow_glob: str | None = field(
        default=None,
        metadata={"help": "Allow folders that match this pattern, such as Work/*."},
    )
    deny_glob: str | None = field(
        default=None,
        metadata={"help": "Deny folders that match this pattern, such as Private/*."},
    )
    allow_regex: str | None = field(
        default=None,
        metadata={"help": "Allow folders that match this regular expression."},
    )
    deny_regex: str | None = field(
        default=None,
        metadata={"help": "Deny folders that match this regular expression."},
    )
    allow_kind: IMAPFolderKind | None = field(
        default=None, metadata={"help": "Allow folders with this purpose."}
    )
    deny_kind: IMAPFolderKind | None = field(
        default=None, metadata={"help": "Deny folders with this purpose."}
    )


@dataclass
class IMAPFolderNameRuleConfig:
    allow_exact: str | None = field(
        default=None, metadata={"help": "Allow this folder name."}
    )
    allow_regex: str | None = field(
        default=None,
        metadata={"help": "Allow folder names that match this regular expression."},
    )


@dataclass
class IMAPFolderRenameRuleConfig:
    source: IMAPFolderNameRuleConfig = field(
        default_factory=IMAPFolderNameRuleConfig,
        metadata={"help": "Folders that agents can rename."},
    )
    destination: IMAPFolderNameRuleConfig = field(
        default_factory=IMAPFolderNameRuleConfig,
        metadata={"help": "New names that agents can use."},
    )


@dataclass
class IMAPFolderAccessConfig:
    rules: list[IMAPFolderAccessRuleConfig] = field(
        default_factory=list,
        metadata={"help": "Rules in order. They decide which folders agents can see."},
    )


@dataclass
class IMAPMovePolicyConfig:
    allowed: bool = field(
        default=False, metadata={"help": "Whether agents can move messages."}
    )
    to_exact: Any = field(
        default=None, metadata={"help": "Allowed destination folder names."}
    )
    to_glob: Any = field(
        default=None, metadata={"help": "Patterns for allowed destination folders."}
    )
    to_regex: Any = field(
        default=None,
        metadata={"help": "Regular expressions for allowed destination folders."},
    )
    to_kind: Any = field(
        default=None, metadata={"help": "Purposes of allowed destination folders."}
    )


@dataclass
class IMAPFolderOperationPolicyConfig:
    read: IMAPOperationDecision | None = field(
        default=None, metadata={"help": "Read messages."}
    )
    search: IMAPOperationDecision | None = field(
        default=None, metadata={"help": "List and search messages."}
    )
    move: Any = field(
        default=None, metadata={"help": "Move messages to other folders."}
    )
    archive: IMAPOperationDecision | None = field(
        default=None, metadata={"help": "Archive messages."}
    )
    unarchive: IMAPOperationDecision | None = field(
        default=None, metadata={"help": "Move messages back from the archive."}
    )
    undelete: IMAPOperationDecision | None = field(
        default=None, metadata={"help": "Restore deleted messages."}
    )
    quarantine: IMAPOperationDecision | None = field(
        default=None, metadata={"help": "Move suspicious messages to quarantine."}
    )
    mark_read: IMAPOperationDecision | None = field(
        default=None, metadata={"help": "Mark messages as read or unread."}
    )
    delete: IMAPOperationDecision | None = field(
        default=None, metadata={"help": "Delete messages."}
    )
    update_draft: IMAPOperationDecision | None = field(
        default=None, metadata={"help": "Change drafts that Arbiter saved."}
    )
    delete_draft: IMAPOperationDecision | None = field(
        default=None, metadata={"help": "Delete drafts that Arbiter saved."}
    )
    folder_append: IMAPOperationDecision | None = field(
        default=None, metadata={"help": "Add messages to a folder."}
    )
    system_flags: IMAPSystemFlagsPolicyConfig | None = field(
        default=None, metadata={"help": "Access to the standard message flags."}
    )
    user_flags: dict[str, IMAPFlagMode] | None = field(
        default=None, metadata={"help": "Access to other message flags, by name."}
    )


@dataclass
class IMAPFolderPolicyDefaultsConfig:
    read: IMAPOperationDecision = field(
        default=IMAPOperationDecision.allow, metadata={"help": "Read messages."}
    )
    search: IMAPOperationDecision = field(
        default=IMAPOperationDecision.allow,
        metadata={"help": "List and search messages."},
    )
    move: Any = field(
        default=False, metadata={"help": "Move messages to other folders."}
    )
    archive: IMAPOperationDecision = field(
        default=IMAPOperationDecision.deny, metadata={"help": "Archive messages."}
    )
    unarchive: IMAPOperationDecision = field(
        default=IMAPOperationDecision.deny,
        metadata={"help": "Move messages back from the archive."},
    )
    undelete: IMAPOperationDecision = field(
        default=IMAPOperationDecision.deny,
        metadata={"help": "Restore deleted messages."},
    )
    quarantine: IMAPOperationDecision = field(
        default=IMAPOperationDecision.deny,
        metadata={"help": "Move suspicious messages to quarantine."},
    )
    mark_read: IMAPOperationDecision = field(
        default=IMAPOperationDecision.deny,
        metadata={"help": "Mark messages as read or unread."},
    )
    delete: IMAPOperationDecision = field(
        default=IMAPOperationDecision.deny, metadata={"help": "Delete messages."}
    )
    update_draft: IMAPOperationDecision = field(
        default=IMAPOperationDecision.deny,
        metadata={"help": "Change drafts that Arbiter saved."},
    )
    delete_draft: IMAPOperationDecision = field(
        default=IMAPOperationDecision.deny,
        metadata={"help": "Delete drafts that Arbiter saved."},
    )
    folder_append: IMAPOperationDecision = field(
        default=IMAPOperationDecision.deny,
        metadata={"help": "Add messages to a folder."},
    )
    system_flags: IMAPSystemFlagsPolicyConfig = field(
        default_factory=default_imap_system_flags_policy,
        metadata={"help": "Access to the standard message flags."},
    )
    user_flags: dict[str, IMAPFlagMode] = field(
        default_factory=dict,
        metadata={"help": "Access to other message flags, by name."},
    )


@dataclass
class IMAPAccessPolicyConfig(Policy):
    folder_access: IMAPFolderAccessConfig = field(
        default_factory=IMAPFolderAccessConfig,
        metadata={"help": "Which folders agents can see."},
    )
    operation_defaults: IMAPFolderPolicyDefaultsConfig = field(
        default_factory=IMAPFolderPolicyDefaultsConfig,
        metadata={
            "help": "What agents can do in every folder, unless the folder has a different rule."
        },
    )
    folders: dict[str, IMAPFolderOperationPolicyConfig] = field(
        default_factory=dict, metadata={"help": "Different rules for single folders."}
    )
    create_folders: list[IMAPFolderNameRuleConfig] = field(
        default_factory=list, metadata={"help": "Folder names that agents can create."}
    )
    rename_folders: list[IMAPFolderRenameRuleConfig] = field(
        default_factory=list,
        metadata={"help": "Folders that agents can rename, and the new names."},
    )
    delete_folders: list[IMAPFolderNameRuleConfig] = field(
        default_factory=list, metadata={"help": "Folders that agents can delete."}
    )


USER_FLAG_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SYSTEM_FLAGS_BY_NAME = {flag.name: flag for flag in IMAPSystemFlag}
SYSTEM_FLAGS_BY_VALUE = {flag.value.lower(): flag for flag in IMAPSystemFlag}


def resolve_system_flag(flag_name: str) -> IMAPSystemFlag | None:
    return SYSTEM_FLAGS_BY_NAME.get(flag_name) or SYSTEM_FLAGS_BY_VALUE.get(
        flag_name.lower()
    )


def normalize_imap_flag_name(flag_name: str) -> str:
    system_flag = resolve_system_flag(flag_name)
    return system_flag.value if system_flag is not None else flag_name


def validate_user_flag_name(flag_name: str) -> None:
    if (
        not USER_FLAG_PATTERN.fullmatch(flag_name)
        or resolve_system_flag(flag_name) is not None
    ):
        raise ValueError(
            f"IMAP user flag name {flag_name!r} must be a non-system IMAP atom"
        )


def _resolved_flag_mode(mode: IMAPFlagMode | None) -> IMAPFlagMode:
    return mode if mode is not None and mode != MISSING else IMAPFlagMode.hidden


def _resolved_system_flag_mode(
    system_flags: IMAPSystemFlagsPolicyConfig | None,
    key: str | None,
) -> IMAPFlagMode | None:
    if key is None:
        return None
    if system_flags is None:
        return IMAPFlagMode.hidden
    return _resolved_flag_mode(getattr(system_flags, key))


def resolve_imap_flag_mode(
    policy: IMAPFolderPolicyDefaultsConfig | IMAPFolderOperationPolicyConfig,
    flag_name: str,
) -> IMAPFlagMode:
    system_flag = resolve_system_flag(flag_name)
    system_flag_mode = _resolved_system_flag_mode(
        policy.system_flags,
        system_flag.name if system_flag is not None else None,
    )
    if system_flag_mode is not None:
        return system_flag_mode
    if flag_name.startswith("\\"):
        return IMAPFlagMode.read_only
    user_flags = policy.user_flags or {}
    return user_flags.get(flag_name, IMAPFlagMode.hidden)


def register_configs(config_store: ConfigStore) -> None:
    config_store.store(
        group="arbiter/account/imap",
        name="schema",
        node=IMAPConfig,
        provider="arbiter-imap",
    )
    config_store.store(
        group="arbiter/policy/imap",
        name="schema",
        node=IMAPAccessPolicyConfig,
        provider="arbiter-imap",
    )

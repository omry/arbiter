from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import imaplib
from typing import Any, Callable, Protocol, TypeVar, cast

from hydra.core.config_store import ConfigStore

from arbiter_server.artifacts import PluginArtifactStore
from arbiter_server.decisions import AndDecision, DecisionResult
from arbiter_server.services import (
    CapabilityDescriptor,
    ConfigCheckError,
    ConfigCheckIssue,
    ConfigCheckWarning,
    OperationDescriptor,
    ServicePluginContext,
    ServiceRuntimeContext,
)
from arbiter_server.errors import (
    OperationError,
    PluginPolicyError,
    PluginValidationError,
)
from arbiter_server.version import distribution_version

from .annotations import AnnotationSupport
from .quarantine import QuarantineMove, UndoReceipts, quarantine_folder
from .archive import (
    Restore,
    UNARCHIVE,
    UNDELETE,
    ArchiveItem,
    ArchiveTarget,
    active_archive,
    archive_uids,
    restore_for_kind,
    unavailable,
)
from .config import (
    RESERVED_FLAGS,
    IMAPAccessPolicyConfig,
    IMAPConfig,
    IMAPFlagMode,
    IMAPFolderConfig,
    IMAPFolderKind,
    IMAPOperationDecision,
    IMAPSystemFlag,
    normalize_imap_flag_name,
    register_configs as register_imap_configs,
    resolve_system_flag,
    validate_user_flag_name,
    validate_imap_limits,
)
from .policy import (
    IMAPFolderResolution,
    IMAPPolicyResolver,
    IMAPResolvedFolderPolicy,
    folder_metadata_matches,
    validate_folder_name,
    validate_imap_policy,
)
from .errors import imap_operation_error
from .drafts import draft_guidance, is_managed
from .doctor import folder_findings
from .wire import validate_imap_string
from .criteria import SEARCH_FIELDS, normalize_search, search_flags
from .discovery import (
    folder_name_rules,
    public_account_config,
    public_policy_config,
    rename_rules,
)

from .runtime_policy import (
    _IMAPRuntimePolicyMixin,
    _PreparedAppend,
    permanent_delete_fallback_warning,
)

from .client import (
    FetchedIMAPMessage,
    IMAPAttachmentContent,
    IMAPOperationError,
    IMAPMessagePage,
)
from .mailbox import IMAPMailbox
from .operations import IMAP_OPERATION_DESCRIPTORS

SERVER_API_VERSION = "0.9"
IMAP_DRAFT_SYSTEM_FLAGS = (IMAPSystemFlag.DRAFT, IMAPSystemFlag.SEEN)
IMAP_DRAFT_FLAGS = (IMAPSystemFlag.DRAFT.name, IMAPSystemFlag.SEEN.name)
_IMAP_READ_OPERATIONS = frozenset(
    {
        "list_folders",
        "list_messages",
        "get_message",
        "get_raw_message",
        "get_attachment",
        "search_messages",
        "search_account",
        "search_folders",
        "get_message_flags",
    }
)


class IMAPClientProtocol(Protocol):
    def test_connection(
        self, *, folders: Sequence[str]
    ) -> dict[str, tuple[str | None, AnnotationSupport]] | None: ...

    def read_draft_flags(self, *, folder: str, uid: str) -> tuple[list[str], str]: ...

    def change_managed_draft(
        self,
        *,
        folder: str,
        uid: str,
        uid_validity: str,
        trash: str,
        replacement: bytes | None,
        flags: Sequence[str],
    ) -> dict[str, object]: ...

    def save_managed_draft(
        self, *, folder: str, message_bytes: bytes, flags: Sequence[str]
    ) -> dict[str, object]: ...

    def list_folders(self) -> list[IMAPMailbox]: ...

    def create_folder(self, name: str, resolver: IMAPPolicyResolver) -> None: ...

    def delete_folder(self, name: str) -> None: ...

    def rename_folder(
        self, source: str, destination: str, resolver: IMAPPolicyResolver
    ) -> None: ...

    def plan_folder_repairs(
        self, resolver: IMAPPolicyResolver
    ) -> dict[str, str | None]: ...

    def repair_folder(
        self, name: str, resolver: IMAPPolicyResolver
    ) -> tuple[bool, str]: ...

    def list_messages(
        self, *, folder: str, limit: int, offset: int = 0
    ) -> IMAPMessagePage: ...

    def get_message(self, *, folder: str, uid: str) -> FetchedIMAPMessage: ...

    def read_reply_source(self, *, folder: str, uid: str) -> tuple[bytes, str]: ...

    def mark_answered(self, *, folder: str, uid: str, uid_validity: str) -> None: ...

    def get_raw_message(self, *, folder: str, uid: str) -> bytes: ...

    def get_attachment(
        self,
        *,
        folder: str,
        uid: str,
        attachment_id: str,
    ) -> IMAPAttachmentContent: ...

    def search_messages(
        self,
        *,
        folder: str,
        query: str | None = None,
        limit: int,
        offset: int = 0,
        from_text: str | None = None,
        to_text: str | None = None,
        cc_text: str | None = None,
        subject: str | None = None,
        body: str | None = None,
        since: str | None = None,
        before: str | None = None,
        gmail_query: str | None = None,
        seen: bool | None = None,
    ) -> IMAPMessagePage: ...

    def archive_message(
        self, *, target: ArchiveTarget, uids: list[str]
    ) -> list[ArchiveItem]: ...

    def quarantine_move(
        self,
        *,
        source: str,
        destination: str,
        uid: str,
        undo: QuarantineMove | None = None,
        claim: Callable[[], None] | None = None,
    ) -> QuarantineMove: ...

    def move_to_trash(self, *, folder: str, uid: str, trash: str) -> ArchiveItem: ...

    def restore_message(
        self,
        *,
        restore: Restore,
        resolver: IMAPPolicyResolver,
        folder: str,
        uid: str,
        uid_validity: str,
    ) -> dict[str, object]: ...

    def move_message(
        self,
        *,
        source_folder: str,
        uid: str,
        destination_folder: str,
    ) -> None: ...

    def mark_message_read(self, *, folder: str, uid: str, read: bool) -> None: ...

    def get_message_flags(self, *, folder: str, uid: str) -> list[str]: ...

    def update_message_flags(
        self,
        *,
        folder: str,
        uid: str,
        add_flags: Sequence[str],
        remove_flags: Sequence[str],
    ) -> None: ...

    def delete_message(self, *, folder: str, uid: str) -> None: ...

    def append_message(
        self,
        *,
        folder: str,
        message_bytes: bytes,
        flags: Sequence[str] = (IMAPSystemFlag.SEEN.value,),
    ) -> None: ...


IMAPClientFactory = Callable[[IMAPConfig], IMAPClientProtocol]


def _format_exception_message(exc: BaseException) -> str:
    if isinstance(exc, OperationError):
        return exc.message
    if isinstance(exc, (imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError)):
        return imap_operation_error(exc, replay="unknown").message
    return "IMAP account check failed."


def _imap_live_auth_error(imap_config: IMAPConfig) -> str | None:
    has_username = bool(imap_config.username.strip())
    has_password = bool(imap_config.password)
    if has_username and not has_password:
        return "IMAP account missing password for live authentication check"
    if has_password and not has_username:
        return "IMAP account missing username for live authentication check"
    return None


def _accessible_trash_folders(
    resolver: IMAPPolicyResolver,
    folder_names: Sequence[str],
) -> list[IMAPFolderResolution]:
    trash_folders: list[IMAPFolderResolution] = []
    for folder_name in sorted(set(folder_names)):
        folder = resolver.resolve_folder(folder_name)
        if folder.metadata.kind is not IMAPFolderKind.TRASH:
            continue
        if folder.access.allowed:
            trash_folders.append(folder)
    return trash_folders


def _delete_allowed_folders(
    resolver: IMAPPolicyResolver,
    folder_names: Sequence[str],
) -> list[IMAPFolderResolution]:
    delete_folders: list[IMAPFolderResolution] = []
    for folder_name in sorted(set(folder_names)):
        folder = resolver.resolve_folder(folder_name)
        if not folder.access.allowed:
            continue
        if folder.policy.delete == IMAPOperationDecision.allow:
            delete_folders.append(folder)
    return delete_folders


def _delete_may_require_trash(
    resolver: IMAPPolicyResolver,
    folder_names: Sequence[str],
    policy: IMAPAccessPolicyConfig,
) -> bool:
    if policy.operation_defaults.delete == IMAPOperationDecision.allow:
        return True
    if any(
        folder_policy.delete == IMAPOperationDecision.allow
        for folder_policy in policy.folders.values()
    ):
        return True
    return bool(_delete_allowed_folders(resolver, folder_names))


def _has_trash_pattern(imap_config: IMAPConfig) -> bool:
    # Access to a pattern's literal spelling says nothing about live matches.
    return any(
        config.kind == IMAPFolderKind.TRASH and ("*" in name or "{" in name)
        for name, config in imap_config.folders.items()
    )


def _draft_folder_names(imap_config: IMAPConfig) -> list[str]:
    return [
        folder_name
        for folder_name, folder_config in imap_config.folders.items()
        if folder_config.kind is IMAPFolderKind.DRAFTS
    ]


def _preferred_draft_folder_name(folder_names: Sequence[str]) -> str:
    return sorted(
        folder_names,
        key=lambda name: (name.lower() != "drafts", name.lower()),
    )[0]


_OperationArgumentSpec = str | tuple[str, object]


IMAP_OPERATION_ARGUMENTS: Mapping[str, tuple[_OperationArgumentSpec, ...]] = {
    "list_messages": ("account", "folder", ("limit", 20), ("offset", 0)),
    "create_folder": ("account", "folder"),
    "delete_folder": ("account", "folder"),
    "rename_folder": ("account", "folder", "destination_folder"),
    "list_folders": ("account", "root", ("recursive", False)),
    "get_message": ("account", "message_id", "folder"),
    "get_raw_message": ("account", "message_id", "folder"),
    "get_attachment": ("account", "message_id", "attachment_id", "folder"),
    "search_messages": (
        "account",
        "folder",
        ("limit", 20),
        ("offset", 0),
        *SEARCH_FIELDS,
        "seen",
    ),
    "search_account": ("account", ("limit_per_folder", 20), *SEARCH_FIELDS, "seen"),
    "search_folders": ("account", "query", "root", ("recursive", True)),
    "archive_message": ("account", "message_id", "folder"),
    "quarantine_message": ("account", "message_id", "folder"),
    "undo_quarantine": ("account", "receipt"),
    "unarchive_message": ("account", "folder", "message_id", "uid_validity"),
    "undelete_message": ("account", "folder", "message_id", "uid_validity"),
    "move_message": ("account", "message_id", "destination_folder", "folder"),
    "mark_message_read": ("account", "message_id", "folder", ("read", True)),
    "get_message_flags": ("account", "message_id", "folder"),
    "update_message_flags": (
        "account",
        "message_id",
        "folder",
        ("add_flags", ()),
        ("remove_flags", ()),
    ),
    "append_message": (
        "account",
        "folder",
        "message",
        ("flags", (IMAPSystemFlag.SEEN.name,)),
    ),
    "save_draft": ("account", "message", "folder"),
    "update_draft": ("account", "message_id", "uid_validity", "message", "folder"),
    "delete_draft": ("account", "message_id", "uid_validity", "folder"),
    "delete_message": ("account", "message_id", "folder", ("permanent", False)),
}


def _operation_arguments(
    operation: str,
    arguments: Mapping[str, object],
) -> dict[str, object]:
    try:
        argument_specs = IMAP_OPERATION_ARGUMENTS[operation]
    except KeyError as exc:
        raise PluginValidationError(
            "imap", f"unknown IMAP operation: {operation}"
        ) from exc
    runtime_arguments: dict[str, object] = {}
    for spec in argument_specs:
        argument_name, default = spec if isinstance(spec, tuple) else (spec, None)
        runtime_arguments[argument_name] = arguments.get(argument_name, default)
    return runtime_arguments


_Result = TypeVar("_Result")


def _invoke_imap_operation(operation: str, invoke: Callable[[], _Result]) -> _Result:
    try:
        return invoke()
    except IMAPOperationError as exc:
        if operation in _IMAP_READ_OPERATIONS:
            raise OperationError(
                exc.code,
                exc.message,
                plugin=exc.plugin,
                domain_code=exc.domain_code,
                details=exc.details,
                transient="no" if exc.code == "not_found" else exc.transient,
                replay="safe",
            ) from None
        raise
    except OperationError:
        raise
    except (imaplib.IMAP4.error, OSError, UnicodeError) as exc:
        replay = "safe" if operation in _IMAP_READ_OPERATIONS else "unknown"
        raise imap_operation_error(exc, replay=replay) from None


class IMAPRuntime(_IMAPRuntimePolicyMixin):
    service_name = "imap"

    def __init__(
        self,
        accounts: Mapping[str, object],
        policies: Mapping[str, object],
        imap_client_factory: IMAPClientFactory | None = None,
        artifact_store: PluginArtifactStore | None = None,
    ) -> None:
        self._accounts = cast(Mapping[str, IMAPConfig], accounts)
        self._policies = cast(
            Mapping[str, IMAPAccessPolicyConfig],
            policies,
        )
        self._imap_client_factory = imap_client_factory
        self._artifact_store = artifact_store
        self._undo_receipts = UndoReceipts()
        for account in self._accounts.values():
            validate_imap_limits(account.limits)
            active_archive(account)
            quarantine_folder(account)
        self._validate_policy_references()

    def account_summaries(self) -> dict[str, object]:
        summaries: dict[str, object] = {}
        for account_name, account in sorted(self._accounts.items()):
            imap_policy = self._policies[account.policy]
            resolver = self._resolver(account)
            summaries[account_name] = {
                "description": account.description,
                "guidance": account.guidance,
                "policy": account.policy,
                "enabled": True,
                "message": self._message_summary(imap_policy),
                "create_folders": folder_name_rules(
                    imap_policy.create_folders, resolver.creation_allowed
                ),
                "delete_folders": folder_name_rules(
                    imap_policy.delete_folders, resolver.deletion_allowed
                ),
                "rename_folders": rename_rules(imap_policy, resolver),
            }
        return summaries

    def repair_folders(
        self, account: str, *, confirm: Callable[[Sequence[str]], bool]
    ) -> dict[str, tuple[bool, str]] | None:
        """CLI only. Never exposed by the operation catalog."""
        config = self._accounts[account]
        resolver = self._resolver(config)
        client = self._make_client(config)
        candidates = client.plan_folder_repairs(resolver)
        plan = tuple(name for name, problem in candidates.items() if problem is None)
        if plan and not confirm(plan):
            return None
        outcomes: dict[str, tuple[bool, str]] = {
            name: (False, problem)
            for name, problem in candidates.items()
            if problem is not None
        }
        for name in plan:
            try:
                outcomes[name] = client.repair_folder(name, resolver)
            except Exception as exc:
                outcomes[name] = (
                    False,
                    _format_exception_message(exc)
                    + " Check the folder before retrying.",
                )
        return outcomes

    def test_accounts(
        self,
        *,
        progress: Callable[[str], None] | None = None,
    ) -> dict[str, object]:
        results: dict[str, object] = {}
        for account_name, imap_config in sorted(self._accounts.items()):
            if progress is not None:
                progress(account_name)
            if auth_error := _imap_live_auth_error(imap_config):
                results[account_name] = {
                    "status": "failed",
                    "stage": "configuration",
                    "error_type": "ValueError",
                    "message": auth_error,
                }
                continue
            client = self._make_client(imap_config)
            warning_messages: list[str] = []
            try:
                server_mailboxes = client.list_folders()
                server_folders = [
                    mailbox.name for mailbox in server_mailboxes if mailbox.selectable
                ]
                issues = folder_findings(
                    imap_config, self._resolver(imap_config), server_mailboxes
                )
                if issues:
                    warning_messages.extend(issue.message for issue in issues)
                    warning_messages.append(
                        "If the provider uses another folder name, correct the mapping before creating a folder."
                    )
                folders = self._test_folders(account_name, imap_config, server_folders)
                drafts = _draft_folder_names(imap_config)
                save_draft_checked = (
                    bool(drafts) and _preferred_draft_folder_name(drafts) in folders
                )
                support = client.test_connection(folders=folders)
                (
                    trash_checked,
                    delete_warning,
                ) = self._test_delete_trash_destination(
                    account_name,
                    imap_config,
                    server_folders,
                )
            except Exception as exc:
                results[account_name] = {
                    "status": "failed",
                    "stage": "connect_auth_noop_examine",
                    "error_type": type(exc).__name__,
                    "message": "; ".join(
                        [_format_exception_message(exc), *warning_messages]
                    ),
                }
                continue
            target = quarantine_folder(imap_config)
            if not folders and not issues and not target:
                results[account_name] = {
                    "status": "skipped",
                    "stage": "connect_auth_noop",
                    "checks": ["connect", "noop"],
                    "reason": "no accessible IMAP folders to examine read-only"
                    + (
                        ". Draft management unavailable. Configure an accessible, selectable DRAFTS folder."
                        if support is not None
                        else ""
                    ),
                }
                continue
            if delete_warning:
                warning_messages.insert(0, delete_warning)
            guidance: list[str] = []
            if support is not None:
                resolver = self._resolver(imap_config)
                trashes = _accessible_trash_folders(resolver, server_folders)
                trash = trashes[0].name if trashes else None
                if not target:
                    guidance.append(
                        "Quarantine disabled. Configure one dedicated QUARANTINE folder."
                    )
                checked_drafts = False
                for name, (problem, annotations) in support.items():
                    folder = resolver.resolve_folder(name)
                    if name == target:
                        if problem:
                            warning_messages.append(
                                f"Quarantine unavailable. {problem}"
                            )
                        elif not any(
                            (source := resolver.resolve_folder(box)).access.allowed
                            and source.policy.quarantine is IMAPOperationDecision.allow
                            for box in server_folders
                        ):
                            guidance.append(
                                "Quarantine disabled. No accessible source allows quarantine."
                            )
                        else:
                            seconds = imap_config.quarantine_undo_seconds
                            undo = (
                                f"undo window {seconds}s"
                                if seconds
                                else "undo disabled"
                            )
                            guidance.append(
                                f"Quarantine supported, {undo}. MOVE and identity are verified on use."
                            )
                        continue
                    if restore := restore_for_kind(folder.metadata.kind):
                        guidance.append(f"{name}: {annotations.describe()}")
                        denial = restore.denial(resolver, name)
                        if denial:
                            guidance.append(
                                f"{name}: {restore.permission} disabled. {denial}"
                            )
                        elif problem:
                            warning_messages.append(
                                f"{name}: {restore.permission} unavailable or unverified: {problem}."
                            )
                        elif annotations.access == "unverified":
                            warning_messages.append(
                                f"{name}: Cannot verify the original folder. Restore requires a successful origin check."
                            )
                        else:
                            if annotations.access == "unsupported":
                                guidance.append(
                                    f"{name}: INBOX-only {restore.permission} for verified markers."
                                )
                            else:
                                guidance.append(
                                    f"{name}: {restore.permission} checks the recorded folder. Only an absent origin falls back to INBOX."
                                )
                            if not resolver.accessible("INBOX") or not any(
                                n.isascii() and n.upper() == "INBOX"
                                for n in server_folders
                            ):
                                warning_messages.append(
                                    f"{name}: INBOX fallback unavailable."
                                )
                        continue
                    checked_drafts = True
                    warn, hint = draft_guidance(folder, trash, problem)
                    (warning_messages if warn else guidance).append(hint)
                if not checked_drafts:
                    reason = "configure a folder with kind DRAFTS"
                    configured = _draft_folder_names(imap_config)
                    if configured:
                        name = _preferred_draft_folder_name(configured)
                        if not resolver.accessible(name):
                            reason = f"allow folder access to {name}"
                        elif name not in server_folders:
                            reason = f"ensure {name} exists and is selectable"
                        else:
                            reason = f"check the effective DRAFTS kind on {name}"
                    guidance.append(f"Draft management unavailable. Please {reason}.")
            messages = warning_messages + guidance
            results[account_name] = {
                "status": "warning" if warning_messages else "ok",
                **(
                    {"message": "\n".join(messages) if issues else "; ".join(messages)}
                    if messages
                    else {}
                ),
                "stage": (
                    "connect_auth_noop_examine" if folders else "connect_auth_noop"
                ),
                "checks": [
                    "connect",
                    "noop",
                    *(["examine"] if folders else []),
                    *(["trash_destination"] if trash_checked else []),
                    *(["save_draft_destination"] if save_draft_checked else []),
                    *(["draft_management"] if support is not None else []),
                ],
                "folders": folders,
            }
        return results

    def list_messages(
        self,
        account: str,
        folder: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, object]:
        imap_config, folder_resolution = self._resolve_context(
            "list_messages", account, folder
        )
        self._require_accessible(account, "list_messages", folder_resolution)
        self._require_operation(
            account,
            "list_messages",
            folder_resolution,
            folder_resolution.policy.read,
        )

        normalized_limit = self._normalize_limit(limit)
        normalized_offset = self._normalize_offset(offset)
        page = self._make_client(imap_config).list_messages(
            folder=folder_resolution.name,
            limit=normalized_limit,
            offset=normalized_offset,
        )
        return {
            "account": account,
            "folder": folder_resolution.name,
            "limit": normalized_limit,
            "offset": normalized_offset,
            "pagination_supported": page.pagination_supported,
            "matched_count": page.matched_count,
            "truncated": page.matched_count > normalized_offset + normalized_limit,
            "messages": [
                self._message_to_dict(
                    message, folder_resolution.policy, include_body=False
                )
                for message in page.messages
            ],
        }

    def _prepare_rename_folder(
        self, account: str, folder: str, destination_folder: str
    ) -> tuple[IMAPConfig, IMAPPolicyResolver]:
        config = self._resolve_account_config("rename_folder", account)
        try:
            for name in (folder, destination_folder):
                validate_folder_name(name, "rename_folders")
        except ValueError as exc:
            raise PluginValidationError("imap", str(exc)) from None
        resolver = self._resolver(config)
        if not resolver.rename_allowed(folder, destination_folder):
            raise PluginPolicyError(
                "imap",
                "Rename requires a matching source and destination rule, access to both ordinary folders and unchanged message permissions.",
                domain_code="operation_denied",
            )
        return config, resolver

    def rename_folder(
        self, account: str, folder: str, destination_folder: str
    ) -> dict[str, object]:
        config, resolver = self._prepare_rename_folder(
            account, folder, destination_folder
        )
        self._make_client(config).rename_folder(folder, destination_folder, resolver)
        return {
            "account": account,
            "folder": folder,
            "destination_folder": destination_folder,
            "renamed": True,
        }

    def _prepare_delete_folder(self, account: str, folder: str) -> IMAPConfig:
        config = self._resolve_account_config("delete_folder", account)
        try:
            validate_folder_name(folder, "delete_folders")
        except ValueError as exc:
            raise PluginValidationError("imap", str(exc)) from None
        if not self._resolver(config).deletion_allowed(folder):
            raise PluginPolicyError(
                "imap",
                "Folder deletion requires an accessible, unprotected name matching delete_folders.",
                domain_code="operation_denied",
            )
        return config

    def delete_folder(self, account: str, folder: str) -> dict[str, object]:
        config = self._prepare_delete_folder(account, folder)
        self._make_client(config).delete_folder(folder)
        return {"account": account, "folder": folder, "deleted": True}

    def _prepare_create_folder(
        self, account: str, folder: str
    ) -> tuple[IMAPConfig, IMAPPolicyResolver]:
        config = self._resolve_account_config("create_folder", account)
        try:
            validate_folder_name(folder, "create_folders")
        except ValueError as exc:
            raise PluginValidationError("imap", str(exc)) from None
        resolver = self._resolver(config)
        if not resolver.creation_allowed(folder):
            raise PluginPolicyError(
                "imap",
                "Folder creation requires an accessible, unprotected name matching create_folders.",
                domain_code="operation_denied",
            )
        return config, resolver

    def create_folder(self, account: str, folder: str) -> dict[str, object]:
        config, resolver = self._prepare_create_folder(account, folder)
        self._make_client(config).create_folder(folder, resolver)
        return {"account": account, "folder": folder, "created": True}

    def list_folders(
        self,
        account: str,
        root: str | None = None,
        recursive: bool = False,
    ) -> dict[str, object]:
        imap_config = self._resolve_account_config("list_folders", account)
        resolver = self._resolver(imap_config)
        normalized_root = self._normalize_folder_root(root)
        folder_items = self._folder_items(
            account,
            imap_config,
            resolver,
            root=normalized_root,
            recursive=recursive,
        )
        return {
            "account": account,
            "root": normalized_root,
            "recursive": recursive,
            "folders": folder_items,
        }

    def get_message(
        self,
        account: str,
        message_id: str,
        folder: str | None = None,
    ) -> dict[str, object]:
        imap_config, folder_resolution = self._resolve_context(
            "get_message", account, folder
        )
        self._require_accessible(account, "get_message", folder_resolution)
        self._require_operation(
            account, "get_message", folder_resolution, folder_resolution.policy.read
        )

        uid = self._normalize_message_uid(message_id)
        message = self._make_client(imap_config).get_message(
            folder=folder_resolution.name,
            uid=uid,
        )
        return {
            "account": account,
            "folder": folder_resolution.name,
            "message": self._message_to_dict(
                message,
                folder_resolution.policy,
                include_body=True,
            ),
        }

    def read_reply_source(
        self, account: str, folder: str, message_id: str
    ) -> tuple[bytes, str]:
        config, source = self._resolve_context("get_message", account, folder)
        self._require_accessible(account, "get_message", source)
        self._require_operation(account, "get_message", source, source.policy.read)
        uid = self._normalize_message_uid(message_id)
        return _invoke_imap_operation(
            "get_message",
            lambda: self._make_client(config).read_reply_source(
                folder=source.name, uid=uid
            ),
        )

    def mark_answered(
        self, account: str, folder: str, message_id: str, uid_validity: str
    ) -> None:
        prepared = self._prepare_update_message_flags(
            account=account,
            folder=folder,
            message_id=message_id,
            add_flags=("ANSWERED",),
            remove_flags=(),
        )
        self._require_decision(prepared.decision)
        self._make_client(prepared.imap_config).mark_answered(
            folder=prepared.folder.name, uid=prepared.uid, uid_validity=uid_validity
        )

    def get_raw_message(
        self,
        account: str,
        message_id: str,
        folder: str | None = None,
    ) -> dict[str, object]:
        imap_config, folder_resolution = self._resolve_context(
            "get_raw_message", account, folder
        )
        self._require_accessible(account, "get_raw_message", folder_resolution)
        self._require_operation(
            account, "get_raw_message", folder_resolution, folder_resolution.policy.read
        )
        if self._artifact_store is None:
            raise PluginValidationError(
                "imap",
                "get_raw_message requires server artifact storage; "
                "HTTP artifact delivery is unavailable",
            )
        if not self.artifact_delivery_available():
            self._artifact_store.require_available(replay="safe")

        uid = self._normalize_message_uid(message_id)
        content = self._make_client(imap_config).get_raw_message(
            folder=folder_resolution.name, uid=uid
        )
        fetched_at = datetime.now(timezone.utc).isoformat()
        source: dict[str, object] = {
            "account": account,
            "folder": folder_resolution.name,
            "message_id": uid,
            "fetched_at": fetched_at,
        }
        return {
            **source,
            **self._artifact_store.deliver(
                content=content,
                filename=f"message-{uid}.eml",
                content_type="message/rfc822",
                source=source,
                replay="safe",
            ),
        }

    def get_attachment(
        self,
        account: str,
        message_id: str,
        attachment_id: str,
        folder: str | None = None,
    ) -> dict[str, object]:
        imap_config, folder_resolution = self._resolve_context(
            "get_attachment", account, folder
        )
        self._require_accessible(account, "get_attachment", folder_resolution)
        self._require_operation(
            account,
            "get_attachment",
            folder_resolution,
            folder_resolution.policy.read,
        )
        if self._artifact_store is None:
            raise PluginValidationError(
                "imap",
                "get_attachment requires server artifact storage; "
                "HTTP artifact delivery is unavailable",
            )
        if not self.artifact_delivery_available():
            self._artifact_store.require_available(replay="safe")

        uid = self._normalize_message_uid(message_id)
        normalized_attachment_id = self._normalize_attachment_id(attachment_id)
        attachment_content = self._make_client(imap_config).get_attachment(
            folder=folder_resolution.name,
            uid=uid,
            attachment_id=normalized_attachment_id,
        )
        attachment = attachment_content.attachment
        return {
            "account": account,
            "folder": folder_resolution.name,
            "message_id": uid,
            "attachment": {
                "id": attachment.id,
                "filename": attachment.filename,
                "content_type": attachment.content_type,
                "size": attachment.size,
                "disposition": attachment.disposition,
                "content_id": attachment.content_id,
                "inline": attachment.inline,
                "deleted": attachment.deleted,
            },
            **self._artifact_store.deliver(
                content=attachment_content.content,
                filename=attachment.filename,
                content_type=attachment.content_type,
                source={
                    "account": account,
                    "folder": folder_resolution.name,
                    "message_id": uid,
                    "attachment_id": attachment.id,
                },
                replay="safe",
            ),
        }

    def artifact_delivery_available(self) -> bool:
        # An older server has no closed store, so its store has no such mark.
        return self._artifact_store is not None and getattr(
            self._artifact_store, "available", True
        )

    def search_messages(
        self,
        account: str,
        query: str | None = None,
        folder: str | list[str] | None = None,
        limit: int = 20,
        offset: int = 0,
        from_text: str | None = None,
        to_text: str | None = None,
        cc_text: str | None = None,
        subject: str | None = None,
        body: str | None = None,
        since: str | None = None,
        before: str | None = None,
        gmail_query: str | None = None,
        seen: bool | None = None,
    ) -> dict[str, object]:
        criteria = {
            "query": query,
            "from_text": from_text,
            "to_text": to_text,
            "cc_text": cc_text,
            "subject": subject,
            "body": body,
            "since": since,
            "before": before,
            "gmail_query": gmail_query,
        }
        if isinstance(folder, list):
            return self._search_folder_pages(
                "search_messages",
                account,
                self._normalize_search_folders(folder),
                limit,
                offset,
                criteria,
                seen,
            )
        imap_config, folder_resolution = self._resolve_context(
            "search_messages", account, folder
        )
        self._require_accessible(account, "search_messages", folder_resolution)
        self._require_operation(
            account,
            "search_messages",
            folder_resolution,
            folder_resolution.policy.search,
        )

        values = normalize_search(criteria, seen=seen)
        flags = search_flags(values, seen=seen)
        if flags:
            self._require_decision(
                self._search_flags_decision(
                    account=account, folder=folder_resolution, flags=flags
                ).evaluate()
            )

        normalized_limit = self._normalize_limit(limit)
        normalized_offset = self._normalize_offset(offset)
        optional_filters: dict[str, Any] = {}
        if "gmail_query" in values:
            optional_filters["gmail_query"] = values["gmail_query"]
        if seen is not None:
            optional_filters["seen"] = seen
        page = self._make_client(imap_config).search_messages(
            folder=folder_resolution.name,
            query=values.get("query"),
            from_text=values.get("from_text"),
            to_text=values.get("to_text"),
            cc_text=values.get("cc_text"),
            subject=values.get("subject"),
            body=values.get("body"),
            since=values.get("since"),
            before=values.get("before"),
            limit=normalized_limit,
            offset=normalized_offset,
            **optional_filters,
        )
        return {
            "account": account,
            "folder": folder_resolution.name,
            "query": values.get("query"),
            **{name: value for name, value in values.items() if name != "query"},
            **({"seen": seen} if seen is not None else {}),
            "limit": normalized_limit,
            "offset": normalized_offset,
            "pagination_supported": page.pagination_supported,
            "matched_count": page.matched_count,
            "truncated": page.matched_count > normalized_offset + normalized_limit,
            "messages": [
                self._message_to_dict(
                    message, folder_resolution.policy, include_body=False
                )
                for message in page.messages
            ],
        }

    def search_account(
        self,
        account: str,
        limit_per_folder: int = 20,
        seen: bool | None = None,
        **criteria: str | None,
    ) -> dict[str, object]:
        return self._search_folder_pages(
            "search_account", account, None, limit_per_folder, 0, criteria, seen
        )

    def _search_folder_pages(
        self,
        operation: str,
        account: str,
        folders: tuple[str, ...] | None,
        limit_per_folder: int,
        offset: int,
        criteria: Mapping[str, str | None],
        seen: bool | None,
    ) -> dict[str, object]:
        self._resolve_account_config(operation, account)
        values = normalize_search(criteria, seen=seen)
        limit = self._normalize_limit(limit_per_folder)
        offset = self._normalize_offset(offset)
        names = self._account_search_folders(account) if folders is None else folders
        results: dict[str, dict[str, object]] = {}
        for folder in names:
            result: dict[str, object]
            try:
                result = _invoke_imap_operation(
                    "search_messages",
                    lambda: self.search_messages(
                        account=account,
                        folder=folder,
                        limit=limit,
                        offset=offset,
                        seen=seen,
                        **values,
                    ),
                )
            except Exception as exc:
                error = (
                    exc
                    if isinstance(exc, OperationError)
                    else imap_operation_error(exc, replay="safe")
                )
                result = {"account": account, "folder": folder, **error.to_dict()}
            results[folder] = result
        return {"account": account, "results": results}

    def search_folders(
        self,
        account: str,
        query: str,
        root: str | None = None,
        recursive: bool = True,
    ) -> dict[str, object]:
        imap_config = self._resolve_account_config("search_folders", account)
        resolver = self._resolver(imap_config)
        normalized_query = query.strip()
        if not normalized_query:
            raise PluginValidationError(
                "imap", "search_folders requires a non-empty query"
            )
        normalized_root = self._normalize_folder_root(root)
        query_text = normalized_query.casefold()
        folder_items = self._folder_items(
            account,
            imap_config,
            resolver,
            root=normalized_root,
            recursive=recursive,
            query=query_text,
        )
        return {
            "account": account,
            "query": normalized_query,
            "root": normalized_root,
            "recursive": recursive,
            "folders": folder_items,
        }

    def _require_decision(self, decision: DecisionResult) -> None:
        if not decision.allowed:
            raise PluginPolicyError(
                "imap",
                decision.why_not or "Operation is not allowed",
                domain_code=decision.failed_gate or "operation_denied",
            )

    @staticmethod
    def _validate_managed_ids(**identifiers: str) -> None:
        for name, value in identifiers.items():
            if not isinstance(value, str) or not (
                value.isascii()
                and value.isdigit()
                and len(value) <= 10
                and not value.startswith("0")
                and int(value) <= 4294967295
            ):
                raise PluginValidationError(
                    "imap", f"{name} must be a positive IMAP identifier"
                )

    def _prepare_restore(
        self,
        restore: Restore,
        account: str,
        folder: str,
        message_id: str,
        uid_validity: str,
    ) -> IMAPConfig:
        config = self._resolve_account_config(f"{restore.permission}_message", account)
        if not isinstance(folder, str) or not folder:
            raise PluginValidationError(
                "imap", f"{restore.permission.capitalize()} requires an explicit folder"
            )
        validate_imap_string(folder, argument="folder")
        self._validate_managed_ids(message_id=message_id, uid_validity=uid_validity)
        denial = restore.denial(self._resolver(config), folder)
        if denial:
            raise PluginPolicyError(
                "imap", denial, domain_code=f"{restore.permission}_denied"
            )
        return config

    def unarchive_message(
        self, account: str, folder: str, message_id: str, uid_validity: str
    ) -> dict[str, object]:
        return self._restore(UNARCHIVE, account, folder, message_id, uid_validity)

    def undelete_message(
        self, account: str, folder: str, message_id: str, uid_validity: str
    ) -> dict[str, object]:
        return self._restore(UNDELETE, account, folder, message_id, uid_validity)

    def _restore(
        self,
        restore: Restore,
        account: str,
        folder: str,
        message_id: str,
        uid_validity: str,
    ) -> dict[str, object]:
        config = self._prepare_restore(
            restore, account, folder, message_id, uid_validity
        )
        result = self._make_client(config).restore_message(
            restore=restore,
            resolver=self._resolver(config),
            folder=folder,
            uid=message_id,
            uid_validity=uid_validity,
        )
        return {
            "ok": True,
            "account": account,
            "source_folder": folder,
            "message_id": message_id,
            "uid_validity": uid_validity,
            **result,
        }

    def _quarantine_route(
        self, account: str, folder: str | None
    ) -> tuple[IMAPConfig, str, str]:
        config, source = self._resolve_context("quarantine_message", account, folder)
        self._require_accessible(account, "quarantine_message", source)
        self._require_operation(
            account, "quarantine_message", source, source.policy.quarantine
        )
        target = quarantine_folder(config)
        if not target:
            raise unavailable(
                "Configure one dedicated QUARANTINE folder.", "quarantine"
            )
        return config, source.name, target

    def quarantine_message(
        self, account: str, message_id: str, folder: str | None = None
    ) -> dict[str, object]:
        config, source, destination = self._quarantine_route(account, folder)
        self._validate_managed_ids(message_id=message_id)
        moved = self._make_client(config).quarantine_move(
            source=source, destination=destination, uid=message_id
        )
        seconds = config.quarantine_undo_seconds
        issued = self._undo_receipts.issue(account, moved, seconds)
        result: dict[str, object] = {
            "ok": True,
            "account": account,
            "source_folder": source,
            "message_id": message_id,
            "status": "quarantined",
            "undo_available": issued is not None,
        }
        if issued:
            receipt, remaining = issued
            result.update(receipt=receipt, undo_window_seconds=remaining)
        return result

    def _prepare_undo_quarantine(
        self, account: str, receipt: str
    ) -> tuple[IMAPConfig, QuarantineMove]:
        config = self._resolve_account_config("undo_quarantine", account)
        moved = self._undo_receipts.lookup(
            account, receipt, config.quarantine_undo_seconds
        )
        _, _, target = self._quarantine_route(account, moved.origin)
        if target != moved.destination:
            raise unavailable("The configured quarantine folder changed.", "quarantine")
        return config, moved

    def undo_quarantine(self, account: str, receipt: str) -> dict[str, object]:
        config, moved = self._prepare_undo_quarantine(account, receipt)

        def claim() -> None:
            self._undo_receipts.lookup(
                account, receipt, config.quarantine_undo_seconds, consume=True
            )

        restored = self._make_client(config).quarantine_move(
            source=moved.destination,
            destination=moved.origin,
            uid=moved.uid,
            undo=moved,
            claim=claim,
        )
        return {
            "ok": True,
            "account": account,
            "status": "restored",
            "destination_folder": restored.destination,
            "destination_message_id": restored.uid,
            "destination_uid_validity": restored.validity,
        }

    def _prepare_archive(
        self,
        account: str,
        message_id: str | list[str],
        folder: str | None,
    ) -> tuple[IMAPConfig, ArchiveTarget, list[str]]:
        config, source = self._resolve_context("archive_message", account, folder)
        uids = archive_uids(message_id)
        self._require_decision(
            self._folder_operation_decision(
                account,
                "archive_message",
                source,
                source.policy.archive,
                operation_label="archive",
            ).evaluate()
        )
        template = active_archive(config)
        if template is None:
            raise unavailable("Archiving requires a configured ACTIVE_ARCHIVE folder.")
        target = ArchiveTarget(source.name, template, self._resolver(config))
        if not target.yearly:
            target.check_destination(target.derive_name({}))
        return config, target, uids

    def archive_message(
        self,
        account: str,
        message_id: str | list[str],
        folder: str | None = None,
    ) -> dict[str, object]:
        config, target, uids = self._prepare_archive(account, message_id, folder)
        items = self._make_client(config).archive_message(target=target, uids=uids)
        result: dict[str, object] = {
            "ok": all(item.status == "moved" for item in items),
            "account": account,
            "source_folder": target.source,
        }
        # The marker and current policy establish eligibility. Restore rechecks both.
        eligible = {
            name: UNARCHIVE.denial(target.resolver, name) is None
            for name in {
                item.destination for item in items if item.managed and item.destination
            }
        }

        def archive_result(item: ArchiveItem) -> dict[str, object]:
            return item.result(
                undo_available=item.managed
                and eligible.get(item.destination or "", False)
                and (
                    item.origin_status == "verified"
                    or target.resolver.accessible("INBOX")
                )
            )

        if isinstance(message_id, list):
            result["results"] = [archive_result(item) for item in items]
            if not result["ok"]:
                result["replay"] = (
                    "unsafe"
                    if any(item.status in ("moved", "uncertain") for item in items)
                    else "safe"
                )
        else:
            item = items[0]
            if item.error:
                if item.status == "uncertain":
                    details = dict(item.error.details)
                    if item.destination is not None:
                        details["destination_folder"] = item.destination
                    if item.destination_uid and item.validity:
                        details["destination_message_id"] = item.destination_uid
                        details["destination_uid_validity"] = item.validity
                    item.error.details = details
                raise item.error
            if item.status == "missing":
                raise PluginValidationError(
                    "imap",
                    "Message does not exist",
                    code="not_found",
                    domain_code="message_not_found",
                )
            result.update(archive_result(item))
            if item.status == "moved":
                result["message_id"] = message_id.strip()
        return result

    def move_message(
        self,
        account: str,
        message_id: str,
        destination_folder: str,
        folder: str | None = None,
    ) -> dict[str, object]:
        prepared = self._prepare_move_message(
            account=account,
            message_id=message_id,
            destination_folder=destination_folder,
            folder=folder,
        )
        self._require_decision(prepared.decision)
        self._make_client(prepared.imap_config).move_message(
            source_folder=prepared.source.name,
            uid=prepared.uid,
            destination_folder=prepared.destination.name,
        )
        return {
            "ok": True,
            "account": account,
            "source_folder": prepared.source.name,
            "destination_folder": prepared.destination.name,
            "message_id": prepared.uid,
        }

    def mark_message_read(
        self,
        account: str,
        message_id: str,
        folder: str | None = None,
        read: bool = True,
    ) -> dict[str, object]:
        prepared = self._prepare_mark_message_read(
            account=account,
            message_id=message_id,
            folder=folder,
            read=read,
        )
        self._require_decision(prepared.decision)
        self._make_client(prepared.imap_config).mark_message_read(
            folder=prepared.folder.name,
            uid=prepared.uid,
            read=prepared.read,
        )
        return {
            "ok": True,
            "account": account,
            "folder": prepared.folder.name,
            "message_id": prepared.uid,
            "read": prepared.read,
        }

    def get_message_flags(
        self,
        account: str,
        message_id: str,
        folder: str | None = None,
    ) -> dict[str, object]:
        imap_config, folder_resolution = self._resolve_context(
            "get_message_flags", account, folder
        )
        self._require_accessible(account, "get_message_flags", folder_resolution)
        self._require_operation(
            account,
            "get_message_flags",
            folder_resolution,
            folder_resolution.policy.read,
            operation_label="read",
        )

        uid = self._normalize_message_uid(message_id)
        client = self._make_client(imap_config)
        extra: dict[str, object] = {}
        if (
            folder_resolution.metadata.kind == IMAPFolderKind.DRAFTS
            and folder_resolution.policy.manages_drafts
        ):
            flags, validity = client.read_draft_flags(
                folder=folder_resolution.name, uid=uid
            )
            extra = {"uid_validity": validity, "managed": is_managed(flags)}
        else:
            flags = client.get_message_flags(folder=folder_resolution.name, uid=uid)
        return {
            **extra,
            "account": account,
            "folder": folder_resolution.name,
            "message_id": uid,
            "flags": self._visible_flags(folder_resolution.policy, flags),
        }

    def update_message_flags(
        self,
        account: str,
        message_id: str,
        folder: str | None = None,
        add_flags: Sequence[str] = (),
        remove_flags: Sequence[str] = (),
    ) -> dict[str, object]:
        prepared = self._prepare_update_message_flags(
            account=account,
            message_id=message_id,
            folder=folder,
            add_flags=add_flags,
            remove_flags=remove_flags,
        )
        self._require_decision(prepared.decision)
        self._make_client(prepared.imap_config).update_message_flags(
            folder=prepared.folder.name,
            uid=prepared.uid,
            add_flags=prepared.add_flags,
            remove_flags=prepared.remove_flags,
        )
        return {
            "ok": True,
            "account": account,
            "folder": prepared.folder.name,
            "message_id": prepared.uid,
            "add_flags": list(prepared.add_flags),
            "remove_flags": list(prepared.remove_flags),
        }

    def check_operation(
        self,
        operation: str,
        arguments: Mapping[str, object],
    ) -> dict[str, object]:
        operation_id = f"imap:{operation}"
        account = cast(str, arguments.get("account"))
        try:
            if operation == "search_account" or (
                operation == "search_messages"
                and isinstance(arguments.get("folder"), list)
            ):
                self._resolve_account_config(operation, account)
                limit_name = (
                    "limit_per_folder" if operation == "search_account" else "limit"
                )
                self._normalize_limit(cast(int, arguments.get(limit_name, 20)))
                if operation == "search_messages":
                    self._normalize_offset(cast(int, arguments.get("offset", 0)))
                seen = cast(bool | None, arguments.get("seen"))
                values = normalize_search(
                    {
                        name: cast(str | None, arguments.get(name))
                        for name in SEARCH_FIELDS
                    },
                    seen=seen,
                )
                try:
                    folders = (
                        self._account_search_folders(account)
                        if operation == "search_account"
                        else self._normalize_search_folders(
                            cast(list[str], arguments.get("folder"))
                        )
                    )
                except OperationError as exc:
                    return {
                        "operation": operation_id,
                        "allowed": False,
                        "why_not": exc.message,
                        **exc.to_dict(),
                    }
                checks = [
                    (
                        folder,
                        self.check_operation(
                            "search_messages",
                            {
                                "account": account,
                                "folder": folder,
                                "seen": seen,
                                **values,
                            },
                        ),
                    )
                    for folder in folders
                ]
                allowed = all(check["allowed"] is True for _, check in checks)
                return {
                    "operation": operation_id,
                    "allowed": allowed,
                    "why_not": (
                        None if allowed else "One or more folders is not allowed."
                    ),
                    "folders": [
                        {"folder": folder, "check": check} for folder, check in checks
                    ],
                }
            if operation in ("unarchive_message", "undelete_message"):
                folder = cast(str, arguments.get("folder"))
                self._prepare_restore(
                    UNDELETE if operation == "undelete_message" else UNARCHIVE,
                    account,
                    folder,
                    cast(str, arguments.get("message_id")),
                    cast(str, arguments.get("uid_validity")),
                )
                return {
                    "operation": operation_id,
                    "allowed": True,
                    "evidence": {
                        "source_folder": folder,
                        "origin_check_pending": True,
                        "destination_policy_pending": True,
                        "uid_validity_check_pending": True,
                        "marker_verification_pending": True,
                        "server_support_pending": True,
                    },
                }
            if operation == "rename_folder":
                folder = cast(str, arguments.get("folder"))
                destination = cast(str, arguments.get("destination_folder"))
                self._prepare_rename_folder(account, folder, destination)
                return {
                    "operation": operation_id,
                    "allowed": True,
                    "folder": folder,
                    "destination_folder": destination,
                    "descendant_checks_pending": True,
                    "server_support_pending": True,
                }
            if operation == "delete_folder":
                folder = cast(str, arguments.get("folder"))
                self._prepare_delete_folder(account, folder)
                return {
                    "operation": operation_id,
                    "allowed": True,
                    "folder": folder,
                    "descendant_checks_pending": True,
                    "message_count_pending": True,
                    "server_support_pending": True,
                }
            if operation == "create_folder":
                folder = cast(str, arguments.get("folder"))
                self._prepare_create_folder(account, folder)
                return {
                    "operation": operation_id,
                    "allowed": True,
                    "folder": folder,
                    "server_support_pending": True,
                }
            if operation == "quarantine_message":
                config, _, _ = self._quarantine_route(
                    account, cast(str | None, arguments.get("folder"))
                )
                self._validate_managed_ids(
                    message_id=cast(str, arguments.get("message_id"))
                )
                return {
                    "operation": operation_id,
                    "allowed": True,
                    "server_support_pending": True,
                    "undo_window_seconds": config.quarantine_undo_seconds,
                }
            if operation == "undo_quarantine":
                self._prepare_undo_quarantine(
                    account, cast(str, arguments.get("receipt"))
                )
                return {
                    "operation": operation_id,
                    "allowed": True,
                    "server_support_pending": True,
                }
            if operation == "archive_message":
                _, target, uids = self._prepare_archive(
                    account,
                    cast(str | list[str], arguments.get("message_id")),
                    cast(str | None, arguments.get("folder")),
                )
                return {
                    "operation": operation_id,
                    "allowed": True,
                    "evidence": {
                        "source_folder": target.source,
                        "archive_template": target.template,
                        "message_count": len(uids),
                        "marker_verification_pending": True,
                        "destination_policy_pending": target.yearly,
                    },
                }
            if operation == "move_message":
                return self._check_move_message(operation_id, account, arguments)
            if operation == "mark_message_read":
                prepared = self._prepare_mark_message_read(
                    account=account,
                    message_id=cast(str, arguments.get("message_id")),
                    folder=cast(str | None, arguments.get("folder")),
                    read=cast(bool, arguments.get("read", True)),
                )
                return self._decision_check_result(operation_id, prepared.decision)
            if operation in ("update_draft", "delete_draft"):
                prepared = self._prepare_draft_change(
                    operation,
                    account,
                    cast(str, arguments.get("message_id")),
                    cast(str, arguments.get("uid_validity")),
                    cast(str | None, arguments.get("folder")),
                    cast(str | None, arguments.get("message")),
                )
                return {
                    "operation": operation_id,
                    "allowed": True,
                    "folder": prepared.folder.name,
                    "managed_draft_check_pending": True,
                    "trash_check_pending": True,
                    "permanent": False,
                }
            if operation == "delete_message":
                prepared = self._prepare_delete_message(
                    account=account,
                    message_id=cast(str, arguments.get("message_id")),
                    folder=cast(str | None, arguments.get("folder")),
                    permanent=cast(bool, arguments.get("permanent", False)),
                )
                result = self._decision_check_result(operation_id, prepared.decision)
                result["permanent"] = prepared.permanent
                return result
            if operation == "update_message_flags":
                return self._check_update_message_flags(
                    operation_id, account, arguments
                )
            if operation == "append_message":
                return self._check_append_message(operation_id, account, arguments)
            if operation == "save_draft":
                return self._check_save_draft(operation_id, account, arguments)
            folder = cast(str | None, arguments.get("folder"))
            imap_config, folder_resolution = self._resolve_context(
                operation, account, folder
            )
            del imap_config
            folder_decision = self._folder_operation_decision(
                account,
                operation,
                folder_resolution,
                self._operation_decision_for_check(operation, folder_resolution),
                access_why_not="folder is not accessible for account",
            )
            decision = folder_decision.evaluate()
            if decision.allowed and operation == "search_messages":
                seen = cast(bool | None, arguments.get("seen"))
                gmail_query = cast(str | None, arguments.get("gmail_query"))
                if seen is not None or gmail_query is not None:
                    values = normalize_search({"gmail_query": gmail_query}, seen=seen)
                    flags = search_flags(values, seen=seen)
                    if flags:
                        decision = AndDecision(
                            folder_decision,
                            self._search_flags_decision(
                                account=account, folder=folder_resolution, flags=flags
                            ),
                        ).evaluate()
            result = self._decision_check_result(operation_id, decision)
            if decision.allowed:
                return result
            if decision.failed_gate == "folder_access":
                result["access_rules"] = self._access_rules_for_output(
                    folder_resolution
                )
            return result
        except Exception as exc:
            return {
                "operation": operation_id,
                "allowed": False,
                "why_not": str(exc),
            }

    def delete_message(
        self,
        account: str,
        message_id: str,
        folder: str | None = None,
        permanent: bool = False,
    ) -> dict[str, object]:
        prepared = self._prepare_delete_message(
            account=account,
            message_id=message_id,
            folder=folder,
            permanent=permanent,
        )
        self._require_decision(prepared.decision)
        config = prepared.imap_config
        destination = (
            None
            if prepared.permanent
            else self._resolve_trash_destination(account, config)
        )
        client = self._make_client(config)
        source = prepared.folder.name
        result: dict[str, object] = {
            "ok": True,
            "account": account,
            "folder": source,
            "message_id": prepared.uid,
            "permanent": destination is None,
        }
        if destination is None:
            client.delete_message(folder=source, uid=prepared.uid)
            return {
                **result,
                "destination_folder": None,
                "managed": False,
                "undo_available": False,
            }
        item = client.move_to_trash(
            folder=source, uid=prepared.uid, trash=destination.name
        )
        resolver = self._resolver(config)
        eligible = (
            item.managed
            and item.restore_supported
            and UNDELETE.denial(resolver, destination.name) is None
            and (item.origin_status == "verified" or resolver.accessible("INBOX"))
        )
        return {**result, **item.result(undo_available=eligible)}

    def check_sent_copy(self, *, account: str, folder: str) -> None:
        """Check the internal SMTP copy destination without issuing IMAP commands."""
        prepared = self._prepare_append_message(
            account,
            folder=folder,
            flags=(IMAPSystemFlag.SEEN.name,),
            tool_name="append_sent_message",
            require_message=False,
            managed_sent_copy=True,
        )
        self._require_decision(prepared.decision)

    def append_sent_message(
        self,
        *,
        account: str,
        folder: str,
        message_bytes: bytes,
    ) -> None:
        prepared = self._prepare_append_message(
            account,
            folder=folder,
            message_bytes=message_bytes,
            flags=(IMAPSystemFlag.SEEN.name,),
            tool_name="append_sent_message",
            managed_sent_copy=True,
        )
        self._require_decision(prepared.decision)
        self._make_client(prepared.imap_config).append_message(
            folder=prepared.folder.name,
            message_bytes=cast(bytes, prepared.message_bytes),
            flags=prepared.flags,
        )

    def append_message(
        self,
        *,
        account: str,
        message: str,
        folder: str | None = None,
        flags: Sequence[str] = (IMAPSystemFlag.SEEN.name,),
    ) -> dict[str, object]:
        prepared = self._prepare_append_message(
            account,
            folder=folder,
            message=message,
            flags=flags,
            tool_name="append_message",
        )
        self._require_decision(prepared.decision)
        self._make_client(prepared.imap_config).append_message(
            folder=prepared.folder.name,
            message_bytes=cast(bytes, prepared.message_bytes),
            flags=prepared.flags,
        )
        return {
            "ok": True,
            "account": account,
            "folder": prepared.folder.name,
            "flags": list(prepared.flags),
        }

    def draft_destination(self, account: str) -> str:
        prepared = self._prepare_save_draft(
            account=account, message=None, folder=None, require_message=False
        )
        self._require_decision(prepared.decision)
        return prepared.folder.name

    def save_composed_draft(self, account: str, message: str) -> dict[str, object]:
        return _invoke_imap_operation(
            "save_draft", lambda: self.save_draft(account=account, message=message)
        )

    def save_draft(
        self,
        *,
        account: str,
        message: str,
        folder: str | None = None,
    ) -> dict[str, object]:
        prepared = self._prepare_save_draft(
            account=account,
            message=message,
            folder=folder,
        )
        self._require_decision(prepared.decision)
        client = self._make_client(prepared.imap_config)
        message_bytes = cast(bytes, prepared.message_bytes)
        result: dict[str, object] = {
            "ok": True,
            "account": account,
            "folder": prepared.folder.name,
            "flags": list(prepared.flags),
        }
        if (
            prepared.folder.metadata.kind == IMAPFolderKind.DRAFTS
            and prepared.folder.policy.manages_drafts
        ):
            result.update(
                client.save_managed_draft(
                    folder=prepared.folder.name,
                    message_bytes=message_bytes,
                    flags=prepared.flags,
                )
            )
        else:
            client.append_message(
                folder=prepared.folder.name,
                message_bytes=message_bytes,
                flags=prepared.flags,
            )
        return result

    def _prepare_draft_change(
        self,
        operation: str,
        account: str,
        message_id: str,
        uid_validity: str,
        folder: str | None,
        message: str | None,
    ) -> _PreparedAppend:
        self._validate_managed_ids(message_id=message_id, uid_validity=uid_validity)
        update = operation == "update_draft"
        prepared = self._prepare_save_draft(
            account=account,
            folder=folder,
            message=message,
            require_message=update,
            tool_name=operation,
        )
        source = prepared.folder
        self._require_accessible(account, operation, source)
        if source.metadata.kind != IMAPFolderKind.DRAFTS:
            raise PluginPolicyError(
                "imap",
                "Managed drafts require a DRAFTS folder",
                domain_code="draft_folder_required",
            )
        self._require_operation(
            account,
            operation,
            source,
            source.policy.update_draft if update else source.policy.delete_draft,
        )
        if update:
            self._require_decision(prepared.decision)
        if not _has_trash_pattern(prepared.imap_config):
            trash = self._configured_trash_decision(
                account=account, imap_config=prepared.imap_config
            )
            self._require_decision(trash.evaluate())
        return prepared

    def update_draft(
        self,
        account: str,
        message_id: str,
        uid_validity: str,
        message: str,
        folder: str | None = None,
    ) -> dict[str, object]:
        prepared = self._prepare_draft_change(
            "update_draft", account, message_id, uid_validity, folder, message
        )
        return self._change_draft(account, prepared, message_id, uid_validity)

    def delete_draft(
        self,
        account: str,
        message_id: str,
        uid_validity: str,
        folder: str | None = None,
    ) -> dict[str, object]:
        prepared = self._prepare_draft_change(
            "delete_draft", account, message_id, uid_validity, folder, None
        )
        return self._change_draft(account, prepared, message_id, uid_validity)

    def _change_draft(
        self, account: str, prepared: _PreparedAppend, uid: str, validity: str
    ) -> dict[str, object]:
        trash = self._resolve_trash_destination(account, prepared.imap_config)
        if trash is None:
            raise OperationError(
                "conflict",
                "Managed drafts require an accessible Trash folder.",
                plugin="imap",
                domain_code="draft_trash_unavailable",
                replay="safe",
            )
        result = self._make_client(prepared.imap_config).change_managed_draft(
            folder=prepared.folder.name,
            uid=uid,
            uid_validity=validity,
            trash=trash.name,
            replacement=prepared.message_bytes,
            flags=prepared.flags,
        )
        return {
            "ok": True,
            "account": account,
            "folder": prepared.folder.name,
            "uid_validity": validity,
            "destination_folder": trash.name,
            "permanent": False,
            **result,
        }

    def _check_save_draft(
        self,
        operation_id: str,
        account: str,
        arguments: Mapping[str, object],
    ) -> dict[str, object]:
        try:
            prepared = self._prepare_save_draft(
                account=account,
                message=cast(str | None, arguments.get("message")),
                folder=cast(str | None, arguments.get("folder")),
            )
            return self._decision_check_result(operation_id, prepared.decision)
        except Exception as exc:
            return {
                "operation": operation_id,
                "allowed": False,
                "why_not": str(exc),
            }

    def _prepare_save_draft(
        self,
        *,
        account: str,
        message: str | None,
        folder: str | None,
        require_message: bool = True,
        tool_name: str = "save_draft",
    ) -> _PreparedAppend:
        imap_config = self._resolve_account_config(tool_name, account)
        draft_folder = self._resolve_draft_folder(
            tool_name,
            account,
            imap_config,
            folder,
        )
        return self._prepare_append_message(
            account,
            folder=draft_folder.name,
            message=message,
            flags=IMAP_DRAFT_FLAGS,
            require_message=require_message,
            tool_name=tool_name,
        )

    def _resolve_context(
        self,
        tool_name: str,
        account_name: str,
        folder: str | None,
    ) -> tuple[IMAPConfig, IMAPFolderResolution]:
        imap_config = self._resolve_account_config(tool_name, account_name)
        folder_resolution = self._resolve_optional_folder(
            tool_name, account_name, imap_config, folder
        )
        return imap_config, folder_resolution

    def _resolve_account_config(self, tool_name: str, account_name: str) -> IMAPConfig:
        imap_config = self._accounts.get(account_name)
        if imap_config is None:
            raise PluginValidationError(
                "imap", f"{tool_name} requires an IMAP-enabled account: {account_name}"
            )
        return imap_config

    def _validate_policy_references(self) -> None:
        for account_name, imap_config in sorted(self._accounts.items()):
            if imap_config.policy not in self._policies:
                raise PluginValidationError(
                    "imap",
                    "IMAP account references an unknown policy: "
                    f"{account_name} -> {imap_config.policy}",
                )
            self._resolver(imap_config)

    def _resolve_optional_folder(
        self,
        tool_name: str,
        account_name: str,
        imap_config: IMAPConfig,
        folder: str | None,
    ) -> IMAPFolderResolution:
        if folder is not None:
            validate_imap_string(folder, argument="folder")
        folder_name = imap_config.default_folder if folder is None else folder
        if not folder_name:
            raise PluginValidationError(
                "imap",
                f"{tool_name} requires folder when the account has no default_folder",
            )
        return self._resolve_named_folder(
            tool_name, account_name, imap_config, folder_name
        )

    def _resolve_named_folder(
        self,
        tool_name: str,
        account_name: str,
        imap_config: IMAPConfig,
        folder: str,
    ) -> IMAPFolderResolution:
        validate_imap_string(folder, argument="folder")
        folder_name = folder
        if not folder_name:
            raise PluginValidationError(
                "imap", f"{tool_name} requires a non-empty folder"
            )
        return self._resolver(imap_config).resolve_folder(folder_name)

    def _resolve_draft_folder(
        self,
        tool_name: str,
        account_name: str,
        imap_config: IMAPConfig,
        folder: str | None,
    ) -> IMAPFolderResolution:
        if folder:
            return self._resolve_named_folder(
                tool_name,
                account_name,
                imap_config,
                folder,
            )
        draft_folder_names = [
            folder_name
            for folder_name, folder_config in imap_config.folders.items()
            if folder_config.kind == IMAPFolderKind.DRAFTS
        ]
        if not draft_folder_names:
            raise PluginValidationError(
                "imap",
                f"{tool_name} requires folder or a configured DRAFTS folder "
                f"for account: {account_name}",
            )
        draft_folder_name = sorted(
            draft_folder_names,
            key=lambda name: (name.lower() != "drafts", name.lower()),
        )[0]
        return self._resolve_named_folder(
            tool_name,
            account_name,
            imap_config,
            draft_folder_name,
        )

    def _resolver(self, imap_config: IMAPConfig) -> IMAPPolicyResolver:
        imap_policy = self._policies.get(imap_config.policy)
        if imap_policy is None:
            raise PluginValidationError(
                "imap",
                f"IMAP account references an unknown policy: {imap_config.policy}",
            )
        return IMAPPolicyResolver(
            folder_metadata=imap_config.folders,
            policy=imap_policy,
            default_folder=imap_config.default_folder,
        )

    def _make_client(self, imap_config: IMAPConfig) -> IMAPClientProtocol:
        if self._imap_client_factory is None:
            raise RuntimeError("IMAP client factory is not configured")
        return self._imap_client_factory(imap_config)

    def _test_folders(
        self,
        account_name: str,
        imap_config: IMAPConfig,
        server_folders: Sequence[str],
    ) -> list[str]:
        resolver = self._resolver(imap_config)
        folder_set = set(server_folders)
        test_folders: set[str] = set()
        if imap_config.default_folder:
            if imap_config.default_folder not in folder_set:
                raise PluginValidationError(
                    "imap",
                    "default_folder does not exist for IMAP account: "
                    f"{account_name}",
                )
            default_resolution = resolver.resolve_folder(imap_config.default_folder)
            if not default_resolution.access.allowed:
                raise PluginValidationError(
                    "imap",
                    "default_folder is not accessible for IMAP account: "
                    f"{account_name}",
                )
            test_folders.add(imap_config.default_folder)

        target = quarantine_folder(imap_config)
        for folder_name in sorted(folder_set):
            configured = folder_metadata_matches(imap_config.folders, folder_name)
            if not configured and not target:
                continue
            folder = resolver.resolve_folder(folder_name)
            if folder.access.allowed and (
                configured or folder.policy.quarantine is IMAPOperationDecision.allow
            ):
                test_folders.add(folder_name)

        return sorted(test_folders)

    def _test_delete_trash_destination(
        self,
        account: str,
        imap_config: IMAPConfig,
        server_folders: Sequence[str],
    ) -> tuple[bool, str | None]:
        resolver = self._resolver(imap_config)
        delete_folders = _delete_allowed_folders(resolver, server_folders)
        if not delete_folders:
            return False, None
        if not _accessible_trash_folders(resolver, server_folders):
            return True, permanent_delete_fallback_warning(account)
        return True, None

    def _resolve_trash_destination(
        self,
        account: str,
        imap_config: IMAPConfig,
    ) -> IMAPFolderResolution | None:
        resolver = self._resolver(imap_config)
        trash_folders = _accessible_trash_folders(
            resolver,
            [
                mailbox.name
                for mailbox in self._make_client(imap_config).list_folders()
                if mailbox.selectable
            ],
        )
        if not trash_folders:
            return None
        return sorted(trash_folders, key=lambda folder: folder.name)[0]

    def _message_summary(
        self,
        imap_policy: IMAPAccessPolicyConfig,
    ) -> dict[str, object]:
        return {
            "defaults": {
                "read": imap_policy.operation_defaults.read.value,
                "search": imap_policy.operation_defaults.search.value,
                "move": (
                    imap_policy.operation_defaults.move
                    if isinstance(imap_policy.operation_defaults.move, bool)
                    else {"allowed": imap_policy.operation_defaults.move.allowed}
                ),
                "archive": imap_policy.operation_defaults.archive.value,
                "unarchive": imap_policy.operation_defaults.unarchive.value,
                "undelete": imap_policy.operation_defaults.undelete.value,
                "quarantine": imap_policy.operation_defaults.quarantine.value,
                "mark_read": imap_policy.operation_defaults.mark_read.value,
                "delete": imap_policy.operation_defaults.delete.value,
                "update_draft": imap_policy.operation_defaults.update_draft.value,
                "delete_draft": imap_policy.operation_defaults.delete_draft.value,
                "folder_append": imap_policy.operation_defaults.folder_append.value,
                "flags": self._flag_summary(imap_policy),
            },
        }

    def _flag_summary(
        self,
        imap_policy: IMAPAccessPolicyConfig,
    ) -> dict[str, object]:
        system_flags = {
            IMAPSystemFlag.SEEN: imap_policy.operation_defaults.system_flags.SEEN,
            IMAPSystemFlag.FLAGGED: imap_policy.operation_defaults.system_flags.FLAGGED,
            IMAPSystemFlag.ANSWERED: imap_policy.operation_defaults.system_flags.ANSWERED,
            IMAPSystemFlag.DELETED: imap_policy.operation_defaults.system_flags.DELETED,
            IMAPSystemFlag.DRAFT: imap_policy.operation_defaults.system_flags.DRAFT,
        }
        flags: dict[str, object] = {
            flag_name.name: mode.value for flag_name, mode in system_flags.items()
        }

        user_flags = {
            flag_name: mode.value
            for flag_name, mode in sorted(
                imap_policy.operation_defaults.user_flags.items()
            )
            if mode is not IMAPFlagMode.hidden
        }
        if user_flags:
            flags["user"] = user_flags

        return flags

    def _normalize_limit(self, limit: int) -> int:
        if limit < 1:
            raise PluginValidationError("imap", "IMAP message limit must be at least 1")
        if limit > 100:
            raise PluginValidationError(
                "imap", "IMAP message limit must be at most 100"
            )
        return limit

    def _normalize_offset(self, offset: int) -> int:
        if (
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or not 0 <= offset <= 4294967295
        ):
            raise PluginValidationError(
                "imap", "IMAP result offset must be an integer from 0 to 4294967295"
            )
        return offset

    def _account_search_folders(self, account: str) -> tuple[str, ...]:
        try:
            listing = _invoke_imap_operation(
                "list_folders",
                lambda: self.list_folders(account=account, recursive=True),
            )
        except OperationError:
            raise
        except Exception as exc:
            raise imap_operation_error(exc, replay="safe") from None
        discovered = cast(list[dict[str, object]], listing["folders"])
        return tuple(
            cast(str, item["name"]) for item in discovered if item["selectable"]
        )

    def _normalize_search_folders(self, folders: list[str]) -> tuple[str, ...]:
        if not isinstance(folders, list) or not folders:
            raise PluginValidationError(
                "imap", "Search requires a nonempty folder list"
            )
        for folder in folders:
            if not isinstance(folder, str) or not folder:
                raise PluginValidationError(
                    "imap", "Search folder names must be nonempty strings"
                )
            validate_imap_string(folder, argument="folder")
            try:
                folder.encode("utf-8")
            except UnicodeError:
                raise PluginValidationError(
                    "imap", "Search folder names must be valid UTF-8"
                ) from None
        if len(set(folders)) != len(folders):
            raise PluginValidationError("imap", "Search folder names must be distinct")
        return tuple(folders)

    def _normalize_folder_root(self, root: str | None) -> str | None:
        if root is None:
            return None
        validate_imap_string(root, argument="root")
        return root or None

    def _folder_items(
        self,
        account: str,
        imap_config: IMAPConfig,
        resolver: IMAPPolicyResolver,
        *,
        root: str | None,
        recursive: bool,
        query: str | None = None,
    ) -> list[dict[str, object]]:
        items: list[dict[str, object]] = []
        for mailbox in self._make_client(imap_config).list_folders():
            folder_name = mailbox.name
            if not self._folder_matches_root(mailbox, root, recursive=recursive):
                continue
            folder_resolution = resolver.resolve_folder(folder_name)
            if not folder_resolution.access.allowed:
                continue
            item = self._folder_to_dict(
                folder_resolution,
                default_folder=imap_config.default_folder,
            )
            item.update(
                {"delimiter": mailbox.delimiter, "selectable": mailbox.selectable}
            )
            if query is not None and not self._folder_matches_query(item, query):
                continue
            items.append(item)
        return items

    def _folder_matches_root(
        self,
        mailbox: IMAPMailbox,
        root: str | None,
        *,
        recursive: bool,
    ) -> bool:
        folder_name, delimiter = mailbox.name, mailbox.delimiter
        if root is None:
            relative = folder_name
        elif folder_name == root:
            return False
        elif delimiter is not None and folder_name.startswith(root + delimiter):
            relative = folder_name[len(root) + len(delimiter) :]
        else:
            return False
        if recursive:
            return True
        return delimiter is None or delimiter not in relative

    def _folder_to_dict(
        self,
        folder: IMAPFolderResolution,
        *,
        default_folder: str | None,
    ) -> dict[str, object]:
        return {
            "name": folder.name,
            "description": folder.metadata.description,
            "kind": (
                folder.metadata.kind.value if folder.metadata.kind is not None else None
            ),
            "default": folder.name == default_folder,
            "operations": folder.policy.operation_summary(),
        }

    def _folder_matches_query(self, folder: dict[str, object], query: str) -> bool:
        searchable = [
            cast(str, folder["name"]),
            cast(str, folder["description"]),
            cast(str | None, folder["kind"]) or "",
        ]
        return any(query in value.casefold() for value in searchable)

    def _normalize_message_uid(self, message_id: str) -> str:
        validate_imap_string(message_id, argument="message_id")
        uid = message_id.strip()
        if not uid:
            raise PluginValidationError("imap", "IMAP message_id must be non-empty")
        if not uid.isascii() or not uid.isdigit():
            raise PluginValidationError("imap", "IMAP message_id must be an IMAP UID")
        return uid

    def _normalize_attachment_id(self, attachment_id: str) -> str:
        normalized = attachment_id.strip()
        if not normalized:
            raise PluginValidationError("imap", "IMAP attachment_id must be non-empty")
        return normalized

    def _normalize_flags(self, flags: Sequence[str]) -> tuple[str, ...]:
        normalized: list[str] = []
        for flag in flags:
            validate_imap_string(flag, argument="flag")
            stripped = flag.strip()
            if not stripped:
                raise PluginValidationError("imap", "IMAP flag names must be non-empty")
            if stripped.lower() in RESERVED_FLAGS:
                raise PluginValidationError("imap", "Reserved Arbiter management flag")
            normalized_flag = normalize_imap_flag_name(stripped)
            if resolve_system_flag(normalized_flag) is None:
                try:
                    validate_user_flag_name(normalized_flag)
                except ValueError as exc:
                    raise PluginValidationError("imap", str(exc)) from None
            normalized.append(normalized_flag)
        return tuple(dict.fromkeys(normalized))

    def _message_to_dict(
        self,
        message: FetchedIMAPMessage,
        imap_policy: IMAPResolvedFolderPolicy,
        *,
        include_body: bool,
    ) -> dict[str, object]:
        message_dict: dict[str, object] = {
            "id": message.uid,
            "uid": message.uid,
            "subject": message.subject,
            "from": message.from_addr,
            "to": message.to,
            "cc": message.cc,
            "date": message.date,
            "flags": self._visible_flags(imap_policy, message.flags),
        }
        if message.rfc822_message_id:
            message_dict["rfc822_message_id"] = message.rfc822_message_id
        if message.snippet:
            message_dict["snippet"] = message.snippet
        if include_body:
            message_dict["text_body"] = message.text_body
            message_dict["html_body"] = message.html_body
        message_dict["attachments"] = [
            {
                "id": attachment.id,
                "filename": attachment.filename,
                "content_type": attachment.content_type,
                "size": attachment.size,
                "disposition": attachment.disposition,
                "content_id": attachment.content_id,
                "inline": attachment.inline,
                "deleted": attachment.deleted,
            }
            for attachment in message.attachments
        ]
        return message_dict


def _imap_account_bootstrap_template(
    *,
    name: str,
    policy_name: str,
    env_suffix: str,
) -> str:
    return f"""# @package arbiter.account.imap.{name}
defaults:
  # Extend the plugin-owned structured schema, then override values below.
  - schema@_here_
  - _self_

# Human-facing summary shown by account listing tools.
description: IMAP account for (${{.username}})

# Operator guidance shown to agents during discovery.
guidance: ""

# Matching policy generated alongside this account.
policy: {policy_name}

# IMAP mailbox endpoint.
host: ${{oc.env:IMAP_{env_suffix}_HOST}}
port: ${{oc.env:IMAP_{env_suffix}_PORT,993}}

# Credentials are read from the Arbiter process environment.
username: ${{oc.env:IMAP_{env_suffix}_USERNAME}}
password: ${{oc.env:IMAP_{env_suffix}_PASSWORD}}

# TLS mode: implicit, starttls, or none.
tls: implicit
verify_peer: true
timeout_seconds: 30

# Default mailbox folder for tools that accept an optional folder.
default_folder: INBOX
folders:
  INBOX:
    description: Primary inbox.
    kind: INBOX
  Sent:
    description: Sent mail.
    kind: SENT
  Drafts:
    description: Draft messages.
    kind: DRAFTS
    # Optional folder kind: INBOX, ALL, ARCHIVE, ACTIVE_ARCHIVE, DRAFTS, FLAGGED, JUNK, SENT, or TRASH.
    # ACTIVE_ARCHIVE selects the destination for archive_message.
"""


def _imap_policy_bootstrap_template(*, name: str, variant: str = "default-open") -> str:
    if variant not in {"default-open", "default-closed"}:
        raise PluginValidationError(
            "imap", f"unknown IMAP policy bootstrap variant: {variant}"
        )
    access_rule = (
        '    - allow_glob: "*"' if variant == "default-open" else '    - deny_glob: "*"'
    )
    access_description = (
        "default-open variant exposes all server folders first, then lets you add deny rules below"
        if variant == "default-open"
        else "default-closed variant denies all server folders first, then lets you add allow rules below"
    )
    return f"""# @package arbiter.policy.imap.{name}
defaults:
  # Extend the plugin-owned structured schema, then override values below.
  - schema@_here_
  - _self_

# Explicit folder access baseline. This {access_description}.
# With default-open, agents can read/search every current and future folder.
# Narrow folder_access rules or choose --variant default-closed for opt-in access.
folder_access:
  rules:
{access_rule}
create_folders: []
rename_folders: []
delete_folders: []
operation_defaults:
  read: allow
  search: allow
  move: false
  archive: deny
  unarchive: deny
  undelete: deny
  quarantine: deny
  mark_read: deny
  delete: deny
  folder_append: deny
  system_flags:
    SEEN: read_only
    FLAGGED: read_only
    ANSWERED: read_only
    DELETED: read_only
    DRAFT: read_only
  user_flags: {{}}

folders:
  Sent:
    folder_append: allow
    system_flags:
      SEEN: read_write
  Drafts:
    folder_append: allow
    system_flags:
      SEEN: read_write
      DRAFT: read_write
"""


class IMAPServicePlugin:
    public_account_config = staticmethod(public_account_config)
    public_policy_config = staticmethod(public_policy_config)

    name = "imap"
    version = distribution_version("arbiter-imap", package_file=__file__)
    server_api_version = SERVER_API_VERSION
    activation_guidance = (
        "The generated default-open policy lets agents read/search every current "
        "and future folder. Review the selected policy; narrow folder_access "
        "rules or bootstrap --policy with --variant default-closed for opt-in access."
    )

    def register_configs(self, config_store: ConfigStore) -> None:
        register_imap_configs(config_store)

    def bootstrap_variants(self, *, kind: str) -> Mapping[str, str]:
        if kind != "policy":
            return {}
        return {
            "default-open": "allow all folders first, then add deny rules",
            "default-closed": "deny all folders first, then add allow rules",
        }

    def bootstrap_config(
        self,
        *,
        kind: str,
        name: str,
        variant: str | None = None,
    ) -> object | None:
        if kind == "account":
            env_suffix = name.upper().replace("-", "_")
            if not env_suffix.endswith("_ACCOUNT"):
                env_suffix = f"{env_suffix}_ACCOUNT"
            return _imap_account_bootstrap_template(
                name=name,
                policy_name=f"{name}_policy",
                env_suffix=env_suffix,
            )
        if kind == "policy":
            return _imap_policy_bootstrap_template(
                name=name,
                variant=variant or "default-open",
            )
        return None

    def build_runtime(
        self,
        accounts: Mapping[str, object],
        policies: Mapping[str, object],
        context: ServiceRuntimeContext,
    ) -> object:
        from .client import IMAPClient

        imap_client_factory = cast(
            IMAPClientFactory,
            context.dependencies.get("imap_client_factory", IMAPClient),
        )
        artifact_store = cast(
            PluginArtifactStore | None,
            context.dependencies.get("artifact_store"),
        )
        return IMAPRuntime(
            accounts=accounts,
            policies=policies,
            imap_client_factory=imap_client_factory,
            artifact_store=artifact_store,
        )

    def check_config(
        self,
        *,
        accounts: Mapping[str, object],
        policies: Mapping[str, object],
    ) -> tuple[ConfigCheckWarning, ...]:
        imap_accounts = cast(Mapping[str, IMAPConfig], accounts)
        imap_policies = cast(Mapping[str, IMAPAccessPolicyConfig], policies)
        errors: list[ConfigCheckIssue] = []
        warnings: list[ConfigCheckWarning] = []
        for policy_name, policy in sorted(imap_policies.items()):
            try:
                validate_imap_policy(policy)
            except Exception as exc:
                errors.append(ConfigCheckIssue(message=str(exc), policy=policy_name))
        if errors:
            raise ConfigCheckError(errors)
        for account_name, imap_config in sorted(imap_accounts.items()):
            try:
                validate_imap_limits(imap_config.limits)
                active_archive(imap_config)
                target = quarantine_folder(imap_config)
            except ValueError as exc:
                errors.append(ConfigCheckIssue(message=str(exc), account=account_name))
                continue
            imap_policy = imap_policies.get(imap_config.policy)
            if imap_policy is None:
                continue
            resolver = IMAPPolicyResolver(
                folder_metadata=imap_config.folders,
                policy=imap_policy,
            )
            source_folder_names: list[str] = []
            configured_folder_names: list[str] = []
            if imap_config.default_folder:
                try:
                    resolver.resolve_folder(imap_config.default_folder)
                except Exception as exc:
                    errors.append(
                        ConfigCheckIssue(
                            message=(
                                "IMAP default_folder is invalid: "
                                f"{imap_config.default_folder}: {exc}"
                            ),
                            account=account_name,
                            policy=imap_config.policy,
                        )
                    )
                    continue
                source_folder_names.append(imap_config.default_folder)
            accessible_configured_folders = 0
            for folder_name in imap_config.folders:
                try:
                    folder = resolver.resolve_folder(folder_name)
                except Exception as exc:
                    errors.append(
                        ConfigCheckIssue(
                            message=(
                                "IMAP configured folder is invalid: "
                                f"{folder_name}: {exc}"
                            ),
                            account=account_name,
                            policy=imap_config.policy,
                        )
                    )
                    continue
                configured_folder_names.append(folder_name)
                source_folder_names.append(folder_name)
                if folder.access.allowed:
                    accessible_configured_folders += 1
            if not target and (
                imap_policy.operation_defaults.quarantine is IMAPOperationDecision.allow
                or any(
                    rule.quarantine is IMAPOperationDecision.allow
                    for rule in imap_policy.folders.values()
                )
            ):
                warnings.append(
                    ConfigCheckWarning(
                        message="Quarantine unavailable. Configure one dedicated QUARANTINE folder.",
                        account=account_name,
                        policy=imap_config.policy,
                    )
                )
            if (
                any(name != target for name in configured_folder_names)
                and accessible_configured_folders == 0
            ):
                warnings.append(
                    ConfigCheckWarning(
                        message="IMAP account has no accessible configured folders",
                        account=account_name,
                        policy=imap_config.policy,
                    )
                )
            for name in configured_folder_names:
                folder = resolver.resolve_folder(name)
                if (
                    folder.metadata.kind != IMAPFolderKind.DRAFTS
                    or not folder.policy.manages_drafts
                ):
                    continue
                if folder.policy.delete == IMAPOperationDecision.allow:
                    warnings.append(
                        ConfigCheckWarning(
                            message=f"{name}: set delete to deny to protect unmanaged drafts from general deletion.",
                            account=account_name,
                            policy=imap_config.policy,
                        )
                    )
                if not _has_trash_pattern(
                    imap_config
                ) and not _accessible_trash_folders(resolver, configured_folder_names):
                    warnings.append(
                        ConfigCheckWarning(
                            message=f"{name}: managed draft changes require an accessible TRASH folder. Draft creation is separate.",
                            account=account_name,
                            policy=imap_config.policy,
                        )
                    )
            warnings.extend(
                self._save_draft_config_warnings(
                    account_name=account_name,
                    imap_config=imap_config,
                    resolver=resolver,
                    resolved_configured_folders=configured_folder_names,
                )
            )
            if _delete_may_require_trash(
                resolver,
                source_folder_names,
                imap_policy,
            ):
                if not _accessible_trash_folders(resolver, configured_folder_names):
                    warnings.append(
                        ConfigCheckWarning(
                            message=permanent_delete_fallback_warning(account_name),
                            account=account_name,
                            policy=imap_config.policy,
                        )
                    )
        if errors:
            raise ConfigCheckError(errors)
        return tuple(warnings)

    def _save_draft_config_warnings(
        self,
        *,
        account_name: str,
        imap_config: IMAPConfig,
        resolver: IMAPPolicyResolver,
        resolved_configured_folders: Sequence[str] | None = None,
    ) -> list[ConfigCheckWarning]:
        warnings: list[ConfigCheckWarning] = []
        draft_folder_names = _draft_folder_names(imap_config)
        if not draft_folder_names:
            if "Drafts" in imap_config.folders:
                warnings.append(
                    ConfigCheckWarning(
                        message=(
                            "save_draft will not select Drafts by default because "
                            "the folder is not marked kind: DRAFTS"
                        ),
                        account=account_name,
                        policy=imap_config.policy,
                    )
                )
            return warnings

        draft_folder_name = _preferred_draft_folder_name(draft_folder_names)
        if (
            resolved_configured_folders is not None
            and draft_folder_name not in resolved_configured_folders
        ):
            return warnings
        if len(draft_folder_names) > 1:
            warnings.append(
                ConfigCheckWarning(
                    message=(
                        "save_draft has multiple configured DRAFTS folders; "
                        f"using {draft_folder_name} by default "
                        f"(configured: {', '.join(sorted(draft_folder_names))})"
                    ),
                    account=account_name,
                    policy=imap_config.policy,
                )
            )

        draft_folder = resolver.resolve_folder(draft_folder_name)
        if not draft_folder.access.allowed:
            warnings.append(
                ConfigCheckWarning(
                    message=(
                        f"save_draft cannot use {draft_folder_name} because "
                        "folder_access denies it"
                    ),
                    account=account_name,
                    policy=imap_config.policy,
                )
            )
        if draft_folder.policy.folder_append == IMAPOperationDecision.deny:
            warnings.append(
                ConfigCheckWarning(
                    message=(
                        f"save_draft cannot append to {draft_folder_name} because "
                        "folder_append is deny"
                    ),
                    account=account_name,
                    policy=imap_config.policy,
                )
            )
        missing_flags = [
            flag.name
            for flag in IMAP_DRAFT_SYSTEM_FLAGS
            if draft_folder.policy.system_flags[flag] != IMAPFlagMode.read_write
        ]
        if missing_flags:
            warnings.append(
                ConfigCheckWarning(
                    message=(
                        f"imap:save_draft cannot set required flags on "
                        f"{draft_folder_name} folder; set "
                        f"{', '.join(missing_flags)} to read_write to allow "
                        "them to be modified"
                    ),
                    account=account_name,
                    policy=imap_config.policy,
                )
            )
        return warnings

    def describe_capability(
        self,
        context: ServicePluginContext,
    ) -> CapabilityDescriptor:
        return CapabilityDescriptor(
            name=self.name,
            description="Read and manage mail through configured IMAP accounts.",
        )

    def describe_operations(
        self,
        context: ServicePluginContext,
    ) -> tuple[OperationDescriptor, ...]:
        runtime = context.runtimes.require(self.name, IMAPRuntime)
        if runtime.artifact_delivery_available():
            return IMAP_OPERATION_DESCRIPTORS
        return tuple(
            descriptor
            for descriptor in IMAP_OPERATION_DESCRIPTORS
            if descriptor.name not in {"get_attachment", "get_raw_message"}
        )

    def invoke_operation(
        self,
        operation: str,
        arguments: Mapping[str, object],
        context: ServicePluginContext,
    ) -> object:
        runtime = context.runtimes.require(self.name, IMAPRuntime)
        runtime_arguments = _operation_arguments(operation, arguments)
        runtime_method = getattr(runtime, operation)
        return _invoke_imap_operation(
            operation, lambda: runtime_method(**runtime_arguments)
        )

    def check_operation(
        self,
        operation: str,
        arguments: Mapping[str, object],
        context: ServicePluginContext,
    ) -> object:
        runtime = context.runtimes.require(self.name, IMAPRuntime)
        return runtime.check_operation(operation, arguments)


def plugin() -> IMAPServicePlugin:
    return IMAPServicePlugin()

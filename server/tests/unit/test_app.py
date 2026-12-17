from collections.abc import Sequence
from dataclasses import replace
from typing import Any, NoReturn, cast

import pytest

from arbiter_server.artifacts import ArtifactDescriptor, PluginArtifactStore
from arbiter_server.app import ArbiterApp
from arbiter_imap.archive import ArchiveItem, Restore
from arbiter_imap.config import (
    IMAPAccessPolicyConfig,
    IMAPConfig,
    IMAPFlagMode,
    IMAPFolderAccessConfig,
    IMAPFolderAccessRuleConfig,
    IMAPFolderConfig,
    IMAPFolderKind,
    IMAPFolderOperationPolicyConfig,
    IMAPFolderPolicyDefaultsConfig,
    IMAPMovePolicyConfig,
    IMAPOperationDecision,
    IMAPSystemFlagsPolicyConfig,
    default_imap_system_flags_policy,
)
from arbiter_smtp.config import (
    SMTPConfig,
    SMTPLimitsConfig,
    SMTPRecipientPolicyConfig,
    SMTPSentCopyFailureMode,
    SMTPSentCopyPolicyConfig,
    SMTPServicePolicyConfig,
)
from arbiter_server.services import RuntimeRegistry, ServicePluginContext
from arbiter_imap import IMAP_OPERATION_DESCRIPTORS, IMAPRuntime, IMAPServicePlugin
from arbiter_imap.mailbox import IMAPMailbox
from arbiter_imap.client import (
    IMAPMessagePage,
    FetchedIMAPMessage,
    IMAPAttachment,
    IMAPAttachmentContent,
)
from arbiter_smtp import SMTPRuntime, SMTPServicePlugin, SentCopyDestination


class FakeSMTPClient:
    def __init__(self) -> None:
        self.message_bytes: bytes | None = None
        self.sender: str | None = None
        self.recipients: list[str] | None = None

    def send(
        self,
        message_bytes: bytes,
        sender: str,
        recipients: list[str],
    ) -> None:
        self.message_bytes = message_bytes
        self.sender = sender
        self.recipients = recipients

    def test_connection(self) -> None:
        return None


class RecordingSMTPClientFactory:
    def __init__(self) -> None:
        self.configs: list[SMTPConfig] = []
        self.clients: list[FakeSMTPClient] = []

    def __call__(self, config: SMTPConfig) -> FakeSMTPClient:
        self.configs.append(config)
        client = FakeSMTPClient()
        self.clients.append(client)
        return client


class RecordingSentMessageAppender:
    def __init__(
        self,
        destination: SentCopyDestination | None = None,
    ) -> None:
        self.destination = destination or SentCopyDestination(
            account="primary",
            folder="Sent",
        )
        self.checked: list[dict[str, object]] = []
        self.resolved: list[dict[str, object]] = []
        self.appended: list[dict[str, object]] = []

    def check_destination(
        self,
        *,
        account: str,
        folder: str | None,
    ) -> SentCopyDestination:
        self.checked.append({"account": account, "folder": folder})
        return self.destination

    def resolve_destination(
        self,
        *,
        account: str,
        folder: str | None,
    ) -> SentCopyDestination:
        self.resolved.append({"account": account, "folder": folder})
        return self.destination

    def append_sent_message(
        self,
        *,
        account: str,
        folder: str,
        message_bytes: bytes,
    ) -> None:
        self.appended.append(
            {"account": account, "folder": folder, "message_bytes": message_bytes}
        )


class FakeIMAPClient:
    def read_draft_flags(self, **kwargs: object) -> tuple[list[str], str]:
        raise AssertionError("unexpected managed draft read")

    def save_managed_draft(self, **kwargs: object) -> dict[str, object]:
        raise AssertionError("unexpected managed draft creation")

    def change_managed_draft(self, **kwargs: object) -> dict[str, object]:
        raise AssertionError("unexpected managed draft change")

    def __init__(self) -> None:
        self.list_calls: list[dict[str, object]] = []
        self.get_calls: list[dict[str, object]] = []
        self.get_attachment_calls: list[dict[str, object]] = []
        self.search_calls: list[dict[str, object]] = []
        self.flag_calls: list[dict[str, object]] = []
        self.update_flag_calls: list[dict[str, object]] = []
        self.move_calls: list[dict[str, object]] = []
        self.mark_read_calls: list[dict[str, object]] = []
        self.delete_calls: list[dict[str, object]] = []
        self.append_calls: list[dict[str, object]] = []
        self.messages = [
            FetchedIMAPMessage(
                uid="42",
                subject="Status update",
                from_addr="sender@example.com",
                to=["bot@example.com"],
                cc=[],
                date="Tue, 03 Mar 2026 12:00:00 +0000",
                flags=["\\Seen", "\\Deleted", "bot.followed_up", "internal_only"],
                rfc822_message_id="<message-42@example.com>",
                text_body="Plain text body",
                html_body=None,
                snippet="Plain text body",
                attachments=[
                    IMAPAttachment(
                        id="part-2",
                        filename="contract.pdf",
                        content_type="application/pdf",
                        size=1234,
                        disposition="attachment",
                        content_id=None,
                        inline=False,
                    )
                ],
            )
        ]

    def list_messages(
        self, *, folder: str, limit: int, offset: int = 0
    ) -> IMAPMessagePage:
        self.list_calls.append({"folder": folder, "limit": limit, "offset": offset})
        return IMAPMessagePage(
            self.messages[offset : offset + limit], len(self.messages), True
        )

    def plan_folder_repairs(self, resolver: object) -> dict[str, str | None]:
        raise AssertionError("unexpected repair preview")

    def delete_folder(self, name: str) -> None:
        raise AssertionError("unexpected folder deletion")

    def rename_folder(self, source: str, destination: str, resolver: object) -> None:
        raise AssertionError("unexpected folder rename")

    def create_folder(self, name: str, resolver: object) -> None:
        raise AssertionError("unexpected folder creation")

    def repair_folder(self, name: str, resolver: object) -> tuple[bool, str]:
        raise AssertionError("unexpected folder creation")

    def list_folders(self) -> list[IMAPMailbox]:
        return [
            IMAPMailbox(name, "/")
            for name in ["Archive", "Archive/2024", "INBOX", "Sent", "Trash"]
        ]

    def test_connection(self, *, folders: Sequence[str]) -> None:
        return None

    def get_message(self, *, folder: str, uid: str) -> FetchedIMAPMessage:
        self.get_calls.append({"folder": folder, "uid": uid})
        return self.messages[0]

    def read_reply_source(self, *, folder: str, uid: str) -> tuple[bytes, str]:
        raise AssertionError("unexpected reply read")

    def mark_answered(self, *, folder: str, uid: str, uid_validity: str) -> None:
        raise AssertionError("unexpected Answered update")

    def get_raw_message(self, *, folder: str, uid: str) -> bytes:
        return b"From: sender@example.com\r\n\r\nOriginal body\r\n"

    def get_attachment(
        self,
        *,
        folder: str,
        uid: str,
        attachment_id: str,
    ) -> IMAPAttachmentContent:
        self.get_attachment_calls.append(
            {
                "folder": folder,
                "uid": uid,
                "attachment_id": attachment_id,
            }
        )
        return IMAPAttachmentContent(
            attachment=self.messages[0].attachments[0],
            content=b"PDF",
        )

    def search_messages(
        self,
        *,
        folder: str,
        query: str | None = None,
        limit: int,
        offset: int = 0,
        **filters: object,
    ) -> IMAPMessagePage:
        self.search_calls.append(
            {
                "folder": folder,
                "query": query,
                "limit": limit,
                "offset": offset,
                **{name: value for name, value in filters.items() if value is not None},
            }
        )
        return IMAPMessagePage(
            self.messages[offset : offset + limit], len(self.messages), True
        )

    def archive_message(self, *, target: object, uids: list[str]) -> list[ArchiveItem]:
        raise AssertionError("archive_message should not be called")

    def quarantine_move(self, **kwargs: object) -> NoReturn:
        raise AssertionError("unexpected quarantine move")

    def restore_message(
        self,
        *,
        restore: Restore,
        resolver: object,
        folder: str,
        uid: str,
        uid_validity: str,
    ) -> dict[str, object]:
        raise AssertionError("restore_message should not be called")

    def move_to_trash(self, *, folder: str, uid: str, trash: str) -> ArchiveItem:
        self.move_message(source_folder=folder, uid=uid, destination_folder=trash)
        return ArchiveItem(uid, destination=trash, status="moved")

    def move_message(
        self, *, source_folder: str, uid: str, destination_folder: str
    ) -> None:
        self.move_calls.append(
            {
                "source_folder": source_folder,
                "uid": uid,
                "destination_folder": destination_folder,
            }
        )

    def mark_message_read(self, *, folder: str, uid: str, read: bool) -> None:
        self.mark_read_calls.append({"folder": folder, "uid": uid, "read": read})

    def get_message_flags(self, *, folder: str, uid: str) -> list[str]:
        self.flag_calls.append({"folder": folder, "uid": uid})
        return self.messages[0].flags

    def update_message_flags(
        self,
        *,
        folder: str,
        uid: str,
        add_flags: Sequence[str],
        remove_flags: Sequence[str],
    ) -> None:
        self.update_flag_calls.append(
            {
                "folder": folder,
                "uid": uid,
                "add_flags": tuple(add_flags),
                "remove_flags": tuple(remove_flags),
            }
        )

    def delete_message(self, *, folder: str, uid: str) -> None:
        self.delete_calls.append({"folder": folder, "uid": uid})

    def append_message(
        self,
        *,
        folder: str,
        message_bytes: bytes,
        flags: Sequence[str] = (r"\Seen",),
    ) -> None:
        self.append_calls.append(
            {"folder": folder, "message_bytes": message_bytes, "flags": tuple(flags)}
        )


class RecordingIMAPClientFactory:
    def __init__(self) -> None:
        self.configs: list[IMAPConfig] = []
        self.clients: list[FakeIMAPClient] = []

    def __call__(self, config: IMAPConfig) -> FakeIMAPClient:
        self.configs.append(config)
        client = FakeIMAPClient()
        self.clients.append(client)
        return client


class FakeArtifactStore(PluginArtifactStore):
    def __init__(self) -> None:
        self._plugin = "imap"
        self.create_calls: list[dict[str, object]] = []

    def create(
        self,
        *,
        content: bytes,
        filename: str | None,
        content_type: str,
        source: dict[str, object],
    ) -> ArtifactDescriptor:
        self.create_calls.append(
            {
                "content": content,
                "filename": filename,
                "content_type": content_type,
                "source": source,
            }
        )
        return ArtifactDescriptor(
            id="art-1",
            url="http://127.0.0.1:8000/_arbiter/artifacts/art-1?nonce=nonce-1",
            filename=filename,
            content_type=content_type,
            size=len(content),
            sha256="sha256",
            created_at="2026-06-09T00:00:00+00:00",
            expires_after_idle_seconds=600,
            one_time=True,
        )


class FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _smtp_runtime(
    *,
    accounts: dict[str, SMTPConfig] | None = None,
    policies: dict[str, SMTPServicePolicyConfig] | None = None,
    smtp_client_factory: RecordingSMTPClientFactory | None = None,
    time_provider: FakeClock | None = None,
) -> SMTPRuntime:
    if time_provider is None:
        return SMTPRuntime(
            accounts=accounts
            or {
                "primary": SMTPConfig(
                    description="Primary SMTP account",
                    policy="bot",
                )
            },
            policies=policies or {"bot": SMTPServicePolicyConfig()},
            smtp_client_factory=smtp_client_factory or RecordingSMTPClientFactory(),
        )
    return SMTPRuntime(
        accounts=accounts
        or {
            "primary": SMTPConfig(
                description="Primary SMTP account",
                policy="bot",
            )
        },
        policies=policies or {"bot": SMTPServicePolicyConfig()},
        smtp_client_factory=smtp_client_factory or RecordingSMTPClientFactory(),
        time_provider=time_provider,
    )


def _imap_config(policy: str = "personal") -> IMAPConfig:
    return IMAPConfig(
        description="Personal IMAP account",
        policy=policy,
        default_folder="INBOX",
        folders={
            "INBOX": IMAPFolderConfig(description="Inbox"),
            "Archive": IMAPFolderConfig(
                description="Archive",
                kind=IMAPFolderKind.ARCHIVE,
            ),
            "Archive/2024": IMAPFolderConfig(
                description="Archived mail from 2024",
                kind=IMAPFolderKind.ARCHIVE,
            ),
            "Sent": IMAPFolderConfig(
                description="Sent mail",
                kind=IMAPFolderKind.SENT,
            ),
            "Trash": IMAPFolderConfig(
                description="Deleted mail",
                kind=IMAPFolderKind.TRASH,
            ),
        },
    )


def _imap_policy(
    *,
    search: IMAPOperationDecision = IMAPOperationDecision.allow,
    move: bool | IMAPMovePolicyConfig = False,
    delete: IMAPOperationDecision = IMAPOperationDecision.deny,
    mark_read: IMAPOperationDecision = IMAPOperationDecision.deny,
    seen: IMAPFlagMode = IMAPFlagMode.read_only,
) -> IMAPAccessPolicyConfig:
    return IMAPAccessPolicyConfig(
        folder_access=IMAPFolderAccessConfig(
            rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
        ),
        operation_defaults=IMAPFolderPolicyDefaultsConfig(
            read=IMAPOperationDecision.allow,
            search=search,
            move=move,
            mark_read=mark_read,
            delete=delete,
            folder_append=IMAPOperationDecision.deny,
            system_flags=replace(default_imap_system_flags_policy(), SEEN=seen),
            user_flags={
                "bot.followed_up": IMAPFlagMode.read_write,
                "triaged": IMAPFlagMode.read_only,
                "internal_only": IMAPFlagMode.hidden,
            },
        ),
        folders={
            "Sent": IMAPFolderOperationPolicyConfig(
                folder_append=IMAPOperationDecision.allow,
                system_flags=IMAPSystemFlagsPolicyConfig(SEEN=IMAPFlagMode.read_write),
                user_flags={"custom": IMAPFlagMode.read_write},
            )
        },
    )


def _expected_imap_operations(
    *,
    folder_append: str = "deny",
    seen: str = "read_only",
    custom: str | None = None,
) -> dict[str, object]:
    user_flags = {
        "bot.followed_up": "read_write",
        "triaged": "read_only",
    }
    if custom is not None:
        user_flags["custom"] = custom
    return {
        "read": "allow",
        "search": "allow",
        "move": {"allowed": False},
        "mark_read": "deny",
        "delete": "deny",
        "archive": "deny",
        "unarchive": "deny",
        "undelete": "deny",
        "quarantine": "deny",
        "update_draft": "deny",
        "delete_draft": "deny",
        "folder_append": folder_append,
        "system_flags": {
            "SEEN": seen,
            "FLAGGED": "read_only",
            "ANSWERED": "read_only",
            "DELETED": "read_only",
            "DRAFT": "read_only",
        },
        "user_flags": user_flags,
    }


def _imap_runtime(
    *,
    accounts: dict[str, IMAPConfig] | None = None,
    policies: dict[str, IMAPAccessPolicyConfig] | None = None,
    imap_client_factory: RecordingIMAPClientFactory | None = None,
    artifact_store: FakeArtifactStore | None = None,
) -> IMAPRuntime:
    return IMAPRuntime(
        accounts=accounts or {"personal": _imap_config()},
        policies=policies or {"personal": _imap_policy()},
        imap_client_factory=imap_client_factory or RecordingIMAPClientFactory(),
        artifact_store=cast(PluginArtifactStore | None, artifact_store),
    )


def _app(
    *,
    smtp_runtime: SMTPRuntime | None = None,
    imap_runtime: IMAPRuntime | None = None,
) -> ArbiterApp:
    runtimes: dict[str, object] = {}
    if smtp_runtime is not None:
        runtimes["smtp"] = smtp_runtime
    if imap_runtime is not None:
        runtimes["imap"] = imap_runtime
    return ArbiterApp(RuntimeRegistry(runtimes))


def test_imap_service_plugin_invocation_dispatches_runtime_arguments() -> None:
    calls: list[dict[str, object]] = []

    class RecordingRuntime(IMAPRuntime):
        def __init__(self) -> None:
            super().__init__(accounts={}, policies={})

    def recording_method(operation: str) -> object:
        def record(**kwargs: object) -> dict[str, object]:
            call = {"operation": operation, **kwargs}
            calls.append(call)
            return call

        return record

    cases: list[tuple[str, dict[str, object], dict[str, object]]] = [
        (
            "list_messages",
            {"account": "personal"},
            {
                "operation": "list_messages",
                "account": "personal",
                "folder": None,
                "limit": 20,
                "offset": 0,
            },
        ),
        (
            "delete_folder",
            {"account": "personal", "folder": "Old"},
            {"operation": "delete_folder", "account": "personal", "folder": "Old"},
        ),
        (
            "rename_folder",
            {"account": "personal", "folder": "Old", "destination_folder": "New"},
            {
                "operation": "rename_folder",
                "account": "personal",
                "folder": "Old",
                "destination_folder": "New",
            },
        ),
        (
            "create_folder",
            {"account": "personal", "folder": "Drafts"},
            {"operation": "create_folder", "account": "personal", "folder": "Drafts"},
        ),
        (
            "list_folders",
            {"account": "personal"},
            {
                "operation": "list_folders",
                "account": "personal",
                "root": None,
                "recursive": False,
            },
        ),
        (
            "get_message",
            {"account": "personal", "message_id": "42"},
            {
                "operation": "get_message",
                "account": "personal",
                "message_id": "42",
                "folder": None,
            },
        ),
        (
            "get_raw_message",
            {"account": "personal", "message_id": "42"},
            {
                "operation": "get_raw_message",
                "account": "personal",
                "message_id": "42",
                "folder": None,
            },
        ),
        (
            "get_attachment",
            {
                "account": "personal",
                "message_id": "42",
                "attachment_id": "part-1",
            },
            {
                "operation": "get_attachment",
                "account": "personal",
                "message_id": "42",
                "attachment_id": "part-1",
                "folder": None,
            },
        ),
        (
            "search_messages",
            {"account": "personal", "query": "invoice"},
            {
                "operation": "search_messages",
                "account": "personal",
                "query": "invoice",
                "folder": None,
                "limit": 20,
                "offset": 0,
                "from_text": None,
                "to_text": None,
                "cc_text": None,
                "subject": None,
                "body": None,
                "since": None,
                "before": None,
                "gmail_query": None,
                "seen": None,
            },
        ),
        (
            "search_folders",
            {"account": "personal", "query": "archive"},
            {
                "operation": "search_folders",
                "account": "personal",
                "query": "archive",
                "root": None,
                "recursive": True,
            },
        ),
        (
            "search_messages",
            {"account": "personal", "folder": ["INBOX", "Sent"], "body": "invoice"},
            {
                "operation": "search_messages",
                "account": "personal",
                "folder": ["INBOX", "Sent"],
                "limit": 20,
                "offset": 0,
                "query": None,
                "from_text": None,
                "to_text": None,
                "cc_text": None,
                "subject": None,
                "body": "invoice",
                "since": None,
                "before": None,
                "gmail_query": None,
                "seen": None,
            },
        ),
        (
            "search_account",
            {"account": "personal", "body": "invoice"},
            {
                "operation": "search_account",
                "account": "personal",
                "limit_per_folder": 20,
                "query": None,
                "from_text": None,
                "to_text": None,
                "cc_text": None,
                "subject": None,
                "body": "invoice",
                "since": None,
                "before": None,
                "gmail_query": None,
                "seen": None,
            },
        ),
        (
            "archive_message",
            {"account": "personal", "message_id": "42"},
            {
                "operation": "archive_message",
                "account": "personal",
                "message_id": "42",
                "folder": None,
            },
        ),
        (
            "archive_message",
            {"account": "personal", "message_id": ["42", "53"], "folder": "INBOX"},
            {
                "operation": "archive_message",
                "account": "personal",
                "message_id": ["42", "53"],
                "folder": "INBOX",
            },
        ),
        (
            "quarantine_message",
            {"account": "personal", "message_id": "42"},
            {
                "operation": "quarantine_message",
                "account": "personal",
                "message_id": "42",
                "folder": None,
            },
        ),
        (
            "undo_quarantine",
            {"account": "personal", "receipt": "one-use"},
            {
                "operation": "undo_quarantine",
                "account": "personal",
                "receipt": "one-use",
            },
        ),
        (
            "unarchive_message",
            {
                "account": "personal",
                "folder": "Archive",
                "message_id": "51",
                "uid_validity": "2",
            },
            {
                "operation": "unarchive_message",
                "account": "personal",
                "folder": "Archive",
                "message_id": "51",
                "uid_validity": "2",
            },
        ),
        (
            "undelete_message",
            {
                "account": "personal",
                "folder": "Trash",
                "message_id": "51",
                "uid_validity": "2",
            },
            {
                "operation": "undelete_message",
                "account": "personal",
                "folder": "Trash",
                "message_id": "51",
                "uid_validity": "2",
            },
        ),
        (
            "move_message",
            {
                "account": "personal",
                "message_id": "42",
                "destination_folder": "Archive",
            },
            {
                "operation": "move_message",
                "account": "personal",
                "message_id": "42",
                "destination_folder": "Archive",
                "folder": None,
            },
        ),
        (
            "mark_message_read",
            {"account": "personal", "message_id": "42"},
            {
                "operation": "mark_message_read",
                "account": "personal",
                "message_id": "42",
                "folder": None,
                "read": True,
            },
        ),
        (
            "get_message_flags",
            {"account": "personal", "message_id": "42"},
            {
                "operation": "get_message_flags",
                "account": "personal",
                "message_id": "42",
                "folder": None,
            },
        ),
        (
            "update_message_flags",
            {"account": "personal", "message_id": "42"},
            {
                "operation": "update_message_flags",
                "account": "personal",
                "message_id": "42",
                "folder": None,
                "add_flags": (),
                "remove_flags": (),
            },
        ),
        (
            "append_message",
            {"account": "personal", "message": "Subject: Hi\r\n\r\nBody"},
            {
                "operation": "append_message",
                "account": "personal",
                "message": "Subject: Hi\r\n\r\nBody",
                "folder": None,
                "flags": ("SEEN",),
            },
        ),
        (
            "save_draft",
            {"account": "personal", "message": "Subject: Draft\r\n\r\nBody"},
            {
                "operation": "save_draft",
                "account": "personal",
                "message": "Subject: Draft\r\n\r\nBody",
                "folder": None,
            },
        ),
        (
            "update_draft",
            {
                "account": "personal",
                "message_id": "41",
                "uid_validity": "37",
                "message": "Subject: New",
            },
            {
                "operation": "update_draft",
                "account": "personal",
                "message_id": "41",
                "uid_validity": "37",
                "message": "Subject: New",
                "folder": None,
            },
        ),
        (
            "delete_draft",
            {"account": "personal", "message_id": "41", "uid_validity": "37"},
            {
                "operation": "delete_draft",
                "account": "personal",
                "message_id": "41",
                "uid_validity": "37",
                "folder": None,
            },
        ),
        (
            "delete_message",
            {"account": "personal", "message_id": "42"},
            {
                "operation": "delete_message",
                "account": "personal",
                "message_id": "42",
                "folder": None,
                "permanent": False,
            },
        ),
    ]

    runtime = RecordingRuntime()
    for operation, _, _ in cases:
        setattr(runtime, operation, recording_method(operation))
    context = ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime}))
    plugin = IMAPServicePlugin()
    assert {operation for operation, _, _ in cases} == {
        descriptor.name for descriptor in IMAP_OPERATION_DESCRIPTORS
    }

    for operation, arguments, expected_call in cases:
        assert plugin.invoke_operation(operation, arguments, context) == expected_call

    assert calls == [expected_call for _, _, expected_call in cases]
    with pytest.raises(ValueError, match="unknown IMAP operation: not_real"):
        plugin.invoke_operation("not_real", {}, context)


def test_list_accounts_returns_service_grouped_summaries() -> None:
    app = _app(smtp_runtime=_smtp_runtime(), imap_runtime=_imap_runtime())

    assert app.list_accounts() == {
        "imap": {
            "personal": {
                "description": "Personal IMAP account",
                "guidance": "",
                "policy": "personal",
                "enabled": True,
                "create_folders": [],
                "rename_folders": [],
                "delete_folders": [],
                "message": {
                    "defaults": {
                        "read": "allow",
                        "search": "allow",
                        "move": False,
                        "mark_read": "deny",
                        "delete": "deny",
                        "archive": "deny",
                        "unarchive": "deny",
                        "undelete": "deny",
                        "quarantine": "deny",
                        "update_draft": "deny",
                        "delete_draft": "deny",
                        "folder_append": "deny",
                        "flags": {
                            "SEEN": "read_only",
                            "FLAGGED": "read_only",
                            "ANSWERED": "read_only",
                            "DELETED": "read_only",
                            "DRAFT": "read_only",
                            "user": {
                                "bot.followed_up": "read_write",
                                "triaged": "read_only",
                            },
                        },
                    },
                },
            },
        },
        "smtp": {
            "primary": {
                "description": "Primary SMTP account",
                "guidance": "",
                "policy": "bot",
                "enabled": True,
                "send": "allowed",
            },
        },
    }


def test_list_accounts_accepts_entry_point_supplied_service_runtime() -> None:
    class FakeRuntime:
        def account_summaries(self) -> dict[str, object]:
            return {
                "primary": {
                    "description": "Primary external account",
                    "enabled": True,
                }
            }

    app = ArbiterApp(RuntimeRegistry({"external": FakeRuntime()}))

    assert app.list_accounts() == {
        "external": {
            "primary": {
                "description": "Primary external account",
                "enabled": True,
            }
        }
    }


def test_send_email_uses_account_policy() -> None:
    factory = RecordingSMTPClientFactory()
    runtime = _smtp_runtime(
        accounts={
            "personal": SMTPConfig(
                description="Personal SMTP account",
                policy="personal",
            )
        },
        policies={
            "personal": SMTPServicePolicyConfig(
                recipient_policy=SMTPRecipientPolicyConfig(
                    allowed_domain_patterns=["example.com"],
                ),
            )
        },
        smtp_client_factory=factory,
    )

    result = runtime.send_email(
        account="personal",
        to=["to@example.com"],
        cc=["cc@example.com"],
        bcc=["bcc@example.com"],
        subject="Hello",
        text_body="Plain body",
    )

    assert result.tool == "send_email"
    assert result.recipient_count == 3
    assert len(factory.clients) == 1
    client = factory.clients[0]
    assert client.sender == "agent@example.com"
    assert client.recipients == [
        "to@example.com",
        "cc@example.com",
        "bcc@example.com",
    ]
    assert client.message_bytes is not None
    assert b"Subject: Hello" in client.message_bytes


def test_send_email_rejects_unconfigured_account() -> None:
    runtime = _smtp_runtime()

    with pytest.raises(ValueError, match="SMTP-enabled account: missing"):
        runtime.send_email(
            account="missing",
            to=["to@example.com"],
            subject="Hello",
            text_body="Plain body",
        )


def test_smtp_runtime_rejects_unknown_policy_reference() -> None:
    with pytest.raises(
        ValueError,
        match="SMTP account references an unknown policy: primary -> missing",
    ):
        _smtp_runtime(accounts={"primary": SMTPConfig(policy="missing")}, policies={})


def test_send_email_enforces_recipient_policy() -> None:
    runtime = _smtp_runtime(
        policies={
            "bot": SMTPServicePolicyConfig(
                recipient_policy=SMTPRecipientPolicyConfig(
                    blocked_domain_patterns=["blocked.example"],
                ),
            )
        }
    )

    with pytest.raises(ValueError, match="blocked by domain policy"):
        runtime.send_email(
            account="primary",
            to=["person@blocked.example"],
            subject="Hello",
            text_body="Plain body",
        )


def test_check_operation_reports_smtp_policy_denial() -> None:
    runtime = _smtp_runtime(
        policies={
            "bot": SMTPServicePolicyConfig(
                recipient_policy=SMTPRecipientPolicyConfig(
                    blocked_domain_patterns=["blocked.example"],
                ),
            )
        }
    )
    plugin = SMTPServicePlugin()
    context = ServicePluginContext(runtimes=RuntimeRegistry({"smtp": runtime}))

    result = cast(
        dict[str, Any],
        plugin.check_operation(
            "send_email",
            {
                "account": "primary",
                "to": ["person@blocked.example"],
                "subject": "Hello",
                "text_body": "Plain body",
            },
            context,
        ),
    )

    assert result["operation"] == "smtp:send_email"
    assert result["allowed"] is False
    assert result["failed_gate"] == "blocked_domain"
    assert result["why_not"] == (
        "send_email recipient is blocked by domain policy: person@blocked.example"
    )


def test_check_operation_allows_smtp_send_without_delivery() -> None:
    factory = RecordingSMTPClientFactory()
    runtime = _smtp_runtime(smtp_client_factory=factory)
    plugin = SMTPServicePlugin()
    context = ServicePluginContext(runtimes=RuntimeRegistry({"smtp": runtime}))

    result = cast(
        dict[str, Any],
        plugin.check_operation(
            "send_email",
            {
                "account": "primary",
                "to": ["to@example.com"],
                "subject": "Hello",
                "text_body": "Plain body",
            },
            context,
        ),
    )

    assert result["operation"] == "smtp:send_email"
    assert result["allowed"] is True
    assert result["evidence"]["recipient_count"] == 1
    assert factory.clients == []


def test_check_operation_reports_required_smtp_sent_copy_preflight_denial() -> None:
    factory = RecordingSMTPClientFactory()
    runtime = _smtp_runtime(
        policies={
            "bot": SMTPServicePolicyConfig(
                sent_copy=SMTPSentCopyPolicyConfig(
                    on_failure=SMTPSentCopyFailureMode.fail,
                ),
            )
        },
        smtp_client_factory=factory,
    )
    plugin = SMTPServicePlugin()
    context = ServicePluginContext(runtimes=RuntimeRegistry({"smtp": runtime}))

    result = cast(
        dict[str, Any],
        plugin.check_operation(
            "send_email",
            {
                "account": "primary",
                "to": ["to@example.com"],
                "subject": "Hello",
                "text_body": "Plain body",
            },
            context,
        ),
    )

    assert result["operation"] == "smtp:send_email"
    assert result["allowed"] is False
    assert result["failed_gate"] == "sent_copy"
    assert result["why_not"] == (
        "send_email sent-copy preflight failed: "
        "IMAP sent-copy appender is not configured"
    )
    assert factory.clients == []


def test_check_operation_uses_smtp_sent_copy_check_without_resolving_or_appending() -> (
    None
):
    factory = RecordingSMTPClientFactory()
    appender = RecordingSentMessageAppender()
    runtime = _smtp_runtime(
        policies={
            "bot": SMTPServicePolicyConfig(
                sent_copy=SMTPSentCopyPolicyConfig(
                    on_failure=SMTPSentCopyFailureMode.fail,
                ),
            )
        },
        smtp_client_factory=factory,
    )
    runtime.configure_sent_message_appender(appender)
    plugin = SMTPServicePlugin()
    context = ServicePluginContext(runtimes=RuntimeRegistry({"smtp": runtime}))

    result = cast(
        dict[str, Any],
        plugin.check_operation(
            "send_email",
            {
                "account": "primary",
                "to": ["to@example.com"],
                "subject": "Hello",
                "text_body": "Plain body",
            },
            context,
        ),
    )

    assert result["operation"] == "smtp:send_email"
    assert result["allowed"] is True
    assert result["evidence"]["sent_copy"] == {
        "status": "resolved",
        "account": "primary",
        "folder": "Sent",
    }
    assert appender.checked == [{"account": "primary", "folder": None}]
    assert appender.resolved == []
    assert appender.appended == []
    assert factory.clients == []


def test_check_operation_reports_smtp_rate_limit_without_consuming_attempt() -> None:
    clock = FakeClock()
    factory = RecordingSMTPClientFactory()
    runtime = _smtp_runtime(
        policies={
            "bot": SMTPServicePolicyConfig(
                limits=SMTPLimitsConfig(max_messages_per_minute=1)
            )
        },
        smtp_client_factory=factory,
        time_provider=clock,
    )
    runtime.send_email(
        account="primary",
        to=["to@example.com"],
        subject="Hello",
        text_body="Plain body",
    )
    plugin = SMTPServicePlugin()
    context = ServicePluginContext(runtimes=RuntimeRegistry({"smtp": runtime}))

    result = cast(
        dict[str, Any],
        plugin.check_operation(
            "send_email",
            {
                "account": "primary",
                "to": ["to@example.com"],
                "subject": "Hello again",
                "text_body": "Plain body",
            },
            context,
        ),
    )

    assert result["operation"] == "smtp:send_email"
    assert result["allowed"] is False
    assert result["failed_gate"] == "max_messages_per_minute"
    assert result["evidence"]["active_attempt_count"] == 1
    assert runtime._rate_limit_attempt_timestamps()["primary"] == [0.0]
    assert len(factory.clients) == 1


def test_send_email_enforces_rate_limit() -> None:
    clock = FakeClock()
    runtime = _smtp_runtime(
        policies={
            "bot": SMTPServicePolicyConfig(
                limits=SMTPLimitsConfig(max_messages_per_minute=1)
            )
        },
        time_provider=clock,
    )

    runtime.send_email(
        account="primary",
        to=["to@example.com"],
        subject="Hello",
        text_body="Plain body",
    )

    with pytest.raises(ValueError, match="max_messages_per_minute"):
        runtime.send_email(
            account="primary",
            to=["to@example.com"],
            subject="Hello again",
            text_body="Plain body",
        )

    clock.advance(61)
    runtime.send_email(
        account="primary",
        to=["to@example.com"],
        subject="Hello later",
        text_body="Plain body",
    )


def test_list_messages_uses_account_policy_and_folder_config() -> None:
    factory = RecordingIMAPClientFactory()
    runtime = _imap_runtime(imap_client_factory=factory)

    result = runtime.list_messages(account="personal", limit=1)

    assert result["account"] == "personal"
    assert result["folder"] == "INBOX"
    assert result["messages"] == [
        {
            "id": "42",
            "uid": "42",
            "subject": "Status update",
            "from": "sender@example.com",
            "to": ["bot@example.com"],
            "cc": [],
            "date": "Tue, 03 Mar 2026 12:00:00 +0000",
            "flags": ["SEEN", "DELETED", "bot.followed_up"],
            "rfc822_message_id": "<message-42@example.com>",
            "snippet": "Plain text body",
            "attachments": [
                {
                    "id": "part-2",
                    "filename": "contract.pdf",
                    "content_type": "application/pdf",
                    "size": 1234,
                    "disposition": "attachment",
                    "content_id": None,
                    "inline": False,
                    "deleted": False,
                }
            ],
        }
    ]
    assert factory.clients[0].list_calls == [
        {"folder": "INBOX", "limit": 1, "offset": 0}
    ]


def test_list_folders_returns_all_accessible_server_folders() -> None:
    factory = RecordingIMAPClientFactory()
    runtime = _imap_runtime(imap_client_factory=factory)

    result = runtime.list_folders(account="personal")
    folders = cast(list[dict[str, object]], result["folders"])
    assert [folder["name"] for folder in folders] == [
        "Archive",
        "INBOX",
        "Sent",
        "Trash",
    ]
    assert {key: value for key, value in result.items() if key != "folders"} == {
        "account": "personal",
        "root": None,
        "recursive": False,
    }
    assert folders[:2] == [
        {
            "name": "Archive",
            "description": "Archive",
            "kind": "ARCHIVE",
            "default": False,
            "operations": _expected_imap_operations(),
            "delimiter": "/",
            "selectable": True,
        },
        {
            "name": "INBOX",
            "description": "Inbox",
            "kind": None,
            "default": True,
            "operations": _expected_imap_operations(),
            "delimiter": "/",
            "selectable": True,
        },
    ]
    assert runtime.list_folders(account="personal", root="Archive") == {
        "account": "personal",
        "root": "Archive",
        "recursive": False,
        "folders": [
            {
                "name": "Archive/2024",
                "description": "Archived mail from 2024",
                "kind": "ARCHIVE",
                "default": False,
                "operations": _expected_imap_operations(),
                "delimiter": "/",
                "selectable": True,
            },
        ],
    }
    assert len(factory.clients) == 2


def test_search_folders_matches_name_description_and_kind() -> None:
    runtime = _imap_runtime()

    assert runtime.search_folders(account="personal", query="sent") == {
        "account": "personal",
        "query": "sent",
        "root": None,
        "recursive": True,
        "folders": [
            {
                "name": "Sent",
                "delimiter": "/",
                "selectable": True,
                "description": "Sent mail",
                "kind": "SENT",
                "default": False,
                "operations": _expected_imap_operations(
                    folder_append="allow",
                    seen="read_write",
                    custom="read_write",
                ),
            },
        ],
    }
    assert runtime.search_folders(
        account="personal",
        query="archive",
        root="Archive",
        recursive=True,
    ) == {
        "account": "personal",
        "query": "archive",
        "root": "Archive",
        "recursive": True,
        "folders": [
            {
                "name": "Archive/2024",
                "description": "Archived mail from 2024",
                "kind": "ARCHIVE",
                "default": False,
                "operations": _expected_imap_operations(),
                "delimiter": "/",
                "selectable": True,
            },
        ],
    }


def test_search_folders_requires_non_empty_query() -> None:
    runtime = _imap_runtime()

    with pytest.raises(ValueError, match="search_folders requires a non-empty query"):
        runtime.search_folders(account="personal", query=" ")


def test_imap_runtime_rejects_unknown_policy_reference() -> None:
    with pytest.raises(
        ValueError,
        match="IMAP account references an unknown policy: personal -> missing",
    ):
        _imap_runtime(
            accounts={"personal": _imap_config(policy="missing")}, policies={}
        )


def test_get_message_includes_body() -> None:
    factory = RecordingIMAPClientFactory()
    runtime = _imap_runtime(imap_client_factory=factory)

    result = runtime.get_message(account="personal", message_id="42")

    message = result["message"]
    assert isinstance(message, dict)
    assert message["text_body"] == "Plain text body"
    assert message["html_body"] is None
    assert message["attachments"] == [
        {
            "id": "part-2",
            "filename": "contract.pdf",
            "content_type": "application/pdf",
            "size": 1234,
            "disposition": "attachment",
            "content_id": None,
            "inline": False,
            "deleted": False,
        }
    ]
    assert factory.clients[0].get_calls == [{"folder": "INBOX", "uid": "42"}]


def test_get_attachment_returns_one_time_artifact_descriptor() -> None:
    factory = RecordingIMAPClientFactory()
    artifact_store = FakeArtifactStore()
    runtime = _imap_runtime(
        imap_client_factory=factory,
        artifact_store=artifact_store,
    )

    result = runtime.get_attachment(
        account="personal",
        message_id="42",
        attachment_id="part-2",
    )

    assert result["account"] == "personal"
    assert result["folder"] == "INBOX"
    assert result["message_id"] == "42"
    assert result["attachment"] == {
        "id": "part-2",
        "filename": "contract.pdf",
        "content_type": "application/pdf",
        "size": 1234,
        "disposition": "attachment",
        "content_id": None,
        "inline": False,
        "deleted": False,
    }
    assert result["delivery"] == "arbiter_artifact"
    artifact = cast(dict[str, object], result["artifact"])
    assert artifact["filename"] == "contract.pdf"
    assert artifact["content_type"] == "application/pdf"
    assert artifact["size"] == 3
    assert factory.clients[0].get_attachment_calls == [
        {
            "folder": "INBOX",
            "uid": "42",
            "attachment_id": "part-2",
        }
    ]
    assert artifact_store.create_calls == [
        {
            "content": b"PDF",
            "filename": "contract.pdf",
            "content_type": "application/pdf",
            "source": {
                "account": "personal",
                "folder": "INBOX",
                "message_id": "42",
                "attachment_id": "part-2",
            },
        }
    ]


@pytest.mark.parametrize("operation", ["get_attachment", "get_raw_message"])
def test_imap_artifact_operations_require_artifact_store(operation: str) -> None:
    runtime = _imap_runtime()
    plugin = IMAPServicePlugin()
    context = ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime}))

    operation_names = {
        descriptor.name for descriptor in plugin.describe_operations(context)
    }

    assert "get_message" in operation_names
    assert operation not in operation_names
    arguments = {"account": "personal", "message_id": "42"}
    if operation == "get_attachment":
        arguments["attachment_id"] = "part-1"
    with pytest.raises(ValueError, match="requires server artifact storage"):
        plugin.invoke_operation(operation, arguments, context)


@pytest.mark.parametrize(
    "criteria",
    [
        {"query": "invoice"},
        {"subject": "invoice", "since": "2026-01-01"},
        {"gmail_query": "+Dino"},
    ],
)
def test_search_messages_requires_policy_permission(criteria) -> None:
    runtime = _imap_runtime(
        policies={"personal": _imap_policy(search=IMAPOperationDecision.deny)}
    )

    with pytest.raises(ValueError, match="search_messages is not allowed"):
        runtime.search_messages(account="personal", **criteria)


def test_move_message_requires_policy_permission() -> None:
    runtime = _imap_runtime()

    with pytest.raises(ValueError, match="destination folder is not allowed"):
        runtime.move_message(
            account="personal",
            message_id="42",
            destination_folder="Archive",
        )


def test_mark_message_read_requires_read_write_seen_flag() -> None:
    runtime = _imap_runtime(
        policies={"personal": _imap_policy(mark_read=IMAPOperationDecision.allow)}
    )

    with pytest.raises(ValueError, match="read_write access"):
        runtime.mark_message_read(account="personal", message_id="42")


def test_check_operation_uses_seen_flag_policy_for_mark_message_read() -> None:
    runtime = _imap_runtime(
        policies={"personal": _imap_policy(mark_read=IMAPOperationDecision.allow)}
    )
    plugin = IMAPServicePlugin()
    context = ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime}))

    result = cast(
        dict[str, Any],
        plugin.check_operation(
            "mark_message_read",
            {"account": "personal", "folder": "INBOX", "message_id": "42"},
            context,
        ),
    )

    assert result["operation"] == "imap:mark_message_read"
    assert result["allowed"] is False
    assert result["failed_gate"] == "SEEN"
    assert result["why_not"] == (
        "mark_message_read requires read_write access to the SEEN flag for account: personal"
    )


def test_get_and_update_message_flags_apply_effective_flag_policy() -> None:
    factory = RecordingIMAPClientFactory()
    runtime = _imap_runtime(
        policies={
            "personal": _imap_policy(
                seen=IMAPFlagMode.read_write,
            )
        },
        imap_client_factory=factory,
    )

    assert runtime.get_message_flags(account="personal", message_id="42") == {
        "account": "personal",
        "folder": "INBOX",
        "message_id": "42",
        "flags": ["SEEN", "DELETED", "bot.followed_up"],
    }
    assert runtime.update_message_flags(
        account="personal",
        message_id="42",
        add_flags=["SEEN", "bot.followed_up"],
        remove_flags=["bot.followed_up"],
    ) == {
        "ok": True,
        "account": "personal",
        "folder": "INBOX",
        "message_id": "42",
        "add_flags": ["\\Seen", "bot.followed_up"],
        "remove_flags": ["bot.followed_up"],
    }
    assert factory.clients[0].flag_calls == [{"folder": "INBOX", "uid": "42"}]
    assert factory.clients[1].update_flag_calls == [
        {
            "folder": "INBOX",
            "uid": "42",
            "add_flags": ("\\Seen", "bot.followed_up"),
            "remove_flags": ("bot.followed_up",),
        }
    ]


def test_update_message_flags_rejects_invalid_flag_names() -> None:
    runtime = _imap_runtime()

    with pytest.raises(ValueError, match="must be a non-system IMAP atom"):
        runtime.update_message_flags(
            account="personal",
            message_id="42",
            add_flags=[r"\Seen) bad"],
        )


def test_update_message_flags_requires_read_write_for_every_changed_flag() -> None:
    runtime = _imap_runtime()

    with pytest.raises(ValueError, match="read_write access"):
        runtime.update_message_flags(
            account="personal",
            message_id="42",
            add_flags=["triaged"],
        )


def test_check_operation_uses_flag_policy_for_update_message_flags() -> None:
    runtime = _imap_runtime()
    plugin = IMAPServicePlugin()
    context = ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime}))

    result = cast(
        dict[str, Any],
        plugin.check_operation(
            "update_message_flags",
            {
                "account": "personal",
                "folder": "INBOX",
                "message_id": "42",
                "add_flags": ["triaged"],
            },
            context,
        ),
    )

    assert result["operation"] == "imap:update_message_flags"
    assert result["allowed"] is False
    assert (
        result["why_not"]
        == "update_message_flags requires read_write access to every changed flag"
    )


def test_check_operation_reports_imap_access_rule_denial() -> None:
    runtime = _imap_runtime(
        policies={
            "personal": IMAPAccessPolicyConfig(
                folder_access=IMAPFolderAccessConfig(
                    rules=[
                        IMAPFolderAccessRuleConfig(allow_glob="*"),
                        IMAPFolderAccessRuleConfig(deny_exact="Archive"),
                    ]
                ),
                operation_defaults=IMAPFolderPolicyDefaultsConfig(
                    read=IMAPOperationDecision.allow,
                    search=IMAPOperationDecision.allow,
                ),
            )
        }
    )
    plugin = IMAPServicePlugin()
    context = ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime}))

    result = cast(
        dict[str, Any],
        plugin.check_operation(
            "get_message",
            {"account": "personal", "folder": "Archive", "message_id": "42"},
            context,
        ),
    )

    assert result["operation"] == "imap:get_message"
    assert result["allowed"] is False
    assert result["why_not"] == "folder is not accessible for account"
    assert result["access_rules"] == [
        {"index": 1, "rule": {"allow_glob": "*"}, "decision": "allow"},
        {"index": 2, "rule": {"deny_exact": "Archive"}, "decision": "deny"},
    ]


def test_check_operation_reports_imap_move_destination_evidence() -> None:
    runtime = _imap_runtime()
    plugin = IMAPServicePlugin()
    context = ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime}))

    result = cast(
        dict[str, Any],
        plugin.check_operation(
            "move_message",
            {
                "account": "personal",
                "folder": "INBOX",
                "message_id": "42",
                "destination_folder": "Archive",
            },
            context,
        ),
    )

    assert result["operation"] == "imap:move_message"
    assert result["allowed"] is False
    assert result["failed_gate"] == "destination_selector"
    evidence = result["evidence"]
    assert evidence["source_folder"]["name"] == "INBOX"
    assert evidence["destination_folder"]["name"] == "Archive"
    assert evidence["destination_folder"]["kind"] == "ARCHIVE"


def test_check_operation_reports_imap_append_requires_message() -> None:
    runtime = _imap_runtime()
    plugin = IMAPServicePlugin()
    context = ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime}))

    result = cast(
        dict[str, Any],
        plugin.check_operation(
            "append_message",
            {"account": "personal", "folder": "INBOX"},
            context,
        ),
    )

    assert result["operation"] == "imap:append_message"
    assert result["allowed"] is False
    assert result["why_not"] == "append_message requires a non-empty message"


def test_check_operation_reports_imap_append_denial() -> None:
    runtime = _imap_runtime()
    plugin = IMAPServicePlugin()
    context = ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime}))

    result = cast(
        dict[str, Any],
        plugin.check_operation(
            "append_message",
            {
                "account": "personal",
                "folder": "INBOX",
                "message": "Subject: Hello\r\n\r\nBody",
            },
            context,
        ),
    )

    assert result["operation"] == "imap:append_message"
    assert result["allowed"] is False
    assert result["why_not"] == "folder_append is not allowed for account: personal"
    assert result["evidence"]["folder"]["operations"]["folder_append"] == "deny"


def test_check_operation_reports_imap_save_draft_denial() -> None:
    imap_config = _imap_config()
    imap_config.folders["Drafts"] = IMAPFolderConfig(
        description="Draft messages",
        kind=IMAPFolderKind.DRAFTS,
    )
    imap_policy = _imap_policy()
    imap_policy.folders["Drafts"] = IMAPFolderOperationPolicyConfig(
        folder_append=IMAPOperationDecision.allow,
    )
    runtime = _imap_runtime(
        accounts={"personal": imap_config},
        policies={"personal": imap_policy},
    )
    plugin = IMAPServicePlugin()
    context = ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime}))

    result = cast(
        dict[str, Any],
        plugin.check_operation(
            "save_draft",
            {
                "account": "personal",
                "message": "Subject: Draft\r\n\r\nBody",
            },
            context,
        ),
    )

    assert result["operation"] == "imap:save_draft"
    assert result["allowed"] is False
    assert "read_write access" in result["why_not"]


def test_check_operation_reports_permanent_delete_fallback_without_trash() -> None:
    imap_config = _imap_config()
    del imap_config.folders["Trash"]
    runtime = _imap_runtime(
        accounts={"personal": imap_config},
        policies={"personal": _imap_policy(delete=IMAPOperationDecision.allow)},
    )
    plugin = IMAPServicePlugin()
    context = ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime}))

    result = cast(
        dict[str, Any],
        plugin.check_operation(
            "delete_message",
            {"account": "personal", "folder": "INBOX", "message_id": "42"},
            context,
        ),
    )

    assert result["operation"] == "imap:delete_message"
    assert result["allowed"] is True
    assert result["permanent"] is True
    assert result["evidence"]["delete_mode"] == "permanent"
    assert result["evidence"]["warning"] == (
        "delete_message operations will permanently delete messages for "
        "account: personal because no accessible TRASH folder exists"
    )


def test_imap_mutations_use_configured_account_policy() -> None:
    factory = RecordingIMAPClientFactory()
    runtime = _imap_runtime(
        policies={
            "personal": _imap_policy(
                move=True,
                delete=IMAPOperationDecision.allow,
                mark_read=IMAPOperationDecision.allow,
                seen=IMAPFlagMode.read_write,
            )
        },
        imap_client_factory=factory,
    )

    assert runtime.move_message(
        account="personal",
        message_id="42",
        destination_folder="Archive",
    ) == {
        "ok": True,
        "account": "personal",
        "source_folder": "INBOX",
        "destination_folder": "Archive",
        "message_id": "42",
    }
    assert runtime.mark_message_read(
        account="personal",
        message_id="42",
        read=False,
    ) == {
        "ok": True,
        "account": "personal",
        "folder": "INBOX",
        "message_id": "42",
        "read": False,
    }
    assert runtime.delete_message(
        account="personal",
        message_id="42",
        permanent=True,
    ) == {
        "ok": True,
        "account": "personal",
        "folder": "INBOX",
        "message_id": "42",
        "permanent": True,
        "managed": False,
        "undo_available": False,
        "destination_folder": None,
    }
    assert factory.clients[0].move_calls == [
        {"source_folder": "INBOX", "uid": "42", "destination_folder": "Archive"}
    ]
    assert factory.clients[1].mark_read_calls == [
        {"folder": "INBOX", "uid": "42", "read": False}
    ]
    assert factory.clients[2].delete_calls == [{"folder": "INBOX", "uid": "42"}]


def test_delete_message_soft_deletes_to_accessible_trash_folder() -> None:
    factory = RecordingIMAPClientFactory()
    runtime = _imap_runtime(
        policies={"personal": _imap_policy(delete=IMAPOperationDecision.allow)},
        imap_client_factory=factory,
    )

    assert runtime.delete_message(account="personal", message_id="42") == {
        "ok": True,
        "account": "personal",
        "folder": "INBOX",
        "message_id": "42",
        "permanent": False,
        "managed": False,
        "undo_available": False,
        "status": "moved",
        "destination_folder": "Trash",
    }
    assert factory.clients[1].move_calls == [
        {"source_folder": "INBOX", "uid": "42", "destination_folder": "Trash"}
    ]


def test_delete_message_falls_back_to_permanent_without_accessible_trash() -> None:
    imap_config = _imap_config()
    del imap_config.folders["Trash"]
    factory = RecordingIMAPClientFactory()
    runtime = _imap_runtime(
        accounts={"personal": imap_config},
        policies={"personal": _imap_policy(delete=IMAPOperationDecision.allow)},
        imap_client_factory=factory,
    )

    assert runtime.delete_message(account="personal", message_id="42") == {
        "ok": True,
        "account": "personal",
        "folder": "INBOX",
        "message_id": "42",
        "permanent": True,
        "managed": False,
        "undo_available": False,
        "destination_folder": None,
    }
    assert factory.clients[0].delete_calls == [{"folder": "INBOX", "uid": "42"}]
    assert factory.clients[0].move_calls == []


def test_append_sent_message_uses_configured_folder() -> None:
    factory = RecordingIMAPClientFactory()
    runtime = _imap_runtime(imap_client_factory=factory)

    runtime.append_sent_message(
        account="personal",
        folder="Sent",
        message_bytes=b"Subject: Hello\r\n\r\nBody",
    )

    assert factory.clients[0].append_calls == [
        {
            "folder": "Sent",
            "message_bytes": b"Subject: Hello\r\n\r\nBody",
            "flags": (r"\Seen",),
        }
    ]


def test_append_message_uses_allowed_folder() -> None:
    factory = RecordingIMAPClientFactory()
    runtime = _imap_runtime(imap_client_factory=factory)

    assert runtime.append_message(
        account="personal",
        folder="Sent",
        message="Subject: Hello\r\n\r\nBody",
        flags=["\\Seen", "custom"],
    ) == {
        "ok": True,
        "account": "personal",
        "folder": "Sent",
        "flags": ["\\Seen", "custom"],
    }
    assert factory.clients[0].append_calls == [
        {
            "folder": "Sent",
            "message_bytes": b"Subject: Hello\r\n\r\nBody",
            "flags": ("\\Seen", "custom"),
        }
    ]


def test_append_message_requires_read_write_for_every_flag() -> None:
    runtime = _imap_runtime()

    with pytest.raises(ValueError, match="read_write access"):
        runtime.append_message(
            account="personal",
            folder="Sent",
            message="Subject: Hello\r\n\r\nBody",
            flags=["internal_only"],
        )


def test_save_draft_uses_configured_drafts_folder() -> None:
    factory = RecordingIMAPClientFactory()
    imap_config = _imap_config()
    imap_config.folders["Drafts"] = IMAPFolderConfig(
        description="Draft messages",
        kind=IMAPFolderKind.DRAFTS,
    )
    imap_policy = _imap_policy()
    imap_policy.folders["Drafts"] = IMAPFolderOperationPolicyConfig(
        folder_append=IMAPOperationDecision.allow,
        system_flags=replace(
            default_imap_system_flags_policy(),
            SEEN=IMAPFlagMode.read_write,
            DRAFT=IMAPFlagMode.read_write,
        ),
    )
    runtime = _imap_runtime(
        accounts={"personal": imap_config},
        policies={"personal": imap_policy},
        imap_client_factory=factory,
    )

    assert runtime.save_draft(
        account="personal",
        message="Subject: Draft\r\n\r\nBody",
    ) == {
        "ok": True,
        "account": "personal",
        "folder": "Drafts",
        "flags": [r"\Draft", r"\Seen"],
    }
    assert factory.clients[0].append_calls == [
        {
            "folder": "Drafts",
            "message_bytes": b"Subject: Draft\r\n\r\nBody",
            "flags": (r"\Draft", r"\Seen"),
        }
    ]


def test_save_draft_requires_draft_flag_write_access() -> None:
    imap_config = _imap_config()
    imap_config.folders["Drafts"] = IMAPFolderConfig(
        description="Draft messages",
        kind=IMAPFolderKind.DRAFTS,
    )
    imap_policy = _imap_policy()
    imap_policy.folders["Drafts"] = IMAPFolderOperationPolicyConfig(
        folder_append=IMAPOperationDecision.allow,
    )
    runtime = _imap_runtime(
        accounts={"personal": imap_config},
        policies={"personal": imap_policy},
    )

    with pytest.raises(ValueError, match="read_write access"):
        runtime.save_draft(
            account="personal",
            message="Subject: Draft\r\n\r\nBody",
        )


def test_managed_sent_copy_does_not_grant_public_append() -> None:
    factory = RecordingIMAPClientFactory()
    policy = _imap_policy()
    policy.folders["Sent"].folder_append = IMAPOperationDecision.deny
    runtime = _imap_runtime(policies={"personal": policy}, imap_client_factory=factory)
    payload = "Subject: Hello\r\n\r\nBody"

    runtime.check_sent_copy(account="personal", folder="Sent")
    assert factory.clients == []
    runtime.append_sent_message(
        account="personal", folder="Sent", message_bytes=payload.encode()
    )
    assert factory.clients[0].append_calls[0]["message_bytes"] == payload.encode()

    with pytest.raises(ValueError, match="folder_append is not allowed"):
        runtime.append_message(account="personal", folder="Sent", message=payload)
    assert len(factory.clients) == 1

    from arbiter_server.services import OperationCatalog

    app = OperationCatalog(
        [IMAPServicePlugin()],
        ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime})),
        max_account_preview_limit=10,
        max_operation_preview_limit=10,
    )
    with pytest.raises(ValueError, match="unknown argument"):
        app.invoke_operation(
            "imap:append_message",
            {
                "account": "personal",
                "folder": "Sent",
                "message": payload,
                "managed_sent_copy": True,
            },
        )
    for operation in ("append_sent_message", "check_sent_copy"):
        with pytest.raises(ValueError, match="unknown operation"):
            app.invoke_operation(
                "imap:" + operation, {"account": "personal", "folder": "Sent"}
            )
    assert len(factory.clients) == 1


@pytest.mark.parametrize("denial", ["access", "flag"])
def test_managed_sent_copy_preserves_access_and_flag_checks(denial) -> None:
    factory = RecordingIMAPClientFactory()
    policy = _imap_policy()
    policy.folders["Sent"].folder_append = IMAPOperationDecision.deny
    if denial == "access":
        policy.folder_access.rules = [IMAPFolderAccessRuleConfig(deny_glob="*")]
    else:
        policy.folders["Sent"].system_flags = IMAPSystemFlagsPolicyConfig(
            SEEN=IMAPFlagMode.read_only
        )
    runtime = _imap_runtime(policies={"personal": policy}, imap_client_factory=factory)
    for action in (
        lambda: runtime.check_sent_copy(account="personal", folder="Sent"),
        lambda: runtime.append_sent_message(
            account="personal",
            folder="Sent",
            message_bytes=b"Subject: Hello\r\n\r\nBody",
        ),
    ):
        with pytest.raises(ValueError):
            action()
    assert factory.clients == []


@pytest.mark.parametrize("operation", ["list_messages", "search_messages"])
def test_imap_result_offset_is_forwarded_and_reports_page_end(operation) -> None:
    factory = RecordingIMAPClientFactory()
    runtime = _imap_runtime(imap_client_factory=factory)
    arguments = {"account": "personal", "limit": 1, "offset": 1}
    if operation == "search_messages":
        arguments["query"] = "invoice"
    result = getattr(runtime, operation)(**arguments)
    assert result["offset"] == 1 and result["pagination_supported"] is True
    assert result["matched_count"] == 1 and result["truncated"] is False
    assert result["messages"] == []
    calls = getattr(
        factory.clients[0],
        "list_calls" if operation == "list_messages" else "search_calls",
    )
    assert calls[0]["offset"] == 1


@pytest.mark.parametrize("operation", ["list_messages", "search_messages"])
@pytest.mark.parametrize("offset", [-1, 4294967296, True, 1.5, "1"])
def test_invalid_imap_result_offset_does_not_contact_upstream(
    operation, offset
) -> None:
    factory = RecordingIMAPClientFactory()
    runtime = _imap_runtime(imap_client_factory=factory)
    arguments = {"account": "personal", "offset": offset}
    if operation == "search_messages":
        arguments["query"] = "invoice"
    with pytest.raises(ValueError, match="offset"):
        getattr(runtime, operation)(**arguments)
    assert factory.clients == []


def test_field_only_search_forwards_all_native_filters_and_pagination() -> None:
    factory = RecordingIMAPClientFactory()
    runtime = _imap_runtime(imap_client_factory=factory)
    filters: dict[str, Any] = {
        "from_text": "sender",
        "to_text": "recipient",
        "cc_text": "copy",
        "subject": "invoice",
        "body": "screen",
        "since": "2026-01-01",
        "before": "2027-01-01",
    }
    result = runtime.search_messages(account="personal", limit=1, offset=1, **filters)
    assert factory.clients[0].search_calls == [
        {"folder": "INBOX", "query": None, "limit": 1, "offset": 1, **filters}
    ]
    assert result["query"] is None
    assert all(result[key] == value for key, value in filters.items())
    assert result["matched_count"] == 1 and result["messages"] == []


def test_gmail_only_search_forwards_native_query_and_echoes_selected_mode() -> None:
    factory = RecordingIMAPClientFactory()
    runtime = _imap_runtime(imap_client_factory=factory)
    result = runtime.search_messages(account="personal", gmail_query="+Dino", limit=1)
    assert factory.clients[0].search_calls == [
        {
            "folder": "INBOX",
            "query": None,
            "limit": 1,
            "offset": 0,
            "gmail_query": "+Dino",
        }
    ]
    assert result["gmail_query"] == "+Dino"

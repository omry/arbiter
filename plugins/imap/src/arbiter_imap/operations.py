from __future__ import annotations

from dataclasses import dataclass, field

from arbiter_server.services import OperationDescriptor

from .config import IMAPSystemFlag


@dataclass(frozen=True)
class ListFoldersInput:
    account: str = field(
        metadata={"description": "Configured IMAP account name."},
    )
    root: str | None = field(
        default=None,
        metadata={
            "description": (
                "Exact server folder name whose descendants to list; the root "
                "itself is excluded. Omit to start at the account root."
            ),
        },
    )
    recursive: bool = field(
        default=False,
        metadata={
            "description": (
                "Include all descendants when true, or only immediate children "
                "when false (default). Uses each server folder's hierarchy delimiter."
            )
        },
    )


@dataclass(frozen=True)
class FolderNameInput:
    account: str = field(metadata={"description": "Configured IMAP account name."})
    folder: str = field(
        metadata={
            "description": "Exact permitted mailbox name, including any existing parents."
        }
    )


@dataclass(frozen=True)
class RenameFolderInput:
    account: str = field(metadata={"description": "Configured IMAP account name."})
    folder: str = field(metadata={"description": "Exact existing folder name."})
    destination_folder: str = field(
        metadata={"description": "New full name under existing parents."}
    )


@dataclass(frozen=True)
class ListMessagesInput:
    account: str = field(
        metadata={"description": "Configured IMAP account name."},
    )
    folder: str | None = field(
        default=None,
        metadata={
            "description": (
                "Configured IMAP folder name. Defaults to the account default folder."
            ),
        },
    )
    limit: int = field(
        default=20,
        metadata={
            "description": "Maximum messages to return (at most 100). Results include matched_count, truncated, and pagination_supported.",
            "minimum": 1,
            "maximum": 100,
        },
    )

    offset: int = field(
        default=0,
        metadata={
            "description": (
                "Number of matches to skip in descending UID order. Nonzero offsets "
                "require upstream ESEARCH, SEARCHRES, and CONTEXT=SEARCH support. "
                "Each call uses live results; mailbox changes can shift offsets."
            ),
            "minimum": 0,
            "maximum": 4294967295,
        },
    )


@dataclass(frozen=True)
class GetMessageInput:
    account: str = field(
        metadata={"description": "Configured IMAP account name."},
    )
    message_id: str = field(
        metadata={"description": "IMAP UID scoped to the selected account and folder."},
    )
    folder: str | None = field(
        default=None,
        metadata={
            "description": (
                "Configured IMAP folder name. Defaults to the account default folder."
            ),
        },
    )


@dataclass(frozen=True)
class ArchiveMessageInput:
    account: str = field(metadata={"description": "Configured IMAP account name."})
    message_id: str | list[str] = field(
        metadata={
            "description": "One IMAP UID or a list of 1–500 distinct UID strings in the source folder. A list returns one result per UID in input order. Use smaller batches if the server has a lower limit."
        }
    )
    folder: str | None = field(
        default=None,
        metadata={"description": "Source folder. Omit for the account default."},
    )


@dataclass(frozen=True)
class UndoQuarantineInput:
    account: str = field(metadata={"description": "Configured IMAP account name."})
    receipt: str = field(
        metadata={
            "description": "Single-use receipt returned by quarantine_message on this account."
        }
    )


@dataclass(frozen=True)
class RestoreMessageInput:
    account: str = field(metadata={"description": "Configured IMAP account name."})
    folder: str = field(
        metadata={
            "description": "Exact archive or Trash folder containing the message."
        }
    )
    message_id: str = field(
        metadata={
            "description": "UID in that folder, returned as destination_message_id."
        }
    )
    uid_validity: str = field(
        metadata={
            "description": "Folder UIDVALIDITY returned as destination_uid_validity."
        }
    )


@dataclass(frozen=True)
class GetAttachmentInput:
    account: str = field(
        metadata={"description": "Configured IMAP account name."},
    )
    message_id: str = field(
        metadata={"description": "IMAP UID scoped to the selected account and folder."},
    )
    attachment_id: str = field(
        metadata={
            "description": "Attachment MIME-part id returned by imap:get_message."
        },
    )
    folder: str | None = field(
        default=None,
        metadata={
            "description": (
                "Configured IMAP folder name. Defaults to the account default folder."
            ),
        },
    )


@dataclass(frozen=True, kw_only=True)
class _SearchFiltersInput:
    query: str | None = field(
        default=None,
        metadata={
            "description": "Optional native IMAP TEXT substring. Supply a query or at least one filter. All supplied criteria combine with AND."
        },
    )
    from_text: str | None = field(
        default=None,
        metadata={
            "description": "Native IMAP FROM substring in sender display name or address."
        },
    )
    to_text: str | None = field(
        default=None,
        metadata={
            "description": "Native IMAP TO substring in recipient display name or address."
        },
    )
    cc_text: str | None = field(
        default=None,
        metadata={
            "description": "Native IMAP CC substring in copied recipient display name or address."
        },
    )
    subject: str | None = field(
        default=None, metadata={"description": "Native IMAP SUBJECT substring."}
    )
    body: str | None = field(
        default=None, metadata={"description": "Native IMAP BODY substring."}
    )
    since: str | None = field(
        default=None,
        metadata={
            "description": "Inclusive IMAP internal calendar date in YYYY-MM-DD format; no time or timezone."
        },
    )
    before: str | None = field(
        default=None,
        metadata={
            "description": "Exclusive IMAP internal calendar date in YYYY-MM-DD format; no time or timezone."
        },
    )
    gmail_query: str | None = field(
        default=None,
        metadata={
            "description": (
                "Optional Gmail search syntax sent verbatim through X-GM-RAW. "
                "Requires X-GM-EXT-1 or X-GM-RAW-PROTOTYPE-4 after login. "
                "The prototype supports a subset: +word for a whole word, subject:/from:/"
                "to:/cc:/bcc:, AND/OR/NOT and parentheses; bare terms are rejected. "
                "Field operators are word or address searches, not exact equality. "
                "Limit 4096 UTF-8 bytes. "
                "Combines with other filters using AND within the selected folder. "
                "The server defines matching. No local matching or fallback. "
                "Flag operators such as is:unread or is:starred are denied "
                "where the folder policy hides that flag."
            ),
        },
    )
    seen: bool | None = field(
        default=None,
        metadata={
            "description": (
                "Optional read-status filter: false sends native IMAP UNSEEN (unread), "
                "true sends SEEN (read). May be the only criterion. Requires a SEEN "
                "flag policy other than hidden. Search never changes read status."
            ),
        },
    )


@dataclass(frozen=True)
class SearchMessagesInput(_SearchFiltersInput):
    account: str = field(
        metadata={"description": "Configured IMAP account name."},
    )
    folder: str | list[str] | None = field(
        default=None,
        metadata={
            "description": (
                "Exact server folder name, or a nonempty list of distinct exact names with no folder-count cap. Omit for the account default folder. A list returns results keyed by folder; large requests take longer."
            ),
        },
    )
    limit: int = field(
        default=20,
        metadata={
            "description": "Maximum messages per folder (at most 100). Results include matched_count, truncated, and pagination_supported.",
            "minimum": 1,
            "maximum": 100,
        },
    )

    offset: int = field(
        default=0,
        metadata={
            "description": (
                "Number of matches to skip in descending UID order. Nonzero offsets "
                "require upstream ESEARCH, SEARCHRES, and CONTEXT=SEARCH support. "
                "Each call uses live results; mailbox changes can shift offsets."
            ),
            "minimum": 0,
            "maximum": 4294967295,
        },
    )


@dataclass(frozen=True, kw_only=True)
class SearchAccountInput(_SearchFiltersInput):
    account: str = field(metadata={"description": "Configured IMAP account name."})
    limit_per_folder: int = field(
        default=20,
        metadata={
            "description": "Maximum messages per folder (1–100). Continue individual folders with search_messages and its offset input.",
            "minimum": 1,
            "maximum": 100,
        },
    )


@dataclass(frozen=True)
class MoveMessageInput:
    account: str = field(
        metadata={"description": "Configured IMAP account name."},
    )
    message_id: str = field(
        metadata={"description": "IMAP UID scoped to the selected account and folder."},
    )
    destination_folder: str = field(
        metadata={"description": "Configured destination folder name."},
    )
    folder: str | None = field(
        default=None,
        metadata={
            "description": (
                "Configured IMAP folder name. Defaults to the account default folder."
            ),
        },
    )


@dataclass(frozen=True)
class MarkMessageReadInput:
    account: str = field(
        metadata={"description": "Configured IMAP account name."},
    )
    message_id: str = field(
        metadata={"description": "IMAP UID scoped to the selected account and folder."},
    )
    folder: str | None = field(
        default=None,
        metadata={
            "description": (
                "Configured IMAP folder name. Defaults to the account default folder."
            ),
        },
    )
    read: bool = field(
        default=True,
        metadata={"description": "Whether the message should be marked read."},
    )


@dataclass(frozen=True)
class GetMessageFlagsInput:
    account: str = field(
        metadata={"description": "Configured IMAP account name."},
    )
    message_id: str = field(
        metadata={"description": "IMAP UID scoped to the selected account and folder."},
    )
    folder: str | None = field(
        default=None,
        metadata={
            "description": (
                "Configured IMAP folder name. Defaults to the account default folder."
            ),
        },
    )


@dataclass(frozen=True)
class UpdateMessageFlagsInput:
    account: str = field(
        metadata={"description": "Configured IMAP account name."},
    )
    message_id: str = field(
        metadata={"description": "IMAP UID scoped to the selected account and folder."},
    )
    folder: str | None = field(
        default=None,
        metadata={
            "description": (
                "Configured IMAP folder name. Defaults to the account default folder."
            ),
        },
    )
    add_flags: list[str] = field(
        default_factory=list,
        metadata={
            "description": "IMAP system flag enum names or configured user flag names."
        },
    )
    remove_flags: list[str] = field(
        default_factory=list,
        metadata={
            "description": "IMAP system flag enum names or configured user flag names."
        },
    )


@dataclass(frozen=True)
class AppendMessageInput:
    account: str = field(
        metadata={"description": "Configured IMAP account name."},
    )
    folder: str | None = field(
        default=None,
        metadata={
            "description": (
                "Configured IMAP folder name. Defaults to the account default folder."
            ),
        },
    )
    message: str | None = field(
        default=None,
        metadata={"description": "Raw RFC 5322 message text to append."},
    )
    flags: list[str] = field(
        default_factory=lambda: [IMAPSystemFlag.SEEN.name],
        metadata={
            "description": "IMAP system flag enum names or configured user flag names."
        },
    )


@dataclass(frozen=True)
class SaveDraftInput:
    account: str = field(
        metadata={"description": "Configured IMAP account name."},
    )
    message: str = field(
        metadata={"description": "Raw RFC 5322 draft message text to append."},
    )
    folder: str | None = field(
        default=None,
        metadata={
            "description": (
                "Configured Drafts folder name. Defaults to the account's configured "
                "DRAFTS folder."
            ),
        },
    )


@dataclass(frozen=True)
class DeleteDraftInput:
    account: str = field(metadata={"description": "Configured IMAP account."})
    message_id: str = field(metadata={"description": "UID of the managed draft."})
    uid_validity: str = field(
        metadata={"description": "Mailbox UIDVALIDITY returned with this draft."}
    )
    folder: str | None = field(
        default=None,
        metadata={
            "description": "Source DRAFTS folder. Defaults to the configured Drafts folder."
        },
    )


@dataclass(frozen=True)
class UpdateDraftInput(DeleteDraftInput):
    message: str = field(
        kw_only=True,
        metadata={
            "description": "Complete replacement draft as raw RFC 5322 message text."
        },
    )


@dataclass(frozen=True)
class SearchFoldersInput:
    account: str = field(
        metadata={"description": "Configured IMAP account name."},
    )
    query: str = field(
        metadata={
            "description": (
                "Case-insensitive substring to match against the server folder "
                "name, configured description, or kind; not message contents."
            )
        },
    )
    root: str | None = field(
        default=None,
        metadata={
            "description": (
                "Exact server folder name whose descendants to search; the root "
                "itself is excluded. Omit to start at the account root."
            ),
        },
    )
    recursive: bool = field(
        default=True,
        metadata={
            "description": (
                "Include all descendants when true (default), or only immediate "
                "children when false. Uses each server folder's hierarchy delimiter."
            )
        },
    )


@dataclass(frozen=True)
class DeleteMessageInput:
    account: str = field(
        metadata={"description": "Configured IMAP account name."},
    )
    message_id: str = field(
        metadata={"description": "IMAP UID scoped to the selected account and folder."},
    )
    folder: str | None = field(
        default=None,
        metadata={
            "description": (
                "Configured IMAP folder name. Defaults to the account default folder."
            ),
        },
    )
    permanent: bool = field(
        default=False,
        metadata={
            "description": (
                "Hard-delete instead of moving to an accessible TRASH folder."
            ),
        },
    )


IMAP_OPERATION_DESCRIPTORS = (
    OperationDescriptor(
        name="list_folders",
        description=(
            "List policy-accessible server folders with configured metadata. "
            "Return immediate children by default, or all descendants with "
            "recursive=true, beneath an optional exact root. No folder-count "
            "limit or pagination; upstream response byte limits still apply."
        ),
        input_schema=ListFoldersInput,
    ),
    OperationDescriptor(
        name="create_folder",
        description="Create one explicitly permitted folder. All parents must already exist.",
        input_schema=FolderNameInput,
    ),
    OperationDescriptor(
        name="rename_folder",
        description="Rename a permitted folder and its descendants without changing their message permissions.",
        input_schema=RenameFolderInput,
    ),
    OperationDescriptor(
        name="delete_folder",
        description=(
            "Permanently delete one permitted folder after checking for messages and "
            "children. IMAP can also delete mail delivered between the check and DELETE."
        ),
        input_schema=FolderNameInput,
    ),
    OperationDescriptor(
        name="list_messages",
        description=(
            "List recent messages from a configured IMAP folder on the selected "
            "account."
        ),
        input_schema=ListMessagesInput,
    ),
    OperationDescriptor(
        name="get_message",
        description=(
            "Fetch one message by IMAP UID from a configured folder on the selected "
            "account."
        ),
        input_schema=GetMessageInput,
    ),
    OperationDescriptor(
        name="get_raw_message",
        description=(
            "Export the original RFC 822 message by IMAP UID as a one-time "
            "message/rfc822 artifact with SHA-256, size, and fetch time. Does not "
            "mark the message read or return message bytes in the tool result. "
            "Save locally only when the user explicitly requests it. The hash "
            "identifies exported bytes; it does not authenticate the sender."
        ),
        input_schema=GetMessageInput,
    ),
    OperationDescriptor(
        name="get_attachment",
        description=(
            "Create a one-time server artifact URL for one attachment by message "
            "UID and attachment id. The attachment bytes are not returned in the "
            "tool result. Use local file save only when the user explicitly asks "
            "to save the attachment."
        ),
        input_schema=GetAttachmentInput,
    ),
    OperationDescriptor(
        name="search_messages",
        description=(
            "Search one folder or an explicit list of folders using native IMAP filters "
            "or optional Gmail search syntax. Lists return results keyed by exact folder name."
        ),
        input_schema=SearchMessagesInput,
    ),
    OperationDescriptor(
        name="search_account",
        description=(
            "Search the entire IMAP account. Discover every accessible selectable "
            "folder, including nested folders, without a folder-count cap. Run "
            "existing searches sequentially with the same native filters. Return "
            "results keyed by exact folder name, each with a first page or safe error; preserve message "
            "locations and per-folder pagination. Large accounts take longer."
        ),
        input_schema=SearchAccountInput,
    ),
    OperationDescriptor(
        name="archive_message",
        description=(
            "Archive one or more UIDs from one folder in the account's ACTIVE_ARCHIVE. "
            "Accepts up to 500 distinct UIDs per call; use smaller batches for stricter servers. "
            "Requires archive permission and native UID MOVE support. "
            "UIDPLUS alone is insufficient. "
            "Yearly archives use each message date and create missing year folders. "
            "Grouped MOVE requires destination UID mapping; MOVE-only servers use one MOVE per UID. "
            "Check each status and destination separately. Marking is best effort. "
            "Archive never uses COPY and source deletion as a fallback. "
            "Reconcile uncertain moves before retrying."
        ),
        input_schema=ArchiveMessageInput,
    ),
    OperationDescriptor(
        name="quarantine_message",
        description=(
            "Isolate one UID in the account's private QUARANTINE folder. "
            "Requires quarantine permission on the source. If undo is available, "
            "keep the returned receipt private and use it before the deadline."
        ),
        input_schema=GetMessageInput,
    ),
    OperationDescriptor(
        name="undo_quarantine",
        description=(
            "Use an unexpired single-use receipt to return one quarantined message "
            "to its original folder. No other destination or message can be selected."
        ),
        input_schema=UndoQuarantineInput,
    ),
    OperationDescriptor(
        name="unarchive_message",
        description=(
            "Restore one managed message from ARCHIVE or ACTIVE_ARCHIVE to its recorded folder or INBOX fallback. "
            "Requires unarchive permission, access to both folders, native MOVE and UID mapping. "
            "Use the archive destination identifiers. Check both folders before retrying an uncertain move."
        ),
        input_schema=RestoreMessageInput,
    ),
    OperationDescriptor(
        name="undelete_message",
        description=(
            "Restore one verified arbiter-deleted message from TRASH to its recorded folder or INBOX fallback. "
            "Requires undelete permission, access to both folders, native MOVE, UID mapping "
            "and persistent keywords. Use the Trash identifiers returned by delete_message."
        ),
        input_schema=RestoreMessageInput,
    ),
    OperationDescriptor(
        name="move_message",
        description=(
            "Move one message by IMAP UID from a configured source folder to a "
            "configured destination folder."
        ),
        input_schema=MoveMessageInput,
    ),
    OperationDescriptor(
        name="mark_message_read",
        description="Set or clear the IMAP SEEN flag for one message by UID.",
        input_schema=MarkMessageReadInput,
    ),
    OperationDescriptor(
        name="get_message_flags",
        description="Fetch visible flags for one message by IMAP UID.",
        input_schema=GetMessageFlagsInput,
    ),
    OperationDescriptor(
        name="update_message_flags",
        description="Add or remove allowed IMAP flags for one message by UID.",
        input_schema=UpdateMessageFlagsInput,
    ),
    OperationDescriptor(
        name="append_message",
        description="Append a raw message to an allowed IMAP folder.",
        input_schema=AppendMessageInput,
    ),
    OperationDescriptor(
        name="save_draft",
        description=(
            "Append a raw draft message to the account's configured Drafts folder."
        ),
        input_schema=SaveDraftInput,
    ),
    OperationDescriptor(
        name="update_draft",
        description="Save a replacement for a managed draft and move the original to accessible Trash. Never sends mail.",
        input_schema=UpdateDraftInput,
    ),
    OperationDescriptor(
        name="delete_draft",
        description="Move a managed draft to accessible Trash. Never permanently delete.",
        input_schema=DeleteDraftInput,
    ),
    OperationDescriptor(
        name="search_folders",
        description=(
            "Search policy-accessible server folder names, configured descriptions, "
            "and kinds using case-insensitive substring matching, not message "
            "contents. Search recursively by default beneath an optional exact "
            "root. No folder-count limit or pagination; upstream response byte "
            "limits still apply."
        ),
        input_schema=SearchFoldersInput,
    ),
    OperationDescriptor(
        name="delete_message",
        description=(
            "Move one message to Trash or delete permanently if requested or Trash is unavailable. "
            "Check permanent and undo_available. Use only destination identifiers for undelete."
        ),
        input_schema=DeleteMessageInput,
    ),
)

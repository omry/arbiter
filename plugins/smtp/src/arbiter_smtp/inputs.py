from __future__ import annotations

from dataclasses import dataclass, field

from arbiter_server.services import OperationDescriptor


@dataclass(frozen=True)
class PreviewEmailInput:
    account: str = field(
        metadata={"description": "Configured SMTP account name."},
    )
    to: list[str] = field(
        metadata={"description": "Primary recipient email addresses."},
    )
    subject: str = field(metadata={"description": "Email subject line."})
    text_body: str | None = field(
        default=None,
        metadata={"description": "Plain text body."},
    )
    html_body: str | None = field(
        default=None,
        metadata={"description": "HTML body."},
    )
    cc: list[str] | None = field(
        default=None,
        metadata={"description": "CC recipient email addresses."},
    )
    bcc: list[str] | None = field(
        default=None,
        metadata={"description": "BCC recipient email addresses."},
    )


@dataclass(frozen=True)
class SendEmailInput(PreviewEmailInput):
    preview_digest: str | None = field(
        default=None,
        metadata={"description": "Reject changes since preview_email when supplied."},
    )
    idempotency_key: str | None = field(
        default=None,
        metadata={
            "description": (
                "Optional retry token for this logical email send. Generate a "
                "unique stable key for a send attempt and reuse it only when "
                "retrying the same account, recipients, subject, and body."
            )
        },
    )


@dataclass(frozen=True)
class PreviewReplyInput:
    account: str = field(
        metadata={"description": "Matching SMTP and IMAP account name."}
    )
    folder: str = field(metadata={"description": "Source IMAP folder."})
    message_id: str = field(
        metadata={
            "description": "IMAP UID in folder, distinct from the Message-ID header."
        }
    )
    text_body: str | None = None
    html_body: str | None = None
    reply_all: bool = field(
        default=True,
        metadata={
            "description": "Include the original To and Cc recipients, excluding self."
        },
    )
    quote: bool = field(
        default=True,
        metadata={"description": "Quote the original body below the reply."},
    )
    add_to: list[str] = field(default_factory=list)
    add_cc: list[str] = field(default_factory=list)
    add_bcc: list[str] = field(default_factory=list)
    remove: list[str] = field(
        default_factory=list,
        metadata={
            "description": "Remove addresses from all inferred roles before adding recipients."
        },
    )


@dataclass(frozen=True)
class ReplyEmailInput(PreviewReplyInput):
    preview_digest: str | None = field(
        default=None,
        metadata={"description": "Reject changes since preview_reply when supplied."},
    )
    idempotency_key: str | None = field(
        default=None,
        metadata={"description": "Reuse only for retries of this same reply."},
    )


@dataclass(frozen=True, kw_only=True)
class SaveEmailDraftInput(PreviewEmailInput):
    preview_digest: str = field(metadata={"description": "Digest from preview_email."})


@dataclass(frozen=True, kw_only=True)
class SaveReplyDraftInput(PreviewReplyInput):
    preview_digest: str = field(metadata={"description": "Digest from preview_reply."})


COMPOSE_OPERATIONS = (
    OperationDescriptor(
        "preview_email",
        "Show the message, send policy and planned effects without writing.",
        PreviewEmailInput,
    ),
    OperationDescriptor(
        "preview_reply",
        "Read an IMAP message and preview a threaded reply. Defaults to reply-all and quoting. No writes.",
        PreviewReplyInput,
    ),
    OperationDescriptor(
        "reply_email",
        "Send a threaded reply. Defaults to reply-all and quoting. Review preview_reply first.",
        ReplyEmailInput,
    ),
    OperationDescriptor(
        "save_email_draft",
        "Append the previewed email to IMAP Drafts without sending.",
        SaveEmailDraftInput,
    ),
    OperationDescriptor(
        "save_reply_draft",
        "Append the previewed threaded reply to IMAP Drafts without sending.",
        SaveReplyDraftInput,
    ),
)

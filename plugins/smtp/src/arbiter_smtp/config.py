from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from arbiter_server.config import Policy
from hydra.core.config_store import ConfigStore


class MailTlsMode(str, Enum):
    none = "none"
    starttls = "starttls"
    implicit = "implicit"


class SMTPSentCopyFailureMode(str, Enum):
    warn = "warn"
    fail = "fail"


@dataclass
class SMTPLimitsConfig:
    max_messages_per_minute: int | None = field(
        default=None, metadata={"help": "Empty means no limit."}
    )
    max_recipients_per_message: int | None = field(
        default=None, metadata={"help": "Empty means no limit."}
    )


@dataclass
class SMTPIdempotencyConfig:
    expiration_days: int = field(
        default=7,
        metadata={"help": "Days during which a repeated send request is recognized."},
    )


@dataclass
class SMTPRecipientPolicyConfig:
    allowed_recipients: list[str] = field(
        default_factory=list,
        metadata={
            "help": "Allowed addresses. If this and the allowed domains are empty, every recipient is allowed."
        },
    )
    blocked_recipients: list[str] = field(
        default_factory=list, metadata={"help": "Addresses that are always refused."}
    )
    allowed_domain_patterns: list[str] = field(
        default_factory=list,
        metadata={"help": "Allowed recipient domains, such as example.com."},
    )
    blocked_domain_patterns: list[str] = field(
        default_factory=list,
        metadata={"help": "Recipient domains that are always refused."},
    )


@dataclass
class SMTPSentCopyAccountConfig:
    folder: str | None = field(
        default=None,
        metadata={
            "help": "IMAP folder for sent copies. Empty uses the Sent folder of the matching account."
        },
    )


@dataclass
class SMTPSentCopyPolicyConfig:
    enabled: bool = field(
        default=True, metadata={"help": "Save sent messages in an IMAP folder."}
    )
    on_failure: SMTPSentCopyFailureMode = field(
        default=SMTPSentCopyFailureMode.warn,
        metadata={
            "help": "warn: sending still succeeds. fail: a problem with the copy is an error."
        },
    )


@dataclass
class SMTPConfig(Policy):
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
        default=587,
        metadata={"help": "Usually 587 with starttls and 465 with implicit."},
    )
    authenticate: bool = field(
        default=False,
        metadata={
            "help": "Log in to the mail server. Turn this off only for a local relay."
        },
    )
    username: str = field(
        default="", metadata={"help": "Login name on the mail server."}
    )
    password: str = field(
        default="",
        metadata={"help": "Login password on the mail server.", "secret": True},
    )
    from_email: str = field(
        default="agent@example.com",
        metadata={"help": "Sender address of every message."},
    )
    from_name: str = field(
        default="Arbiter", metadata={"help": "Sender name of every message."}
    )
    aliases: list[str] = field(
        default_factory=list,
        metadata={"help": "Your other addresses. Replies to all leave them out."},
    )
    tls: MailTlsMode = field(
        default=MailTlsMode.starttls,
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
    sent_copy: SMTPSentCopyAccountConfig = field(
        default_factory=SMTPSentCopyAccountConfig,
        metadata={"help": "Where to save copies of sent messages."},
    )


@dataclass
class SMTPServicePolicyConfig(Policy):
    limits: SMTPLimitsConfig = field(
        default_factory=SMTPLimitsConfig, metadata={"help": "How much agents can send."}
    )
    idempotency: SMTPIdempotencyConfig = field(
        default_factory=SMTPIdempotencyConfig,
        metadata={"help": "Protection against sending the same message twice."},
    )
    recipient_policy: SMTPRecipientPolicyConfig = field(
        default_factory=SMTPRecipientPolicyConfig,
        metadata={"help": "Who can receive messages."},
    )
    sent_copy: SMTPSentCopyPolicyConfig = field(
        default_factory=SMTPSentCopyPolicyConfig,
        metadata={"help": "Whether to save copies of sent messages."},
    )


SMTP_ACCOUNT_EXAMPLE = SMTPConfig(
    policy="bot_policy",
    description="SMTP account for (${.from_email})",
    host="smtp.example.com",
    port=587,
    authenticate=True,
    username="${oc.env:SMTP_BOT_ACCOUNT_USERNAME}",
    password="${oc.env:SMTP_BOT_ACCOUNT_PASSWORD}",
    from_email="agent@example.com",
    from_name="Arbiter",
    tls=MailTlsMode.starttls,
    verify_peer=True,
    timeout_seconds=30.0,
)

SMTP_POLICY_EXAMPLE = SMTPServicePolicyConfig(
    limits=SMTPLimitsConfig(
        max_messages_per_minute=30,
        max_recipients_per_message=10,
    ),
    recipient_policy=SMTPRecipientPolicyConfig(
        allowed_domain_patterns=[],
    ),
)


def register_configs(config_store: ConfigStore) -> None:
    config_store.store(
        group="arbiter/account/smtp",
        name="schema",
        node=SMTPConfig,
        provider="arbiter-smtp",
    )
    config_store.store(
        group="arbiter/account/smtp",
        name="example",
        node=SMTP_ACCOUNT_EXAMPLE,
        provider="arbiter-smtp",
    )
    config_store.store(
        group="arbiter/policy/smtp",
        name="schema",
        node=SMTPServicePolicyConfig,
        provider="arbiter-smtp",
    )
    config_store.store(
        group="arbiter/policy/smtp",
        name="example",
        node=SMTP_POLICY_EXAMPLE,
        provider="arbiter-smtp",
    )

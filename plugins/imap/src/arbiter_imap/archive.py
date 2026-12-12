"""Resolve archive destinations from account configuration and message metadata."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
import re

from arbiter_server.errors import OperationError, PluginPolicyError

from .config import IMAPConfig, IMAPFolderKind
from .fetch import Value
from .mailbox import IMAPMailbox
from .policy import IMAPPolicyResolver
from .wire import validate_imap_string

YEAR = "{year}"


def active_archive(config: IMAPConfig) -> str | None:
    names = [
        name
        for name, folder in config.folders.items()
        if folder.kind is IMAPFolderKind.ACTIVE_ARCHIVE
    ]
    if not names:
        return None
    if len(names) != 1:
        raise ValueError(
            "IMAP account must have at most one ACTIVE_ARCHIVE declaration"
        )
    name = names[0]
    validate_imap_string(name, argument="ACTIVE_ARCHIVE")
    if not name or any(char in name.replace(YEAR, "", 1) for char in "*{}"):
        raise ValueError(
            "ACTIVE_ARCHIVE requires a literal folder or one {year} placeholder"
        )
    return name


def archive_year(attributes: Mapping[bytes, Value]) -> str:
    envelope = attributes.get(b"ENVELOPE")
    date = envelope[0] if isinstance(envelope, list) and len(envelope) == 10 else None
    for value in (date, attributes.get(b"INTERNALDATE")):
        if isinstance(value, bytes):
            try:
                text = value.decode("ascii")
                instant = parsedate_to_datetime(text)
                # email.utils represents RFC 5322 -0000 as naive UTC.
                if instant.tzinfo is None and re.search(
                    r"\d:\d{2}\s+-0000(?:\s|$)", text
                ):
                    instant = instant.replace(tzinfo=timezone.utc)
                return f"{instant.astimezone().year:04d}"
            except (ValueError, OverflowError, OSError):
                continue
    raise OperationError(
        "upstream_protocol_error",
        "No usable message date for yearly archiving.",
        plugin="imap",
        domain_code="archive_date_unavailable",
        replay="safe",
    )


def unavailable(reason: str) -> OperationError:
    return OperationError(
        "conflict",
        reason,
        plugin="imap",
        domain_code="archive_unavailable",
        replay="safe",
    )


@dataclass(frozen=True)
class ArchiveTarget:
    source: str
    template: str
    resolver: IMAPPolicyResolver

    @property
    def yearly(self) -> bool:
        return YEAR in self.template

    def destination(self, attributes: Mapping[bytes, Value]) -> str:
        name = self.template
        if self.yearly:
            name = name.replace(YEAR, archive_year(attributes))
        folder = self.resolver.resolve_folder(name)
        if not folder.access.allowed:
            raise PluginPolicyError(
                "imap",
                "Archive destination is not accessible",
                domain_code="destination_access",
            )
        if folder.metadata.kind is not IMAPFolderKind.ACTIVE_ARCHIVE:
            raise unavailable("The destination is no longer marked ACTIVE_ARCHIVE.")
        if name == self.source or name.upper() == self.source.upper() == "INBOX":
            raise unavailable("The message is already in the archive destination.")
        return name

    def exists(self, name: str, mailboxes: list[IMAPMailbox]) -> bool:
        existing = next((box for box in mailboxes if box.name == name), None)
        if existing is None:
            if not self.yearly:
                raise unavailable("The configured archive folder does not exist.")
            return False
        if not existing.selectable or any(
            flag.lower() == r"\nonexistent" for flag in existing.flags
        ):
            raise unavailable("The archive folder is not selectable.")
        return True

    def validate_creation(
        self, name: str, mailboxes: list[IMAPMailbox], delimiter: str | None
    ) -> None:
        # CREATE can implicitly create ancestors. Only the year leaf may be new.
        if not delimiter or delimiter not in name:
            return
        parent, _, leaf = name.rpartition(delimiter)
        box = next((box for box in mailboxes if box.name == parent), None)
        if (
            box is None
            or box.delimiter != delimiter
            or any(
                flag.lower() in {r"\nonexistent", r"\noinferiors"} for flag in box.flags
            )
            or not leaf
            or YEAR not in self.template.rsplit(delimiter, 1)[-1]
        ):
            raise unavailable("Yearly archiving requires an existing parent folder.")

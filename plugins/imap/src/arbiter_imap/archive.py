"""Resolve archive destinations from account configuration and message metadata."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
import re
from typing import Literal

from arbiter_server.errors import (
    OperationError,
    PluginPolicyError,
    PluginValidationError,
)

from .config import (
    ARCHIVED_FLAG,
    DELETED_FLAG,
    IMAPConfig,
    IMAPFolderKind,
    IMAPOperationDecision,
)
from .fetch import Value
from .mailbox import IMAPMailbox
from .policy import IMAPPolicyResolver
from .wire import validate_imap_string

YEAR = "{year}"
MAX_ARCHIVE_UIDS = 500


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


ARCHIVE_KINDS = (IMAPFolderKind.ARCHIVE, IMAPFolderKind.ACTIVE_ARCHIVE)


@dataclass(frozen=True)
class Restore:
    permission: Literal["unarchive", "undelete"]
    marker: str
    kinds: tuple[IMAPFolderKind, ...]
    source: Literal["archive", "trash"]

    def denial(self, resolver: IMAPPolicyResolver, folder: str) -> str | None:
        resolved = resolver.resolve_folder(folder)
        if not resolved.access.allowed:
            return "The source folder is not accessible."
        if resolved.metadata.kind not in self.kinds or (
            folder.isascii() and folder.upper() == "INBOX"
        ):
            kinds = " or ".join(kind.name for kind in self.kinds)
            return f"{self.permission.capitalize()} requires a folder of kind {kinds} distinct from INBOX."
        if getattr(resolved.policy, self.permission) is not IMAPOperationDecision.allow:
            return f"{self.permission.capitalize()} is not allowed on this folder."
        return None


UNARCHIVE = Restore("unarchive", ARCHIVED_FLAG, ARCHIVE_KINDS, "archive")
UNDELETE = Restore("undelete", DELETED_FLAG, (IMAPFolderKind.TRASH,), "trash")


def restore_for_kind(kind: IMAPFolderKind | None) -> Restore | None:
    return next((r for r in (UNARCHIVE, UNDELETE) if kind in r.kinds), None)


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


def unavailable(reason: str, source: str = "archive") -> OperationError:
    return OperationError(
        "conflict",
        reason,
        plugin="imap",
        domain_code=f"{source}_unavailable",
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

    def derive_name(self, attributes: Mapping[bytes, Value]) -> str:
        name = self.template
        if self.yearly:
            name = name.replace(YEAR, archive_year(attributes))
        return name

    def check_destination(self, name: str) -> None:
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

    def exists(self, name: str, mailboxes: list[IMAPMailbox]) -> bool:
        existing = next((box for box in mailboxes if box.name == name), None)
        if existing is None:
            if not self.yearly:
                raise unavailable("The configured archive folder does not exist.")
            return False
        if not existing.selectable:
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


def archive_uids(message_id: str | list[str]) -> list[str]:
    values = message_id if isinstance(message_id, list) else [message_id]
    if not values:
        raise PluginValidationError("imap", "Archive requires at least one UID")
    if len(values) > MAX_ARCHIVE_UIDS:
        raise PluginValidationError(
            "imap", f"Archive accepts at most {MAX_ARCHIVE_UIDS} UIDs per call"
        )
    uids = []
    for value in values:
        if not isinstance(value, str):
            raise PluginValidationError("imap", "Archive UIDs must be strings")
        validate_imap_string(value, argument="message_id")
        uid = value.strip().lstrip("0")
        if not re.fullmatch(r"[1-9][0-9]{0,9}", uid) or int(uid) > 4294967295:
            raise PluginValidationError("imap", "Invalid archive message UID")
        uids.append(uid)
    if len(set(uids)) != len(uids):
        raise PluginValidationError("imap", "Archive UIDs must be distinct")
    return uids


@dataclass
class ArchiveItem:
    uid: str
    destination: str | None = None
    status: Literal["unattempted", "missing", "failed", "uncertain", "moved"] = (
        "unattempted"
    )
    destination_uid: str | None = None
    validity: str | None = None
    managed: bool = False
    restore_supported: bool = False
    origin_status: Literal["verified", "absent", "unverified"] | None = None
    error: OperationError | None = None

    def result(self, *, undo_available: bool = False) -> dict[str, object]:
        row: dict[str, object] = {
            "message_id": self.uid,
            "destination_folder": self.destination,
            "status": self.status,
            "managed": self.managed,
            "undo_available": undo_available,
        }
        if self.origin_status:
            row["origin_status"] = self.origin_status
        if self.destination_uid:
            row.update(
                destination_message_id=self.destination_uid,
                destination_uid_validity=self.validity,
            )
        if self.error:
            row.update(self.error.to_dict())
        return row


def _copy_uids(raw: bytes, limit: int) -> list[str]:
    # COPYUID pairs in wire order. Bound expansion by the number requested.
    result: list[str] = []
    for part in raw.split(b",", limit):
        match = re.fullmatch(rb"([1-9][0-9]{0,9})(?::([1-9][0-9]{0,9}))?", part)
        if not match:
            raise ValueError
        first, last = sorted((int(match[1]), int(match[2] or match[1])))
        if last > 4294967295 or last - first >= limit - len(result):
            raise ValueError
        result.extend(str(uid) for uid in range(first, last + 1))
    if len(set(result)) != len(result):
        raise ValueError
    return result


def copy_uid_mapping(
    values: Sequence[object], requested: Sequence[str]
) -> dict[str, tuple[str, str]]:
    """Only a single, unambiguous COPYUID can authorize destination writes."""
    if len(values) != 1 or not isinstance(values[0], bytes):
        return {}
    match = re.fullmatch(rb"([1-9][0-9]{0,9}) ([0-9,:]+) ([0-9,:]+)", values[0])
    if not match or int(match[1]) > 4294967295:
        return {}
    try:
        sources = _copy_uids(match[2], len(requested))
        destinations = _copy_uids(match[3], len(requested))
    except ValueError:
        return {}
    if len(sources) != len(destinations) or not set(sources).issubset(requested):
        return {}
    return {
        src: (dst, match[1].decode("ascii")) for src, dst in zip(sources, destinations)
    }

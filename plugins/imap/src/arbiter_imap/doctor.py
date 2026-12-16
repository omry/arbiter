"""Operator-only checks for literal IMAP folder mappings."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .archive import YEAR, active_archive
from .config import IMAPConfig, IMAPFolderKind, IMAPOperationDecision
from .mailbox import IMAPMailbox
from .policy import IMAPFolderResolution, IMAPPolicyResolver


@dataclass(frozen=True)
class FolderFinding:
    name: str
    message: str
    repairable: bool


def _impact(
    folder: IMAPFolderResolution,
    destinations: Sequence[IMAPFolderResolution],
    default: str | None,
) -> str:
    if folder.name == default:
        return "blocks operations using the default folder"
    kind = folder.metadata.kind
    allow = IMAPOperationDecision.allow
    operations = []
    if kind == IMAPFolderKind.QUARANTINE:
        return "blocks quarantine and message visibility checks"
    if kind == IMAPFolderKind.DRAFTS:
        if folder.policy.folder_append == allow:
            operations.append("save_draft")
        elif folder.policy.delete_draft != allow:
            return "optional (save_draft disabled by policy)"
        drafts = [folder]
    elif kind == IMAPFolderKind.TRASH:
        if any(item.metadata.kind == kind for item in destinations):
            return "optional (another Trash destination is available)"
        if any(item.policy.delete == allow for item in destinations):
            operations.append("delete_message to Trash")
        drafts = [
            item for item in destinations if item.metadata.kind == IMAPFolderKind.DRAFTS
        ]
    elif kind == IMAPFolderKind.ACTIVE_ARCHIVE:
        return "blocks archive_message"
    elif kind == IMAPFolderKind.SENT:
        return "optional unless SMTP saves Sent copies here"
    else:
        return "optional for direct folder access"
    if any(
        item.policy.folder_append == allow and item.policy.update_draft == allow
        for item in drafts
    ):
        operations.append("update_draft")
    if any(item.policy.delete_draft == allow for item in drafts):
        operations.append("delete_draft")
    return (
        "blocks " + ", ".join(operations)
        if operations
        else "optional for Trash delivery"
    )


def folder_findings(
    config: IMAPConfig, resolver: IMAPPolicyResolver, mailboxes: Sequence[IMAPMailbox]
) -> list[FolderFinding]:
    listed = {box.name: box for box in mailboxes}
    archive = active_archive(config)
    delimiters = {box.delimiter for box in mailboxes if box.delimiter}
    destinations = [
        folder
        for name, box in listed.items()
        if box.selectable and (folder := resolver.resolve_folder(name)).access.allowed
    ]
    # Missing Drafts and Trash can be joint prerequisites for managed drafts.
    for name, mapping in config.folders.items():
        if (
            mapping.kind == IMAPFolderKind.DRAFTS
            and name not in listed
            and "*" not in name
            and "{" not in name
        ):
            draft = resolver.resolve_folder(name)
            if draft.access.allowed:
                destinations.append(draft)
    findings = []
    for name, mapping in config.folders.items():
        if "*" in name or "{" in name:
            continue
        folder = resolver.resolve_folder(name)
        kind = folder.metadata.kind
        box = listed.get(name)
        if box is not None and box.selectable:
            continue
        if not folder.access.allowed and kind != IMAPFolderKind.QUARANTINE:
            state = "access denied by policy"
        elif box is not None:
            state = "listed but not selectable"
        else:
            state = "missing"
        impact = _impact(folder, destinations, config.default_folder)
        if (
            archive
            and YEAR in archive
            and any(
                archive.rpartition(delimiter)[0] == name for delimiter in delimiters
            )
        ):
            impact = "blocks archive_message from creating new yearly folders"
        label = kind.name if kind else "untyped"
        eligible = (
            state == "missing"
            and name.upper() != "INBOX"
            and name != config.default_folder
            and name.strip() == name
            and bool(name)
            and name.isprintable()
            and not any(ch in name for ch in "%}")
            and mapping.kind == kind
            and kind
            in (
                IMAPFolderKind.DRAFTS,
                IMAPFolderKind.TRASH,
                IMAPFolderKind.SENT,
                IMAPFolderKind.ARCHIVE,
                IMAPFolderKind.ACTIVE_ARCHIVE,
                IMAPFolderKind.JUNK,
            )
        )
        if (
            kind in (IMAPFolderKind.DRAFTS, IMAPFolderKind.SENT)
            and folder.policy.folder_append != IMAPOperationDecision.allow
        ):
            eligible = False
        findings.append(
            FolderFinding(name, f"{name!r} ({label}) {state}, {impact}", eligible)
        )
    return findings


def parent_problem(
    name: str,
    delimiter: str | None,
    mailboxes: Sequence[IMAPMailbox],
    resolver: IMAPPolicyResolver,
) -> str | None:
    if delimiter is None or delimiter not in name:
        return None
    parts = name.split(delimiter)
    if not all(parts):
        return "empty hierarchy component"
    listed = {box.name: box for box in mailboxes}
    for index in range(1, len(parts)):
        parent = delimiter.join(parts[:index])
        box = listed.get(parent)
        if (
            box is None
            or box.delimiter != delimiter
            or not resolver.accessible(parent)
            or not box.selectable
            or any(flag.lower() == r"\noinferiors" for flag in box.flags)
        ):
            return "parent is missing, inaccessible or cannot contain children"
    return None

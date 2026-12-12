"""Managed draft checks. A keyword denotes shared management, not identity."""

from __future__ import annotations

import imaplib
import re
from collections.abc import Sequence

from arbiter_server.errors import OperationError

from .config import (
    MANAGED_DRAFT_FLAG,
    IMAPFlagMode,
    IMAPOperationDecision,
    IMAPSystemFlag,
)
from .fetch import fetch_attributes
from .policy import IMAPFolderResolution


UNVERIFIED = "persistent keywords could not be verified during read-only inspection"


def draft_support(server: imaplib.IMAP4) -> str | None:
    """Read selection metadata only. EXAMINE can omit writable flags."""
    caps = set(server.capabilities)
    if not ({"UIDPLUS", "IMAP4REV2"} & caps):
        return "the server does not advertise UIDPLUS for identifying saved drafts"
    _, values = server.response("PERMANENTFLAGS")
    if len(values) != 1 or not isinstance(values[0], bytes):
        return UNVERIFIED
    flags = values[0].strip(b"()").lower().split()
    if not flags:
        return UNVERIFIED
    if b"\\draft" not in flags:
        return "the server does not advertise persistent DRAFT flags"
    if b"\\*" not in flags and MANAGED_DRAFT_FLAG.encode() not in flags:
        return (
            "the server does not advertise the arbiter-managed keyword or new keywords"
        )
    return None


def draft_guidance(
    folder: IMAPFolderResolution, trash: str | None, support: str | None
) -> tuple[bool, str]:
    policy = folder.policy
    missing = []
    if policy.folder_append != IMAPOperationDecision.allow:
        missing.append("allow folder_append")
    for flag in (IMAPSystemFlag.DRAFT, IMAPSystemFlag.SEEN):
        if policy.system_flags[flag] != IMAPFlagMode.read_write:
            missing.append(f"set {flag.name} to read_write")
    available = []
    issues = []
    if not trash:
        issues.append("configure an accessible, selectable TRASH folder")
    unsupported = support not in (None, UNVERIFIED)
    if support and unsupported:
        advice = "Leave management off"
        if not missing:
            advice += ". Policy still allows ordinary draft creation"
        issues.append(f"{support}. {advice}")
    if not issues:
        if policy.update_draft == IMAPOperationDecision.allow and not missing:
            available.append("update_draft")
        if policy.delete_draft == IMAPOperationDecision.allow:
            available.append("delete_draft")
    if not policy.manages_drafts and not unsupported:
        issues.append("enable update_draft or delete_draft on this folder to opt in")
    if missing:
        issues.append("to save drafts, " + " and ".join(missing))
    if available:
        state = "configured but unverified" if support == UNVERIFIED else "available"
        status = (
            f"{state} for {', '.join(available)} via the shared plaintext "
            f"{MANAGED_DRAFT_FLAG} keyword. Originals move to {trash}. "
            "Only drafts with both \\Draft and this keyword qualify."
        )
    else:
        status = "unavailable."
    if support == UNVERIFIED:
        issues.append(UNVERIFIED)
    if issues:
        status += (
            " " + ". ".join(issue[0].upper() + issue[1:] for issue in issues) + "."
        )
    return (
        bool(issues) and policy.manages_drafts,
        f"Draft management on {folder.name}: {status}",
    )


def appended_uid(data: Sequence[object], validity: str) -> str | None:
    if len(data) != 1 or not isinstance(data[0], bytes):
        return None
    match = re.match(
        rb"^\[APPENDUID ([1-9][0-9]{0,9}) ([1-9][0-9]{0,9})\](?: |$)", data[0], re.I
    )
    if not match or match[1].decode() != validity or int(match[2]) > 4294967295:
        return None
    return match[2].decode()


def draft_flags(
    server: imaplib.IMAP4, uid: str, *, allow_missing: bool = False
) -> list[str]:
    # Unsolicited FETCH responses for other UIDs cannot authorize this operation.
    status, data = server.uid("FETCH", uid, "(UID FLAGS)")
    if status != "OK":
        raise OperationError(
            "upstream_rejected",
            "Cannot verify draft flags.",
            plugin="imap",
            domain_code="draft_flags_unavailable",
        )
    if allow_missing and (not data or (len(data) == 1 and data[0] is None)):
        return []
    try:
        flags = fetch_attributes(data, uid, required_attribute=b"FLAGS")[b"FLAGS"]
    except ValueError:
        flags = None
    if not isinstance(flags, list) or not all(isinstance(f, bytes) for f in flags):
        raise OperationError(
            "conflict",
            "Draft flags not confirmed for this UID.",
            plugin="imap",
            domain_code="draft_flags_unavailable",
        )
    return [f.decode("ascii", errors="replace") for f in flags if isinstance(f, bytes)]


def is_managed(flags: Sequence[str]) -> bool:
    names = {f.lower() for f in flags}
    return {"\\draft", MANAGED_DRAFT_FLAG} <= names and "\\deleted" not in names

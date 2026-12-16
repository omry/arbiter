"""Quarantine configuration, cross-folder identity and single-use undo."""

from __future__ import annotations

from dataclasses import dataclass, field
import imaplib
import re
import secrets
from threading import Lock
from time import monotonic

from arbiter_server.errors import OperationError

from .archive import unavailable
from .fetch import Value
from .config import IMAPConfig, IMAPFolderKind
from .policy import resolve_folder_metadata
from .wire import quote_imap_string


def quarantine_folder(config: IMAPConfig) -> str | None:
    seconds = config.quarantine_undo_seconds
    if type(seconds) is not int or seconds < 0:
        raise ValueError("quarantine_undo_seconds must be a non-negative integer")
    names = [
        name
        for name, folder in config.folders.items()
        if folder.kind is IMAPFolderKind.QUARANTINE
    ]
    if not names:
        return None
    if len(names) != 1:
        raise ValueError("Only one QUARANTINE folder may be configured")
    name = names[0]
    if (
        not name
        or name.strip() != name
        or not name.isprintable()
        or any(ch in name for ch in "*%{}?[]")
        or name.casefold() == "inbox"
        or name.casefold() == (config.default_folder or "").casefold()
        or resolve_folder_metadata(config.folders, name).kind
        is not IMAPFolderKind.QUARANTINE
    ):
        raise ValueError(
            "QUARANTINE requires one literal, dedicated non-default folder distinct from INBOX"
        )
    return name


def identity_key(server: imaplib.IMAP4) -> str:
    if "X-GM-EXT-1" in server.capabilities:
        return "X-GM-MSGID"
    if "OBJECTID" in server.capabilities:
        return "EMAILID"
    # Dovecot does not advertise X-GUID. Verify FETCH and SEARCH before MOVE.
    return "X-GUID"


def message_identity(key: str, value: Value) -> str:
    """Return a validated SEARCH argument, also used for exact comparisons."""
    if (
        key == "X-GUID"
        and isinstance(value, bytes)
        and re.fullmatch(rb"[!-~]{1,255}", value)
    ):
        # Maildir GUIDs can include punctuation such as commas and equals signs.
        return quote_imap_string(value.decode("ascii"), argument="X-GUID")
    if key == "EMAILID" and isinstance(value, list) and len(value) == 1:
        atom = value[0]
        if isinstance(atom, bytes) and re.fullmatch(rb"[a-zA-Z0-9_-]{1,255}", atom):
            return atom.decode("ascii")
    if (
        key == "X-GM-MSGID"
        and isinstance(value, bytes)
        and re.fullmatch(rb"[1-9][0-9]{0,19}", value)
        and int(value) < 2**64
    ):
        return value.decode("ascii")
    raise unavailable("Invalid cross-folder message identity.", "quarantine")


@dataclass(frozen=True)
class QuarantineMove:
    origin: str
    origin_validity: str
    destination: str
    uid: str
    validity: str
    identity: str
    moved_at: float = field(default_factory=lambda: monotonic())


class UndoReceipts:
    """Process-local receipts. Never derive a move target from caller input."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._pending: dict[tuple[str, str], tuple[QuarantineMove, int]] = {}

    def issue(
        self, account: str, message: QuarantineMove, seconds: int
    ) -> tuple[str, int] | None:
        with self._lock:
            now = monotonic()
            for key, (move, window) in list(self._pending.items()):
                if now - move.moved_at >= window:
                    del self._pending[key]
            # Logout can consume part of the window. Round remaining time up
            # to whole seconds without extending the actual deadline.
            remaining = seconds - int(now - message.moved_at)
            if remaining <= 0:
                return None
            receipt = secrets.token_urlsafe(32)
            self._pending[account, receipt] = message, seconds
            return receipt, remaining

    def lookup(
        self, account: str, receipt: str, seconds: int, *, consume: bool = False
    ) -> QuarantineMove:
        with self._lock:
            key = (account, receipt)
            entry = self._pending.get(key) if isinstance(receipt, str) else None
            if entry:
                message, window = entry
                if monotonic() - message.moved_at < min(window, seconds):
                    if consume:
                        del self._pending[key]
                    return message
                del self._pending[key]
        raise OperationError(
            "conflict",
            "Quarantine receipt is invalid, expired or already used.",
            plugin="imap",
            domain_code="quarantine_receipt_invalid",
            replay="safe",
        )

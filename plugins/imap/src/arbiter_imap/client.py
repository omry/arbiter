from __future__ import annotations

from dataclasses import dataclass, field, replace
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formataddr, getaddresses
import base64
import binascii
import imaplib
import re
import quopri
import ssl
from typing import Any, cast

from .annotations import AnnotationSupport, OriginError, Origins, annotation_support
from .archive import (
    Restore,
    UNARCHIVE,
    UNDELETE,
    restore_for_kind,
    ArchiveItem,
    ArchiveTarget,
    archive_uids,
    copy_uid_mapping,
    unavailable,
)
from .quarantine import (
    QuarantineMove,
    identity_key,
    message_identity,
    quarantine_folder,
)
from .drafts import appended_uid, draft_flags, draft_support, is_managed
from .policy import IMAPPolicyResolver, canonical_folder_name, resolve_folder_metadata
from .doctor import folder_findings, parent_problem
from .rename import rename_targets, rename_verified
from .config import (
    IMAPConfig,
    IMAPFolderKind,
    MANAGED_DRAFT_FLAG,
    IMAPSystemFlag,
    MailTlsMode,
    resolve_system_flag,
    validate_user_flag_name,
    validate_imap_limits,
)
from .errors import IMAPAuthenticationError, imap_operation_error
from .fetch import (
    BodyPart,
    Value,
    body_parts,
    envelope_message,
    fetch_attributes,
    fetch_attributes_by_uid,
    text,
)
from .mailbox import IMAPMailbox, parse_list_mailboxes, status_message_count
from .wire import quote_imap_string, validate_imap_string
from .criteria import normalize_search, search_criteria
from .search import (
    SearchWindow,
    latest_search_uids,
    partial_search_available,
    search_command,
)
from .transport import (
    BoundedIMAP4,
    BoundedIMAP4SSL,
    metadata_literal_guard,
    check_message_size,
    message_literal_guard,
)
from arbiter_server.errors import (
    OperationError,
    PluginPolicyError,
    PluginValidationError,
    Replay,
    Transient,
)

_RAW_SEARCH_CAPABILITIES = frozenset({"X-GM-EXT-1", "X-GM-RAW-PROTOTYPE-4"})


@dataclass(frozen=True)
class IMAPAttachment:
    id: str
    filename: str | None
    content_type: str
    size: int
    disposition: str | None
    content_id: str | None
    inline: bool
    deleted: bool = False


@dataclass(frozen=True)
class IMAPAttachmentContent:
    attachment: IMAPAttachment
    content: bytes


@dataclass(frozen=True)
class FetchedIMAPMessage:
    uid: str
    subject: str
    from_addr: str
    to: list[str]
    cc: list[str]
    date: str
    flags: list[str]
    rfc822_message_id: str | None
    text_body: str | None
    html_body: str | None
    snippet: str
    attachments: list[IMAPAttachment] = field(default_factory=list)


@dataclass(frozen=True)
class IMAPMessagePage:
    messages: list[FetchedIMAPMessage]
    matched_count: int
    pagination_supported: bool = False


@dataclass
class _SummaryPreview:
    message: FetchedIMAPMessage
    candidates: list[BodyPart]
    remaining: int


class IMAPOperationError(OperationError, RuntimeError):
    def __init__(
        self,
        diagnostic: str,
        *,
        code: str = "upstream_protocol_error",
        domain_code: str = "invalid_response",
        details: dict[str, object] | None = None,
        transient: Transient = "unknown",
        replay: Replay = "unknown",
        message: str = "IMAP operation failed.",
    ) -> None:
        super().__init__(
            code,
            message,
            plugin="imap",
            domain_code=domain_code,
            details=details,
            transient=transient,
            replay=replay,
        )
        self.args = (diagnostic,)


def _command_with_bad_status(
    command: str, call: Any, *args: Any
) -> tuple[str, list[Any]]:
    try:
        return call(*args)
    except imaplib.IMAP4.error as exc:
        if isinstance(exc, imaplib.IMAP4.abort) or not str(exc).startswith(
            f"{command} command error: BAD "
        ):
            raise
        return "BAD", [str(exc)]


def _persistent_keyword(server: imaplib.IMAP4, marker: str) -> bool:
    _, permanent = server.response("PERMANENTFLAGS")
    if len(permanent) != 1 or not isinstance(permanent[0], bytes):
        return False
    payload = permanent[0]
    if payload[:1] != b"(" or payload[-1:] != b")":
        return False
    inner = payload[1:-1]
    if any(byte < 32 or byte > 126 for byte in inner):
        return False
    allowed: set[bytes] = set()
    for flag in inner.split(b" "):
        if flag == b"\\*":
            allowed.add(flag)
            continue
        atom = flag[1:] if flag.startswith(b"\\") else flag
        if not atom or any(byte in b'(){%*"\\]' for byte in atom):
            return False
        allowed.add(flag.lower())
    if b"\\*" not in allowed and marker.encode() not in allowed:
        return False
    return True


def _supports_mapped_move(server: imaplib.IMAP4) -> bool:
    caps = set(server.capabilities)
    return "IMAP4REV2" in caps or {"MOVE", "UIDPLUS"} <= caps


def _quarantine_problem(
    server: imaplib.IMAP4, boxes: Sequence[IMAPMailbox], target: str
) -> str | None:
    if not _supports_mapped_move(server):
        return "Quarantine requires native MOVE and UID mapping."
    matching = [box for box in boxes if box.name.casefold() == target.casefold()]
    if len(matching) != 1 or matching[0].name != target or not matching[0].selectable:
        return "The quarantine mailbox is missing, ambiguous or not selectable."
    if matching[0].special_use:
        return "Quarantine requires a dedicated mailbox."
    return None


def _restore_support(server: imaplib.IMAP4, restore: Restore) -> str | None:
    if not _supports_mapped_move(server):
        return "native MOVE and UIDPLUS are required"
    if not _persistent_keyword(server, restore.marker):
        return f"persistent {restore.source} keywords could not be verified"
    return None


class IMAPClient:
    def __init__(self, config: IMAPConfig) -> None:
        validate_imap_limits(config.limits)
        self._config = config

    def test_connection(
        self, *, folders: Sequence[str]
    ) -> dict[str, tuple[str | None, AnnotationSupport]]:
        support: dict[str, tuple[str | None, AnnotationSupport]] = {}
        for folder in folders:
            validate_imap_string(folder, argument="folder")
        with self._session() as server:
            status, data = server.noop()
            self._expect_ok(status, data, "NOOP")
            for folder in folders:
                self._select_folder(server, folder, readonly=True)
                kind = resolve_folder_metadata(self._config.folders, folder).kind
                if kind == IMAPFolderKind.DRAFTS:
                    support[folder] = draft_support(server), annotation_support(server)
                elif restore := restore_for_kind(kind):
                    support[folder] = _restore_support(
                        server, restore
                    ), annotation_support(server)
            if target := quarantine_folder(self._config):
                problem = _quarantine_problem(
                    server, self._list_folders(server), target
                )
                annotations = AnnotationSupport("unverified")
                if not problem:
                    probe_guid = identity_key(server) == "X-GUID"
                    try:
                        self._quarantined_ids(server, target)
                        annotations = annotation_support(server)
                        if probe_guid:
                            self._check_guid_support(server, folders)
                    except OperationError as exc:
                        if (
                            not probe_guid
                            or exc.domain_code != "quarantine_unavailable"
                        ):
                            raise
                        problem = exc.message
                support[target] = problem, annotations
        return support

    def list_folders(self) -> list[IMAPMailbox]:
        with self._session() as server:
            return self._list_folders(server)

    def _list_folders(
        self, server: imaplib.IMAP4, *, hierarchy_for: str | None = None
    ) -> list[IMAPMailbox]:
        if hierarchy_for is None:
            status, data = _command_with_bad_status("LIST", server.list)
        else:
            # LIST with an empty pattern returns the reference's hierarchy
            # delimiter and root, which can be the empty string (RFC 3501 §6.3.8).
            status, data = _command_with_bad_status(
                "LIST", server.list, self._quote_mailbox(hierarchy_for), '""'
            )
        if status.upper() in {"NO", "BAD"}:
            # imaplib retains untagged LIST rows after a rejected command.
            server.response("LIST")
        self._expect_ok(status, data, "list folders")
        try:
            return parse_list_mailboxes(
                data, allow_empty_root=hierarchy_for is not None
            )
        except (ValueError, UnicodeError) as exc:
            raise IMAPOperationError(
                "Invalid IMAP LIST response", details={"stage": "list_folders"}
            ) from exc

    def _parent_problem(
        self,
        server: imaplib.IMAP4,
        name: str,
        mailboxes: Sequence[IMAPMailbox],
        resolver: IMAPPolicyResolver,
    ) -> str | None:
        # imaplib sends mailbox arguments as ASCII on these connections.
        if not name.isascii():
            return "cannot create a non-ASCII folder name"
        try:
            roots = self._list_folders(server, hierarchy_for=name)
        except IMAPOperationError:
            return "could not determine mailbox hierarchy"
        if len(roots) != 1:
            return "could not determine mailbox hierarchy"
        return parent_problem(name, roots[0].delimiter, mailboxes, resolver)

    def plan_folder_repairs(
        self, resolver: IMAPPolicyResolver
    ) -> dict[str, str | None]:
        with self._session() as server:
            mailboxes = self._list_folders(server)
            return {
                item.name: self._parent_problem(server, item.name, mailboxes, resolver)
                for item in folder_findings(self._config, resolver, mailboxes)
                if item.repairable
            }

    def repair_folder(
        self, name: str, resolver: IMAPPolicyResolver
    ) -> tuple[bool, str]:
        """Revalidate one approved leaf on the connection that issues CREATE."""
        with self._session() as server:
            mailboxes = self._list_folders(server)
            if any(box.name == name and box.selectable for box in mailboxes):
                return True, "already exists"
            if not any(
                item.name == name and item.repairable
                for item in folder_findings(self._config, resolver, mailboxes)
            ):
                return False, "no longer eligible for creation"
            try:
                self._create_leaf(server, name, mailboxes, resolver)
            except OperationError as exc:
                return False, exc.message
            return True, "created"

    @contextmanager
    def _folder_change(self) -> Iterator[imaplib.IMAP4]:
        verified = False
        try:
            with self._session() as server:
                yield server
                verified = True
        except OperationError as exc:
            if verified:
                # LOGOUT cannot undo a verified change.
                return
            if isinstance(exc, IMAPOperationError):
                exc.replay = "safe"
            raise
        except (imaplib.IMAP4.error, OSError, ValueError) as exc:
            if not verified:
                raise imap_operation_error(exc, replay="safe") from None

    def rename_folder(
        self, source: str, destination: str, resolver: IMAPPolicyResolver
    ) -> None:
        with self._folder_change() as server:
            roots = self._list_folders(server, hierarchy_for=destination)
            if len(roots) != 1:
                raise OperationError(
                    "conflict",
                    "Cannot determine destination hierarchy.",
                    plugin="imap",
                    domain_code="folder_hierarchy_unavailable",
                    replay="safe",
                )
            delimiter = roots[0].delimiter
            expected = rename_targets(
                self._list_folders(server), source, destination, delimiter, resolver
            )
            try:
                status, _ = _command_with_bad_status(
                    "RENAME",
                    server.rename,
                    self._quote_mailbox(source),
                    self._quote_mailbox(destination),
                )
                if status == "OK":
                    # Discard unsolicited RENAME rows before obtaining fresh evidence.
                    server.response("LIST")
                    if rename_verified(
                        self._list_folders(server),
                        source,
                        destination,
                        delimiter,
                        expected,
                    ):
                        return
            except (OperationError, imaplib.IMAP4.error, OSError, ValueError):
                status = None
            if status in ("NO", "BAD"):
                raise OperationError(
                    "upstream_rejected",
                    (
                        "Provider refused RENAME."
                        if status == "NO"
                        else "Provider does not accept RENAME."
                    ),
                    plugin="imap",
                    domain_code="folder_rename_rejected",
                    replay="safe",
                )
            raise OperationError(
                "partial_failure",
                "Could not verify folder rename. Check both folder trees before retrying.",
                plugin="imap",
                domain_code="folder_rename_unverified",
                replay="unsafe",
            )

    def _require_empty_leaf(self, server: imaplib.IMAP4, name: str) -> None:
        boxes = self._list_folders(server)
        target = next((box for box in boxes if box.name == name), None)
        if target is None:
            raise OperationError(
                "not_found",
                "Folder not found.",
                plugin="imap",
                domain_code="folder_not_found",
                replay="safe",
            )
        if target.special_use:
            raise PluginPolicyError(
                "imap",
                "Cannot delete a special-use folder.",
                domain_code="operation_denied",
            )
        delimiter = target.delimiter
        if (
            not target.selectable
            or (delimiter and "" in name.split(delimiter))
            or any(
                box.name != name and box.name.casefold() == name.casefold()
                for box in boxes
            )
        ):
            raise OperationError(
                "conflict",
                "Cannot verify a unique, selectable folder.",
                plugin="imap",
                domain_code="folder_hierarchy_unavailable",
                replay="safe",
            )
        if any(flag.lower() == r"\haschildren" for flag in target.flags) or (
            delimiter
            and any(
                box.name.casefold().startswith((name + delimiter).casefold())
                for box in boxes
            )
        ):
            raise OperationError(
                "conflict",
                "Cannot delete a folder with children.",
                plugin="imap",
                domain_code="folder_has_children",
                replay="safe",
            )
        # MESSAGES includes messages flagged \Deleted until expunged.
        server.response("STATUS")
        status, data = _command_with_bad_status(
            "STATUS", server.status, self._quote_mailbox(name), "(MESSAGES)"
        )
        self._expect_ok(status, data, "count messages")
        try:
            count = status_message_count(data, name)
        except ValueError:
            raise IMAPOperationError("Invalid IMAP STATUS message count") from None
        if count:
            raise OperationError(
                "conflict",
                "Cannot delete a folder containing messages.",
                plugin="imap",
                domain_code="folder_not_empty",
                replay="safe",
            )

    def delete_folder(self, name: str) -> None:
        with self._folder_change() as server:
            quoted = self._quote_mailbox(name)
            self._require_empty_leaf(server, name)
            # IMAP cannot make DELETE conditional on the preceding STATUS.
            try:
                status, _ = _command_with_bad_status("DELETE", server.delete, quoted)
                if status == "OK":
                    server.response("LIST")
                    if not any(
                        box.name.casefold() == name.casefold() and box.selectable
                        for box in self._list_folders(server)
                    ):
                        return
            except (OperationError, imaplib.IMAP4.error, OSError, ValueError):
                status = None
            if status in ("NO", "BAD"):
                raise OperationError(
                    "upstream_rejected",
                    (
                        "Provider refused DELETE."
                        if status == "NO"
                        else "Provider does not accept DELETE."
                    ),
                    plugin="imap",
                    domain_code="folder_delete_rejected",
                    replay="safe",
                )
            raise OperationError(
                "partial_failure",
                "Could not verify folder deletion. Check the provider before retrying.",
                plugin="imap",
                domain_code="folder_delete_unverified",
                replay="unsafe",
            )

    def create_folder(self, name: str, resolver: IMAPPolicyResolver) -> None:
        with self._folder_change() as server:
            mailboxes = self._list_folders(server)
            if any(box.name == name for box in mailboxes):
                raise OperationError(
                    "conflict",
                    "Folder already exists.",
                    plugin="imap",
                    domain_code="folder_exists",
                    replay="safe",
                )
            self._create_leaf(server, name, mailboxes, resolver)

    def _create_leaf(
        self,
        server: imaplib.IMAP4,
        name: str,
        mailboxes: Sequence[IMAPMailbox],
        resolver: IMAPPolicyResolver,
    ) -> None:
        problem = self._parent_problem(server, name, mailboxes, resolver)
        if problem:
            raise OperationError(
                "conflict",
                problem,
                plugin="imap",
                domain_code="folder_hierarchy_unavailable",
                replay="safe",
            )
        try:
            status, _ = _command_with_bad_status(
                "CREATE", server.create, self._quote_mailbox(name)
            )
            if status == "OK" and any(
                box.name == name and box.selectable
                for box in self._list_folders(server)
            ):
                return
        except (OperationError, imaplib.IMAP4.error, OSError, ValueError):
            status = None
        if status in ("NO", "BAD"):
            raise OperationError(
                "upstream_rejected",
                (
                    "provider refused CREATE"
                    if status == "NO"
                    else "provider does not accept CREATE"
                ),
                plugin="imap",
                domain_code="folder_create_rejected",
                replay="safe",
            )
        raise OperationError(
            "partial_failure",
            "Could not verify folder creation. List folders before retrying.",
            plugin="imap",
            domain_code="folder_create_unverified",
            replay="unsafe",
        )

    def _identities(
        self,
        server: imaplib.IMAP4,
        uids: Sequence[str],
        *,
        missing: set[str] | None = None,
    ) -> list[str]:
        key = identity_key(server)
        identities = []
        for start in range(0, len(uids), 100):
            batch = uids[start : start + 100]
            with metadata_literal_guard(server):
                status, data = server.uid("FETCH", ",".join(batch), f"(UID {key})")
            self._expect_ok(status, data, "fetch message identities")
            invalid: set[str] = set()
            try:
                rows = fetch_attributes_by_uid(
                    [] if data == [None] else data,
                    batch,
                    required_attribute=key.encode(),
                    allow_missing=missing is not None,
                    invalid_uids=invalid,
                )
                if invalid:
                    raise ValueError
            except ValueError:
                raise unavailable(
                    "Cannot verify message identities.", "quarantine"
                ) from None
            # Only ordinary source operations can skip vanished UIDs. Never
            # skip a missing identity when establishing quarantine membership.
            if missing is not None:
                missing.update(set(batch) - rows.keys())
            identities.extend(
                message_identity(key, row[key.encode()]) for row in rows.values()
            )
        return identities

    def _quarantined_ids(self, server: imaplib.IMAP4, target: str) -> set[str]:
        # The mailbox is authoritative even after restart or manual recovery.
        self._select_folder(server, target, readonly=True)
        uids = self._search_uids(server, "ALL", require_response=True)
        if not uids and identity_key(server) == "X-GUID":
            # Even an empty quarantine must reject servers without GUID search.
            try:
                matches = self._search_uids(
                    server, "X-GUID", '"arbiter-probe"', require_response=True
                )
            except IMAPOperationError as exc:
                if exc.domain_code != "command_rejected":
                    raise
                raise unavailable(
                    "Quarantine requires OBJECTID, Gmail message IDs or Dovecot X-GUID.",
                    "quarantine",
                ) from None
            if matches:
                raise unavailable("Quarantine membership changed.", "quarantine")
        return set(self._identities(server, uids))

    def _check_guid_support(
        self, server: imaplib.IMAP4, folders: Sequence[str]
    ) -> None:
        # Doctor starts in quarantine. Only examine an accessible folder if empty.
        for folder in (None, *folders):
            if folder is not None:
                self._select_folder(server, folder, readonly=True)
            uids = self._search_uids(server, "UID", "*", require_response=True)
            if uids:
                self._move_identity(server, uids[-1])
                return
        raise unavailable(
            "Cannot verify X-GUID until a checked mailbox contains a message.",
            "quarantine",
        )

    def _move_identity(self, server: imaplib.IMAP4, uid: str) -> str:
        (identity,) = self._identities(server, [uid])
        if identity_key(server) == "X-GUID":
            # Scope both tests to this UID since copies can share a GUID.
            if self._search_uids(
                server, "UID", uid, "X-GUID", identity, require_response=True
            ) != [uid] or self._search_uids(
                server, "UID", uid, "NOT", "X-GUID", identity, require_response=True
            ):
                raise unavailable("Cannot verify X-GUID search.", "quarantine")
        return identity

    def _select_messages(
        self,
        server: imaplib.IMAP4,
        folder: str,
        uids: Sequence[str] = (),
        *,
        readonly: bool,
        missing: set[str] | None = None,
    ) -> set[str]:
        target = quarantine_folder(self._config)
        hidden = self._quarantined_ids(server, target) if target else set()
        self._select_folder(server, folder, readonly=readonly)
        if hidden and uids:
            absent = set() if missing is None else missing
            if hidden.intersection(self._identities(server, uids, missing=absent)):
                raise PluginPolicyError(
                    "imap",
                    "Message access denied.",
                    domain_code="message_access_denied",
                )
            if absent and missing is None:
                raise IMAPOperationError(
                    "Requested message no longer exists",
                    code="not_found",
                    domain_code="message_not_found",
                    transient="no",
                    replay="safe",
                )
        return hidden

    def _visible_page(
        self,
        server: imaplib.IMAP4,
        folder: str,
        limit: int,
        offset: int,
        *criteria: str | bytes,
    ) -> IMAPMessagePage:
        hidden = self._select_messages(server, folder, readonly=True)
        # Apply exclusions before COUNT, SAVE and PARTIAL, including Gmail raw queries.
        exclusions = [
            arg
            for value in sorted(hidden)
            for arg in ("NOT", identity_key(server), value)
        ]
        window = self._latest_uids(server, limit, *criteria, *exclusions, offset=offset)
        missing: set[str] = set()
        if hidden and hidden.intersection(
            self._identities(server, window.uids, missing=missing)
        ):
            raise unavailable(
                "Server returned a quarantined search result.", "quarantine"
            )
        return IMAPMessagePage(
            self._fetch_summaries(
                server, [uid for uid in window.uids if uid not in missing]
            ),
            window.count,
            window.pagination_supported,
        )

    def list_messages(
        self, *, folder: str, limit: int, offset: int = 0
    ) -> IMAPMessagePage:
        validate_imap_string(folder, argument="folder")
        with self._session() as server:
            return self._visible_page(server, folder, limit, offset, "ALL")

    def get_message(self, *, folder: str, uid: str) -> FetchedIMAPMessage:
        validate_imap_string(folder, argument="folder")
        self._validate_uid(uid)
        with self._session() as server:
            self._select_messages(server, folder, [uid], readonly=True)
            return self._fetch_message(server, uid)

    def get_attachment(
        self,
        *,
        folder: str,
        uid: str,
        attachment_id: str,
    ) -> IMAPAttachmentContent:
        validate_imap_string(folder, argument="folder")
        self._validate_uid(uid)
        with self._session() as server:
            self._select_messages(server, folder, [uid], readonly=True)
            message_bytes = self._fetch_message_bytes(server, uid)
        email_message = BytesParser(policy=policy.default).parsebytes(message_bytes)
        return self._extract_attachment_content(
            email_message,
            attachment_id=attachment_id,
        )

    @staticmethod
    def _uid_validity(server: imaplib.IMAP4) -> str:
        _, values = server.response("UIDVALIDITY")
        if (
            len(values) != 1
            or not isinstance(values[0], bytes)
            or not re.fullmatch(rb"[1-9][0-9]{0,9}", values[0])
            or int(values[0]) > 4294967295
        ):
            raise IMAPOperationError("Missing or ambiguous IMAP UIDVALIDITY")
        return values[0].decode("ascii")

    def read_reply_source(self, *, folder: str, uid: str) -> tuple[bytes, str]:
        with self._session() as server:
            self._select_messages(server, folder, [uid], readonly=True)
            validity = self._uid_validity(server)
            return self._fetch_message_bytes(server, uid), validity

    def mark_answered(self, *, folder: str, uid: str, uid_validity: str) -> None:
        self._validate_uid(uid)
        with self._session() as server:
            self._select_messages(server, folder, [uid], readonly=False)
            if self._uid_validity(server) != uid_validity:
                raise IMAPOperationError("Reply source mailbox changed")
            # A successful STORE can match zero messages. Require the updated flags.
            status, data = server.uid("STORE", uid, "+FLAGS", r"(\Answered)")
            self._expect_ok(status, data, "mark answered")
            try:
                flags = fetch_attributes(data, uid, required_attribute=b"FLAGS")[
                    b"FLAGS"
                ]
            except ValueError as exc:
                raise IMAPOperationError("IMAP did not confirm Answered") from exc
            if not isinstance(flags, list) or not any(
                isinstance(flag, bytes) and flag.lower() == b"\\answered"
                for flag in flags
            ):
                raise IMAPOperationError("IMAP did not confirm Answered")

    def get_raw_message(self, *, folder: str, uid: str) -> bytes:
        """Fetch the original message octets without parsing or changing flags."""
        validate_imap_string(folder, argument="folder")
        self._validate_uid(uid)
        with self._session() as server:
            self._select_messages(server, folder, [uid], readonly=True)
            return self._fetch_message_bytes(server, uid)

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
    ) -> IMAPMessagePage:
        validate_imap_string(folder, argument="folder")
        values = normalize_search(
            {
                "query": query,
                "from_text": from_text,
                "to_text": to_text,
                "cc_text": cc_text,
                "subject": subject,
                "body": body,
                "since": since,
                "before": before,
                "gmail_query": gmail_query,
            },
            seen=seen,
        )
        with self._session() as server:
            if "gmail_query" in values and _RAW_SEARCH_CAPABILITIES.isdisjoint(
                getattr(server, "capabilities", ())
            ):
                raise OperationError(
                    "upstream_rejected",
                    "IMAP gmail_query requires X-GM-EXT-1 or X-GM-RAW-PROTOTYPE-4.",
                    plugin="imap",
                    domain_code="gmail_search_not_supported",
                    details={"required_capabilities": sorted(_RAW_SEARCH_CAPABILITIES)},
                    transient="no",
                    replay="safe",
                )
            criteria = search_criteria(
                values,
                utf8_enabled=getattr(server, "utf8_enabled", False),
                seen=seen,
            )
            return self._visible_page(server, folder, limit, offset, *criteria)

    def archive_message(
        self, *, target: ArchiveTarget, uids: list[str]
    ) -> list[ArchiveItem]:
        values = archive_uids(uids)
        destination = None
        if not target.yearly:
            destination = target.derive_name({})
            target.check_destination(destination)
        items = [ArchiveItem(value, destination=destination) for value in values]
        groups: dict[str, list[ArchiveItem]] = {}
        try:
            with self._session() as server:
                missing: set[str] = set()
                self._select_messages(
                    server, target.source, values, readonly=False, missing=missing
                )
                for item in items:
                    if item.uid in missing:
                        item.status = "missing"
                present = [item for item in items if item.status != "missing"]
                if not present:
                    return items
                try:
                    self._route_archive(server, target, present, groups)
                    if not groups:
                        return items
                    mailboxes = self._list_folders(server)
                except OperationError as exc:
                    if exc.details.get("imap_status") not in {"NO", "BAD"}:
                        raise
                    exc.replay = "safe"
                    for item in items:
                        if item.status == "unattempted":
                            item.status, item.error = "failed", exc
                    return items
                readonly_error: OperationError | None = None
                for destination, group in groups.items():
                    try:
                        self._ensure_archive(server, target, destination, mailboxes)
                    except imaplib.IMAP4.readonly:
                        server.response("READ-ONLY")
                        readonly_error = unavailable("Archive source is read-only.")
                        break
                    except OperationError as exc:
                        session_closed = getattr(
                            server, "_response_limit_exceeded", False
                        ) or exc.domain_code in {
                            "response_too_large",
                            "metadata_too_large",
                        }
                        tagged_rejection = exc.details.get("imap_status") in {
                            "NO",
                            "BAD",
                        }
                        if tagged_rejection or session_closed:
                            exc.replay = "safe"
                        if tagged_rejection or not session_closed:
                            for item in group:
                                item.status, item.error = "failed", exc
                        if session_closed:
                            raise
                        continue
                    try:
                        self._transfer_managed(server, destination, group)
                    except imaplib.IMAP4.readonly:
                        server.response("READ-ONLY")
                        readonly_error = unavailable("Archive source is read-only.")
                        for item in group:
                            if item.status == "uncertain" and item.error is None:
                                item.status, item.error = "failed", readonly_error
                        break

                if readonly_error is not None:
                    for item in items:
                        if item.status == "unattempted" and item.error is None:
                            item.error = readonly_error

                # Keep the source selected through every move. Only then switch
                # mailboxes to mark mapped destination UIDs, never source UIDs.
                for destination, group in groups.items():
                    moved = [item for item in group if item.status == "moved"]
                    if moved:
                        self._mark_moved(
                            server, destination, moved, UNARCHIVE, target.source
                        )
        except (OperationError, imaplib.IMAP4.error, OSError, ValueError) as exc:
            # A broken session stops further writes. Keep earlier confirmations
            # even if marking or LOGOUT lost the connection.
            if all(item.status == "unattempted" for item in items):
                if isinstance(exc, OperationError):
                    exc.replay = "safe"
                    error = exc
                else:
                    error = imap_operation_error(exc, replay="safe")
                for item in items:
                    item.error = error
                return items
            error = (
                exc
                if isinstance(exc, OperationError)
                else imap_operation_error(exc, replay="safe")
            )
            uncertain_error = (
                exc
                if isinstance(exc, OperationError)
                else imap_operation_error(exc, replay="unknown")
            )
            unattempted_error = OperationError(
                error.code,
                error.message,
                plugin=error.plugin,
                domain_code=error.domain_code,
                details=error.details,
                transient=error.transient,
                replay="safe",
            )
            for item in items:
                if item.status == "uncertain" and not item.error:
                    item.error = uncertain_error
                elif item.status == "unattempted" and not item.error:
                    item.error = unattempted_error
        return items

    def _route_archive(
        self,
        server: imaplib.IMAP4,
        target: ArchiveTarget,
        items: list[ArchiveItem],
        groups: dict[str, list[ArchiveItem]],
    ) -> None:
        uids = [item.uid for item in items]
        fields = "(UID ENVELOPE INTERNALDATE)" if target.yearly else "(UID)"
        with metadata_literal_guard(server):
            status, data = _command_with_bad_status(
                "UID", server.uid, "FETCH", ",".join(uids), fields
            )
        self._expect_ok(status, data, "fetch archive metadata")
        invalid_uids: set[str] = set()
        try:
            rows = fetch_attributes_by_uid(
                [] if data == [None] else data,
                uids,
                allow_missing=True,
                invalid_uids=invalid_uids,
                required_attribute=(
                    (b"ENVELOPE", b"INTERNALDATE") if target.yearly else b"UID"
                ),
            )
        except ValueError:
            error = IMAPOperationError("Invalid archive metadata", replay="safe")
            for item in items:
                item.status, item.error = "failed", error
            return
        invalid_error = IMAPOperationError("Invalid archive metadata", replay="safe")
        for item in items:
            if item.uid in invalid_uids:
                item.status, item.error = "failed", invalid_error
                continue
            if item.uid not in rows:
                item.status = "missing"
                continue
            try:
                name = target.derive_name(rows[item.uid])
                item.destination = name
                target.check_destination(name)
            except OperationError as exc:
                item.status, item.error = "failed", exc
                continue
            groups.setdefault(name, []).append(item)

    def _ensure_archive(
        self,
        server: imaplib.IMAP4,
        target: ArchiveTarget,
        destination: str,
        mailboxes: list[IMAPMailbox],
    ) -> None:
        if not {"MOVE", "IMAP4REV2"}.intersection(server.capabilities):
            raise unavailable("Archive requires native UID MOVE support.")
        if not target.exists(destination, mailboxes):
            roots = self._list_folders(server, hierarchy_for=destination)
            if len(roots) != 1:
                raise IMAPOperationError("Invalid archive hierarchy", replay="safe")
            target.validate_creation(destination, mailboxes, roots[0].delimiter)
            status, data = _command_with_bad_status(
                "CREATE", server.create, self._quote_mailbox(destination)
            )
            # A concurrent archive can create the same year between LIST and CREATE.
            if not (
                status.upper() == "NO"
                and data
                and isinstance(data[0], bytes)
                and data[0].upper().startswith(b"[ALREADYEXISTS]")
                and target.exists(destination, self._list_folders(server))
            ):
                try:
                    self._expect_ok(status, data, "create archive folder")
                except OperationError as exc:
                    if status.upper() == "BAD":
                        exc.replay = "safe"
                    raise

    def _transfer_managed(
        self,
        server: imaplib.IMAP4,
        destination: str,
        items: list[ArchiveItem],
    ) -> None:
        capabilities = set(server.capabilities)
        if "MOVE" in capabilities and not capabilities.intersection(
            {"UIDPLUS", "IMAP4REV2"}
        ):
            self._transfer_move_only(server, destination, items)
            return
        uids = [item.uid for item in items]
        uid_set = ",".join(uids)
        quoted = self._quote_mailbox(destination)
        for item in items:
            item.status = "uncertain"
        server.response("COPYUID")
        try:
            status, data = self._try_move(server, uid_set, quoted)
            _, codes = server.response("COPYUID")
        except (OperationError, imaplib.IMAP4.error, OSError, ValueError):
            _, interrupted_codes = server.response("COPYUID")
            mapping = copy_uid_mapping(interrupted_codes, uids)
            for item in items:
                if pair := mapping.get(item.uid):
                    item.destination_uid, item.validity = pair
            raise
        mapping = copy_uid_mapping(codes, uids)
        for item in items:
            if pair := mapping.get(item.uid):
                item.destination_uid, item.validity = pair
        try:
            self._expect_ok(status, data, "move message")
        except OperationError as exc:
            # MOVE can make partial progress even on NO (RFC 6851).
            normalized_status = status.upper()
            definite_rejection = codes == [None] and normalized_status == "BAD"
            if definite_rejection:
                exc.replay = "safe"
            for item in items:
                if definite_rejection:
                    item.status = "failed"
                item.error = exc
            return
        if not mapping:
            # Do not guess destination identifiers when MOVE omits COPYUID.
            error = IMAPOperationError(
                "Missing or ambiguous archive COPYUID",
                code="partial_failure",
                domain_code="archive_mapping_unknown",
                message="Check both folders before retrying. The server did not identify the moved copies.",
                replay="unsafe",
            )
            for item in items:
                item.error = error
            return
        for item in items:
            if item.uid not in mapping:
                # Missing from an otherwise valid response: vanished after FETCH.
                item.status = "missing"
            else:
                item.status = "moved"

    def _transfer_move_only(
        self, server: imaplib.IMAP4, destination: str, items: list[ArchiveItem]
    ) -> None:
        quoted = self._quote_mailbox(destination)
        for item in items:
            item.status = "uncertain"
            status, data = self._try_move(server, item.uid, quoted)
            try:
                self._expect_ok(status, data, "move message")
            except OperationError as exc:
                if status.upper() == "BAD":
                    item.status = "failed"
                    exc.replay = "safe"
                item.error = exc
                continue
            # MOVE without UIDPLUS has no COPYUID mapping. OK confirms the
            # requested move, but destination identifiers remain unknown.
            item.status = "moved"

    def _mark_moved(
        self,
        server: imaplib.IMAP4,
        destination: str,
        moved: list[ArchiveItem],
        restore: Restore,
        source: str,
    ) -> None:
        marker = restore.marker
        if not any(item.destination_uid for item in moved):
            return
        try:
            self._select_folder(server, destination, readonly=False)
            validity = self._uid_validity(server)
            if not _persistent_keyword(server, marker):
                return
            by_uid = {
                item.destination_uid: item
                for item in moved
                if item.destination_uid and item.validity == validity
            }
            if not by_uid:
                return
            # Verify the origin before granting the matching management marker.
            support = annotation_support(server)
            if support.access != "unsupported":
                origins = Origins(restore.source)
                for item in by_uid.values():
                    item.origin_status = "unverified"
                # MOVE and COPY can carry an older marker and origin together.
                # Revoke that marker before attempting a fallible origin write.
                cleared = self._set_marker(server, list(by_uid), marker, present=False)
                by_uid = {uid: item for uid, item in by_uid.items() if uid in cleared}
                if not by_uid:
                    return
                if support.access == "read-only":
                    existing = origins.read(server, list(by_uid))
                    verified = {uid for uid, name in existing.items() if name is None}
                else:
                    verified = origins.write(server, support, list(by_uid), source)
                by_uid = {uid: item for uid, item in by_uid.items() if uid in verified}
                if not by_uid:
                    return
                for item in by_uid.values():
                    item.origin_status = (
                        "absent" if support.access == "read-only" else "verified"
                    )
            for uid in self._set_marker(server, list(by_uid), marker, present=True):
                by_uid[uid].managed = True
        except imaplib.IMAP4.readonly:
            # readonly subclasses abort, but this accepted selection is local
            # to the destination whose marker is best effort.
            server.response("READ-ONLY")
            return
        except imaplib.IMAP4.error as exc:
            if isinstance(exc, imaplib.IMAP4.abort) or not str(exc).startswith(
                ("SELECT command error: BAD ", "UID command error: BAD ")
            ):
                raise
            # imaplib raises tagged BAD instead of returning its status.
            return
        except (OperationError, OriginError):
            # A marker is best effort. A failed check never undoes the move.
            return

    def _set_marker(
        self, server: imaplib.IMAP4, uids: list[str], marker: str, *, present: bool
    ) -> set[str]:
        """Return only mapped UIDs with the requested, verified marker state."""
        uid_set = ",".join(uids)
        status, _ = _command_with_bad_status(
            "UID",
            server.uid,
            "STORE",
            uid_set,
            "+FLAGS.SILENT" if present else "-FLAGS.SILENT",
            f"({marker})",
        )
        if status != "OK":
            return set()
        status, data = _command_with_bad_status(
            "UID", server.uid, "FETCH", uid_set, "(UID FLAGS)"
        )
        if status != "OK":
            return set()
        try:
            rows = fetch_attributes_by_uid(
                [] if data == [None] else data,
                uids,
                required_attribute=b"FLAGS",
                allow_missing=True,
                invalid_uids=set(),
            )
        except ValueError:
            return set()
        verified = set()
        for uid, row in rows.items():
            flags = row[b"FLAGS"]
            if isinstance(flags, list) and all(isinstance(f, bytes) for f in flags):
                names = {f.lower() for f in flags if isinstance(f, bytes)}
                if (marker.encode() in names) == present and b"\\deleted" not in names:
                    verified.add(uid)
        return verified

    def _verified_flags(
        self, server: imaplib.IMAP4, uid: str, source: str
    ) -> set[bytes]:
        status, data = server.uid("FETCH", uid, "(UID FLAGS)")
        self._expect_ok(status, data, "fetch message flags")
        if not data or data == [None]:
            raise IMAPOperationError(
                "Requested UID is no longer in the selected folder",
                code="not_found",
                domain_code="message_not_found",
                transient="no",
                replay="safe",
                message=(
                    "This message is no longer in the selected folder. "
                    "Check the destination or refresh the message identifiers."
                ),
            )
        try:
            flags = fetch_attributes(data, uid, required_attribute=b"FLAGS")[b"FLAGS"]
        except ValueError:
            flags = None
        if not isinstance(flags, list) or not all(isinstance(f, bytes) for f in flags):
            raise IMAPOperationError(
                "Unverified message flags",
                domain_code=f"{source}_flags_unverified",
                message="Could not verify flags for this UID.",
                replay="safe",
            )
        return {f.lower() for f in flags if isinstance(f, bytes)}

    def _restore_destination(
        self,
        server: imaplib.IMAP4,
        restore: Restore,
        resolver: IMAPPolicyResolver,
        folder: str,
        uid: str,
    ) -> tuple[str, bool]:
        support = annotation_support(server)
        origin = None
        if support.access != "unsupported":
            try:
                if support.access == "unverified":
                    raise OriginError
                origin = Origins(restore.source).read(server, [uid])[uid]
            except OriginError:
                raise unavailable(
                    "Cannot verify the original folder.", restore.source
                ) from None
        destination = canonical_folder_name(origin or "INBOX")
        if not resolver.accessible(destination):
            raise PluginPolicyError(
                "imap",
                "The restore destination is not accessible.",
                domain_code=f"{restore.permission}_denied",
            )
        if origin and (
            destination == folder
            or not any(
                box.selectable and canonical_folder_name(box.name) == destination
                for box in self._list_folders(server)
            )
        ):
            raise unavailable(
                "The recorded folder is not a selectable destination.", restore.source
            )
        return destination, origin is not None

    def restore_message(
        self,
        *,
        restore: Restore,
        resolver: IMAPPolicyResolver,
        folder: str,
        uid: str,
        uid_validity: str,
    ) -> dict[str, object]:
        self._validate_uid(uid)
        item = ArchiveItem(uid)
        result: dict[str, object] = {}
        cleanup = "unattempted"
        try:
            with self._session() as server:
                self._select_messages(server, folder, [uid], readonly=False)
                if self._uid_validity(server) != uid_validity:
                    raise unavailable(
                        f"{restore.source.capitalize()} UIDVALIDITY changed. Refresh the message identifiers.",
                        restore.source,
                    )
                problem = _restore_support(server, restore)
                if problem:
                    raise unavailable(
                        f"Cannot {restore.permission}: {problem}.", restore.source
                    )
                flags = self._verified_flags(server, uid, restore.source)
                if restore.marker.encode() not in flags or b"\\deleted" in flags:
                    raise PluginValidationError(
                        "imap",
                        f"Missing {restore.source} marker or message flagged for deletion.",
                        code="conflict",
                        domain_code=f"{restore.source}_not_managed",
                    )

                # Use the same native MOVE and exact COPYUID pairing as archive.
                destination, has_origin = self._restore_destination(
                    server, restore, resolver, folder, uid
                )
                item.destination = destination
                result["destination_folder"] = destination
                if has_origin:
                    result["origin_cleanup"] = "unattempted"
                self._transfer_managed(server, destination, [item])
                if item.error:
                    raise item.error
                if not item.destination_uid or not item.validity:
                    raise IMAPOperationError("Missing restore mapping")
                result.update(
                    status="moved",
                    destination_message_id=item.destination_uid,
                    destination_uid_validity=item.validity,
                )
                self._select_folder(server, destination, readonly=False)
                if self._uid_validity(server) != item.validity:
                    raise unavailable(
                        "Destination UIDVALIDITY changed.", restore.source
                    )
                if not _persistent_keyword(server, restore.marker):
                    raise unavailable(
                        "Cannot verify persistent keywords at the destination.",
                        restore.source,
                    )
                cleanup = "uncertain"
                status, data = _command_with_bad_status(
                    "UID",
                    server.uid,
                    "STORE",
                    item.destination_uid,
                    "-FLAGS.SILENT",
                    f"({restore.marker})",
                )
                if status.upper() in {"BAD", "NO"}:
                    cleanup = "failed"
                self._expect_ok(status, data, "remove management marker")
                if restore.marker.encode() in self._verified_flags(
                    server, item.destination_uid, restore.source
                ):
                    cleanup = "failed"
                    raise IMAPOperationError("Management marker still present")
                cleanup = "cleared"
                if has_origin:
                    support = annotation_support(server)
                    if support.access in ("unsupported", "unverified"):
                        raise OriginError
                    result["origin_cleanup"] = "uncertain"
                    origins = Origins(restore.source)
                    mapped = [item.destination_uid]
                    if support.access == "read-only":
                        cleared = (
                            origins.read(server, mapped)[item.destination_uid] is None
                        )
                    else:
                        cleared = item.destination_uid in origins.write(
                            server, support, mapped, None
                        )
                    if not cleared:
                        result["origin_cleanup"] = "failed"
                        raise OriginError
                    result["origin_cleanup"] = "cleared"
        except (OperationError, imaplib.IMAP4.error, OSError, ValueError) as exc:
            if item.status in ("unattempted", "failed"):
                if isinstance(exc, OperationError):
                    exc.replay = "safe"
                    raise
                raise imap_operation_error(exc, replay="safe") from None
            if item.status != "moved":
                if item.destination_uid:
                    result.update(
                        destination_message_id=item.destination_uid,
                        destination_uid_validity=item.validity,
                    )
                raise OperationError(
                    "partial_failure",
                    f"Could not confirm the move. Check the {restore.source} folder and destination before retrying.",
                    plugin="imap",
                    domain_code=f"{restore.permission}_move_uncertain",
                    replay="unsafe",
                    details={
                        **result,
                        "status": "uncertain",
                        "marker_cleanup": "unattempted",
                    },
                ) from None
            if cleanup != "cleared" or result.get("origin_cleanup") not in (
                None,
                "cleared",
            ):
                raise OperationError(
                    "partial_failure",
                    "Message moved. Check the destination marker and origin. Do not repeat the move.",
                    plugin="imap",
                    domain_code=f"{restore.permission}_cleanup_incomplete",
                    replay="unsafe",
                    details={**result, "marker_cleanup": cleanup},
                ) from None
            # LOGOUT cannot undo a confirmed move and verified cleanup.
        return {**result, "marker_cleanup": cleanup}

    def quarantine_move(
        self,
        *,
        source: str,
        destination: str,
        uid: str,
        undo: QuarantineMove | None = None,
        claim: Callable[[], None] | None = None,
    ) -> QuarantineMove:
        """Move one UID, with no COPY fallback and no caller-chosen recovery target."""
        if (undo is None) != (claim is None):
            raise ValueError("Undo requires a receipt claim")
        item = ArchiveItem(uid)
        result = None
        try:
            with self._session() as server:
                boxes = self._list_folders(server)
                problem = _quarantine_problem(
                    server, boxes, source if undo else destination
                )
                if problem:
                    raise unavailable(problem, "quarantine")
                origin = destination if undo else source
                if not any(
                    box.selectable
                    and canonical_folder_name(box.name) == canonical_folder_name(origin)
                    for box in boxes
                ):
                    raise unavailable(
                        "Original mailbox missing or not selectable.", "quarantine"
                    )
                if undo:
                    self._select_folder(server, destination, readonly=True)
                    hidden = set()
                else:
                    hidden = self._quarantined_ids(server, destination)
                target_validity = self._uid_validity(server)
                self._select_folder(server, source, readonly=False)
                validity = self._uid_validity(server)
                if undo and (
                    validity != undo.validity or target_validity != undo.origin_validity
                ):
                    raise unavailable(
                        "Mailbox UIDVALIDITY changed. Recover manually.", "quarantine"
                    )
                if b"\\deleted" in self._verified_flags(server, uid, "quarantine"):
                    raise unavailable("Message is marked for deletion.", "quarantine")
                identity = self._move_identity(server, uid)
                if identity in hidden or (undo and identity != undo.identity):
                    raise unavailable("Message identity is not eligible.", "quarantine")
                if claim:
                    claim()
                self._transfer_managed(server, destination, [item])
                if item.error:
                    raise item.error
                if not item.destination_uid or item.validity != target_validity:
                    raise IMAPOperationError("Unverified quarantine destination")
                self._select_folder(server, destination, readonly=True)
                if self._uid_validity(server) != target_validity or self._identities(
                    server, [item.destination_uid]
                ) != [identity]:
                    raise IMAPOperationError("Unverified moved message")
                # Confirm the mapped UID is visible to the same membership query
                # used by subsequent requests, even on a provider with delayed views.
                if not undo and item.destination_uid not in self._search_uids(
                    server, "ALL", require_response=True
                ):
                    raise IMAPOperationError("Cannot confirm quarantine membership")
                result = QuarantineMove(
                    source,
                    validity,
                    destination,
                    item.destination_uid,
                    target_validity,
                    identity,
                )
        except (OperationError, imaplib.IMAP4.error, OSError, ValueError) as exc:
            if item.status in ("unattempted", "failed"):
                if isinstance(exc, OperationError):
                    exc.replay = (
                        "safe" if item.status == "unattempted" or not undo else "unsafe"
                    )
                    raise
                raise imap_operation_error(exc, replay="safe") from None
            if result is None:
                raise OperationError(
                    "partial_failure",
                    "Could not confirm the move. Have a human check both folders before retrying.",
                    plugin="imap",
                    domain_code="quarantine_move_uncertain",
                    replay="unsafe",
                    details={"status": "uncertain"},
                ) from None
            # An error during logout cannot undo the mapped move.
        return result

    def move_to_trash(self, *, folder: str, uid: str, trash: str) -> ArchiveItem:
        self._validate_uid(uid)
        validate_imap_string(trash, argument="destination_folder")
        item = ArchiveItem(uid, destination=trash)
        codes: list[Any] = [None]
        copyuid_read = False
        try:
            with self._session() as server:
                self._select_messages(server, folder, [uid], readonly=False)
                server.response("COPYUID")
                item.status = "uncertain"
                try:
                    native = self._move_selected(server, uid, trash, track_copy=True)
                    item.status = "moved"
                    item.restore_supported = native and _supports_mapped_move(server)
                finally:
                    _, codes = server.response("COPYUID")
                    copyuid_read = True
                    if pair := copy_uid_mapping(codes, [uid]).get(uid):
                        item.destination_uid, item.validity = pair
                if item.restore_supported and not item.destination_uid:
                    item.restore_supported = False
                    item.status = "uncertain"
                    raise IMAPOperationError(
                        "Missing or ambiguous delete COPYUID",
                        code="partial_failure",
                        domain_code="delete_mapping_unknown",
                        message=(
                            "Could not confirm the move. Check the source and "
                            "Trash before retrying."
                        ),
                        replay="unsafe",
                    )
                # Moving within Trash must never grant undo for unrelated mail.
                if (
                    resolve_folder_metadata(self._config.folders, folder).kind
                    != IMAPFolderKind.TRASH
                ):
                    self._mark_moved(server, trash, [item], UNDELETE, folder)
        except (OperationError, imaplib.IMAP4.error, OSError, ValueError) as exc:
            if item.status == "unattempted":
                raise
            if item.status == "uncertain":
                if (
                    isinstance(exc, OperationError)
                    and exc.domain_code == "move_cleanup_failed"
                ):
                    exc.details = {**exc.details, **item.result()}
                    raise
                if isinstance(exc, OperationError):
                    details = exc.details or {}
                    stage = details.get("stage")
                    status = details.get("imap_status")
                    definite_rejection = (
                        stage == "move_message"
                        and status == "BAD"
                        and copyuid_read
                        and codes == [None]
                    ) or (stage == "copy_message" and status in {"BAD", "NO"})
                    if definite_rejection:
                        exc.replay = "safe"
                        raise
                    if exc.domain_code == "delete_mapping_unknown":
                        exc.details = {**details, **item.result()}
                        raise
                raise OperationError(
                    "partial_failure",
                    "Could not confirm the move. Check the source and Trash before retrying.",
                    plugin="imap",
                    domain_code="delete_move_uncertain",
                    replay="unsafe",
                    details=item.result(),
                ) from None
            # A failed marker check or logout cannot undo a confirmed move.
        return item

    def move_message(
        self, *, source_folder: str, uid: str, destination_folder: str
    ) -> None:
        validate_imap_string(source_folder, argument="folder")
        validate_imap_string(destination_folder, argument="destination_folder")
        self._validate_uid(uid)
        with self._session() as server:
            self._select_messages(server, source_folder, [uid], readonly=False)
            if (
                resolve_folder_metadata(self._config.folders, destination_folder).kind
                == IMAPFolderKind.TRASH
            ):
                try:
                    flags = self._verified_flags(server, uid, UNDELETE.source)
                except OperationError as exc:
                    exc.replay = "safe"
                    raise
                except (imaplib.IMAP4.error, OSError, ValueError) as exc:
                    raise imap_operation_error(exc, replay="safe") from None
                if UNDELETE.marker.encode() in flags:
                    error = PluginValidationError(
                        "imap",
                        "Cannot move a message with the delete marker into Trash.",
                        code="conflict",
                        domain_code="trash_not_managed",
                    )
                    error.replay = "safe"
                    raise error
            self._move_selected(server, uid, destination_folder)

    def _move_selected(
        self,
        server: imaplib.IMAP4,
        uid: str,
        destination_folder: str,
        *,
        track_copy: bool = False,
    ) -> bool:
        """Return whether the server completed a native MOVE."""
        quoted_destination = self._quote_mailbox(destination_folder)
        status, data = self._try_move(server, uid, quoted_destination)
        if self._move_status_supports_fallback(status, data):
            if track_copy and server.response("COPYUID")[1] != [None]:
                raise IMAPOperationError("Conflicting MOVE response")
            self._copy_then_delete(server, uid, destination_folder)
            return False
        self._expect_ok(status, data, "move message")
        return True

    def _try_move(
        self, server: imaplib.IMAP4, uid: str, quoted_destination: str
    ) -> tuple[str, list[Any]]:
        # imaplib raises for tagged BAD replies instead of returning them. A
        # transport abort still leaves the write outcome uncertain.
        return _command_with_bad_status(
            "UID", server.uid, "MOVE", uid, quoted_destination
        )

    def mark_message_read(self, *, folder: str, uid: str, read: bool) -> None:
        validate_imap_string(folder, argument="folder")
        self._validate_uid(uid)
        with self._session() as server:
            self._select_messages(server, folder, [uid], readonly=False)
            operation = "+FLAGS.SILENT" if read else "-FLAGS.SILENT"
            status, data = server.uid(
                "STORE",
                uid,
                operation,
                self._format_flag_list([IMAPSystemFlag.SEEN.value]),
            )
            self._expect_ok(status, data, "mark message read")

    def get_message_flags(self, *, folder: str, uid: str) -> list[str]:
        validate_imap_string(folder, argument="folder")
        self._validate_uid(uid)
        with self._session() as server:
            self._select_messages(server, folder, [uid], readonly=True)
            return self._fetch_flags(server, uid)

    def update_message_flags(
        self,
        *,
        folder: str,
        uid: str,
        add_flags: Sequence[str],
        remove_flags: Sequence[str],
    ) -> None:
        validate_imap_string(folder, argument="folder")
        self._validate_uid(uid)
        formatted_add = self._format_flag_list(add_flags)
        formatted_remove = self._format_flag_list(remove_flags)
        with self._session() as server:
            self._select_messages(server, folder, [uid], readonly=False)
            if add_flags:
                status, data = server.uid(
                    "STORE",
                    uid,
                    "+FLAGS.SILENT",
                    formatted_add,
                )
                self._expect_ok(status, data, "add message flags")
            if remove_flags:
                try:
                    status, data = server.uid(
                        "STORE",
                        uid,
                        "-FLAGS.SILENT",
                        formatted_remove,
                    )
                    self._expect_ok(status, data, "remove message flags")
                except (OperationError, imaplib.IMAP4.error, OSError):
                    if not add_flags:
                        raise
                    raise OperationError(
                        "partial_failure",
                        "IMAP added flags but could not complete flag removal.",
                        plugin="imap",
                        domain_code="flag_update_incomplete",
                        details={
                            "steps": {
                                "add_flags": "succeeded",
                                "remove_flags": "unknown",
                            }
                        },
                        replay="unknown",
                    ) from None

    def delete_message(self, *, folder: str, uid: str) -> None:
        validate_imap_string(folder, argument="folder")
        self._validate_uid(uid)
        with self._session() as server:
            self._select_messages(server, folder, [uid], readonly=False)
            self._mark_deleted(server, uid)
            try:
                self._expunge_uid(server, uid, "expunge deleted message")
            except (OperationError, imaplib.IMAP4.error, OSError):
                raise OperationError(
                    "partial_failure",
                    "IMAP marked the message deleted but could not confirm expunge.",
                    plugin="imap",
                    domain_code="delete_cleanup_failed",
                    details={
                        "steps": {"mark_deleted": "succeeded", "expunge": "unknown"}
                    },
                    replay="unknown",
                ) from None

    def read_draft_flags(self, *, folder: str, uid: str) -> tuple[list[str], str]:
        self._validate_uid(uid)
        with self._session() as server:
            self._select_messages(server, folder, [uid], readonly=True)
            return (
                draft_flags(server, uid, allow_missing=True),
                self._uid_validity(server),
            )

    def change_managed_draft(
        self,
        *,
        folder: str,
        uid: str,
        uid_validity: str,
        trash: str,
        replacement: bytes | None,
        flags: Sequence[str],
    ) -> dict[str, object]:
        self._validate_uid(uid)
        with self._session() as server:
            # LIST alone does not prove that the configured Trash can be opened.
            self._select_folder(server, trash, readonly=True)
            self._select_messages(server, folder, [uid], readonly=False)
            if self._uid_validity(server) != uid_validity:
                raise PluginValidationError(
                    "imap",
                    "Draft mailbox changed",
                    code="conflict",
                    domain_code="draft_mailbox_changed",
                )
            if draft_support(server) is not None or not is_managed(
                draft_flags(server, uid)
            ):
                raise PluginValidationError(
                    "imap",
                    "Cannot verify a managed draft",
                    code="conflict",
                    domain_code="draft_not_managed",
                )
            result: dict[str, object] = {"message_id": uid}
            if replacement is not None:
                new_uid = self._append_managed(
                    server, folder, replacement, flags, uid_validity
                )
                if new_uid is None or int(new_uid) <= int(uid):
                    raise OperationError(
                        "partial_failure",
                        "Replacement appended but unverified. Original not moved. Check Drafts before retrying.",
                        plugin="imap",
                        domain_code="draft_replacement_unverified",
                        replay="unsafe",
                    )
                result = {
                    "managed": True,
                    "message_id": new_uid,
                    "replaced_message_id": uid,
                }
            try:
                if replacement is not None and not is_managed(draft_flags(server, uid)):
                    raise IMAPOperationError("Original draft changed")
                self._move_selected(server, uid, trash)
            except (OperationError, imaplib.IMAP4.error, OSError, UnicodeError):
                if replacement is None:
                    raise
                raise OperationError(
                    "partial_failure",
                    "Replacement saved. Could not confirm moving the original to Trash. Check both folders before retrying.",
                    plugin="imap",
                    domain_code="draft_cleanup_failed",
                    details={**result, "uid_validity": uid_validity},
                    replay="unsafe",
                ) from None
            return result

    def _append_managed(
        self,
        server: imaplib.IMAP4,
        folder: str,
        message: bytes,
        flags: Sequence[str],
        validity: str,
    ) -> str | None:
        status, data = server.append(
            self._quote_mailbox(folder),
            self._format_flag_list((*flags, MANAGED_DRAFT_FLAG)),
            cast(Any, None),
            message,
        )
        self._expect_ok(status, cast(list[Any], data), "append draft")
        uid = appended_uid(data, validity)
        if uid is None:
            return None
        try:
            return uid if is_managed(draft_flags(server, uid)) else None
        except (OperationError, imaplib.IMAP4.error, OSError):
            # APPEND already succeeded. Never tell the caller to append again.
            return None

    def save_managed_draft(
        self, *, folder: str, message_bytes: bytes, flags: Sequence[str]
    ) -> dict[str, object]:
        append_attempted = False
        try:
            with self._session() as server:
                self._select_folder(server, folder, readonly=False)
                if draft_support(server) is not None:
                    append_attempted = True
                    status, data = server.append(
                        self._quote_mailbox(folder),
                        self._format_flag_list(flags),
                        cast(Any, None),
                        message_bytes,
                    )
                    self._expect_ok(status, cast(list[Any], data), "append draft")
                else:
                    validity = self._uid_validity(server)
                    append_attempted = True
                    uid = self._append_managed(
                        server, folder, message_bytes, flags, validity
                    )
                    if uid is not None:
                        return {
                            "managed": True,
                            "message_id": uid,
                            "uid_validity": validity,
                        }
                return {
                    "managed": False,
                    "warning": "Draft saved. Management could not be verified. Do not repeat the save.",
                }
        except OperationError as exc:
            if not append_attempted:
                exc.replay = "safe"
            raise
        except (imaplib.IMAP4.error, OSError, UnicodeError) as exc:
            replay = "unknown" if append_attempted else "safe"
            raise imap_operation_error(exc, replay=replay) from None
        except Exception as exc:
            if append_attempted:
                raise
            raise imap_operation_error(exc, replay="safe") from None

    def append_message(
        self,
        *,
        folder: str,
        message_bytes: bytes,
        flags: Sequence[str] = (IMAPSystemFlag.SEEN.value,),
    ) -> None:
        quoted_folder = self._quote_mailbox(folder)
        formatted_flags = self._format_flag_list(flags)
        try:
            session = self._session()
        except OperationError:
            raise
        except Exception as exc:
            # No APPEND command was attempted while establishing the session.
            raise imap_operation_error(exc, replay="safe") from None
        with session as server:
            try:
                # This client uses stdlib's ASCII command mode. Validate the
                # mailbox before APPEND can transmit its command or literal.
                quoted_folder.encode("ascii")
            except UnicodeError as exc:
                raise imap_operation_error(exc, replay="safe") from None
            date_time: Any = None
            status, data = server.append(
                quoted_folder,
                formatted_flags,
                date_time,
                message_bytes,
            )
            self._expect_ok(status, cast(list[Any], data), "append message")

    def _session(self) -> IMAPSession:
        return IMAPSession(self._connect())

    def _connect(self) -> imaplib.IMAP4 | imaplib.IMAP4_SSL:
        ssl_context = self._build_ssl_context()
        imap_client: imaplib.IMAP4 | imaplib.IMAP4_SSL
        if self._config.tls == MailTlsMode.implicit:
            imap_client = BoundedIMAP4SSL(
                self._config.host,
                self._config.port,
                ssl_context=ssl_context,
                timeout=self._config.timeout_seconds,
                max_literal_bytes=self._config.limits.max_message_bytes,
                max_response_bytes=self._config.limits.upstream_server.max_response_bytes,
            )
        else:
            imap_client = BoundedIMAP4(
                self._config.host,
                self._config.port,
                timeout=self._config.timeout_seconds,
                max_literal_bytes=self._config.limits.max_message_bytes,
                max_response_bytes=self._config.limits.upstream_server.max_response_bytes,
            )
            if self._config.tls == MailTlsMode.starttls:
                imap_client.starttls(ssl_context=ssl_context)

        if self._config.username:
            try:
                imap_client.login(self._config.username, self._config.password)
            except imaplib.IMAP4.abort:
                try:
                    imap_client.shutdown()
                except Exception:
                    pass
                raise
            except imaplib.IMAP4.error:
                try:
                    imap_client.shutdown()
                except Exception:
                    pass
                raise IMAPAuthenticationError("IMAP authentication failed") from None

        try:
            if self._config.username:
                imap_client._get_capabilities()
            # LIST, policy checks, ordinary reads and managed moves must agree
            # on the spelling of folder names. ENABLE must precede SELECT.
            if {"ENABLE", "UTF8=ACCEPT", "ANNOTATE-EXPERIMENT-1"}.issubset(
                imap_client.capabilities
            ):
                status, data = imap_client.enable("UTF8=ACCEPT")
                self._expect_ok(status, data, "enable UTF-8")
        except Exception:
            try:
                imap_client.shutdown()
            except Exception:
                pass
            raise

        return imap_client

    def _build_ssl_context(self) -> ssl.SSLContext:
        if self._config.verify_peer:
            return ssl.create_default_context()

        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context

    def _select_folder(
        self,
        server: imaplib.IMAP4 | imaplib.IMAP4_SSL,
        folder: str,
        *,
        readonly: bool,
    ) -> None:
        status, data = server.select(self._quote_mailbox(folder), readonly=readonly)
        if status.upper() == "NO":
            # Diagnose only a rejected selection, with an exact-name comparison.
            # LIST patterns may match other names; never expose those names.
            try:
                list_status, rows = server.list('""', self._quote_mailbox(folder))
                if list_status.upper() == "OK" and any(
                    mailbox.name == folder and not mailbox.selectable
                    for mailbox in parse_list_mailboxes(rows)
                ):
                    raise IMAPOperationError(
                        "IMAP folder is a nonselectable container",
                        code="upstream_rejected",
                        domain_code="folder_not_selectable",
                        details={"stage": "select_folder", "imap_status": "NO"},
                        transient="no",
                        replay="safe",
                    )
            except IMAPOperationError:
                raise
            except (imaplib.IMAP4.error, OSError, ValueError, AttributeError):
                pass  # Keep the original SELECT rejection if diagnosis fails.
        self._expect_ok(status, data, "select folder")

    def _latest_uids(
        self,
        server: imaplib.IMAP4 | imaplib.IMAP4_SSL,
        limit: int,
        *criteria: str | bytes,
        offset: int = 0,
    ) -> SearchWindow:
        if partial_search_available(server):
            try:
                return latest_search_uids(
                    server, criteria, limit, self._expect_ok, offset=offset
                )
            except ValueError as exc:
                raise IMAPOperationError(
                    "Invalid IMAP partial search response",
                    details={"stage": "search_messages"},
                ) from exc
        if offset:
            raise OperationError(
                "upstream_rejected",
                "The upstream IMAP server does not support result-window pagination.",
                plugin="imap",
                domain_code="pagination_not_supported",
                details={
                    "required_capabilities": ["ESEARCH", "SEARCHRES", "CONTEXT=SEARCH"]
                },
                transient="no",
                replay="safe",
            )
        uids = self._search_uids(server, *criteria)
        return SearchWindow(list(reversed(uids))[:limit], len(uids))

    def _search_uids(
        self,
        server: imaplib.IMAP4 | imaplib.IMAP4_SSL,
        *criteria: str | bytes,
        require_response: bool = False,
    ) -> list[str]:
        data = search_command(server, (None, *criteria), self._expect_ok)
        if data == [None] or not data:
            if require_response:
                raise unavailable("Missing quarantine SEARCH response.", "quarantine")
            return []
        if len(data) != 1 or not isinstance(data[0], bytes):
            raise IMAPOperationError(
                "Invalid IMAP SEARCH response", details={"stage": "search_messages"}
            )
        raw_uids = data[0].split()
        if any(
            not re.fullmatch(rb"[1-9][0-9]{0,9}", uid) or int(uid) > 4294967295
            for uid in raw_uids
        ):
            raise IMAPOperationError(
                "Invalid IMAP SEARCH UID", details={"stage": "search_messages"}
            )
        uids = [uid.decode("ascii") for uid in raw_uids]
        if len(set(uids)) != len(uids):
            raise IMAPOperationError(
                "Duplicate IMAP SEARCH UID", details={"stage": "search_messages"}
            )
        return sorted(uids, key=int)

    def _fetch_summaries(
        self,
        server: imaplib.IMAP4 | imaplib.IMAP4_SSL,
        uids: Sequence[str],
    ) -> list[FetchedIMAPMessage]:
        if not uids:
            return []
        for uid in uids:
            self._validate_uid(uid)
        with metadata_literal_guard(server):
            status, data = server.uid(
                "FETCH", ",".join(uids), "(ENVELOPE FLAGS BODYSTRUCTURE)"
            )
        self._expect_ok(status, data, "fetch message metadata")
        try:
            metadata = fetch_attributes_by_uid(
                data, uids, required_attribute=b"BODYSTRUCTURE"
            )
            previews = [self._summary_metadata(uid, metadata[uid]) for uid in uids]
        except (ValueError, TypeError, OverflowError) as exc:
            raise IMAPOperationError(
                "Invalid IMAP message metadata",
                details={"stage": "fetch_message_metadata"},
            ) from exc

        # One request per section/budget group, with at most plain + HTML rounds.
        while True:
            groups: dict[tuple[str, int], list[tuple[_SummaryPreview, BodyPart]]] = {}
            for preview in previews:
                if (
                    not preview.message.snippet
                    and preview.remaining
                    and preview.candidates
                ):
                    part = preview.candidates.pop(0)
                    groups.setdefault((part.section, preview.remaining), []).append(
                        (preview, part)
                    )
            if not groups:
                break
            for (section, maximum), group in groups.items():
                group_uids = [preview.message.uid for preview, _ in group]
                with message_literal_guard(server, maximum, count=len(group)):
                    try:
                        status, data = server.uid(
                            "FETCH",
                            ",".join(group_uids),
                            f"(BODY.PEEK[{section}]<0.{maximum}>)",
                        )
                    except OperationError as exc:
                        if (
                            exc.plugin == "imap"
                            and exc.domain_code == "message_too_large"
                        ):
                            raise IMAPOperationError(
                                "IMAP preview exceeded the requested byte budget",
                                details={"stage": "fetch_message_preview"},
                            ) from None
                        raise
                self._expect_ok(status, data, "fetch message preview")
                try:
                    body_attribute = f"BODY[{section}]<0>".encode()
                    bodies = fetch_attributes_by_uid(
                        data, group_uids, required_attribute=body_attribute
                    )
                    for preview, part in group:
                        content = bodies[preview.message.uid].get(body_attribute)
                        if not isinstance(content, bytes) or len(content) > maximum:
                            raise ValueError("Invalid bounded preview")
                        preview.remaining -= len(content)
                        preview.message = replace(
                            preview.message, snippet=self._decode_preview(part, content)
                        )
                except (ValueError, binascii.Error) as exc:
                    raise IMAPOperationError(
                        "Invalid IMAP preview response",
                        details={"stage": "fetch_message_preview"},
                    ) from exc
        return [preview.message for preview in previews]

    def _summary_metadata(
        self, uid: str, attributes: dict[bytes, Value]
    ) -> _SummaryPreview:
        message = envelope_message(attributes.get(b"ENVELOPE"))
        parts = list(body_parts(attributes.get(b"BODYSTRUCTURE")))
        flags = attributes.get(b"FLAGS")
        if not isinstance(flags, list):
            raise ValueError("Missing message flags")
        decoded_flags = [text(flag) for flag in flags]
        attachments = []
        for index, part in enumerate(parts, start=1):
            headers = part.headers
            disposition = headers.get_content_disposition()
            deleted = self._attachment_is_deleted(headers)
            if (
                disposition in {"attachment", "inline"}
                or headers.get_filename() is not None
                or headers.get("Content-ID") is not None
                or deleted
            ):
                attachments.append(
                    IMAPAttachment(
                        id=f"part-{index}",
                        filename=headers.get_filename(),
                        content_type=headers.get_content_type(),
                        size=part.encoded_size,
                        disposition=disposition,
                        content_id=headers.get("Content-ID"),
                        inline=disposition == "inline",
                        deleted=deleted,
                    )
                )
        # Prefer the first plain-text body, then HTML only if that yields no
        # snippet. Neither attachment leaves nor their nested bodies qualify.
        candidates = []
        for content_type in ("text/plain", "text/html"):
            candidate = next(
                (
                    part
                    for part in parts
                    if not part.within_attachment
                    and part.headers.get_content_type() == content_type
                ),
                None,
            )
            if candidate is not None:
                candidates.append(candidate)
        result = FetchedIMAPMessage(
            uid=uid,
            subject=message.get("Subject", ""),
            from_addr=self._first_address(message, "From"),
            to=self._addresses(message, "To"),
            cc=self._addresses(message, "Cc"),
            date=message.get("Date", ""),
            flags=decoded_flags,
            rfc822_message_id=message.get("Message-ID"),
            text_body=None,
            html_body=None,
            snippet="",
            attachments=attachments,
        )
        return _SummaryPreview(
            result, candidates, self._config.limits.max_preview_bytes
        )

    def _decode_preview(self, part: BodyPart, content: bytes) -> str:
        if part.encoding.upper() == "BASE64":
            # Decode only complete transfer-encoding groups from the bounded prefix.
            encoded = b"".join(content.split())
            content = base64.b64decode(encoded[: len(encoded) // 4 * 4])
        elif part.encoding.upper() == "QUOTED-PRINTABLE":
            content = quopri.decodestring(content)
        charset = part.headers.get_content_charset() or "utf-8"
        try:
            preview = content.decode(charset, errors="replace")
        except LookupError:
            preview = content.decode("utf-8", errors="replace")
        return self._snippet_from_body(preview)

    def _fetch_message(
        self,
        server: imaplib.IMAP4 | imaplib.IMAP4_SSL,
        uid: str,
    ) -> FetchedIMAPMessage:
        flags = self._fetch_flags(server, uid)
        message_bytes = self._fetch_message_bytes(server, uid)
        email_message = BytesParser(policy=policy.default).parsebytes(message_bytes)
        text_body, html_body = self._extract_bodies(email_message)
        attachments = self._extract_attachments(email_message)
        snippet = self._snippet_from_body(text_body or html_body or "")
        return FetchedIMAPMessage(
            uid=uid,
            subject=email_message.get("Subject", ""),
            from_addr=self._first_address(email_message, "From"),
            to=self._addresses(email_message, "To"),
            cc=self._addresses(email_message, "Cc"),
            date=email_message.get("Date", ""),
            flags=flags,
            rfc822_message_id=email_message.get("Message-ID"),
            text_body=text_body,
            html_body=html_body,
            snippet=snippet,
            attachments=attachments,
        )

    def _fetch_flags(
        self,
        server: imaplib.IMAP4 | imaplib.IMAP4_SSL,
        uid: str,
    ) -> list[str]:
        self._validate_uid(uid)
        status, data = server.uid("FETCH", uid, "(FLAGS)")
        self._expect_ok(status, data, "fetch message flags")
        flags: list[str] = []
        for item in data:
            raw = self._raw_fetch_item(item)
            if raw is None:
                continue
            match = re.search(rb"FLAGS \((.*?)\)", raw)
            if match is None:
                continue
            flags.extend(
                flag.decode("utf-8", errors="replace")
                for flag in match.group(1).split()
            )
        return flags

    def _fetch_numeric_attributes(self, raw: bytes, name: bytes) -> list[int]:
        # Only outer FETCH attributes are numbers: flag atoms and strings can
        # contain the same words. Protocol attribute names are case-insensitive.
        tokens = re.findall(rb'"(?:[^"\\]|\\.)*"|[()]|[^ ()]+', raw)
        depth = 0
        values: list[int] = []
        for index, token in enumerate(tokens):
            if token == b"(":
                depth += 1
            elif token == b")":
                depth -= 1
            elif depth == 1 and token.upper() == name:
                if index + 1 == len(tokens) or not tokens[index + 1].isdigit():
                    raise IMAPOperationError(
                        "IMAP returned an invalid numeric FETCH attribute"
                    )
                try:
                    values.append(int(tokens[index + 1]))
                except ValueError:
                    raise IMAPOperationError(
                        "IMAP returned an invalid numeric FETCH attribute"
                    ) from None
        return values

    def _fetch_message_bytes(
        self,
        server: imaplib.IMAP4 | imaplib.IMAP4_SSL,
        uid: str,
    ) -> bytes:
        self._validate_uid(uid)
        wanted_uid = uid.lstrip("0") or "0"
        maximum = self._config.limits.max_message_bytes
        status, data = server.uid("FETCH", uid, "(RFC822.SIZE)")
        self._expect_ok(status, data, "fetch message size")
        sizes = []
        requested_response = False
        for item in data:
            raw = self._raw_fetch_item(item)
            if raw is None:
                continue
            # Ignore unsolicited size responses for another UID.
            response_uids = [
                str(value) for value in self._fetch_numeric_attributes(raw, b"UID")
            ]
            if not response_uids:
                if self._fetch_numeric_attributes(raw, b"RFC822.SIZE"):
                    raise IMAPOperationError("IMAP fetch returned an ambiguous UID")
                # Independent unsolicited flag updates need not include a UID.
                continue
            if wanted_uid in response_uids and response_uids != [wanted_uid]:
                raise IMAPOperationError("IMAP fetch returned an ambiguous UID")
            if response_uids != [wanted_uid]:
                continue
            requested_response = True
            sizes.extend(self._fetch_numeric_attributes(raw, b"RFC822.SIZE"))
        if not requested_response:
            raise IMAPOperationError(
                "Requested message no longer exists",
                code="not_found",
                domain_code="message_not_found",
                transient="no",
                replay="safe",
            )
        if len(sizes) != 1:
            raise IMAPOperationError(
                f"IMAP fetch for UID {uid} did not return one valid RFC822.SIZE"
            )
        # Size metadata may be an estimate, including an overestimate. The
        # literal guard enforces the cap before allocation of the actual body.
        # PEEK leaves flags unchanged; a bounded request also limits a message
        # that grows between the size check and content retrieval.
        with message_literal_guard(server):
            try:
                status, data = server.uid(
                    "FETCH", uid, f"(BODY.PEEK[]<0.{maximum + 1}>)"
                )
            except OperationError as exc:
                if exc.plugin == "imap" and exc.domain_code == "message_too_large":
                    # This read-only PEEK cannot mutate the mailbox. A transport
                    # guard outside this read does not know the enclosing outcome.
                    exc.replay = "safe"
                raise
        self._expect_ok(status, data, "fetch message body")
        try:
            attributes = fetch_attributes(
                data, uid, required_attribute=(b"BODY[]", b"BODY[]<0>")
            )
            bodies = [
                attributes[name]
                for name in (b"BODY[]", b"BODY[]<0>")
                if name in attributes
            ]
            if len(bodies) != 1 or not isinstance(bodies[0], bytes):
                raise ValueError("Missing or ambiguous full-message body")
        except (ValueError, TypeError, OverflowError) as exc:
            try:
                server.shutdown()
            except Exception:
                pass
            raise IMAPOperationError(
                f"IMAP fetch for UID {uid} did not return RFC822 data unambiguously"
            ) from exc
        # RFC822.SIZE may be an estimate; enforce the returned octets.
        body = bodies[0]
        check_message_size(len(body), maximum)
        return body

    def _copy_then_delete(
        self,
        server: imaplib.IMAP4 | imaplib.IMAP4_SSL,
        uid: str,
        destination_folder: str,
    ) -> None:
        status, data = _command_with_bad_status(
            "UID",
            server.uid,
            "COPY",
            uid,
            self._quote_mailbox(destination_folder),
        )
        self._expect_ok(status, data, "copy message")
        steps: dict[str, object] = {
            "copy": "succeeded",
            "mark_deleted": "unknown",
            "expunge": "not_attempted",
        }
        try:
            self._mark_deleted(server, uid)
            steps["mark_deleted"] = "succeeded"
            steps["expunge"] = "unknown"
            self._expunge_uid(server, uid, "expunge moved message")
        except (OperationError, imaplib.IMAP4.error, OSError):
            raise OperationError(
                "partial_failure",
                "IMAP copied the message but could not complete the move.",
                plugin="imap",
                domain_code="move_cleanup_failed",
                details={"steps": steps},
                replay="unsafe",
            ) from None

    def _mark_deleted(
        self,
        server: imaplib.IMAP4 | imaplib.IMAP4_SSL,
        uid: str,
    ) -> None:
        status, data = server.uid(
            "STORE",
            uid,
            "+FLAGS.SILENT",
            self._format_flag_list([IMAPSystemFlag.DELETED.value]),
        )
        self._expect_ok(status, data, "mark message deleted")

    def _expunge_uid(
        self,
        server: imaplib.IMAP4 | imaplib.IMAP4_SSL,
        uid: str,
        action: str,
    ) -> None:
        status, data = server.uid("EXPUNGE", uid)
        self._expect_ok(status, data, action)

    def _expect_ok(self, status: str, data: list[Any], action: str) -> None:
        if status.upper() != "OK":
            # All action names are internal constants; upstream text is private.
            details: dict[str, object] = {"stage": action.replace(" ", "_")}
            if status.upper() in {"NO", "BAD"}:
                details["imap_status"] = status.upper()
            allowlisted = {
                b"BADCHARSET",
                b"NONEXISTENT",
                b"NOPERM",
                b"CANNOT",
                b"UNAVAILABLE",
                b"SERVERBUG",
                b"CLIENTBUG",
                b"LIMIT",
            }
            for item in data:
                if isinstance(item, bytes):
                    match = re.match(rb"\[([A-Za-z]+)(?:[ \]])", item)
                    if match and match[1].upper() in allowlisted:
                        details["imap_response_code"] = match[1].upper().decode("ascii")
                        break
            rejected = status.upper() in {"NO", "BAD"}
            raise IMAPOperationError(
                f"IMAP failed to {action}: {status}",
                code="upstream_rejected" if rejected else "upstream_protocol_error",
                domain_code=(
                    "unsupported_charset"
                    if details.get("imap_response_code") == "BADCHARSET"
                    else "command_rejected" if rejected else "invalid_response"
                ),
                details=details,
            )

    def _format_flag_list(self, flags: Sequence[str]) -> str:
        for flag in flags:
            if resolve_system_flag(flag) is None:
                try:
                    validate_user_flag_name(flag)
                except ValueError:
                    raise PluginValidationError(
                        "imap", "IMAP flag must be a system flag or a valid user atom"
                    ) from None
        return "(" + " ".join(flags) + ")"

    def _validate_uid(self, uid: str) -> None:
        if not uid.isascii() or not uid.isdigit():
            raise PluginValidationError("imap", "IMAP message_id must be an IMAP UID")

    def _move_status_supports_fallback(self, status: str, data: list[Any]) -> bool:
        normalized_status = status.upper()
        if normalized_status not in {"BAD", "NO"}:
            return False

        response_text = " ".join(
            (
                item.decode("utf-8", errors="replace")
                if isinstance(item, bytes)
                else str(item)
            )
            for item in data
        ).lower()
        return any(
            marker in response_text
            for marker in (
                "move unsupported",
                "move unavailable",
                "move not supported",
                "unknown command",
                "unrecognized command",
            )
        )

    def _raw_fetch_item(self, item: object) -> bytes | None:
        if isinstance(item, bytes):
            return item
        if isinstance(item, tuple) and item and isinstance(item[0], bytes):
            return item[0]
        return None

    def _quote_mailbox(self, folder: str) -> str:
        return quote_imap_string(folder, argument="folder")

    def _addresses(self, message: EmailMessage, header_name: str) -> list[str]:
        values = message.get_all(header_name, [])
        return [
            formataddr((display_name, address)) if display_name else address
            for display_name, address in getaddresses(values)
            if address
        ]

    def _first_address(self, message: EmailMessage, header_name: str) -> str:
        addresses = self._addresses(message, header_name)
        if not addresses:
            return ""
        return addresses[0]

    def _extract_bodies(self, message: EmailMessage) -> tuple[str | None, str | None]:
        text_body: str | None = None
        html_body: str | None = None

        if message.is_multipart():
            for part in message.walk():
                email_part = part
                if email_part.is_multipart():
                    continue
                if email_part.get_content_disposition() == "attachment":
                    continue
                if self._attachment_is_deleted(email_part):
                    continue
                content_type = email_part.get_content_type()
                if content_type == "text/plain" and text_body is None:
                    text_body = self._part_content(email_part)
                elif content_type == "text/html" and html_body is None:
                    html_body = self._part_content(email_part)
            return text_body, html_body

        if self._attachment_is_deleted(message):
            return None, None
        content_type = message.get_content_type()
        if content_type == "text/html":
            return None, self._part_content(message)
        return self._part_content(message), None

    def _part_content(self, part: EmailMessage) -> str:
        content = part.get_content()
        if isinstance(content, str):
            return content
        if isinstance(content, bytes):
            return content.decode(
                part.get_content_charset() or "utf-8", errors="replace"
            )
        return str(content)

    def _extract_attachments(self, message: EmailMessage) -> list[IMAPAttachment]:
        attachments: list[IMAPAttachment] = []
        for index, part in enumerate(self._iter_leaf_parts(message), start=1):
            attachment = self._attachment_metadata(part, index)
            if attachment is None:
                continue
            attachments.append(attachment)
        return attachments

    def _extract_attachment_content(
        self,
        message: EmailMessage,
        *,
        attachment_id: str,
    ) -> IMAPAttachmentContent:
        for index, part in enumerate(self._iter_leaf_parts(message), start=1):
            attachment = self._attachment_metadata(part, index)
            if attachment is None or attachment.id != attachment_id:
                continue
            if attachment.deleted:
                raise IMAPOperationError(
                    "attachment content was deleted",
                    code="not_found",
                    domain_code="attachment_deleted",
                    transient="no",
                    replay="safe",
                    message=(
                        "This attachment was deleted from the stored message. "
                        "Its original content is unavailable."
                    ),
                )
            content = self._part_payload_bytes(part)
            return IMAPAttachmentContent(
                attachment=attachment,
                content=content,
            )
        raise IMAPOperationError(
            f"attachment not found: {attachment_id}",
            code="not_found",
            domain_code="attachment_not_found",
            transient="no",
            replay="safe",
            message=(
                "The requested attachment was not found in this message. "
                "Use an attachment ID returned by imap:get_message for the same "
                "account, folder, and message."
            ),
        )

    def _attachment_is_deleted(self, part: EmailMessage) -> bool:
        altered = str(part.get("X-Mozilla-Altered", ""))
        return (
            part.get_content_type() == "text/x-moz-deleted"
            or altered.partition(";")[0].strip().casefold() == "attachmentdeleted"
        )

    def _attachment_metadata(
        self,
        part: EmailMessage,
        index: int,
    ) -> IMAPAttachment | None:
        disposition = part.get_content_disposition()
        filename = part.get_filename()
        content_id = part.get("Content-ID")
        deleted = self._attachment_is_deleted(part)
        if (
            disposition not in {"attachment", "inline"}
            and filename is None
            and content_id is None
            and not deleted
        ):
            return None
        return IMAPAttachment(
            id=f"part-{index}",
            filename=filename,
            content_type=part.get_content_type(),
            size=len(self._part_payload_bytes(part)),
            disposition=disposition,
            content_id=content_id,
            inline=disposition == "inline",
            deleted=deleted,
        )

    def _iter_leaf_parts(self, message: EmailMessage) -> list[EmailMessage]:
        if message.is_multipart():
            return [
                part
                for part in message.walk()
                if isinstance(part, EmailMessage) and not part.is_multipart()
            ]
        return [message]

    def _part_payload_size(self, part: EmailMessage) -> int:
        return len(self._part_payload_bytes(part))

    def _part_payload_bytes(self, part: EmailMessage) -> bytes:
        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes):
            return payload
        content = part.get_content()
        if isinstance(content, str):
            return content.encode(part.get_content_charset() or "utf-8")
        if isinstance(content, bytes):
            return content
        return b""

    def _snippet_from_body(self, body: str) -> str:
        compact = " ".join(body.split())
        return compact[:240]


class IMAPSession:
    def __init__(self, server: imaplib.IMAP4 | imaplib.IMAP4_SSL) -> None:
        self._server = server

    def __enter__(self) -> imaplib.IMAP4 | imaplib.IMAP4_SSL:
        return self._server

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> None:
        try:
            self._server.logout()
        except OSError:
            return
        except Exception:
            if exc is None:
                raise

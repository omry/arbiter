"""Compose outgoing mail without contacting a transport or consuming a retry key."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import policy
from email.errors import HeaderParseError
from email.headerregistry import AddressHeader
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, formataddr, make_msgid
import hashlib
from html import escape
from html.parser import HTMLParser
import json
import re
from typing import Protocol, cast

from arbiter_server.errors import PluginValidationError

from .config import SMTPConfig
from .inputs import EmailInput, ReplyInput


class Mailbox(Protocol):
    def read_reply_source(
        self, account: str, folder: str, message_id: str
    ) -> tuple[bytes, str]: ...
    def check_operation(
        self, operation: str, arguments: Mapping[str, object]
    ) -> dict[str, object]: ...
    def mark_answered(
        self, account: str, folder: str, message_id: str, uid_validity: str
    ) -> None: ...
    def draft_destination(self, account: str) -> str: ...
    def save_composed_draft(self, account: str, message: str) -> dict[str, object]: ...


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def mailbox_address(value: str) -> str:
    """Compare one envelope mailbox, independent of its display name."""
    try:
        header = cast(AddressHeader, policy.default.header_factory("To", value))
        if not getattr(header, "defects", ()) and len(header.addresses) == 1:
            address = header.addresses[0]
            if (
                address.username
                and address.domain
                and address.addr_spec.isascii()
                and not any(char in value for char in "\r\n\x00")
            ):
                return address.addr_spec
    except (ValueError, IndexError, HeaderParseError):
        pass
    raise PluginValidationError(
        "smtp",
        "Expected one valid ASCII mailbox per recipient",
        domain_code="invalid_recipient",
    )


@dataclass(frozen=True)
class _ThreadHeader:
    """Fold only between validated IDs. Older Python encodes long IDs as words."""

    name: str
    ids: list[str]

    def fold(self, *, policy: policy.EmailPolicy) -> str:
        # Each ID is at most 980 ASCII bytes, leaving room for the field name.
        value = (policy.linesep + " ").join(self.ids)
        return f"{self.name}: {value}{policy.linesep}"


@dataclass(frozen=True)
class Composed:
    account: str
    sender: str
    to: list[str]
    cc: list[str]
    bcc: list[str]
    subject: str
    text_body: str | None
    html_body: str | None
    source: dict[str, str] | None = None
    references: list[str] = field(default_factory=list)
    recipients: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def envelope(self) -> list[str]:
        return self.to + self.cc + self.bcc

    @property
    def policy_recipients(self) -> list[str]:
        return [mailbox_address(a) for a in self.envelope]

    def render(self, domain: str, *, draft: bool = False) -> EmailMessage:
        message = EmailMessage()
        message["From"] = self.sender
        message["To"] = ", ".join(self.to)
        if self.cc:
            message["Cc"] = ", ".join(self.cc)
        if draft and self.bcc:
            message["Bcc"] = ", ".join(self.bcc)
        message["Subject"] = self.subject
        if self.source:
            message["In-Reply-To"] = _ThreadHeader(
                "In-Reply-To", [self.source["rfc_message_id"]]
            )
            message["References"] = _ThreadHeader("References", self.references)
        if not draft:
            message["Date"] = format_datetime(datetime.now(timezone.utc))
            message["Message-ID"] = make_msgid(domain=domain)
        if self.text_body:
            message.set_content(self.text_body)
            if self.html_body:
                message.add_alternative(self.html_body, subtype="html")
        else:
            message.set_content(self.html_body or "", subtype="html")
        return message


_PREFIX = re.compile(r"^(?:(?:re|fw|fwd|aw|wg)\s*(?:\[\d+\])?\s*:\s*)+", re.I)
_ATOM = r"[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+"
_DOT = rf"{_ATOM}(?:\.{_ATOM})*"
_ID = re.compile(rf"<{_DOT}@{_DOT}>")


def _thread(message: EmailMessage, warnings: list[str]) -> tuple[str, list[str]]:
    headers = list(message.raw_items())

    def values(name: str) -> list[str]:
        return [
            re.sub(r"\r?\n[ \t]+", " ", value).strip()
            for key, value in headers
            if key.lower() == name
        ]

    def valid_id(value: str) -> bool:
        return len(value) <= 980 and _ID.fullmatch(value) is not None

    ids = values("message-id")
    if len(ids) != 1 or not valid_id(ids[0]):
        raise PluginValidationError(
            "smtp",
            "Expected a single valid Message-ID",
            domain_code="invalid_reply_message_id",
        )
    parent = ids[0]
    history = values("references")
    fallback = not history
    if fallback:
        history = values("in-reply-to")
    entries = history[0].split() if history else []
    # A token inside a comment or quoted string can look like a complete ID.
    if (
        len(history) > 1
        or (fallback and len(entries) > 1)
        or (history and any(char in history[0] for char in '()"'))
    ):
        warnings.append("Ignored invalid or ambiguous thread history.")
        return parent, [parent]

    # Unfolding can leave whitespace inside a damaged ID. Never join fragments.
    refs = [entry for entry in entries if valid_id(entry)]
    if len(refs) != len(entries):
        warnings.append(
            "Skipped invalid entries in References. The direct reply is intact."
            if refs
            else "Ignored invalid or ambiguous thread history."
        )
    return parent, list(dict.fromkeys(ref for ref in refs if ref != parent)) + [parent]


def _addresses(message: EmailMessage, name: str) -> list[str]:
    fields = message.get_all(name, [])
    if not fields:
        return []
    header = cast(AddressHeader, fields[0])
    if len(fields) != 1 or getattr(header, "defects", ()):
        raise PluginValidationError(
            "smtp",
            f"Ambiguous or invalid {name}",
            domain_code="invalid_reply_recipient",
        )
    return [a.addr_spec for a in header.addresses]


class _HTMLText(HTMLParser):
    """Quote text only, so original markup, tracking URLs and scripts stay out."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("head", "script", "style"):
            self.hidden += 1
        if tag in ("p", "br", "div", "li", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("head", "script", "style"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def _quotation(original: EmailMessage) -> str:
    part = original.get_body(preferencelist=("plain", "html"))
    if part is None or part.get_filename():
        raise PluginValidationError(
            "smtp", "No quotable body. Use quote=false.", domain_code="no_quotable_body"
        )
    content = str(part.get_content())
    if part.get_content_subtype() == "html":
        parser = _HTMLText()
        parser.feed(content)
        parser.close()
        content = "".join(parser.parts)
    return content.strip()


def compose(
    config: SMTPConfig,
    request: EmailInput | ReplyInput,
    imap: Mailbox | None,
) -> Composed:
    if not request.text_body and not request.html_body:
        raise PluginValidationError(
            "smtp", "send_email requires text_body or html_body"
        )
    sender = formataddr((config.from_name, config.from_email))
    if isinstance(request, EmailInput):
        return Composed(
            request.account,
            sender,
            request.to,
            request.cc or [],
            request.bcc or [],
            request.subject,
            request.text_body,
            request.html_body,
        )
    if imap is None or not hasattr(imap, "read_reply_source"):
        raise PluginValidationError(
            "smtp",
            "Reply requires a matching IMAP account",
            domain_code="reply_source_unavailable",
        )
    raw, validity = imap.read_reply_source(
        request.account, request.folder, request.message_id
    )
    try:
        original = BytesParser(policy=policy.default).parsebytes(raw)
        return _reply(
            config, sender, request, original, validity, hashlib.sha256(raw).hexdigest()
        )
    except PluginValidationError:
        raise
    except (
        ValueError,
        IndexError,
        LookupError,
        RecursionError,
        TypeError,
        HeaderParseError,
    ) as exc:
        raise PluginValidationError(
            "smtp", "Invalid source message", domain_code="invalid_reply_source"
        ) from exc


def _reply(
    config: SMTPConfig,
    sender: str,
    request: ReplyInput,
    original: EmailMessage,
    validity: str,
    fingerprint: str,
) -> Composed:
    warnings: list[str] = []
    parent, references = _thread(original, warnings)
    source = {
        "account": request.account,
        "folder": request.folder,
        "message_id": request.message_id.strip(),
        "uid_validity": validity,
        "rfc_message_id": parent,
        "sha256": fingerprint,
    }
    authors = _addresses(original, "From")
    if len(authors) != 1:
        raise PluginValidationError(
            "smtp", "Expected a single author", domain_code="invalid_reply_recipient"
        )
    mailbox_address(authors[0])
    own = {mailbox_address(a).lower() for a in (config.from_email, *config.aliases)}
    self_authored = authors[0].lower() in own
    redirected = _addresses(original, "Reply-To") if not self_authored else []
    if redirected and [a.lower() for a in redirected] != [authors[0].lower()]:
        warnings.append("Reply-To differs from From (" + authors[0] + ").")
    if "List-Id" in original or "List-Post" in original:
        warnings.append("The original message appears to be from a mailing list.")

    removed = {mailbox_address(a).lower() for a in request.remove}
    roles: dict[str, list[str]] = {"to": [], "cc": [], "bcc": []}
    recipients: list[dict[str, str]] = []
    seen: set[str] = set()

    def include(
        role: str, addresses: list[str], reason: str, *, explicit: bool = False
    ) -> None:
        for value in addresses:
            address = mailbox_address(value)
            key = address.lower()
            if key in seen or (not explicit and (key in own or key in removed)):
                continue
            roles[role].append(address)
            recipients.append({"role": role, "address": address, "reason": reason})
            seen.add(key)

    if not self_authored:
        include("to", redirected or authors, "Reply-To" if redirected else "From")
    if request.reply_all or self_authored:
        include("to", _addresses(original, "To"), "To")
    if request.reply_all:
        include("cc", _addresses(original, "Cc"), "Cc")
    for role, additions in (
        ("to", request.add_to),
        ("cc", request.add_cc),
        ("bcc", request.add_bcc),
    ):
        include(role, additions, "added", explicit=True)
    if request.quote and any(item["reason"] == "added" for item in recipients):
        warnings.append("Explicitly added recipients will see quoted history.")
    subject = "Re: " + _PREFIX.sub("", str(original.get("Subject", "")).strip())
    text_body, html_body = request.text_body, request.html_body
    if request.quote:
        content = _quotation(original)
        date = " ".join(str(original.get("Date", "")).split())
        attribution = (f"On {date}, " if date else "") + f"{authors[0]} wrote:"
        if text_body:
            text_body += (
                "\n\n"
                + attribution
                + "\n"
                + "\n".join("> " + line for line in content.splitlines())
            )
        if html_body:
            html_body += f"<p>{escape(attribution)}</p><blockquote><pre>{escape(content)}</pre></blockquote>"
    return Composed(
        request.account,
        sender,
        roles["to"],
        roles["cc"],
        roles["bcc"],
        subject,
        text_body,
        html_body,
        source,
        references,
        recipients,
        warnings,
    )

"""Parse mailbox names, hierarchy metadata and message counts."""

from __future__ import annotations

from dataclasses import dataclass
import re
from collections.abc import Sequence
from typing import Any


@dataclass(frozen=True)
class IMAPMailbox:
    name: str
    delimiter: str | None
    flags: tuple[str, ...] = ()

    @property
    def special_use(self) -> bool:
        return any(
            flag.lower()
            in {
                r"\all",
                r"\flagged",
                r"\important",
                r"\trash",
                r"\junk",
                r"\drafts",
                r"\sent",
                r"\archive",
            }
            for flag in self.flags
        )

    @property
    def selectable(self) -> bool:
        return not any(
            flag.lower() in {r"\noselect", r"\nonexistent"} for flag in self.flags
        )


def parse_list_mailboxes(
    data: Sequence[Any], *, allow_empty_root: bool = False
) -> list[IMAPMailbox]:
    """Parse ordinary LIST grammar, including imaplib's split mailbox literals.

    A literal is opaque: it cannot supply flags, delimiters or response framing.
    The transport already enforces response/literal byte limits.
    """
    mailboxes: list[IMAPMailbox] = []
    trailing_literal = False
    for item in data:
        if trailing_literal:
            if item != b"":
                raise ValueError("Invalid LIST literal suffix")
            trailing_literal = False
            continue
        if item is None:
            if len(data) != 1:
                raise ValueError("Invalid empty LIST response")
            continue
        literal = None
        if isinstance(item, tuple) and len(item) == 2:
            raw, literal = item
            if not isinstance(literal, bytes):
                raise ValueError("Invalid LIST literal")
        else:
            raw = item
        if not isinstance(raw, bytes):
            raise ValueError("Invalid LIST response")
        flags_match = re.match(rb"\(([^()]*)\) ", raw)
        if flags_match is None:
            raise ValueError("Invalid LIST flags")
        flags = flags_match[1].decode("ascii").split()
        if any(not re.fullmatch(r"[^\x00-\x20\x7f(){\"%*]+", flag) for flag in flags):
            raise ValueError("Invalid LIST flag")
        position = flags_match.end()
        delimiter, position = _string(raw, position, allow_nil=True)
        if delimiter is not None and (
            len(delimiter) != 1 or ord(delimiter) < 32 or ord(delimiter) == 127
        ):
            raise ValueError("Invalid LIST delimiter")
        if raw[position : position + 1] != b" ":
            raise ValueError("Missing LIST mailbox")
        position += 1
        if literal is not None:
            marker = re.fullmatch(rb"\{([0-9]+)\}", raw[position:])
            if marker is None or marker[1].lstrip(b"0") != (
                str(len(literal)).encode() if literal else b""
            ):
                raise ValueError("Invalid LIST literal framing")
            name = literal.decode("utf-8")
            trailing_literal = True
        else:
            name, position = _string(raw, position, allow_nil=False)
            if position != len(raw):
                raise ValueError("Invalid LIST mailbox suffix")
        if name is None or (not name and not allow_empty_root):
            raise ValueError("Invalid LIST mailbox name")
        if any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise ValueError("Invalid LIST mailbox control")
        mailboxes.append(IMAPMailbox(name, delimiter, tuple(flags)))
    if trailing_literal:
        raise ValueError("Missing LIST literal suffix")
    names = [mailbox.name for mailbox in mailboxes]
    if len(set(names)) != len(names):
        raise ValueError("Duplicate LIST mailbox")
    return sorted(mailboxes, key=lambda mailbox: mailbox.name)


def status_message_count(data: Sequence[Any], name: str) -> int:
    """Require exactly one STATUS response for the requested mailbox."""
    if len(data) == 1 and isinstance(data[0], bytes):
        mailbox, end = _string(data[0], 0, allow_nil=False)
        suffix = data[0][end:]
    elif len(data) == 2 and isinstance(data[0], tuple) and isinstance(data[1], bytes):
        # imaplib splits a literal mailbox name from the rest of the response.
        raw = name.encode("ascii")
        if data[0] != (b"{%d}" % len(raw), raw):
            raise ValueError("Unexpected STATUS literal")
        mailbox, suffix = name, data[1]
    else:
        raise ValueError("Invalid STATUS response")
    match = re.fullmatch(rb" \(MESSAGES ([0-9]{1,10})\)", suffix, re.IGNORECASE)
    if mailbox != name or match is None:
        raise ValueError("Unexpected STATUS response")
    return int(match[1])


def _string(raw: bytes, position: int, *, allow_nil: bool) -> tuple[str | None, int]:
    if raw[position : position + 1] == b'"':
        result = bytearray()
        position += 1
        while position < len(raw):
            char = raw[position]
            position += 1
            if char == ord('"'):
                return result.decode("utf-8"), position
            if char == ord("\\"):
                if position == len(raw) or raw[position] not in (ord('"'), ord("\\")):
                    raise ValueError("Invalid LIST quoted escape")
                char = raw[position]
                position += 1
            result.append(char)
        raise ValueError("Unclosed LIST quoted string")
    end = raw.find(b" ", position)
    if end < 0:
        end = len(raw)
    value = raw[position:end]
    if allow_nil:
        if value.upper() == b"NIL":
            return None, end
        raise ValueError("LIST delimiter must be quoted or NIL")
    if not value or not re.fullmatch(rb'[^\x00-\x20\x7f(){"\\]+', value):
        raise ValueError("Invalid LIST atom")
    return value.decode("utf-8"), end

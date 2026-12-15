"""Typed search inputs compiled to native IMAP criteria."""

from collections.abc import Mapping
from datetime import date
import re

from arbiter_server.errors import PluginValidationError

from .config import IMAPSystemFlag
from .wire import quote_imap_string, validate_imap_string


SEARCH_FIELDS = {
    "query": "TEXT",
    "gmail_query": "X-GM-RAW",
    "from_text": "FROM",
    "to_text": "TO",
    "cc_text": "CC",
    "subject": "SUBJECT",
    "body": "BODY",
    "since": "SINCE",
    "before": "BEFORE",
}
_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def _gmail_operators(prefixes: str, values: str) -> re.Pattern[str]:
    return re.compile(
        rf"(?<!\w)(?:{prefixes})\s*:\s*(?:[\"(]\s*)?(?:{values})(?![\w-])",
        re.IGNORECASE,
    )


# Gmail operators that select messages by a system flag. A folder that hides a
# flag must not let search reveal it. Matching is deliberately broad: a false
# positive only costs a denial in a folder where that flag is hidden. Gmail has
# no search operators for \Answered or \Deleted.
_GMAIL_FLAG_OPERATORS = {
    IMAPSystemFlag.SEEN: _gmail_operators("is|in|label|l", r"unread|read|\^u"),
    IMAPSystemFlag.FLAGGED: (
        _gmail_operators("is|in|label|l", r"starred|flagged|\^t|\^ss_\w+")
    ),
    IMAPSystemFlag.DRAFT: _gmail_operators("is|in|label|l", r"drafts?|\^r"),
}
_GMAIL_STAR_OPERATOR = re.compile(
    r"(?<!\w)has\s*:\s*(?:[\"(]\s*)?[a-z]+-(?:star|bang|guillemet|check|info|question)"
    r"(?![\w-])",
    re.IGNORECASE,
)


def gmail_query_flags(query: str | None) -> frozenset[IMAPSystemFlag]:
    """Return the system flags a Gmail query can select messages by."""
    if not isinstance(query, str):
        return frozenset()
    flags = {
        flag for flag, pattern in _GMAIL_FLAG_OPERATORS.items() if pattern.search(query)
    }
    if _GMAIL_STAR_OPERATOR.search(query):
        flags.add(IMAPSystemFlag.FLAGGED)
    return frozenset(flags)


def search_flags(
    values: Mapping[str, str], *, seen: bool | None
) -> frozenset[IMAPSystemFlag]:
    """Return the system flags a normalized search selects messages by."""
    flags = gmail_query_flags(values.get("gmail_query"))
    return flags | {IMAPSystemFlag.SEEN} if seen is not None else flags


class SearchLiteral(bytes):
    """A string that must use IMAP literal framing rather than quoting."""


def normalize_search(
    values: Mapping[str, str | None], *, seen: bool | None = None
) -> dict[str, str]:
    if seen is not None and not isinstance(seen, bool):
        raise PluginValidationError("imap", "IMAP seen must be true or false")
    result: dict[str, str] = {}
    for name, value in values.items():
        if value is None:
            continue
        if name not in SEARCH_FIELDS or not isinstance(value, str):
            raise PluginValidationError("imap", "Invalid IMAP search filter")
        validate_imap_string(value, argument=name)
        try:
            encoded = value.encode("utf-8")
        except UnicodeEncodeError:
            raise PluginValidationError(
                "imap", "IMAP search values must be valid UTF-8"
            ) from None
        if name == "gmail_query" and len(encoded) > 4096:
            raise PluginValidationError(
                "imap", "IMAP gmail_query must not exceed 4096 UTF-8 bytes"
            )
        if not value.strip():
            raise PluginValidationError(
                "imap", f"search_messages requires a non-empty {name}"
            )
        if name in {"since", "before"}:
            try:
                if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
                    raise ValueError
                date.fromisoformat(value)
            except ValueError:
                raise PluginValidationError(
                    "imap", f"IMAP {name} must be a calendar date in YYYY-MM-DD format"
                ) from None
        result[name] = value.strip() if name == "query" else value
    if not result and seen is None:
        raise PluginValidationError(
            "imap", "search_messages requires a query or at least one filter"
        )
    if "since" in result and "before" in result and result["since"] >= result["before"]:
        raise PluginValidationError("imap", "IMAP since must be earlier than before")
    return result


def search_criteria(
    values: Mapping[str, str], *, utf8_enabled: bool, seen: bool | None = None
) -> tuple[str | bytes, ...]:
    criteria: list[str | bytes] = []
    if not utf8_enabled and any(not value.isascii() for value in values.values()):
        criteria.extend(("CHARSET", "UTF-8"))
    for name, value in values.items():
        criteria.append(SEARCH_FIELDS[name])
        if name in {"since", "before"}:
            day = date.fromisoformat(value)
            criteria.append(f"{day.day:02}-{_MONTHS[day.month - 1]}-{day.year:04}")
        elif not value.isascii() and not utf8_enabled:
            criteria.append(SearchLiteral(value.encode("utf-8")))
        else:
            criteria.append(
                quote_imap_string(value, argument=name).encode("utf-8")
                if utf8_enabled
                else quote_imap_string(value, argument=name)
            )
    if seen is not None:
        criteria.append("SEEN" if seen else "UNSEEN")
    return tuple(criteria)

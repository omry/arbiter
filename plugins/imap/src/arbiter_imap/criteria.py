"""Typed search inputs compiled to native IMAP criteria."""

from collections.abc import Mapping
from datetime import date
import re

from arbiter_server.errors import PluginValidationError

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


class SearchLiteral(bytes):
    """A string that must use IMAP literal framing rather than quoting."""


def normalize_search(values: Mapping[str, str | None]) -> dict[str, str]:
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
    if not result:
        raise PluginValidationError(
            "imap", "search_messages requires a query or at least one filter"
        )
    if "since" in result and "before" in result and result["since"] >= result["before"]:
        raise PluginValidationError("imap", "IMAP since must be earlier than before")
    return result


def search_criteria(
    values: Mapping[str, str], *, utf8_enabled: bool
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
    return tuple(criteria)

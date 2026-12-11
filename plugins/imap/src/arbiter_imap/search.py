"""Bound UID results with Dovecot's RFC 5267 partial-search extension."""

from __future__ import annotations

from dataclasses import dataclass
import imaplib
import re
from collections.abc import Callable
from typing import Any, cast


_PARTIAL_CAPABILITIES = {"ESEARCH", "SEARCHRES", "CONTEXT=SEARCH"}


@dataclass(frozen=True)
class SearchWindow:
    uids: list[str]
    count: int
    pagination_supported: bool = False


def partial_search_available(server: imaplib.IMAP4) -> bool:
    return _PARTIAL_CAPABILITIES.issubset(getattr(server, "capabilities", ()))


def latest_search_uids(
    server: imaplib.IMAP4,
    criteria: tuple[str | bytes, ...],
    limit: int,
    expect_ok: Callable[[str, Any, str], None],
    *,
    offset: int = 0,
) -> SearchWindow:
    """Count/save matches, then retrieve only the requested descending-UID window.

    RFC 5267 supports positive result offsets, including on Dovecot 2.3.
    SEARCHRES avoids repeating the text query and keeps the same saved result.
    """
    for attempt in range(2):
        # Expunges shrink SEARCHRES between commands. Recount that same saved
        # result once if the window is short, without repeating the text query.
        options = "(SAVE COUNT)" if attempt == 0 else "(COUNT)"
        search_criteria = criteria if attempt == 0 else ("UID", "$")
        count_result = _esearch(server, options, search_criteria, expect_ok)
        match = re.fullmatch(rb"COUNT ([0-9]{1,10})", count_result)
        if match is None:
            raise ValueError("Invalid ESEARCH count")
        count = int(match[1])
        if count > 4294967295:
            raise ValueError("Invalid ESEARCH count")
        end = count - offset
        if end <= 0:
            return SearchWindow([], count, pagination_supported=True)
        start = max(1, end - limit + 1)
        result_range = f"{start}:{end}"
        partial = _esearch(
            server, f"(COUNT PARTIAL {result_range})", ("UID", "$"), expect_ok
        )
        expected = min(limit, end)
        # Expunges can shift an older window without shortening it. Require
        # COUNT from this same upstream response to match the positional base.
        count_match = re.search(rb"(?:^| )COUNT ([0-9]{1,10})(?= |$)", partial)
        if count_match is None or int(count_match[1]) > 4294967295:
            raise ValueError("Invalid ESEARCH partial count")
        payload = (
            partial[: count_match.start()] + partial[count_match.end() :]
        ).strip()
        uids = _partial_uids(payload, result_range, expected)
        if int(count_match[1]) == count and len(uids) == expected:
            return SearchWindow(uids, count, pagination_supported=True)
    raise ValueError("IMAP search results changed repeatedly while fetching the window")


def _partial_uids(partial: bytes, result_range: str, maximum: int) -> list[str]:
    match = re.fullmatch(
        rb"PARTIAL \(" + result_range.encode() + rb" (NIL|[0-9:,]+)\)", partial
    )
    if match is None:
        raise ValueError("Invalid ESEARCH partial result")
    if match[1] == b"NIL":
        return []
    uids: set[int] = set()
    for item in match[1].split(b","):
        ends = item.split(b":")
        if len(ends) not in (1, 2) or any(not end or len(end) > 10 for end in ends):
            raise ValueError("Invalid ESEARCH UID range")
        first, last = sorted((int(ends[0]), int(ends[-1])))
        if not 1 <= first <= last <= 4294967295 or last - first + 1 > maximum - len(
            uids
        ):
            raise ValueError("ESEARCH UID range exceeds the requested window")
        for uid in range(first, last + 1):
            if uid in uids:
                raise ValueError("Duplicate ESEARCH UID")
            uids.add(uid)
    return [str(uid) for uid in sorted(uids, reverse=True)]


def _esearch(
    server: imaplib.IMAP4,
    options: str,
    criteria: tuple[str | bytes, ...],
    expect_ok: Callable[[str, Any, str], None],
) -> bytes:
    # Consume only this command's correlated result. imaplib retains ESEARCH
    # separately from the SEARCH response returned by uid().
    server.response("ESEARCH")
    tag = cast(bytes, getattr(server, "tagpre")) + str(server.tagnum).encode()
    search_command(server, ("RETURN", options, *criteria), expect_ok)
    _, results = server.response("ESEARCH")
    if len(results) != 1 or not isinstance(results[0], bytes):
        raise ValueError("Missing or ambiguous ESEARCH response")
    prefix = b'(TAG "' + tag + b'") UID '
    if not results[0].startswith(prefix):
        raise ValueError("Uncorrelated ESEARCH response")
    return results[0][len(prefix) :]


def search_command(
    server: imaplib.IMAP4,
    arguments: tuple[str | bytes | None, ...],
    expect_ok: Callable[[str, Any, str], None],
) -> Any:
    """Classify tagged BAD, which stdlib raises rather than returning."""
    try:
        status, data = server.uid("SEARCH", *arguments)  # type: ignore[arg-type]
    except imaplib.IMAP4.abort:
        raise
    except imaplib.IMAP4.error:
        # stdlib retains the response code separately from attacker-controlled
        # text. Only the allowlisted charset code is needed on this path.
        _, charset = server.response("BADCHARSET")
        status, data = "BAD", ([b"[BADCHARSET]"] if charset != [None] else [])
    expect_ok(status, data, "search messages")
    return data

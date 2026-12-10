from __future__ import annotations

import imaplib
from typing import cast

import pytest

from arbiter_imap.client import IMAPClient, IMAPOperationError
from arbiter_imap.config import IMAPConfig
from arbiter_imap.search import latest_search_uids, partial_search_available


class PartialSearchServer(imaplib.IMAP4):
    all_capabilities = ("IMAP4rev1", "ESEARCH", "SEARCHRES", "CONTEXT=SEARCH")
    tagnum = 0

    def __init__(self, count=170_000, uids=b"169981:170000"):
        setattr(self, "tagpre", b"A")
        setattr(self, "capabilities", self.all_capabilities)
        self.count = count
        self.uids = uids
        self.responses = []
        self.calls = []
        self.transform = lambda response: response

    def uid(self, command, *args):
        self.calls.append((command, args))
        tag = cast(bytes, getattr(self, "tagpre")) + str(self.tagnum).encode()
        self.tagnum += 1
        if args[1] in ("(SAVE COUNT)", "(COUNT)"):
            result = f"COUNT {self.count}".encode()
        else:
            start, end = args[1].removeprefix("(PARTIAL ").removesuffix(")").split(":")
            result = f"PARTIAL ({start}:{end} ".encode() + self.uids + b")"
        self.responses = [self.transform(b'(TAG "' + tag + b'") UID ' + result)]
        return "OK", [None]

    def response(self, code):
        result, self.responses = self.responses, []
        return code, result or [None]


def test_partial_search_downloads_only_latest_window_for_large_match_count():
    server = PartialSearchServer()
    result = latest_search_uids(
        server, ("TEXT", '"invoice"'), 20, IMAPClient(IMAPConfig())._expect_ok
    ).uids
    assert result == [str(uid) for uid in range(170000, 169980, -1)]
    assert server.calls == [
        ("SEARCH", ("RETURN", "(SAVE COUNT)", "TEXT", '"invoice"')),
        ("SEARCH", ("RETURN", "(PARTIAL 169981:170000)", "UID", "$")),
    ]


@pytest.mark.parametrize(
    "count,window,expected",
    [
        (0, b"NIL", []),
        (2, b"4,9", ["9", "4"]),
        (2, b"9:8", ["9", "8"]),
        (2, b"4294967295:4294967294", ["4294967295", "4294967294"]),
    ],
)
def test_partial_search_handles_empty_small_and_expunged_results(
    count, window, expected
):
    server = PartialSearchServer(count, window)
    client = IMAPClient(IMAPConfig())
    assert client._latest_uids(server, 20, "ALL").uids == expected
    assert len(server.calls) == (1 if count == 0 else 2)
    if count:
        assert server.calls[1][1][1] == "(PARTIAL 1:2)"


class ExpungingSearchServer(PartialSearchServer):
    def __init__(self, first_window, updated_count, second_window=b"81:100"):
        super().__init__(100)
        self.windows = iter((first_window, second_window))
        self.updated_count = updated_count

    def uid(self, command, *args):
        if args[1] == "(COUNT)":
            self.count = self.updated_count
        elif str(args[1]).startswith("(PARTIAL "):
            self.uids = next(self.windows)
        return super().uid(command, *args)


@pytest.mark.parametrize(
    "first_window,updated_count,start", [(b"NIL", 79, 60), (b"86:100", 95, 76)]
)
def test_partial_search_recounts_saved_results_after_expunges(
    first_window, updated_count, start
):
    server = ExpungingSearchServer(first_window, updated_count)
    assert IMAPClient(IMAPConfig())._latest_uids(
        server, 20, "TEXT", '"invoice"'
    ).uids == [str(uid) for uid in range(100, 80, -1)]
    assert server.calls == [
        ("SEARCH", ("RETURN", "(SAVE COUNT)", "TEXT", '"invoice"')),
        ("SEARCH", ("RETURN", "(PARTIAL 81:100)", "UID", "$")),
        ("SEARCH", ("RETURN", "(COUNT)", "UID", "$")),
        ("SEARCH", ("RETURN", f"(PARTIAL {start}:{updated_count})", "UID", "$")),
    ]


def test_partial_search_returns_empty_after_all_saved_matches_are_expunged():
    server = ExpungingSearchServer(b"NIL", 0)
    assert IMAPClient(IMAPConfig())._latest_uids(server, 20, "ALL").uids == []
    assert len(server.calls) == 3


@pytest.mark.parametrize("second_window", [b"NIL", b"86:100"])
def test_partial_search_bounds_recovery_when_saved_results_keep_shrinking(
    second_window,
):
    server = ExpungingSearchServer(b"NIL", 79, second_window)
    with pytest.raises(IMAPOperationError, match="partial search"):
        IMAPClient(IMAPConfig())._latest_uids(server, 20, "ALL").uids
    assert len(server.calls) == 4


@pytest.mark.parametrize(
    "uids",
    [
        b"1:4294967295",
        b"0",
        b"21:1",
        b"4294967295:1",
        b"2:0",
        b"4294967296:4294967295",
        b"1,1",
        b"1:20,21",
        b"4294967296",
        b"1::2",
        b"1,",
        b"NIL UID 3",
    ],
)
def test_partial_search_rejects_invalid_or_unbounded_uid_sets(uids):
    server = PartialSearchServer(uids=uids)
    with pytest.raises(IMAPOperationError, match="partial search"):
        IMAPClient(IMAPConfig())._latest_uids(server, 20, "ALL").uids


@pytest.mark.parametrize(
    "replacement",
    [
        b'(TAG "wrong") UID COUNT 0',
        b'(TAG "A0") COUNT 0',
        b'(TAG "A0") UID COUNT 4294967296',
        b'(TAG "A0") UID COUNT -1',
    ],
)
def test_partial_search_requires_valid_correlated_uid_response(replacement):
    server = PartialSearchServer()
    server.transform = lambda response: replacement
    with pytest.raises(IMAPOperationError):
        IMAPClient(IMAPConfig())._latest_uids(server, 20, "ALL").uids


def test_partial_search_requires_all_advertised_extensions():
    server = PartialSearchServer()
    assert partial_search_available(server)
    for missing in ("ESEARCH", "SEARCHRES", "CONTEXT=SEARCH"):
        setattr(
            server,
            "capabilities",
            tuple(
                cap for cap in PartialSearchServer.all_capabilities if cap != missing
            ),
        )
        assert not partial_search_available(server)

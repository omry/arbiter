from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
import imaplib
import time
from typing import Any

import pytest

from arbiter_imap import IMAPRuntime, IMAPServicePlugin
from arbiter_imap.archive import archive_year, copy_uid_mapping
from arbiter_imap.client import IMAPClient
from arbiter_imap.config import (
    IMAPAccessPolicyConfig,
    IMAPConfig,
    IMAPFolderAccessConfig,
    IMAPFolderAccessRuleConfig,
    IMAPFolderConfig,
    IMAPFolderKind,
    IMAPFolderOperationPolicyConfig,
    IMAPOperationDecision,
)
from arbiter_imap.fetch import fetch_attributes_by_uid
from arbiter_imap.discovery import public_policy_config
from arbiter_imap.quarantine import message_identity
from arbiter_server.errors import OperationError, PluginPolicyError
from arbiter_server.services import ConfigCheckError


class Mailbox:
    def __init__(self):
        self.calls: list[tuple[str, ...]] = []
        self.rows = [b'() "/" "INBOX"', b'(\\Noselect) "/" "Archives"']
        self.metadata = [
            b'1 (UID 42 ENVELOPE ("5 Jul 2022 02:00:00 +0000" NIL NIL NIL NIL NIL NIL NIL NIL NIL) '
            b'INTERNALDATE "12-Dec-2025 00:00:00 +0000")'
        ]
        self.create_status = "OK"
        self.capabilities: tuple[str, ...] = ("UIDPLUS", "MOVE")
        self.codes: list[bytes | None] = [None]
        self.validity = b"73"
        self.permanent = rb"(\*)"
        self.annotations: bytes | None = b"2048"
        self.origin = rb'"\"Work\""'
        self.reject_origin = False
        self.flag_rows: list[bytes | None] | None = None
        self.marker = "Arbiter-Archived"
        self.marked: set[str] = set()
        self.lost: set[str] = set()
        self.mapping: dict[str, bytes] = {}
        self.roots = [b'() "/" ""']
        self._response_limit_exceeded = False
        self.search_result: bytes | None = b""

    def select(self, name, readonly):
        self.calls.append(("EXAMINE" if readonly else "SELECT", name))
        return "OK", [b"1"]

    def list(self, *args):
        if args:
            self.calls.append(("LIST", *args))
            return "OK", self.roots
        self.calls.append(("LIST",))
        return "OK", self.rows

    def response(self, name):
        if name == "ANNOTATIONS":
            return name, [self.annotations]
        if name == "COPYUID":
            codes = self.codes
            self.codes = [None]
            return name, codes
        return name, [self.validity if name == "UIDVALIDITY" else self.permanent]

    def uid(self, command, *args):
        self.calls.append((command, *args))
        if command == "SEARCH":
            return "OK", [self.search_result]
        uids = args[0].split(",")
        if command == "STORE" and args[1] == "ANNOTATION":
            return ("NO" if self.reject_origin else "OK"), []
        if command == "FETCH":
            if args[1] == "(UID EMAILID)":
                return "OK", [
                    f"{i} (UID {uid} EMAILID (M{int(uid)%100}))".encode()
                    for i, uid in enumerate(uids, 1)
                ]
            if args[1].startswith("(UID ANNOTATION"):
                return "OK", [
                    b"1 (UID "
                    + args[0].encode()
                    + b" ANNOTATION ("
                    + args[1].split()[2][1:].encode()
                    + b" (value.priv "
                    + self.origin
                    + b")))"
                ]
            if args[1] == "(UID FLAGS)":
                if self.flag_rows is not None:
                    return "OK", self.flag_rows
                return "OK", [
                    f"{i} (UID {uid} FLAGS ({self.marker if uid in self.marked else ''}))".encode()
                    for i, uid in enumerate(uids, 1)
                ]
            return "OK", self.metadata
        if command in ("MOVE", "COPY"):
            if command == "MOVE" and "MOVE" not in self.capabilities:
                return "BAD", [b"MOVE unsupported"]
            destinations = [str(int(uid) + 100) for uid in uids]
            for uid, dest in zip(uids, destinations):
                if uid in self.marked:
                    self.marked.remove(uid)
                    self.marked.add(dest)
            if args[1] == '"Isolation"':
                self.search_result = " ".join(destinations).encode()
            mapping = f"73 {args[0]} {','.join(destinations)}".encode()
            if "UIDPLUS" in self.capabilities or "IMAP4REV2" in self.capabilities:
                self.codes = [self.mapping.get(args[0], mapping) or None]
            else:
                self.codes = [None]
        if command == "STORE" and args[-1] == f"({self.marker.lower()})":
            if args[1] == "-FLAGS.SILENT":
                self.marked.difference_update(uids)
            else:
                self.marked.update(set(uids) - self.lost)
        return "OK", [b""]

    def create(self, name):
        self.calls.append(("CREATE", name))
        return self.create_status, [b"private upstream text"]

    @property
    def writes(self):
        return [
            call
            for call in self.calls
            if call[0] not in ("SELECT", "EXAMINE", "SEARCH", "FETCH", "LIST")
        ]


def runtime_for(monkeypatch, template="Archives/{year}", *, allowed=True):
    config = IMAPConfig(default_folder="INBOX")
    if template:
        config.folders[template] = IMAPFolderConfig(kind=IMAPFolderKind.ACTIVE_ARCHIVE)
    policy = IMAPAccessPolicyConfig(
        folder_access=IMAPFolderAccessConfig(
            rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
        ),
    )
    if allowed:
        policy.folders["INBOX"] = IMAPFolderOperationPolicyConfig(
            archive=IMAPOperationDecision.allow
        )
    server = Mailbox()
    client = IMAPClient(config)
    monkeypatch.setattr(client, "_session", lambda: nullcontext(server))
    runtime = IMAPRuntime({"me": config}, {"bot": policy}, lambda _: client)
    return runtime, server, config, policy


@pytest.mark.parametrize(
    "template, name",
    [
        ("Archives/{year}", "Archives/2022"),
        ("archive_{year}", "archive_2022"),
        ("Archives.{year}", "Archives.2022"),
    ],
)
def test_archive_creates_only_derived_folder(monkeypatch, template, name):
    runtime, server, _, policy = runtime_for(monkeypatch, template)
    if "." in template:
        server.roots = [b'() "." ""']
        server.rows = [row.replace(b'"/"', b'"."') for row in server.rows]
    args = {"account": "me", "message_id": "42"}
    check = runtime.check_operation("archive_message", args)
    assert check["allowed"] is True
    assert isinstance(check["evidence"], dict)
    assert check["evidence"]["destination_policy_pending"] is True
    assert server.calls == []
    assert runtime.archive_message("me", "42") == {
        "ok": True,
        "account": "me",
        "source_folder": "INBOX",
        "message_id": "42",
        "destination_folder": name,
        "destination_message_id": "142",
        "destination_uid_validity": "73",
        "managed": True,
        "undo_available": False,
        "status": "moved",
    }
    assert server.calls == [
        ("SELECT", '"INBOX"'),
        ("FETCH", "42", "(UID ENVELOPE INTERNALDATE)"),
        ("LIST",),
        ("LIST", f'"{name}"', '""'),
        ("CREATE", f'"{name}"'),
        ("MOVE", "42", f'"{name}"'),
        ("SELECT", f'"{name}"'),
        ("STORE", "142", "+FLAGS.SILENT", "(arbiter-archived)"),
        ("FETCH", "142", "(UID FLAGS)"),
    ]
    with pytest.raises(PluginPolicyError):
        runtime.move_message("me", "42", name)
    assert len(server.calls) == 9
    projection: Any = public_policy_config(policy)
    assert projection["folders"]["INBOX"]["archive"] == "allow"
    assert projection["operation_defaults"]["archive"] == "deny"


@pytest.mark.parametrize("template", ["Saved", "Archives/{year}"])
def test_existing_target_never_created(monkeypatch, template):
    runtime, server, _, _ = runtime_for(monkeypatch, template)
    name = template.replace("{year}", "2022")
    server.rows.append(f'() "/" "{name}"'.encode())
    if template == "Saved":
        server.metadata = [b"1 (UID 42)"]
    runtime.archive_message("me", "42")
    assert server.writes == [
        ("MOVE", "42", f'"{name}"'),
        ("STORE", "142", "+FLAGS.SILENT", "(arbiter-archived)"),
    ]


@pytest.mark.parametrize(
    "allowed,template", [(False, "archive_{year}"), (True, None), (True, "INBOX")]
)
def test_unavailable_before_contact(monkeypatch, allowed, template):
    runtime, server, config, _ = runtime_for(monkeypatch, template, allowed=allowed)
    config.folders["Other"] = IMAPFolderConfig(kind=IMAPFolderKind.ARCHIVE)
    assert (
        runtime.check_operation(
            "archive_message", {"account": "me", "message_id": "42"}
        )["allowed"]
        is False
    )
    with pytest.raises(OperationError):
        runtime.archive_message("me", "42")
    assert not server.calls


@pytest.mark.parametrize(
    "failure",
    [
        "denied",
        "overridden",
        "literal",
        "container",
        "missing_parent",
        "missing_uid",
        "other_uid",
        "bad_dates",
        "denied_source",
    ],
)
def test_archive_refusal_never_writes(monkeypatch, failure):
    runtime, server, config, policy = runtime_for(
        monkeypatch, "Saved" if failure == "literal" else "Archives/{year}"
    )
    if failure == "denied":
        policy.folder_access.rules.append(
            IMAPFolderAccessRuleConfig(deny_exact="Archives/2022")
        )
    elif failure == "overridden":
        config.folders["Archives/2022"] = IMAPFolderConfig(kind=IMAPFolderKind.ARCHIVE)
    elif failure == "container":
        server.rows.append(b'(\\Noselect) "/" "Archives/2022"')
    elif failure == "missing_parent":
        server.rows.pop()
    elif failure == "missing_uid":
        server.metadata = []
    elif failure == "other_uid":
        server.metadata = [b'1 (UID 99 INTERNALDATE "12-Dec-2023 00:00:00 +0000")']
    elif failure == "bad_dates":
        server.metadata = [b'1 (UID 42 INTERNALDATE "invalid")']
    elif failure == "denied_source":
        policy.folder_access.rules.append(
            IMAPFolderAccessRuleConfig(deny_exact="INBOX")
        )
    with pytest.raises(OperationError):
        runtime.archive_message("me", "42")
    assert server.writes == []


def test_move_only_archive_uses_sequential_moves_without_guessed_ids(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.capabilities = ("MOVE",)
    server.metadata.append(b'2 (UID 43 INTERNALDATE "12-Dec-2022 00:00:00 +0000")')

    single = runtime.archive_message("me", "42")
    batch = runtime.archive_message("me", ["42", "43"])

    assert single["ok"] and single["status"] == "moved"
    assert "destination_message_id" not in single
    assert "destination_uid_validity" not in single
    assert single["managed"] is False
    assert batch["ok"]
    rows = batch["results"]
    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["moved", "moved"]
    assert all("destination_message_id" not in row for row in rows)
    assert all("destination_uid_validity" not in row for row in rows)
    assert all(not row["managed"] and not row["undo_available"] for row in rows)
    assert [call[:2] for call in server.writes if call[0] == "MOVE"] == [
        ("MOVE", "42"),
        ("MOVE", "42"),
        ("MOVE", "43"),
    ]
    assert not any(call[0] in ("COPY", "STORE", "EXPUNGE") for call in server.writes)
    assert not any(call == ("SELECT", '"Archives/2022"') for call in server.calls)


def test_create_failure_does_not_move(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.create_status = "NO"
    with pytest.raises(OperationError) as exc:
        runtime.archive_message("me", "42")
    assert server.writes == [("CREATE", '"Archives/2022"')]
    assert "private" not in str(exc.value.to_dict())


@pytest.mark.parametrize(
    "names", [("a", "b"), ("a.*",), ("a.{name}",), ("a.{year}.{year}",), ("a.\r",)]
)
def test_bad_archive_config_rejected(names):
    account = IMAPConfig(
        folders={
            name: IMAPFolderConfig(kind=IMAPFolderKind.ACTIVE_ARCHIVE) for name in names
        }
    )
    with pytest.raises(ConfigCheckError, match="ACTIVE_ARCHIVE"):
        IMAPServicePlugin().check_config(accounts={"me": account}, policies={})


@pytest.mark.parametrize("header", [None, b"bad date", b"31 Feb 2023 01:00:00 +0000"])
def test_internaldate_fallback(header):
    assert (
        archive_year(
            {
                b"ENVELOPE": [header] + [None] * 9,
                b"INTERNALDATE": b" 1-Feb-2020 02:00:00 +0000",
            }
        )
        == "2020"
    )


def test_archive_uses_local_calendar_year():
    expected = datetime(2023, 12, 31, 23, 30, tzinfo=timezone.utc).astimezone().year
    assert archive_year(
        {b"ENVELOPE": [b"1 Jan 2024 01:30:00 +0200"] + [None] * 9}
    ) == str(expected)


def test_active_kind_is_numeric_and_respects_order(monkeypatch):
    runtime, server, config, _ = runtime_for(monkeypatch, "Archives.{year}")
    config.folders = {
        "Archives.{**:path}": IMAPFolderConfig(kind=IMAPFolderKind.ARCHIVE),
        **config.folders,
    }
    server.rows = [
        b'() "." "Archives.2022"',
        b'() "." "Archives.Work"',
        b'() "." "Archives.2020-2029.2022"',
        b'() "." "Archives.123"',
    ]
    folders: Any = runtime.list_folders("me", recursive=True)["folders"]
    kinds = {row["name"]: row["kind"] for row in folders}
    assert kinds == {
        "Archives.Work": "ARCHIVE",
        "Archives.123": "ARCHIVE",
        "Archives.2020-2029.2022": "ARCHIVE",
        "Archives.2022": "ACTIVE_ARCHIVE",
    }
    config.folders = dict(reversed(config.folders.items()))
    with pytest.raises(OperationError, match="no longer marked"):
        runtime.archive_message("me", "42")
    assert not server.writes


def test_archive_does_not_create_parent_or_intermediate_year(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch, "Archives/{year}/Mail")
    server.rows.append(b'() "/" "Archives/2022"')
    with pytest.raises(OperationError, match="parent folder"):
        runtime.archive_message("me", "42")
    assert not server.writes


@pytest.mark.parametrize("flag", [b"\\NonExistent", b"\\Noinferiors"])
def test_archive_creation_requires_real_parent_accepting_children(monkeypatch, flag):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.rows[1] = b"(" + flag + b') "/" "Archives"'
    with pytest.raises(OperationError, match="parent folder"):
        runtime.archive_message("me", "42")
    assert server.writes == []


def test_restricted_policy_allows_only_the_yearly_destination(monkeypatch):
    runtime, server, _, policy = runtime_for(monkeypatch)
    policy.folder_access.rules = [
        IMAPFolderAccessRuleConfig(deny_glob="*"),
        IMAPFolderAccessRuleConfig(allow_exact="INBOX"),
        IMAPFolderAccessRuleConfig(allow_kind=IMAPFolderKind.ACTIVE_ARCHIVE),
    ]
    server.rows.append(b'() "/" "Archives/Work"')
    assert runtime.archive_message("me", "42")["destination_folder"] == "Archives/2022"
    assert server.writes == [
        ("CREATE", '"Archives/2022"'),
        ("MOVE", "42", '"Archives/2022"'),
        ("STORE", "142", "+FLAGS.SILENT", "(arbiter-archived)"),
    ]
    folders: Any = runtime.list_folders("me", recursive=True)["folders"]
    assert [folder["name"] for folder in folders] == ["INBOX"]
    assert folders[0]["operations"]["archive"] == "allow"


@pytest.mark.parametrize(
    "template,parent",
    [
        ("Archives/archive_{year}.mail", "Archives"),
        ("Archives.Work/{year}", "Archives.Work"),
    ],
)
def test_create_uses_destination_hierarchy(monkeypatch, template, parent):
    runtime, server, _, _ = runtime_for(monkeypatch, template)
    server.rows = [b'() "." "Shared.Mail"', f'() "/" "{parent}"'.encode()]
    destination = template.replace("{year}", "2022")
    runtime.archive_message("me", "42")
    assert ("LIST", f'"{destination}"', '""') in server.calls
    assert server.writes == [
        ("CREATE", f'"{destination}"'),
        ("MOVE", "42", f'"{destination}"'),
        ("STORE", "142", "+FLAGS.SILENT", "(arbiter-archived)"),
    ]


@pytest.mark.parametrize("roots", [[], [b'() "/" ""', b'() "." "Shared"']])
def test_unknown_hierarchy_never_creates(monkeypatch, roots):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.roots = roots
    with pytest.raises(OperationError):
        runtime.archive_message("me", "42")
    assert not server.writes


@pytest.mark.parametrize(
    "row",
    [
        b'() "/" "Archives/2022"',
        b'(\\Noselect) "/" "Archives/2022"',
        b'() "/" "Archives/2021"',
    ],
)
def test_concurrent_archive_requires_selectable_destination(monkeypatch, row):
    runtime, server, _, _ = runtime_for(monkeypatch)

    def create(name):
        server.calls.append(("CREATE", name))
        server.rows.append(row)
        return "NO", [b"[ALREADYEXISTS] Created concurrently"]

    monkeypatch.setattr(server, "create", create)
    if row == b'() "/" "Archives/2022"':
        runtime.archive_message("me", "42")
        assert server.writes[1] == ("MOVE", "42", '"Archives/2022"')
    else:
        with pytest.raises(OperationError):
            runtime.archive_message("me", "42")
        assert server.writes == [("CREATE", '"Archives/2022"')]


@pytest.mark.skipif(
    not hasattr(time, "tzset"), reason="requires POSIX timezone support"
)
def test_negative_zero_is_utc_before_local_year_conversion(monkeypatch):
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "PST8")
            time.tzset()
            for zone in [b"+0000", b"-0000", b"-0000 (UTC)"]:
                assert (
                    archive_year(
                        {b"ENVELOPE": [b"1 Jan 2024 00:30:00 " + zone] + [None] * 9}
                    )
                    == "2023"
                )
            assert (
                archive_year({b"ENVELOPE": [b"1 Jan 2024 00:30:00"] + [None] * 9})
                == "2024"
            )
    finally:
        time.tzset()


@pytest.mark.parametrize(
    "invalid",
    [
        [],
        ["1", "01"],
        ["1", " 1 "],
        ["1", "0"],
        ["1", "4294967296"],
        ["1:*"],
        ["1,2"],
        ["１"],
        [False],
        [1],
        ["2\n"],
        "0",
        None,
    ],
)
def test_invalid_archive_input_never_connects(monkeypatch, invalid):
    runtime, server, _, _ = runtime_for(monkeypatch)
    args = {"account": "me", "message_id": invalid}
    assert not runtime.check_operation("archive_message", args)["allowed"]
    with pytest.raises(OperationError):
        runtime.archive_message(**args)
    assert not server.calls


def test_batch_archive_routes_by_year_and_reports_each_result(monkeypatch):
    runtime, server, _, policy = runtime_for(monkeypatch)
    policy.folder_access.rules.append(
        IMAPFolderAccessRuleConfig(deny_exact="Archives/2021")
    )
    server.rows.append(b'() "/" "Archives/2023"')
    server.metadata += [
        b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")',
        b'3 (UID 44 INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
        b'4 (UID 45 INTERNALDATE "12-Dec-2021 00:00:00 +0000")',
        b'5 (UID 46 INTERNALDATE "bad")',
        b'6 (UID 99 INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
    ]
    server.lost.add("144")
    ids = ["44", "43", "42", "45", "46", "47"]
    check = runtime.check_operation(
        "archive_message", {"account": "me", "message_id": ids}
    )
    assert isinstance(check["evidence"], dict)
    assert check["allowed"] and check["evidence"]["message_count"] == 6
    assert check["evidence"]["marker_verification_pending"]
    assert not server.calls
    result = runtime.archive_message("me", ids)
    assert not result["ok"] and result["replay"] == "unsafe"
    rows = result["results"]
    assert isinstance(rows, list)
    assert [r["message_id"] for r in rows] == ids
    assert [r["status"] for r in rows] == [
        "moved",
        "moved",
        "moved",
        "failed",
        "failed",
        "missing",
    ]
    assert [r["managed"] for r in rows] == [False, True, True, False, False, False]
    assert rows[3]["error"]["code"] == "policy_denied"
    assert rows[3]["destination_folder"] == "Archives/2021"
    assert rows[4]["error"]["domain_code"] == "archive_date_unavailable"
    assert server.marked == {"142", "143"}
    assert not any("Archives/2021" in str(call) for call in server.writes)
    assert server.calls.count(("LIST",)) == 1
    assert server.writes == [
        ("CREATE", '"Archives/2022"'),
        ("MOVE", "44,42", '"Archives/2022"'),
        ("MOVE", "43", '"Archives/2023"'),
        ("STORE", "144,142", "+FLAGS.SILENT", "(arbiter-archived)"),
        ("STORE", "143", "+FLAGS.SILENT", "(arbiter-archived)"),
    ]


def test_archive_reports_uid_only_year_metadata_as_invalid(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata = [
        b"1 (UID 42)",
        b"2 (UID 43 FLAGS ())",
        b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")',
    ]

    result = runtime.archive_message("me", ["42", "43", "44"])
    rows = result["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["failed", "moved", "missing"]
    assert rows[0]["error"]["domain_code"] == "invalid_response"
    assert rows[1]["destination_folder"] == "Archives/2023"
    assert [call[1] for call in server.writes if call[0] == "MOVE"] == ["43"]


def test_scalar_archive_uid_only_year_metadata_is_invalid(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata = [b"1 (UID 42)"]

    with pytest.raises(OperationError) as caught:
        runtime.archive_message("me", "42")

    assert caught.value.domain_code == "invalid_response"


def test_archive_isolates_conflicting_metadata_rows(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata.extend(
        [
            b'2 (UID 42 INTERNALDATE "12-Dec-2024 00:00:00 +0000")',
            b'3 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")',
        ]
    )
    server.rows.append(b'() "/" "Archives/2023"')
    data = [
        b'1 (UID 42 INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
        b'2 (UID 42 INTERNALDATE "12-Dec-2024 00:00:00 +0000")',
    ]

    with pytest.raises(ValueError, match="duplicate requested data"):
        fetch_attributes_by_uid(
            data,
            ["42"],
            required_attribute=(b"ENVELOPE", b"INTERNALDATE"),
            allow_missing=True,
        )

    rows = runtime.archive_message("me", ["42", "43", "999"])["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["failed", "moved", "missing"]
    assert rows[1]["destination_folder"] == "Archives/2023"
    assert server.writes == [
        ("MOVE", "43", '"Archives/2023"'),
        ("STORE", "143", "+FLAGS.SILENT", "(arbiter-archived)"),
    ]


@pytest.mark.parametrize(
    "bad_row",
    [
        b'1 (UID 42 UID 42 INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
        b'1 (UID 42 INTERNALDATE "12-Dec-2022 00:00:00 +0000"',
        b'1 (UID 42 INTERNALDATE "12-Dec-2022 00:00:00 +0000" '
        b'INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
        b'1 (INTERNALDATE "12-Dec-2022 00:00:00 +0000" '
        b'INTERNALDATE "12-Dec-2022 00:00:00 +0000" UID 42)',
        b'1 (UID 42 INTERNALDATE "12-Dec-2022 00:00:00 +0000" () NIL)',
        b'1 (INTERNALDATE "12-Dec-2022 00:00:00 +0000" () NIL UID 42)',
        b'1 (UID 42 INTERNALDATE "12-Dec-2022 00:00:00 +0000" ENVELOPE)',
        b'1 (UID 42 INTERNALDATE "12-Dec-2022 00:00:00 +0000"))',
        b'1 (UID 42 INTERNALDATE "12-Dec-2022 00:00:00 +0000")) )',
        b'1 (INTERNALDATE "12-Dec-2022 00:00:00 +0000"))',
        b'1 (UID 42 INTERNALDATE "12-Dec-2022 00:00:00 +0000")) '
        b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")',
        b'1 (UID 42 UID 43 INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
        b'1 (UID 42 INTERNALDATE "12-Dec-2022 00:00:00 +0000" UID)',
    ],
)
def test_archive_keeps_malformed_metadata_strict(monkeypatch, bad_row):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata = [
        bad_row,
        b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")',
    ]

    with pytest.raises(ValueError):
        fetch_attributes_by_uid(
            [bad_row],
            ["42"],
            required_attribute=(b"ENVELOPE", b"INTERNALDATE"),
            allow_missing=True,
        )

    rows = runtime.archive_message("me", ["42", "43"])["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["failed", "failed"]
    assert all(row["error"]["domain_code"] == "invalid_response" for row in rows)
    assert all(row["error"]["retry"]["replay"] == "safe" for row in rows)
    assert server.writes == []


@pytest.mark.parametrize(
    "bad_row",
    [
        b'1 (INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
        b'1 (UID NIL INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
        b'1 (UID 42a INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
    ],
)
def test_archive_keeps_unattributable_metadata_strict(monkeypatch, bad_row):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata = [
        bad_row,
        b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")',
    ]
    rows = runtime.archive_message("me", ["42", "43"])["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["failed", "failed"]
    assert all(row["error"]["domain_code"] == "invalid_response" for row in rows)
    assert all(row["error"]["retry"]["replay"] == "safe" for row in rows)
    assert server.writes == []


def test_archive_duplicate_uid_row_fails_before_reporting_missing(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata = [
        b'1 (UID 7 X UID 42 INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
        b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")',
    ]

    rows = runtime.archive_message("me", ["42", "43"])["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["failed", "failed"]
    assert all(row["error"]["domain_code"] == "invalid_response" for row in rows)
    assert all(row["error"]["retry"]["replay"] == "safe" for row in rows)
    assert server.writes == []

    with pytest.raises(OperationError) as caught:
        runtime.archive_message("me", "42")

    assert caught.value.domain_code == "invalid_response"
    assert server.writes == []


@pytest.mark.parametrize(
    "bad_row",
    [
        b'1 (INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
        b'1 (UID NIL INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
    ],
)
def test_scalar_archive_unattributable_metadata_is_not_missing(monkeypatch, bad_row):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata = [bad_row]

    with pytest.raises(OperationError) as caught:
        runtime.archive_message("me", "42")

    assert caught.value.domain_code == "invalid_response"
    assert server.writes == []


def test_archive_metadata_keeps_extra_paren_after_literal_strict():
    data = [(b"1 (UID 42 BODY[] {5}", b"hello"), b"))"]

    with pytest.raises(ValueError, match="Unbalanced"):
        fetch_attributes_by_uid(
            data,
            ["42"],
            required_attribute=b"UID",
            allow_missing=True,
            invalid_uids=set(),
        )


@pytest.mark.parametrize(
    "notification",
    [
        b"1 (FLAGS (\\Seen))",
        b"1 (FLAGS (\\Seen) MODSEQ (5))",
        b"1 ()",
        b"1 (X-GM-LABELS (\\Inbox))",
    ],
)
def test_archive_ignores_uidless_flag_notifications(monkeypatch, notification):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata = [
        notification,
        b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")',
    ]
    server.rows.append(b'() "/" "Archives/2023"')

    rows = runtime.archive_message("me", ["42", "43"])["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["missing", "moved"]
    assert [call for call in server.writes if call[0] == "MOVE"] == [
        ("MOVE", "43", '"Archives/2023"')
    ]


@pytest.mark.parametrize(
    "marker_row, expected_managed",
    [
        (None, [False, True]),
        (b"1 (UID 142 FLAGS ())", [False, True]),
        (b"1 (UID 142 FLAGS () FLAGS (arbiter-archived))", [False, False]),
        (b"1 (UID 142 FLAGS () () NIL)", [False, False]),
        (b"1 (UID 142 FLAGS () FLAGS)", [False, False]),
    ],
)
def test_archive_marker_verification_isolates_invalid_uid(
    monkeypatch, marker_row, expected_managed
):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata.append(b'2 (UID 43 INTERNALDATE "12-Dec-2022 00:00:00 +0000")')
    server.rows.append(b'() "/" "Archives/2022"')
    original = server.uid

    def duplicate_marker_row(command, *args):
        result = original(command, *args)
        if command == "FETCH" and args[1] == "(UID FLAGS)":
            if marker_row is None:
                return "OK", [b"1 (UID 142 FLAGS ())", *result[1]]
            return "OK", [marker_row, result[1][1]]
        return result

    monkeypatch.setattr(server, "uid", duplicate_marker_row)
    rows = runtime.archive_message("me", ["42", "43"])["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["moved", "moved"]
    assert [row["managed"] for row in rows] == expected_managed
    assert [call for call in server.writes if call[0] == "STORE"] == [
        ("STORE", "142,143", "+FLAGS.SILENT", "(arbiter-archived)")
    ]
    assert [
        call for call in server.calls if call[0] == "FETCH" and call[2] == "(UID FLAGS)"
    ] == [("FETCH", "142,143", "(UID FLAGS)")]


@pytest.mark.parametrize("failure", ["disconnect", "reject"])
def test_batch_archive_stops_on_disconnect_and_continues_after_rejection(
    monkeypatch, failure
):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata += [
        f'{i} (UID {uid} INTERNALDATE "12-Dec-{year} 00:00:00 +0000")'.encode()
        for i, uid, year in [(2, 43, 2023), (3, 44, 2024)]
    ]
    server.lost.add("142")
    original = server.uid

    def transfer(command, *args):
        if command == "MOVE" and args[0] == "43":
            if failure == "disconnect":
                raise ConnectionResetError("private")
            return "BAD", [b"private"]
        return original(command, *args)

    monkeypatch.setattr(server, "uid", transfer)
    result = runtime.archive_message("me", ["42", "43", "44"])
    assert result["replay"] == "unsafe" and "private" not in str(result)
    rows = result["results"]
    assert isinstance(rows, list)
    if failure == "disconnect":
        assert [r["status"] for r in rows] == ["moved", "uncertain", "unattempted"]
        assert not server.marked
        assert not any("44" in c for c in server.writes)
    else:
        assert [r["status"] for r in rows] == ["moved", "failed", "moved"]
        assert [r["managed"] for r in rows] == [False, False, True]
        assert server.marked == {"144"}


@pytest.mark.parametrize("capabilities", [("MOVE",), ("MOVE", "UIDPLUS")])
@pytest.mark.parametrize("prior_move", [False, True])
def test_archive_readonly_before_move_is_safe(monkeypatch, capabilities, prior_move):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.capabilities = capabilities
    second_year = 2023 if prior_move else 2022
    server.metadata = [
        b'1 (UID 42 INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
        f'2 (UID 43 INTERNALDATE "12-Dec-{second_year} 00:00:00 +0000")'.encode(),
    ]
    server.rows.extend([b'() "/" "Archives/2022"', b'() "/" "Archives/2023"'])
    original = server.uid

    def reject_before_send(command, *args):
        if command == "MOVE" and (not prior_move or args[0] == "43"):
            raise imaplib.IMAP4.readonly("source became read-only")
        return original(command, *args)

    monkeypatch.setattr(server, "uid", reject_before_send)
    result = runtime.archive_message("me", ["42", "43"])
    rows = result["results"]

    assert isinstance(rows, list)
    assert [call[1] for call in server.writes if call[0] == "MOVE"] == (
        ["42"] if prior_move else []
    )
    assert result["replay"] == ("unsafe" if prior_move else "safe")
    if prior_move:
        assert rows[0]["status"] == "moved"
        if "UIDPLUS" in capabilities:
            assert rows[0]["managed"] is True
            assert server.marked == {"142"}
            assert [call for call in server.writes if call[0] == "STORE"] == [
                ("STORE", "142", "+FLAGS.SILENT", "(arbiter-archived)")
            ]
        else:
            assert rows[0]["managed"] is False
            assert server.marked == set()
    for row in rows[int(prior_move) :]:
        assert row["status"] in ("failed", "unattempted")
        assert row["error"]["domain_code"] == "archive_unavailable"
        assert row["error"]["retry"]["replay"] == "safe"


def test_archive_readonly_keeps_prior_uncertainty(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata = [
        b'1 (UID 42 INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
        b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")',
    ]
    server.rows.extend([b'() "/" "Archives/2022"', b'() "/" "Archives/2023"'])
    original = server.uid

    def transfer(command, *args):
        if command == "MOVE" and args[0] == "43":
            raise imaplib.IMAP4.readonly("source became read-only")
        result = original(command, *args)
        if command == "MOVE":
            server.codes = [None]
        return result

    server.capabilities = ("MOVE", "UIDPLUS")
    monkeypatch.setattr(server, "uid", transfer)
    result = runtime.archive_message("me", ["42", "43"])
    rows = result["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["uncertain", "failed"]
    assert rows[0]["error"]["domain_code"] == "archive_mapping_unknown"
    assert rows[0]["error"]["retry"]["replay"] == "unsafe"
    assert rows[1]["error"]["domain_code"] == "archive_unavailable"
    assert result["replay"] == "unsafe"


def test_archive_readonly_during_setup_marks_prior_move(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata = [
        b'1 (UID 42 INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
        b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")',
    ]
    server.rows.append(b'() "/" "Archives/2022"')

    def readonly_create(name):
        raise imaplib.IMAP4.readonly("source became read-only")

    monkeypatch.setattr(server, "create", readonly_create)
    result = runtime.archive_message("me", ["42", "43"])
    rows = result["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["moved", "unattempted"]
    assert rows[0]["managed"] is True
    assert rows[1]["error"]["domain_code"] == "archive_unavailable"
    assert rows[1]["error"]["retry"]["replay"] == "safe"
    assert result["replay"] == "unsafe"
    assert [call for call in server.writes if call[0] == "MOVE"] == [
        ("MOVE", "42", '"Archives/2022"')
    ]
    assert [call for call in server.writes if call[0] == "STORE"] == [
        ("STORE", "142", "+FLAGS.SILENT", "(arbiter-archived)")
    ]
    assert server.marked == {"142"}


def test_archive_readonly_keeps_uncertain_no_in_same_move_only_group(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.capabilities = ("MOVE",)
    server.metadata.append(b'2 (UID 43 INTERNALDATE "12-Dec-2022 00:00:00 +0000")')
    original = server.uid

    def transfer(command, *args):
        if command == "MOVE" and args[0] == "42":
            return "NO", [b"not finished"]
        if command == "MOVE" and args[0] == "43":
            raise imaplib.IMAP4.readonly("source became read-only")
        return original(command, *args)

    monkeypatch.setattr(server, "uid", transfer)
    result = runtime.archive_message("me", ["42", "43"])
    rows = result["results"]

    assert isinstance(rows, list)
    assert rows[0]["status"] == "uncertain"
    assert rows[0]["error"]["details"]["imap_status"] == "NO"
    assert rows[1]["status"] == "failed"
    assert rows[1]["error"]["domain_code"] == "archive_unavailable"
    assert rows[1]["error"]["retry"]["replay"] == "safe"
    assert result["replay"] == "unsafe"


def test_batch_archive_surfaces_list_disconnect_after_missing_uid(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)

    def disconnected(*args):
        raise ConnectionResetError("private upstream text")

    monkeypatch.setattr(server, "list", disconnected)
    result = runtime.archive_message("me", ["42", "999"])

    rows = result["results"]
    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["unattempted", "missing"]
    assert rows[0]["error"]["domain_code"] == "connection_failed"
    assert rows[0]["error"]["retry"]["replay"] == "safe"
    assert "error" not in rows[1]
    assert result["replay"] == "safe"
    assert "private" not in str(result)


def test_batch_archive_creation_disconnect_marks_interrupted_group(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata.append(b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")')
    original = server.create

    def disconnected(name):
        if name == '"Archives/2023"':
            raise ConnectionResetError("private upstream text")
        return original(name)

    monkeypatch.setattr(server, "create", disconnected)
    result = runtime.archive_message("me", ["42", "43"])

    rows = result["results"]
    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["moved", "unattempted"]
    assert rows[1]["error"]["domain_code"] == "connection_failed"
    assert rows[1]["error"]["retry"]["replay"] == "safe"
    assert result["replay"] == "unsafe"
    assert "private" not in str(result)


def test_response_limit_during_archive_setup_stops_later_groups(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata.append(b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")')
    server.rows.append(b'() "/" "Archives/2023"')
    original_list = server.list
    original_uid = server.uid

    def overflow_hierarchy(*args):
        if args:
            server._response_limit_exceeded = True
            raise OperationError(
                "upstream_protocol_error",
                "IMAP server response exceeds the configured upstream limit.",
                plugin="imap",
                domain_code="response_too_large",
                details={"max_response_bytes": 1024},
                transient="no",
                replay="unknown",
            )
        return original_list(*args)

    def closed_session_uid(command, *args):
        if getattr(server, "_response_limit_exceeded", False):
            raise OperationError(
                "upstream_protocol_error",
                "IMAP server response exceeds the configured upstream limit.",
                plugin="imap",
                domain_code="response_too_large",
                details={"max_response_bytes": 1024},
                transient="no",
                replay="unknown",
            )
        return original_uid(command, *args)

    monkeypatch.setattr(server, "list", overflow_hierarchy)
    monkeypatch.setattr(server, "uid", closed_session_uid)
    result = runtime.archive_message("me", ["42", "43"])

    rows = result["results"]
    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["unattempted", "unattempted"]
    assert rows[0]["error"]["message"] == (
        "IMAP server response exceeds the configured upstream limit."
    )
    assert rows[0]["error"]["retry"]["replay"] == "safe"
    assert rows[1]["error"]["retry"]["replay"] == "safe"
    assert result["replay"] == "safe"
    assert not any(call[0] in ("MOVE", "COPY") for call in server.writes)


@pytest.mark.parametrize("status", ["NO", "BAD"])
def test_batch_archive_shared_list_rejection_fails_only_routed_uids(
    monkeypatch, status
):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata.append(b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")')
    original = server.list

    def reject_shared_list(*args):
        if not args:
            return status, [b"private LIST rejection"]
        return original(*args)

    monkeypatch.setattr(server, "list", reject_shared_list)
    result = runtime.archive_message("me", ["42", "43", "999"])
    rows = result["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["failed", "failed", "missing"]
    assert all(row["error"]["domain_code"] == "command_rejected" for row in rows[:2])
    assert result["replay"] == "safe"
    assert server.writes == []


def test_literal_archive_uses_only_mapped_uids(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch, "Saved")
    server.rows.append(b'() "/" "Saved"')
    server.metadata = [b"1 (UID 4)", b"2 (UID 5)", b"3 (UID 6)"]
    server.mapping["6,5,4"] = b"73 4,6 80:81"
    rows = runtime.archive_message("me", ["6", "5", "4"])["results"]
    assert isinstance(rows, list)
    assert [r.get("destination_message_id") for r in rows] == ["81", None, "80"]
    assert [r["status"] for r in rows] == ["moved", "missing", "moved"]
    assert rows[1]["destination_folder"] == "Saved"
    assert server.marked == {"80", "81"}
    assert ("FETCH", "6,5,4", "(UID)") in server.calls


@pytest.mark.parametrize(
    "copyuid",
    [
        b"73 42:43 142:143",
        b"73 43:42 142:143",
        b"73 42:43 143:142",
        b"73 43:42 143:142",
    ],
)
def test_archive_maps_descending_copyuid_ranges(monkeypatch, copyuid):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata.append(b'2 (UID 43 INTERNALDATE "12-Dec-2022 00:00:00 +0000")')
    server.rows.append(b'() "/" "Archives/2022"')
    server.mapping["42,43"] = copyuid

    result = runtime.archive_message("me", ["42", "43"])
    rows = result["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["moved", "moved"]
    assert [row["destination_message_id"] for row in rows] == ["142", "143"]
    assert [row["destination_folder"] for row in rows] == [
        "Archives/2022",
        "Archives/2022",
    ]
    assert server.marked == {"142", "143"}
    assert [call for call in server.writes if call[0] == "MOVE"] == [
        ("MOVE", "42,43", '"Archives/2022"')
    ]
    assert [call for call in server.writes if call[0] == "STORE"] == [
        ("STORE", "142,143", "+FLAGS.SILENT", "(arbiter-archived)")
    ]


@pytest.mark.parametrize(
    "codes",
    [
        [None],
        [b"1 1 2", b"1 1 3"],
        [b"1 1 2:3"],
        [b"1 1:2 3,3"],
        [b"1 1,1 3:4"],
        [b"1 3 4"],
        [b"1 1:4294967295 1:4294967295"],
        [b"4294967296 1 2"],
        [b"1 1 0"],
        [b"1 1 2:*"],
    ],
)
def test_ambiguous_archive_mapping(codes):
    assert not copy_uid_mapping(codes, ["1", "2"])


@pytest.mark.parametrize(
    "failure", ["validity", "permanent", "disconnected", "malformed", "refused"]
)
def test_marker_is_best_effort(monkeypatch, failure):
    runtime, server, _, _ = runtime_for(monkeypatch)
    original = server.uid

    def transfer(command, *args):
        if command == "STORE" and failure == "disconnected":
            raise ConnectionResetError()
        if command == "STORE" and failure == "refused":
            return "NO", [b"rejected"]
        if command == "FETCH" and args[1] == "(UID FLAGS)" and failure == "malformed":
            return "OK", [b"invalid"]
        return original(command, *args)

    monkeypatch.setattr(server, "uid", transfer)
    if failure == "validity":
        server.validity = b"74"
    if failure == "permanent":
        server.permanent = rb"(\Seen)"
    result = runtime.archive_message("me", ["42"])
    assert result["ok"]
    assert isinstance(result["results"], list)
    row = result["results"][0]
    assert row["status"] == "moved" and not row["managed"]
    if failure in ("validity", "permanent"):
        assert not server.marked


@pytest.mark.parametrize(
    "permanent, expected",
    [
        (rb"\*", False),
        (rb"(\*", False),
        (rb"(\*))", False),
        (rb"(\* (nested))", False),
        (rb"(\* )", False),
        (rb"( \*)", False),
        (rb"(\Seen  \*)", False),
        (rb"(custom} \*)", True),
        (rb"(\*)", True),
        (b"(arbiter-archived)", True),
    ],
)
def test_archive_requires_flat_permanentflags(monkeypatch, permanent, expected):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.permanent = permanent

    result = runtime.archive_message("me", "42")

    assert result["status"] == "moved"
    assert result["managed"] is expected
    assert bool(server.marked) is expected
    assert bool([call for call in server.writes if call[0] == "STORE"]) is expected


def test_unmapped_archive_never_marks_or_deletes(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.codes = [b"73 42 77"]
    server.mapping["42"] = b"73 43 99"
    result = runtime.archive_message("me", ["42"])
    assert isinstance(result["results"], list)
    row = result["results"][0]
    assert not result["ok"] and result["replay"] == "unsafe"
    assert row["status"] == "uncertain" and not row["managed"]
    assert "destination_message_id" not in row
    assert not any(call[0] in ("STORE", "EXPUNGE") for call in server.calls)


def test_archive_setup_no_has_safe_replay_for_batch_and_scalar(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.create_status = "NO"

    batch = runtime.archive_message("me", ["42"])

    rows = batch["results"]
    assert isinstance(rows, list)
    row = rows[0]
    assert isinstance(row, dict)
    assert row["status"] == "failed"
    error = row["error"]
    assert isinstance(error, dict)
    retry = error["retry"]
    assert isinstance(retry, dict)
    assert retry["replay"] == "safe"
    assert batch["replay"] == "safe"

    with pytest.raises(OperationError) as caught:
        runtime.archive_message("me", "42")
    assert caught.value.replay == "safe"


def test_archive_setup_list_no_has_safe_replay(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    original = server.list

    def reject_hierarchy_list(*args):
        if args:
            return "NO", [b"private LIST rejection"]
        return original(*args)

    monkeypatch.setattr(server, "list", reject_hierarchy_list)
    batch = runtime.archive_message("me", ["42"])

    rows = batch["results"]
    assert isinstance(rows, list)
    row = rows[0]
    assert isinstance(row, dict)
    assert row["status"] == "failed"
    error = row["error"]
    assert isinstance(error, dict)
    retry = error["retry"]
    assert isinstance(retry, dict)
    assert retry["replay"] == "safe"
    assert batch["replay"] == "safe"
    assert "private LIST rejection" not in str(batch)


def test_archive_fetch_no_has_safe_replay_for_scalar_and_batch(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    original = server.uid

    def reject_metadata_fetch(command, *args):
        if command == "FETCH" and args[1] == "(UID ENVELOPE INTERNALDATE)":
            return "NO", [b"private FETCH rejection"]
        return original(command, *args)

    monkeypatch.setattr(server, "uid", reject_metadata_fetch)
    batch = runtime.archive_message("me", ["42"])
    rows = batch["results"]
    assert isinstance(rows, list)
    assert rows[0]["status"] == "failed"
    assert rows[0]["error"]["retry"]["replay"] == "safe"
    assert batch["replay"] == "safe"

    with pytest.raises(OperationError) as caught:
        runtime.archive_message("me", "42")
    assert caught.value.replay == "safe"


def test_tagged_bad_create_fails_only_its_group_and_keeps_later_groups(
    monkeypatch,
):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata.extend(
        [
            b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")',
            b'3 (UID 44 INTERNALDATE "12-Dec-2024 00:00:00 +0000")',
        ]
    )
    server.rows.extend([b'() "/" "Archives/2022"', b'() "/" "Archives/2024"'])
    original = server.create

    def reject_create(name):
        if name == '"Archives/2023"':
            raise imaplib.IMAP4.error("CREATE command error: BAD private-create-text")
        return original(name)

    monkeypatch.setattr(server, "create", reject_create)
    result = runtime.archive_message("me", ["42", "43", "44"])

    rows = result["results"]
    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["moved", "failed", "moved"]
    assert rows[0]["managed"] and rows[2]["managed"]
    assert rows[1]["error"]["domain_code"] == "command_rejected"
    assert rows[1]["error"]["retry"]["replay"] == "safe"
    assert "private-create-text" not in str(rows[1])
    assert [call[0] for call in server.writes if call[0] == "MOVE"] == [
        "MOVE",
        "MOVE",
    ]


@pytest.mark.parametrize("bad_command", ["STORE", "FETCH"])
def test_tagged_bad_marker_command_continues_to_later_destination(
    monkeypatch, bad_command
):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata.append(b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")')
    original = server.uid

    def reject_first_destination(command, *args):
        if command == bad_command and args[0] == "142":
            if command == "STORE" or args[1] == "(UID FLAGS)":
                raise imaplib.IMAP4.error(
                    f"UID command error: BAD {bad_command} rejected"
                )
        return original(command, *args)

    monkeypatch.setattr(server, "uid", reject_first_destination)
    result = runtime.archive_message("me", ["42", "43"])

    rows = result["results"]
    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["moved", "moved"]
    assert rows[1]["managed"] is True
    assert server.marked == ({"143"} if bad_command == "STORE" else {"142", "143"})


@pytest.mark.parametrize("selection_error", ["readonly", "tagged_bad"])
def test_marker_select_rejection_is_scoped_to_destination(monkeypatch, selection_error):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata.append(b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")')
    original = server.select

    def reject_first_destination(name, readonly):
        if name == '"Archives/2022"':
            if selection_error == "readonly":
                raise imaplib.IMAP4.readonly("private read-only detail")
            raise imaplib.IMAP4.error("SELECT command error: BAD private detail")
        return original(name, readonly)

    monkeypatch.setattr(server, "select", reject_first_destination)
    result = runtime.archive_message("me", ["42", "43"])

    rows = result["results"]
    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["moved", "moved"]
    assert [row["managed"] for row in rows] == [False, True]
    assert server.marked == {"143"}
    assert ("SELECT", '"Archives/2023"') in server.calls
    assert "private" not in str(result)


def test_marker_select_abort_stops_later_destinations(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata.append(b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")')
    original = server.select

    def abort_first_destination(name, readonly):
        if name == '"Archives/2022"':
            raise imaplib.IMAP4.abort("private disconnect")
        return original(name, readonly)

    monkeypatch.setattr(server, "select", abort_first_destination)
    result = runtime.archive_message("me", ["42", "43"])

    rows = result["results"]
    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["moved", "moved"]
    assert not any(call == ("SELECT", '"Archives/2023"') for call in server.calls)
    assert not server.marked


def test_native_move_abort_still_stops_later_groups(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata.append(b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")')
    original = server.uid

    def abort_move(command, *args):
        if command == "MOVE" and args[0] == "42":
            raise imaplib.IMAP4.abort("private disconnect")
        return original(command, *args)

    monkeypatch.setattr(server, "uid", abort_move)
    result = runtime.archive_message("me", ["42", "43"])

    rows = result["results"]
    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["uncertain", "unattempted"]
    assert rows[0]["error"]["domain_code"] == "connection_failed"
    assert rows[0]["error"]["retry"]["replay"] == "unknown"
    assert rows[1]["error"]["retry"]["replay"] == "safe"
    assert not any(call[0] == "MOVE" and call[1] == "43" for call in server.writes)
    assert "private" not in str(result)


@pytest.mark.parametrize("message_id", ["42", ["42"]])
def test_archive_requires_native_move_for_scalar_and_list(monkeypatch, message_id):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.capabilities = ("UIDPLUS",)

    if isinstance(message_id, list):
        result = runtime.archive_message("me", message_id)
        rows = result["results"]
        assert isinstance(rows, list)
        assert rows[0]["status"] == "failed"
        assert rows[0]["error"]["domain_code"] == "archive_unavailable"
        assert result["replay"] == "safe"
    else:
        with pytest.raises(OperationError) as caught:
            runtime.archive_message("me", message_id)
        assert caught.value.domain_code == "archive_unavailable"

    assert server.writes == []


@pytest.mark.parametrize("message_id", ["42", ["42"]])
def test_archive_move_bad_never_falls_back_to_copy(monkeypatch, message_id):
    runtime, server, _, _ = runtime_for(monkeypatch)
    original = server.uid

    def reject_move(command, *args):
        if command == "MOVE":
            server.calls.append((command, *args))
            return "BAD", [b"MOVE unsupported"]
        return original(command, *args)

    monkeypatch.setattr(server, "uid", reject_move)
    if isinstance(message_id, list):
        result = runtime.archive_message("me", message_id)
        rows = result["results"]
        assert isinstance(rows, list)
        assert rows[0]["status"] == "failed"
        assert rows[0]["error"]["retry"]["replay"] == "safe"
    else:
        with pytest.raises(OperationError) as caught:
            runtime.archive_message("me", message_id)
        assert caught.value.replay == "safe"

    assert [call[0] for call in server.writes] == ["CREATE", "MOVE"]


@pytest.mark.parametrize("with_mapping", [True, False])
def test_archive_move_no_never_replays(monkeypatch, with_mapping):
    runtime, server, _, _ = runtime_for(monkeypatch)
    original = server.uid

    def transfer(command, *args):
        result = original(command, *args)
        if command == "MOVE":
            if not with_mapping:
                server.codes = [None]
            return "NO", [b"MOVE unavailable"]
        return result

    monkeypatch.setattr(server, "uid", transfer)
    result = runtime.archive_message("me", ["42"])
    assert isinstance(result["results"], list)
    assert result["results"][0]["status"] == "uncertain"
    assert result["replay"] == "unsafe"
    assert [c[0] for c in server.writes] == ["CREATE", "MOVE"]


def test_archive_accepts_500_uids_with_one_grouped_transfer_and_marker_pass(
    monkeypatch,
):
    runtime, server, _, _ = runtime_for(monkeypatch, "Saved")
    server.rows.append(b'() "/" "Saved"')
    uids = [str(uid) for uid in range(1, 501)]
    server.metadata = [f"{uid} (UID {uid})".encode() for uid in uids]

    check = runtime.check_operation(
        "archive_message", {"account": "me", "message_id": uids}
    )
    assert check["allowed"] is True
    assert server.calls == []

    result = runtime.archive_message("me", uids)
    assert result["ok"] is True
    metadata_fetches = [
        call for call in server.calls if call[0] == "FETCH" and call[2] == "(UID)"
    ]
    marker_fetches = [
        call for call in server.calls if call[0] == "FETCH" and call[2] == "(UID FLAGS)"
    ]
    moves = [call for call in server.writes if call[0] == "MOVE"]
    stores = [call for call in server.writes if call[0] == "STORE"]
    assert metadata_fetches == [("FETCH", ",".join(uids), "(UID)")]
    assert moves == [("MOVE", ",".join(uids), '"Saved"')]
    assert len(stores) == 1
    assert len(marker_fetches) == 1
    assert len(server.marked) == 500


def test_archive_rejects_501_uids_before_connecting_in_preview_and_execution(
    monkeypatch,
):
    runtime, server, _, _ = runtime_for(monkeypatch)
    uids = [str(uid) for uid in range(1, 502)]
    args = {"account": "me", "message_id": uids}

    preview = runtime.check_operation("archive_message", args)
    assert preview["allowed"] is False
    assert preview["why_not"] == "Archive accepts at most 500 UIDs per call"
    with pytest.raises(OperationError) as caught:
        runtime.archive_message("me", uids)
    assert caught.value.code == "validation_error"
    assert caught.value.domain_code == "invalid_arguments"
    assert server.calls == []


def test_ambiguous_copyuid_does_not_hide_independent_destination_mapping(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.rows.append(b'() "/" "Archives/2023"')
    server.metadata.extend(
        [
            b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")',
        ]
    )
    original = server.uid

    def conflicting_response(command, *args):
        result = original(command, *args)
        if command == "MOVE" and args[0] == "42":
            server.codes = [b"73 42 142", b"73 42 144"]
        return result

    monkeypatch.setattr(server, "uid", conflicting_response)
    rows = runtime.archive_message("me", ["42", "43"])["results"]

    assert isinstance(rows, list)
    assert rows[0]["status"] == "uncertain"
    assert "destination_message_id" not in rows[0]
    assert rows[1]["status"] == "moved"
    assert rows[1]["destination_message_id"] == "143"
    assert server.marked == {"143"}
    assert ("STORE", "143", "+FLAGS.SILENT", "(arbiter-archived)") in server.writes
    assert not any(
        call[0] == "STORE" and "142" in call[1].split(",") for call in server.writes
    )


def test_literal_archive_tolerates_unsolicited_uid_flags(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch, "Saved")
    server.rows.append(b'() "/" "Saved"')
    server.metadata = [
        b"1 (UID 42 FLAGS (\\Seen))",
        b"1 (UID 42)",
        b"2 (UID 43)",
    ]

    rows = runtime.archive_message("me", ["42", "43"])["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["moved", "moved"]
    assert ("FETCH", "42,43", "(UID)") in server.calls
    assert ("MOVE", "42,43", '"Saved"') in server.writes
    assert server.marked == {"142", "143"}


def test_archive_continues_after_tagged_bad_year_hierarchy_list(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata.append(b'2 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")')
    server.rows.append(b'() "/" "Archives/2023"')
    original = server.list

    def reject_missing_year(*args):
        if args:
            raise imaplib.IMAP4.error("LIST command error: BAD private LIST rejection")
        return original(*args)

    monkeypatch.setattr(server, "list", reject_missing_year)
    result = runtime.archive_message("me", ["42", "43"])
    rows = result["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["failed", "moved"]
    assert rows[0]["error"]["domain_code"] == "command_rejected"
    assert rows[0]["error"]["retry"]["replay"] == "safe"
    assert "private LIST rejection" not in str(result)
    assert ("MOVE", "43", '"Archives/2023"') in server.writes
    assert not any(call[0] == "MOVE" and call[1] == "42" for call in server.writes)


@pytest.mark.parametrize(
    "codes, mapped",
    [
        ([b"73 42 142"], True),
        ([None], False),
        ([b"73 42 142", b"73 42 144"], False),
    ],
)
def test_scalar_archive_uncertainty_includes_reliable_reconciliation_details(
    monkeypatch, codes, mapped
):
    runtime, server, _, _ = runtime_for(monkeypatch)
    original = server.uid

    def interrupt_move(command, *args):
        if command == "MOVE":
            server.codes = codes
            raise imaplib.IMAP4.abort("private connection loss")
        return original(command, *args)

    monkeypatch.setattr(server, "uid", interrupt_move)
    with pytest.raises(OperationError) as caught:
        runtime.archive_message("me", "42")

    error = caught.value
    assert error.domain_code == "connection_failed"
    assert error.replay == "unknown"
    assert error.details["destination_folder"] == "Archives/2022"
    if mapped:
        assert error.details["destination_message_id"] == "142"
        assert error.details["destination_uid_validity"] == "73"
    else:
        assert "destination_message_id" not in error.details
        assert "destination_uid_validity" not in error.details


def test_scalar_archive_preserves_stripped_uid_spelling(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)

    result = runtime.archive_message("me", " 00042 ")

    assert result["message_id"] == "00042"
    assert [call[1] for call in server.writes if call[0] == "MOVE"] == ["42"]


@pytest.mark.parametrize("with_mapping", [True, False])
@pytest.mark.parametrize("interruption", ["disconnect", "response_limit"])
def test_interrupted_archive_move_preserves_only_current_copyuid(
    monkeypatch, with_mapping, interruption
):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata.extend(
        [
            b'2 (UID 44 INTERNALDATE "12-Dec-2022 00:00:00 +0000")',
            b'3 (UID 43 INTERNALDATE "12-Dec-2023 00:00:00 +0000")',
        ]
    )
    server.rows.extend([b'() "/" "Archives/2022"', b'() "/" "Archives/2023"'])
    original = server.uid

    def interrupt(command_name, *args):
        if command_name == "MOVE" and args[0] == "42,44":
            server.codes = [b"73 42,44 142,144"] if with_mapping else [None]
            if interruption == "response_limit":
                server._response_limit_exceeded = True
                raise OperationError(
                    "upstream_protocol_error",
                    "IMAP server response exceeds the configured upstream limit.",
                    plugin="imap",
                    domain_code="response_too_large",
                    details={"max_response_bytes": 1024},
                    transient="no",
                    replay="unknown",
                )
            raise imaplib.IMAP4.abort("private connection loss")
        return original(command_name, *args)

    monkeypatch.setattr(server, "uid", interrupt)
    result = runtime.archive_message("me", ["42", "44", "43"])
    rows = result["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == [
        "uncertain",
        "uncertain",
        "unattempted",
    ]
    if with_mapping:
        assert [row["destination_message_id"] for row in rows[:2]] == ["142", "144"]
        assert [row["destination_uid_validity"] for row in rows[:2]] == ["73", "73"]
    else:
        assert all("destination_message_id" not in row for row in rows)
    assert rows[0]["error"]["domain_code"] == (
        "response_too_large"
        if interruption == "response_limit"
        else "connection_failed"
    )
    assert rows[2]["error"]["retry"]["replay"] == "safe"
    assert not any(call[0] in ("STORE", "EXPUNGE") for call in server.writes)
    assert not any(call[0] == "MOVE" and call[1] == "43" for call in server.writes)
    assert result["replay"] == "unsafe"


def test_initial_archive_interruptions_return_ordered_unattempted_rows(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    server.metadata.append(b'2 (UID 43 INTERNALDATE "12-Dec-2022 00:00:00 +0000")')

    def disconnected(*args):
        raise ConnectionResetError("private connection loss")

    monkeypatch.setattr(server, "list", disconnected)
    result = runtime.archive_message("me", ["42", "43"])
    rows = result["results"]

    assert isinstance(rows, list)
    assert [row["message_id"] for row in rows] == ["42", "43"]
    assert [row["status"] for row in rows] == ["unattempted", "unattempted"]
    assert [row["destination_folder"] for row in rows] == [
        "Archives/2022",
        "Archives/2022",
    ]
    assert all(row["error"]["retry"]["replay"] == "safe" for row in rows)
    assert result["replay"] == "safe"
    with pytest.raises(OperationError) as caught:
        runtime.archive_message("me", "42")
    assert caught.value.replay == "safe"
    assert not server.writes


def test_literal_archive_keeps_known_destination_on_initial_interruption(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch, "Saved")
    original = server.select

    def disconnected(name, readonly):
        if name == '"INBOX"':
            raise ConnectionResetError("private connection loss")
        return original(name, readonly)

    monkeypatch.setattr(server, "select", disconnected)
    result = runtime.archive_message("me", ["42", "43"])
    rows = result["results"]

    assert isinstance(rows, list)
    assert [row["status"] for row in rows] == ["unattempted", "unattempted"]
    assert [row["destination_folder"] for row in rows] == ["Saved", "Saved"]
    assert result["replay"] == "safe"
    assert not server.writes


def test_initial_archive_metadata_disconnect_returns_ordered_rows(monkeypatch):
    runtime, server, _, _ = runtime_for(monkeypatch)
    original = server.uid

    def disconnected(command, *args):
        if command == "FETCH" and args[1] == "(UID ENVELOPE INTERNALDATE)":
            raise ConnectionResetError("private connection loss")
        return original(command, *args)

    monkeypatch.setattr(server, "uid", disconnected)
    result = runtime.archive_message("me", ["42", "43"])
    rows = result["results"]

    assert isinstance(rows, list)
    assert [row["message_id"] for row in rows] == ["42", "43"]
    assert [row["status"] for row in rows] == ["unattempted", "unattempted"]
    assert all(row["destination_folder"] is None for row in rows)
    assert all(row["error"]["retry"]["replay"] == "safe" for row in rows)
    assert result["replay"] == "safe"
    assert not server.writes


RESTORE = {
    "account": "me",
    "folder": "Archives/2022",
    "message_id": "142",
    "uid_validity": "73",
}


@pytest.fixture
def restore(monkeypatch):
    runtime, server, config, policy = runtime_for(monkeypatch)
    policy.folders["Archives/*"] = IMAPFolderOperationPolicyConfig(
        unarchive=IMAPOperationDecision.allow
    )
    server.marked.add("142")
    return runtime, server, config, policy


@pytest.mark.parametrize(
    "change",
    [
        {"folder": None},
        {"folder": ""},
        {"folder": "Archives/old"},
        {"folder": "INBOX"},
        {"message_id": "1,2"},
        {"message_id": ["142"]},
        {"message_id": "0"},
        {"uid_validity": "4294967296"},
        {"uid_validity": "01"},
        {"uid_validity": 73},
    ],
)
def test_unarchive_requires_explicit_folder_and_one_id_pair(restore, change) -> None:
    runtime, server, _, _ = restore
    args = {**RESTORE, **change}
    assert runtime.check_operation("unarchive_message", args)["allowed"] is False
    with pytest.raises(OperationError):
        runtime.unarchive_message(**args)
    assert not server.calls


@pytest.mark.parametrize("denied", ["source", "unarchive"])
def test_unarchive_requires_source_access_and_separate_permission(
    restore, denied
) -> None:
    runtime, server, _, policy = restore
    policy.operation_defaults.move = True
    policy.operation_defaults.archive = IMAPOperationDecision.allow
    if denied == "unarchive":
        policy.folders.clear()
    else:
        policy.folder_access.rules.append(
            IMAPFolderAccessRuleConfig(deny_exact=RESTORE["folder"])
        )
    assert runtime.check_operation("unarchive_message", RESTORE)["allowed"] is False
    with pytest.raises(PluginPolicyError):
        runtime.unarchive_message(**RESTORE)
    assert not server.calls


def test_undo_eligibility_uses_destination_policy_and_verified_marker(restore) -> None:
    runtime, server, _, policy = restore
    server.marked.clear()
    assert runtime.archive_message("me", "42")["undo_available"] is True
    server.metadata += [b'2 (UID 43 INTERNALDATE "12-Dec-2022 00:00:00 +0000")']
    server.lost.add("143")
    rows = runtime.archive_message("me", ["43", "42"])["results"]
    assert [row["undo_available"] for row in rows] == [False, True]
    projection: Any = public_policy_config(policy)
    assert projection["operation_defaults"]["unarchive"] == "deny"
    assert projection["operation_defaults"]["undelete"] == "deny"
    del policy.folders["Archives/*"]
    result = runtime.archive_message("me", "42")
    assert result["managed"] is True and result["undo_available"] is False


MISSING = ("not_found", "message_not_found")
UNMANAGED = ("conflict", "archive_not_managed")
UNVERIFIED = ("upstream_protocol_error", "archive_flags_unverified")


@pytest.mark.parametrize(
    "rows, error",
    [
        ([None], MISSING),
        ([], MISSING),
        ([b"1 (UID 142 FLAGS ())"], UNMANAGED),
        ([b"1 (UID 142 FLAGS (arbiter-managed arbiter-deleted))"], UNMANAGED),
        ([rb"1 (UID 142 FLAGS (arbiter-archived \Deleted))"], UNMANAGED),
        ([b"1 (UID 141 FLAGS (arbiter-archived))", b"2 (UID 142 FLAGS ())"], UNMANAGED),
        (
            [b"1 (UID 142 FLAGS (arbiter-archived))", b"2 (UID 142 FLAGS ())"],
            UNVERIFIED,
        ),
        ([b"1 (UID 142 FLAGS (arbiter-archived)"], UNVERIFIED),
        ([b"1 (FLAGS (arbiter-archived))"], UNVERIFIED),
    ],
)
def test_unarchive_requires_verified_marker_for_exact_uid(restore, rows, error) -> None:
    runtime, server, _, _ = restore
    server.flag_rows = rows
    with pytest.raises(OperationError) as exc:
        runtime.unarchive_message(**RESTORE)
    assert (exc.value.code, exc.value.domain_code) == error
    assert exc.value.replay == "safe"
    assert server.calls == [
        ("SELECT", '"Archives/2022"'),
        ("FETCH", "142", "(UID FLAGS)"),
    ]


@pytest.mark.parametrize("reason", ["validity", "move", "mapping", "persistence"])
def test_unarchive_preflight_refuses_before_any_write(restore, reason) -> None:
    runtime, server, _, _ = restore
    if reason == "validity":
        server.validity = b"74"
    elif reason == "persistence":
        server.permanent = rb"(\Seen)"
    else:
        server.capabilities = ("UIDPLUS",) if reason == "move" else ("MOVE",)
    with pytest.raises(OperationError) as exc:
        runtime.unarchive_message(**RESTORE)
    assert exc.value.replay == "safe"
    assert not server.writes


@pytest.mark.parametrize(
    "problem, outcome, cleanup",
    [
        ("bad_mapping", "uncertain", "unattempted"),
        ("move_lost", "uncertain", "unattempted"),
        ("uidvalidity", "moved", "unattempted"),
        ("rejected", "moved", "failed"),
        ("lost", "moved", "uncertain"),
        ("retained", "moved", "failed"),
        ("verification", "moved", "uncertain"),
    ],
)
@pytest.mark.parametrize("undelete", [False, True])
def test_restore_partial_results(
    restore, trash, undelete, monkeypatch, problem, outcome, cleanup
) -> None:
    if undelete:
        runtime, server, _ = trash
        server.marked.add("142")
        operation, args = runtime.undelete_message, TRASH
    else:
        runtime, server, _, _ = restore
        operation, args = runtime.unarchive_message, RESTORE
    original = server.uid

    def respond(command, *args):
        if command == "MOVE":
            if problem == "bad_mapping":
                server.mapping["142"] = b"73 141 242"
            if problem == "uidvalidity":
                server.validity = b"74"
            reply = original(command, *args)
            if problem == "move_lost":
                raise imaplib.IMAP4.abort("private")
            return reply
        if command == "STORE":
            assert args == ("242", "-FLAGS.SILENT", f"({server.marker.lower()})")
            if problem == "retained":
                return "OK", []
            if problem == "lost":
                raise TimeoutError("private")
            if problem == "rejected":
                return "NO", [b"private"]
        if command == "FETCH" and args[0] == "242" and problem == "verification":
            return "OK", [None]
        return original(command, *args)

    monkeypatch.setattr(server, "uid", respond)
    with pytest.raises(OperationError) as failure:
        operation(**args)
    error = failure.value
    assert error.code == "partial_failure" and error.replay == "unsafe"
    assert error.details["status"] == outcome
    assert error.details["marker_cleanup"] == cleanup
    assert "private" not in str(error.to_dict())
    if problem != "bad_mapping":
        assert error.details["destination_message_id"] == "242"
    if cleanup == "unattempted":
        assert server.writes == [("MOVE", "142", '"INBOX"')]


@pytest.mark.parametrize(
    "kind", [IMAPFolderKind.ARCHIVE, IMAPFolderKind.ACTIVE_ARCHIVE]
)
def test_unarchive_policy_preview_and_restore_without_move(restore, kind) -> None:
    runtime, server, config, _ = restore
    config.folders = {RESTORE["folder"]: IMAPFolderConfig(kind=kind)}
    check = runtime.check_operation("unarchive_message", RESTORE)
    assert check["allowed"] is True
    assert check["evidence"]["origin_check_pending"]
    assert check["evidence"]["destination_policy_pending"]
    assert check["evidence"]["marker_verification_pending"]
    with pytest.raises(PluginPolicyError):
        runtime.move_message("me", "142", "INBOX", folder=RESTORE["folder"])
    assert not server.calls
    result = runtime.unarchive_message(**RESTORE)
    assert (
        result["ok"]
        and result["status"] == "moved"
        and result["marker_cleanup"] == "cleared"
    )
    assert result["destination_message_id"] == "242"
    assert result["destination_uid_validity"] == "73"
    assert server.calls == [
        ("SELECT", '"Archives/2022"'),
        ("FETCH", "142", "(UID FLAGS)"),
        ("MOVE", "142", '"INBOX"'),
        ("SELECT", '"INBOX"'),
        ("STORE", "242", "-FLAGS.SILENT", "(arbiter-archived)"),
        ("FETCH", "242", "(UID FLAGS)"),
    ]


TRASH = {**RESTORE, "folder": "Trash"}


@pytest.fixture
def trash(monkeypatch):
    runtime, server, config, policy = runtime_for(monkeypatch)
    config.folders["Trash"] = IMAPFolderConfig(kind=IMAPFolderKind.TRASH)
    policy.folders["INBOX"].delete = IMAPOperationDecision.allow
    policy.folders["Trash"] = IMAPFolderOperationPolicyConfig(
        undelete=IMAPOperationDecision.allow
    )
    server.rows.append(b'() "/" "Trash"')
    server.marker = "Arbiter-Deleted"
    return runtime, server, policy


@pytest.mark.parametrize("reason", ["permission", "kind", "source", "uid", "validity"])
def test_undelete_denied_before_connecting(trash, reason) -> None:
    runtime, server, policy = trash
    args = dict(TRASH)
    if reason == "permission":
        policy.operation_defaults.move = True
        policy.operation_defaults.unarchive = IMAPOperationDecision.allow
        del policy.folders["Trash"]
    elif reason == "kind":
        args["folder"] = "Archives/2022"
        policy.operation_defaults.undelete = IMAPOperationDecision.allow
    elif reason == "source":
        policy.folder_access.rules.append(
            IMAPFolderAccessRuleConfig(deny_exact="Trash")
        )
    else:
        args["message_id" if reason == "uid" else "uid_validity"] = "0"
    assert not runtime.check_operation("undelete_message", args)["allowed"]
    with pytest.raises(OperationError):
        runtime.undelete_message(**args)
    assert not server.calls


@pytest.mark.parametrize(
    "flags",
    [
        b"",
        b"arbiter-archived",
        rb"\Draft arbiter-managed",
        rb"\Deleted arbiter-deleted",
    ],
)
def test_undelete_requires_its_own_marker(trash, flags) -> None:
    runtime, server, _ = trash
    server.flag_rows = [b"1 (UID 142 FLAGS (" + flags + b"))"]
    with pytest.raises(OperationError) as exc:
        runtime.undelete_message(**TRASH)
    assert exc.value.domain_code == "trash_not_managed"
    assert not server.writes


def test_undelete_rechecks_validity_and_policy(trash) -> None:
    runtime, server, policy = trash
    del policy.folders["Trash"]
    result = runtime.delete_message("me", "42")
    assert result["managed"] and not result["undo_available"]
    policy.operation_defaults.undelete = IMAPOperationDecision.allow
    assert runtime.check_operation("undelete_message", TRASH)["allowed"]
    server.calls.clear()
    with pytest.raises(OperationError) as exc:
        runtime.undelete_message(**{**TRASH, "uid_validity": "74"})
    assert exc.value.replay == "safe" and not server.writes
    assert runtime.undelete_message(**TRASH)["marker_cleanup"] == "cleared"


@pytest.mark.parametrize(
    "problem, expected_domain_code",
    [
        ("marked", "trash_not_managed"),
        ("unverified", "trash_flags_unverified"),
    ],
)
def test_generic_move_into_trash_refuses_stale_or_unverified_marker(
    trash, problem, expected_domain_code
) -> None:
    runtime, server, _ = trash
    if problem == "marked":
        server.marked.add("42")
    else:
        server.flag_rows = [b"1 (UID 42)"]

    with pytest.raises(OperationError) as exc:
        runtime.move_message("me", "42", "Trash", folder="INBOX")

    assert exc.value.domain_code == expected_domain_code
    assert exc.value.replay == "safe"
    assert server.calls == [
        ("SELECT", '"INBOX"'),
        ("FETCH", "42", "(UID FLAGS)"),
    ]


def test_generic_unmarked_move_into_trash_remains_allowed(trash) -> None:
    runtime, server, _ = trash

    runtime.move_message("me", "42", "Trash", folder="INBOX")

    assert server.calls == [
        ("SELECT", '"INBOX"'),
        ("FETCH", "42", "(UID FLAGS)"),
        ("MOVE", "42", '"Trash"'),
    ]
    assert not server.marked


@pytest.mark.parametrize(
    "scenario, expected_code, expected_domain_code, expected_replay",
    [
        ("move_bad", "upstream_rejected", "command_rejected", "safe"),
        ("copy_bad", "upstream_rejected", "command_rejected", "safe"),
        ("copy_no", "upstream_rejected", "command_rejected", "safe"),
        ("move_no", "partial_failure", "delete_move_uncertain", "unsafe"),
    ],
)
def test_delete_move_rejection_classification(
    trash,
    monkeypatch,
    scenario,
    expected_code,
    expected_domain_code,
    expected_replay,
) -> None:
    runtime, server, _ = trash
    if scenario in {"copy_bad", "copy_no"}:
        server.capabilities = ("UIDPLUS",)
    original = server.uid

    def reject(command, *args):
        if scenario == "move_bad" and command == "MOVE":
            server.calls.append((command, *args))
            return "BAD", [b"invalid syntax"]
        if scenario == "move_no" and command == "MOVE":
            server.calls.append((command, *args))
            return "NO", [b"permission denied"]
        if scenario == "copy_bad" and command == "COPY":
            server.calls.append((command, *args))
            raise imaplib.IMAP4.error("UID command error: BAD invalid syntax")
        if scenario == "copy_no" and command == "COPY":
            server.calls.append((command, *args))
            return "NO", [b"[NOPERM] permission denied"]
        return original(command, *args)

    monkeypatch.setattr(server, "uid", reject)

    with pytest.raises(OperationError) as exc:
        runtime.delete_message("me", "42")

    assert exc.value.code == expected_code
    assert exc.value.domain_code == expected_domain_code
    assert exc.value.replay == expected_replay
    assert not any(call[0] in {"STORE", "EXPUNGE"} for call in server.calls)
    assert not server.marked


@pytest.mark.parametrize("problem", ["unknown", "wrong_uid", "stale", "lost", "copy"])
def test_trash_move_reports_mapping_and_management_separately(trash, problem) -> None:
    runtime, server, _ = trash
    if problem == "copy":
        server.capabilities = ("UIDPLUS",)
    elif problem == "lost":
        server.lost.add("142")
    else:
        server.mapping["42"] = {
            "unknown": b"",
            "wrong_uid": b"73 41 142",
            "stale": b"74 42 142",
        }[problem]
    if problem in {"unknown", "wrong_uid"}:
        with pytest.raises(OperationError) as exc:
            runtime.delete_message("me", "42")
        assert exc.value.code == "partial_failure"
        assert exc.value.domain_code == "delete_mapping_unknown"
        assert exc.value.replay == "unsafe"
        assert exc.value.details["status"] == "uncertain"
        assert not any(call[0] == "STORE" for call in server.calls)
        return
    result = runtime.delete_message("me", "42")
    assert result["status"] == "moved"
    assert not result["undo_available"]
    assert result["managed"] is (problem == "copy")
    assert result["destination_message_id"] == "142"
    assert result["destination_uid_validity"] == ("74" if problem == "stale" else "73")
    if problem not in {"copy", "lost"}:
        assert server.writes == [("MOVE", "42", '"Trash"')]


def test_move_only_delete_reports_confirmed_move_without_mapping(trash) -> None:
    runtime, server, _ = trash
    server.capabilities = ("MOVE",)

    result = runtime.delete_message("me", "42")

    assert result["status"] == "moved"
    assert not result["managed"] and not result["undo_available"]
    assert "destination_message_id" not in result
    assert server.writes == [("MOVE", "42", '"Trash"')]


@pytest.mark.parametrize("stage", ["MOVE", "STORE"])
def test_trash_disconnect_preserves_confirmed_progress(
    trash, monkeypatch, stage
) -> None:
    runtime, server, _ = trash
    original = server.uid

    def disconnect(command, *args):
        result = original(command, *args)
        if command == stage:
            raise TimeoutError()
        return result

    monkeypatch.setattr(server, "uid", disconnect)
    if stage == "MOVE":
        with pytest.raises(OperationError) as exc:
            runtime.delete_message("me", "42")
        assert exc.value.domain_code == "delete_move_uncertain"
        assert exc.value.replay == "unsafe"
        assert exc.value.details["destination_message_id"] == "142"
        assert not server.marked
    else:
        result = runtime.delete_message("me", "42")
        assert result["status"] == "moved" and not result["managed"]
        assert not result["undo_available"]


@pytest.mark.parametrize("operation", ["unarchive", "undelete"])
def test_denied_inbox_blocks_only_fallback(request, operation):
    runtime, server, *_, policy = request.getfixturevalue(
        "restore" if operation == "unarchive" else "trash"
    )
    args = RESTORE if operation == "unarchive" else TRASH
    server.marked.add("142")
    policy.folder_access.rules.append(IMAPFolderAccessRuleConfig(deny_exact="inbox"))
    name = operation + "_message"
    assert runtime.check_operation(name, args)["evidence"]["destination_policy_pending"]
    with pytest.raises(PluginPolicyError):
        getattr(runtime, name)(**args)
    assert not server.writes


@pytest.fixture
def annotated(restore):
    runtime, server, _, policy = restore
    server.capabilities += ("ANNOTATE-EXPERIMENT-1",)
    server.rows.append(b'() "/" "Work"')
    return runtime, server, policy


@pytest.mark.parametrize(
    "problem", ["denied", "missing", "noselect", "same", "invalid", "unknown_support"]
)
def test_bad_origin_never_redirects_to_inbox(annotated, problem):
    runtime, server, policy = annotated
    if problem == "denied":
        policy.folder_access.rules.append(IMAPFolderAccessRuleConfig(deny_exact="Work"))
    elif problem == "missing":
        server.rows.pop()
    elif problem == "noselect":
        server.rows[-1] = rb'(\Noselect) "/" "Work"'
    elif problem == "same":
        server.rows.append(b'() "/" "Archives/2022"')
        server.origin = rb'"\"Archives/2022\""'
    elif problem == "invalid":
        server.origin = rb'"\"Work\\n\""'
    else:
        server.annotations = None
    with pytest.raises(OperationError) as failure:
        runtime.unarchive_message(**RESTORE)
    assert failure.value.replay == "safe" and not server.writes
    assert "Work" not in str(failure.value.to_dict())


@pytest.mark.parametrize(
    "problem", ["rejected", "lost", "read-only", "stale", "ambiguous"]
)
def test_origin_failure_keeps_move_without_granting_management(annotated, problem):
    runtime, server, _ = annotated
    server.marked.clear()
    if problem == "rejected":
        server.reject_origin = True
    elif problem == "lost":
        server.origin = b"NIL"
    elif problem == "read-only":
        server.annotations = b"READ-ONLY"
    elif problem == "ambiguous":
        server.mapping["42"] = b"73 43 142"
    else:
        server.validity = b"74"
    result = runtime.archive_message("me", ["42"])["results"][0]
    assert result["status"] == ("uncertain" if problem == "ambiguous" else "moved")
    assert not result["managed"] and not result["undo_available"]
    if problem in ("stale", "ambiguous"):
        assert not any(call[0] == "STORE" for call in server.writes)
    else:
        assert result["origin_status"] == "unverified"
    assert all("+FLAGS.SILENT" not in call for call in server.writes)


@pytest.mark.parametrize("operation", ["archive", "delete"])
@pytest.mark.parametrize("access", [b"READ-ONLY", b"2048"])
def test_inherited_marker_cannot_restore_to_stale_origin(request, operation, access):
    runtime, server, *_ = request.getfixturevalue(
        "annotated" if operation == "archive" else "trash"
    )
    server.capabilities = ("UIDPLUS", "MOVE", "ANNOTATE-EXPERIMENT-1")
    server.marked = {"42"}
    server.annotations = access
    server.reject_origin = True
    result = getattr(runtime, operation + "_message")("me", "42")
    assert result["status"] == "moved" and result["origin_status"] == "unverified"
    assert not result["managed"] and not result["undo_available"]
    assert result["destination_message_id"] not in server.marked
    with pytest.raises(OperationError) as failure:
        if operation == "archive":
            runtime.unarchive_message(**RESTORE)
        else:
            runtime.undelete_message(**TRASH)
    assert failure.value.domain_code in {"archive_not_managed", "trash_not_managed"}
    assert sum(call[0] == "MOVE" for call in server.writes) == 1


def test_read_only_confirmed_absence_allows_marker_and_fallback(annotated):
    runtime, server, _ = annotated
    server.marked.clear()
    server.annotations = b"READ-ONLY"
    server.origin = b"NIL"
    result = runtime.archive_message("me", "42")
    assert result["origin_status"] == "absent" and result["undo_available"]
    assert runtime.unarchive_message(**RESTORE)["destination_folder"] == "INBOX"
    assert not any("ANNOTATION" in call for call in server.writes)


@pytest.mark.parametrize("rejected", [False, True])
def test_failed_origin_cleanup_reports_marker_cleared_and_move_complete(
    annotated, rejected
):
    runtime, server, policy = annotated
    policy.folder_access.rules.append(IMAPFolderAccessRuleConfig(deny_exact="INBOX"))
    server.reject_origin = rejected
    with pytest.raises(OperationError) as failure:
        runtime.unarchive_message(**RESTORE)
    error = failure.value
    assert (
        error.domain_code == "unarchive_cleanup_incomplete" and error.replay == "unsafe"
    )
    assert (
        error.details["status"] == "moved"
        and error.details["destination_folder"] == "Work"
    )
    assert error.details["marker_cleanup"] == "cleared"
    assert error.details["origin_cleanup"] == ("uncertain" if rejected else "failed")
    assert server.writes[0] == ("MOVE", "142", '"Work"')


def test_trash_copy_records_origin_after_source_cleanup(trash):
    runtime, server, _ = trash
    server.capabilities = ("UIDPLUS", "ANNOTATE-EXPERIMENT-1")
    server.origin = rb'"\"INBOX\""'
    result = runtime.delete_message("me", "42")
    assert result["origin_status"] == "verified" and result["managed"]
    assert not result["undo_available"]
    index = server.writes.index(("EXPUNGE", "42"))
    assert server.writes[index + 1] == (
        "STORE",
        "142",
        "-FLAGS.SILENT",
        "(arbiter-deleted)",
    )
    assert server.writes[index + 2][:3] == ("STORE", "142", "ANNOTATION")
    assert "/vendor/arbiter/trash-origin" in server.writes[index + 2][3]


@pytest.fixture
def quarantine(monkeypatch):
    runtime, server, config, policy = runtime_for(monkeypatch, template="Archive")
    config.folders["Isolation"] = IMAPFolderConfig(kind=IMAPFolderKind.QUARANTINE)
    policy.folders["INBOX"].quarantine = IMAPOperationDecision.allow
    server.rows.append(b'() "/" "Isolation"')
    server.capabilities += ("OBJECTID",)
    return runtime, server, config, policy


@pytest.mark.parametrize(
    "name", ["INBOX", "inbox", "*", "Bad?", "Q[1]", "Q/{year}", " ", "Inbox.Also"]
)
def test_quarantine_requires_one_literal_nondefault_folder(quarantine, name):
    _, _, config, policy = quarantine
    if name != "Inbox.Also":
        del config.folders["Isolation"]
    config.folders[name] = IMAPFolderConfig(kind=IMAPFolderKind.QUARANTINE)
    with pytest.raises(ConfigCheckError, match="QUARANTINE"):
        IMAPServicePlugin().check_config(
            accounts={"me": config}, policies={"bot": policy}
        )


@pytest.mark.parametrize("message_id", [None, ["1"], "0", "4294967296", "42,43", "1:*"])
def test_quarantine_validates_one_uid_before_connecting(quarantine, message_id):
    runtime, server, _, _ = quarantine
    with pytest.raises(OperationError):
        runtime.quarantine_message("me", message_id)
    assert not server.calls


def test_quarantine_permission_and_route_are_independent(quarantine):
    runtime, server, config, policy = quarantine
    policy.operation_defaults.move = True
    policy.operation_defaults.delete = IMAPOperationDecision.allow
    policy.operation_defaults.folder_append = IMAPOperationDecision.allow
    for call in [
        lambda: runtime.quarantine_message("me", "42", "Work"),
        lambda: runtime.get_message("me", "42", "isolation"),
        lambda: runtime.search_messages("me", folder="Isolation", query="x"),
        lambda: runtime.list_messages("me", "Isolation"),
        lambda: runtime.move_message("me", "42", "Isolation"),
        lambda: runtime.move_message("me", "42", "Work", "Isolation"),
        lambda: runtime.delete_message("me", "42", "Isolation", permanent=True),
        lambda: runtime.append_message(
            account="me", folder="Isolation", message="test"
        ),
    ]:
        with pytest.raises(PluginPolicyError):
            call()
    args = {"account": "me", "message_id": "42"}
    assert runtime.check_operation("quarantine_message", args)["allowed"]
    del config.folders["Isolation"]
    assert not runtime.check_operation("quarantine_message", args)["allowed"]
    with pytest.raises(OperationError, match="QUARANTINE"):
        runtime.quarantine_message("me", "42")
    assert not server.calls


@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "ambiguous",
        "noselect",
        "special",
        "move",
        "mapping",
        "identity",
        "deleted",
        "no_search",
    ],
)
def test_quarantine_preflight_refuses_before_writing(quarantine, problem):
    runtime, server, _, _ = quarantine
    if problem == "missing":
        server.rows.pop()
    elif problem == "ambiguous":
        server.rows.append(b'() "/" "ISOLATION"')
    elif problem in ("noselect", "special"):
        flag = "Noselect" if problem == "noselect" else "All"
        server.rows[-1] = f'(\\{flag}) "/" "Isolation"'.encode()
    elif problem == "deleted":
        server.flag_rows = [rb"1 (UID 42 FLAGS (\Deleted))"]
    elif problem == "no_search":
        server.search_result = None
    else:
        missing = {"move": "MOVE", "mapping": "UIDPLUS", "identity": "OBJECTID"}[
            problem
        ]
        server.capabilities = tuple(c for c in server.capabilities if c != missing)
    with pytest.raises(OperationError) as exc:
        runtime.quarantine_message("me", "42")
    assert exc.value.replay == "safe" and not server.writes


@pytest.mark.parametrize(
    "value", [None, [], b"", b"x\r\n", b"\x00", b"\xff", b"a" * 256]
)
def test_quarantine_rejects_invalid_guid(value):
    with pytest.raises(OperationError, match="Invalid cross-folder"):
        message_identity("X-GUID", value)


def test_quarantine_quotes_maildir_guid():
    assert message_identity("X-GUID", rb'a.b"c\d,S=1') == r'"a.b\"c\\d,S=1"'


@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "wrong_uid",
        "ignored_not",
        "no_response",
        "rejected",
        "changed",
        "undo",
    ],
)
def test_quarantine_requires_verified_guid(quarantine, monkeypatch, problem):
    runtime, server, _, _ = quarantine
    server.capabilities = ("MOVE", "UIDPLUS")
    original = server.uid

    def respond(command, *args):
        if command == "FETCH" and args[1] == "(UID X-GUID)":
            uid = args[0]
            guid = "changed" if problem == "changed" and uid == "142" else "a.b,S=1"
            return "OK", [f"1 (UID {uid} X-GUID {guid})".encode()]
        if command == "SEARCH" and args[1] == "UID":
            uid = args[2].encode()
            assert args[-2:] == ("X-GUID", '"a.b,S=1"')
            if "NOT" in args:
                if problem == "no_response":
                    return "OK", [None]
                return "OK", [uid if problem == "ignored_not" else b""]
            if problem == "rejected":
                return "NO", []
            if problem == "missing" or (problem == "undo" and uid == b"142"):
                return "OK", [b""]
            return "OK", [b"43" if problem == "wrong_uid" else uid]
        return original(command, *args)

    monkeypatch.setattr(server, "uid", respond)
    if problem == "undo":
        receipt = runtime.quarantine_message("me", "42")["receipt"]
        with pytest.raises(OperationError, match="Cannot verify X-GUID"):
            runtime.undo_quarantine("me", receipt)
        assert runtime.check_operation(
            "undo_quarantine", {"account": "me", "receipt": receipt}
        )["allowed"]
        assert server.writes == [("MOVE", "42", '"Isolation"')]
        return
    with pytest.raises(OperationError) as exc:
        runtime.quarantine_message("me", "42")
    if problem == "changed":
        assert exc.value.domain_code == "quarantine_move_uncertain"
        assert exc.value.replay == "unsafe"
        assert server.writes == [("MOVE", "42", '"Isolation"')]
    else:
        assert exc.value.replay == "safe" and not server.writes


@pytest.mark.parametrize(
    "problem",
    [
        "bad",
        "no",
        "abort",
        "no_mapping",
        "wrong_uid",
        "wrong_validity",
        "identity",
        "unlisted",
    ],
)
def test_quarantine_move_error_truth(quarantine, monkeypatch, problem):
    runtime, server, _, _ = quarantine
    server.mapping["42"] = {
        "no_mapping": b"",
        "wrong_uid": b"73 41 142",
        "wrong_validity": b"74 42 142",
        "identity": b"73 42 143",
    }.get(problem, b"73 42 142")
    original = server.uid

    def uid(command, *args):
        if command == "MOVE" and problem in ("bad", "no", "abort"):
            server.calls.append((command, *args))
            if problem == "abort":
                raise imaplib.IMAP4.abort("disconnected")
            return problem.upper(), []
        if command == "SEARCH" and problem == "unlisted":
            return "OK", [b""]
        return original(command, *args)

    monkeypatch.setattr(server, "uid", uid)
    with pytest.raises(OperationError) as exc:
        runtime.quarantine_message("me", "42")
    if problem == "bad":
        assert (exc.value.domain_code, exc.value.replay) == ("command_rejected", "safe")
    else:
        assert (exc.value.domain_code, exc.value.replay) == (
            "quarantine_move_uncertain",
            "unsafe",
        )
    assert server.writes == [("MOVE", "42", '"Isolation"')]
    if problem == "unlisted":
        assert ("FETCH", "142", "(UID EMAILID)") in server.calls


@pytest.mark.parametrize("invalid", [False, True])
def test_quarantine_archive_distinguishes_absent_uid_from_invalid_identity(
    quarantine, monkeypatch, invalid
):
    runtime, server, _, _ = quarantine
    server.search_result = b"199"
    server.rows.append(b'() "/" "Archive"')
    server.metadata = [b"1 (UID 42)"]
    original = server.uid

    def respond(command, *args):
        if command == "FETCH" and args == ("42,43", "(UID EMAILID)"):
            server.calls.append((command, *args))
            rows = [b"1 (UID 42 EMAILID (M42))"]
            if invalid:
                rows.append(b"2 (UID 43)")
            return "OK", rows
        return original(command, *args)

    monkeypatch.setattr(server, "uid", respond)
    batch = runtime.archive_message("me", ["42", "43"])["results"]
    if invalid:
        assert [item["status"] for item in batch] == ["unattempted", "unattempted"]
        assert not server.writes
    else:
        assert [item["status"] for item in batch] == ["moved", "missing"]
        assert ("MOVE", "42", '"Archive"') in server.writes
    assert [
        call
        for call in server.calls
        if call[0] in ("FETCH", "MOVE") and "43" in call[1].split(",")
    ] == [("FETCH", "42,43", "(UID EMAILID)")]


def test_quarantine_other_view_denied_for_every_uid_path(quarantine):
    runtime, server, config, _ = quarantine
    server.search_result = b"142"
    client = runtime._make_client(config)
    args = {"folder": "INBOX", "uid": "42"}
    for call in [
        lambda: client.get_message(**args),
        lambda: client.get_raw_message(**args),
        lambda: client.get_attachment(**args, attachment_id="1"),
        lambda: client.read_reply_source(**args),
        lambda: client.mark_answered(**args, uid_validity="73"),
        lambda: client.get_message_flags(**args),
        lambda: client.mark_message_read(**args, read=True),
        lambda: client.update_message_flags(
            **args, add_flags=["SEEN"], remove_flags=[]
        ),
        lambda: client.move_message(
            source_folder="INBOX", uid="42", destination_folder="Work"
        ),
        lambda: client.delete_message(**args),
        lambda: client.move_to_trash(**args, trash="Trash"),
        lambda: client.read_draft_flags(**args),
        lambda: client.change_managed_draft(
            **args, uid_validity="73", trash="Trash", replacement=None, flags=[]
        ),
        lambda: runtime.archive_message("me", "42"),
    ]:
        with pytest.raises(PluginPolicyError) as exc:
            call()
        assert exc.value.domain_code == "message_access_denied"
    with pytest.raises(OperationError):
        runtime.quarantine_message("me", "42")
    assert not server.writes
    assert all(
        call[-1] in ("(UID EMAILID)", "(UID FLAGS)")
        for call in server.calls
        if call[0] == "FETCH"
    )


def test_quarantine_undo_rechecks_policy_account_and_validity(quarantine):
    runtime, server, config, policy = quarantine
    runtime._accounts["other"] = config
    receipt = runtime.quarantine_message("me", "42")["receipt"]
    with pytest.raises(OperationError, match="invalid"):
        runtime.undo_quarantine("other", receipt)
    policy.folders["INBOX"].quarantine = IMAPOperationDecision.deny
    with pytest.raises(PluginPolicyError):
        runtime.undo_quarantine("me", receipt)
    policy.folders["INBOX"].quarantine = IMAPOperationDecision.allow
    server.validity = b"81"
    with pytest.raises(OperationError, match="UIDVALIDITY"):
        runtime.undo_quarantine("me", receipt)
    assert len(server.writes) == 1
    server.validity = b"73"
    assert runtime.check_operation(
        "undo_quarantine", {"account": "me", "receipt": receipt}
    )["allowed"]
    assert runtime.undo_quarantine("me", receipt)["destination_message_id"] == "242"
    assert server.writes[-1] == ("MOVE", "142", '"INBOX"')


@pytest.mark.parametrize(
    "seconds,elapsed,new_seconds",
    [(120, 120, 240), (120, 10, 10), (2, 2, 2), (120, 0, 0), (10**309, 1, 1)],
)
def test_quarantine_receipt_expires_without_extension(
    quarantine, monkeypatch, seconds, elapsed, new_seconds
):
    runtime, server, config, _ = quarantine
    config.quarantine_undo_seconds = seconds
    monkeypatch.setattr("arbiter_imap.quarantine.monotonic", lambda: 5.0)
    receipt = runtime.quarantine_message("me", "42")["receipt"]
    config.quarantine_undo_seconds = new_seconds
    monkeypatch.setattr("arbiter_imap.quarantine.monotonic", lambda: 5 + elapsed)
    server.calls.clear()
    with pytest.raises(OperationError, match="expired"):
        runtime.undo_quarantine("me", receipt)
    assert not server.calls


def test_quarantine_reports_time_left_after_logout(quarantine, monkeypatch):
    runtime, _, config, _ = quarantine
    config.quarantine_undo_seconds = 30
    clock = iter([0, 25.4, 30])
    monkeypatch.setattr("arbiter_imap.quarantine.monotonic", lambda: next(clock))
    result = runtime.quarantine_message("me", "42")
    assert result["undo_window_seconds"] == 5
    with pytest.raises(OperationError, match="expired"):
        runtime.undo_quarantine("me", result["receipt"])


def test_quarantine_receipt_expires_during_preflight(quarantine, monkeypatch):
    runtime, server, _, _ = quarantine
    monkeypatch.setattr("arbiter_imap.quarantine.monotonic", lambda: 0)
    receipt = runtime.quarantine_message("me", "42")["receipt"]
    clock = iter([119, 120])
    monkeypatch.setattr("arbiter_imap.quarantine.monotonic", lambda: next(clock))
    with pytest.raises(OperationError, match="expired"):
        runtime.undo_quarantine("me", receipt)
    assert len(server.writes) == 1


def test_quarantine_no_undo_and_invalid_window(quarantine):
    runtime, _, config, policy = quarantine
    config.quarantine_undo_seconds = 0
    result = runtime.quarantine_message("me", "42")
    assert not result["undo_available"] and "receipt" not in result
    config.quarantine_undo_seconds = -1
    with pytest.raises(ConfigCheckError, match="quarantine_undo_seconds"):
        IMAPServicePlugin().check_config(
            accounts={"me": config}, policies={"bot": policy}
        )


@pytest.mark.parametrize(
    "row",
    [
        None,
        b"1 (UID 142 EMAILID NIL)",
        b"1 (UID 141 EMAILID (M42))",
        b"1 (UID 142 EMAILID (a b))",
    ],
)
def test_quarantine_unverified_membership_blocks_access(quarantine, monkeypatch, row):
    runtime, server, _, _ = quarantine
    server.search_result = b"142"
    original = server.uid

    def broken(command, *args):
        if command == "FETCH":
            return "OK", [row]
        return original(command, *args)

    monkeypatch.setattr(server, "uid", broken)
    with pytest.raises(OperationError) as exc:
        runtime.get_message("me", "42")
    assert exc.value.domain_code == "quarantine_unavailable"
    assert ("EXAMINE", '"INBOX"') not in server.calls


def test_quarantine_undo_consumes_receipt_even_on_lost_response(
    quarantine, monkeypatch
):
    runtime, server, _, _ = quarantine
    receipt = runtime.quarantine_message("me", "42")["receipt"]
    original = server.uid

    def drop(command, *args):
        result = original(command, *args)
        if command == "MOVE":
            raise imaplib.IMAP4.abort("lost response")
        return result

    monkeypatch.setattr(server, "uid", drop)
    with pytest.raises(OperationError) as exc:
        runtime.undo_quarantine("me", receipt)
    assert exc.value.replay == "unsafe"
    with pytest.raises(OperationError, match="already used"):
        runtime.undo_quarantine("me", receipt)
    assert len(server.writes) == 2

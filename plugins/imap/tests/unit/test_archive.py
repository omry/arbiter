from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
import time
from typing import Any

import pytest

from arbiter_imap import IMAPRuntime, IMAPServicePlugin
from arbiter_imap.archive import archive_year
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
from arbiter_imap.discovery import public_policy_config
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
        self.roots = [b'() "/" ""']

    def select(self, name, readonly):
        assert readonly is False
        self.calls.append(("SELECT", name))
        return "OK", [b"1"]

    def list(self, *args):
        if args:
            self.calls.append(("LIST", *args))
            return "OK", self.roots
        self.calls.append(("LIST",))
        return "OK", self.rows

    def uid(self, command, *args):
        self.calls.append((command, *args))
        return "OK", self.metadata if command == "FETCH" else [b""]

    def create(self, name):
        self.calls.append(("CREATE", name))
        return self.create_status, [b"private upstream text"]

    @property
    def writes(self):
        return [
            call for call in self.calls if call[0] not in ("SELECT", "FETCH", "LIST")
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
    }
    assert server.calls == [
        ("SELECT", '"INBOX"'),
        ("FETCH", "42", "(UID ENVELOPE INTERNALDATE)"),
        ("LIST",),
        ("LIST", f'"{name}"', '""'),
        ("CREATE", f'"{name}"'),
        ("MOVE", "42", f'"{name}"'),
    ]
    with pytest.raises(PluginPolicyError):
        runtime.move_message("me", "42", name)
    assert len(server.calls) == 6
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
    assert server.writes == [("MOVE", "42", f'"{name}"')]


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
        assert server.writes[-1] == ("MOVE", "42", '"Archives/2022"')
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

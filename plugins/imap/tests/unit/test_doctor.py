from __future__ import annotations

from contextlib import nullcontext
from collections.abc import Sequence

import pytest

from arbiter_server.errors import OperationError
from arbiter_imap import IMAPRuntime
from arbiter_imap.client import IMAPClient
from arbiter_imap.config import (
    IMAPAccessPolicyConfig,
    IMAPConfig,
    IMAPFolderAccessRuleConfig,
    IMAPFolderCreationRuleConfig,
    IMAPFolderConfig,
    IMAPFolderKind,
    IMAPOperationDecision,
)


class MailboxServer:
    capabilities = ("IMAP4REV1",)

    def __init__(self) -> None:
        self.folders = {"INBOX": ""}
        self.creates: list[str] = []
        self.refuse: set[str] = set()
        self.hierarchy = [b'() "/" ""']

    def noop(self) -> tuple[str, list[bytes]]:
        return "OK", []

    def select(self, mailbox: str, *, readonly: bool) -> tuple[str, list[bytes]]:
        assert readonly
        assert mailbox[1:-1] in self.folders
        return "OK", [b"0"]

    def create(self, mailbox: str) -> tuple[str, list[bytes]]:
        assert mailbox.startswith('"') and mailbox.endswith('"')
        self.creates.append(mailbox)
        name = mailbox[1:-1]
        assert name not in self.folders
        if name in self.refuse:
            return "NO", [b"private upstream diagnostic"]
        self.folders[name] = ""
        return "OK", []

    def list(self, *args: str) -> tuple[str, list[bytes]]:
        if args:
            assert args[1] == '""'
            return "OK", self.hierarchy
        return "OK", [
            f'({flags}) "/" "{name}"'.encode() for name, flags in self.folders.items()
        ]


def runtime_for(
    server: MailboxServer,
    monkeypatch: pytest.MonkeyPatch,
    folders: dict[str, IMAPFolderKind | None],
    *,
    create: tuple[str, ...] = (),
    create_regex: str | None = None,
    append: bool = True,
    delete_draft: bool = False,
    default_folder: str | None = "INBOX",
) -> IMAPRuntime:
    policy = IMAPAccessPolicyConfig(
        create_folders=[
            IMAPFolderCreationRuleConfig(allow_exact=name) for name in create
        ]
    )
    if create_regex is not None:
        policy.create_folders.append(
            IMAPFolderCreationRuleConfig(allow_regex=create_regex)
        )
    policy.folder_access.rules = [
        IMAPFolderAccessRuleConfig(allow_glob="*"),
        IMAPFolderAccessRuleConfig(deny_exact="Private"),
    ]
    if append:
        policy.operation_defaults.folder_append = IMAPOperationDecision.allow
        policy.operation_defaults.update_draft = IMAPOperationDecision.allow
    if append or delete_draft:
        policy.operation_defaults.delete_draft = IMAPOperationDecision.allow
    config = IMAPConfig(
        default_folder=default_folder,
        folders={name: IMAPFolderConfig(kind=kind) for name, kind in folders.items()},
    )
    client = IMAPClient(config)
    monkeypatch.setattr(client, "_session", lambda: nullcontext(server))
    return IMAPRuntime(
        {"bot": config}, {"bot": policy}, imap_client_factory=lambda cfg: client
    )


def test_doctor_preview_partial_repair_and_repeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = MailboxServer()
    runtime = runtime_for(
        server,
        monkeypatch,
        {
            "My Drafts": IMAPFolderKind.DRAFTS,
            "Trash": IMAPFolderKind.TRASH,
            "Old": None,
        },
    )
    report = str(runtime.test_accounts()["bot"])
    assert (
        "'My Drafts' (DRAFTS) missing, blocks save_draft, update_draft, delete_draft"
        in report
    )
    assert "'Trash' (TRASH) missing, blocks update_draft, delete_draft" in report
    assert "'Old' (untyped) missing, optional" in report
    assert "correct the mapping" in report
    assert not server.creates
    assert runtime.repair_folders("bot", confirm=lambda names: False) is None
    assert not server.creates

    def approve(names: Sequence[str]) -> bool:
        assert tuple(names) == ("My Drafts", "Trash")
        assert not server.creates
        return True

    server.refuse.add("Trash")
    assert runtime.repair_folders("bot", confirm=approve) == {
        "My Drafts": (True, "created"),
        "Trash": (False, "provider refused CREATE"),
    }
    assert server.creates == ['"My Drafts"', '"Trash"']
    report = str(runtime.test_accounts()["bot"])
    assert "'My Drafts' (DRAFTS) missing" not in report
    assert "'Trash' (TRASH) missing" in report
    server.refuse.clear()
    assert runtime.repair_folders(
        "bot", confirm=lambda names: tuple(names) == ("Trash",)
    ) == {"Trash": (True, "created")}
    assert (
        runtime.repair_folders(
            "bot", confirm=lambda names: pytest.fail("empty preview")
        )
        == {}
    )
    assert server.creates == ['"My Drafts"', '"Trash"', '"Trash"']


def test_doctor_excludes_patterns_unselectable_and_policy_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = MailboxServer()
    server.folders.update({"Unavailable": r"\NoSelect", "Placeholder": r"\NonExistent"})
    runtime = runtime_for(
        server,
        monkeypatch,
        {
            "Unavailable": IMAPFolderKind.TRASH,
            "Placeholder": IMAPFolderKind.TRASH,
            "Private": IMAPFolderKind.TRASH,
            "Disabled": IMAPFolderKind.DRAFTS,
            "Archives/{year}": IMAPFolderKind.ACTIVE_ARCHIVE,
            "Sent*": IMAPFolderKind.SENT,
            "Unknown": None,
        },
        append=False,
    )
    report = str(runtime.test_accounts()["bot"])
    assert "'Private' (TRASH) access denied" in report
    assert report.count("listed but not selectable") == 2
    assert "Archives/" not in report and "Sent*" not in report
    assert (
        runtime.repair_folders(
            "bot", confirm=lambda names: pytest.fail("unsafe preview")
        )
        == {}
    )
    assert not server.creates


@pytest.mark.parametrize(
    "parent,flags",
    [
        ("Missing", None),
        ("Private", ""),
        ("Root", r"\NoInferiors"),
        ("Root", r"\NoSelect"),
    ],
)
def test_doctor_never_creates_implicit_parents(
    monkeypatch: pytest.MonkeyPatch, parent: str, flags: str | None
) -> None:
    server = MailboxServer()
    if flags is not None:
        server.folders[parent] = flags
    name = parent + "/Trash"
    runtime = runtime_for(server, monkeypatch, {name: IMAPFolderKind.TRASH})
    results = runtime.repair_folders(
        "bot", confirm=lambda names: pytest.fail("unsafe preview")
    )
    assert results and not results[name][0] and "parent" in results[name][1]
    assert not server.creates


def test_doctor_revalidates_hierarchy_and_folder_after_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = MailboxServer()
    server.folders["Root"] = ""
    runtime = runtime_for(
        server,
        monkeypatch,
        {"Root/Trash": IMAPFolderKind.TRASH, "Drafts": IMAPFolderKind.DRAFTS},
    )

    def confirm(names: Sequence[str]) -> bool:
        assert tuple(names) == ("Root/Trash", "Drafts")
        del server.folders["Root"]
        server.folders["Drafts"] = ""
        return True

    results = runtime.repair_folders("bot", confirm=confirm)
    assert results and not results["Root/Trash"][0]
    assert results["Drafts"] == (True, "already exists")
    assert not server.creates


def test_doctor_reports_unsupported_name_and_repairs_other_folders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = MailboxServer()
    runtime = runtime_for(
        server,
        monkeypatch,
        {"Entwürfe": IMAPFolderKind.DRAFTS, "Trash": IMAPFolderKind.TRASH},
    )
    assert runtime.repair_folders(
        "bot", confirm=lambda names: tuple(names) == ("Trash",)
    ) == {
        "Entwürfe": (False, "cannot create a non-ASCII folder name"),
        "Trash": (True, "created"),
    }
    assert server.creates == ['"Trash"']


def test_doctor_requires_known_hierarchy(monkeypatch: pytest.MonkeyPatch) -> None:
    server = MailboxServer()
    server.hierarchy = []
    runtime = runtime_for(server, monkeypatch, {"Trash": IMAPFolderKind.TRASH})
    assert runtime.repair_folders(
        "bot", confirm=lambda names: pytest.fail("unknown hierarchy")
    ) == {"Trash": (False, "could not determine mailbox hierarchy")}
    assert not server.creates


def test_doctor_reports_missing_archive_parent_without_inventing_year(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = MailboxServer()
    runtime = runtime_for(
        server,
        monkeypatch,
        {
            "Archives": IMAPFolderKind.ARCHIVE,
            "Archives/{year}": IMAPFolderKind.ACTIVE_ARCHIVE,
        },
        default_folder=None,
    )
    result = runtime.test_accounts()["bot"]
    assert isinstance(result, dict)
    assert "'Archives' (ARCHIVE) missing, blocks archive_message" in result["message"]
    assert "examine" not in result["checks"]
    assert runtime.repair_folders(
        "bot", confirm=lambda names: tuple(names) == ("Archives",)
    ) == {"Archives": (True, "created")}
    assert server.creates == ['"Archives"']


def test_missing_drafts_blocks_delete_without_append(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = MailboxServer()
    runtime = runtime_for(
        server,
        monkeypatch,
        {"Drafts": IMAPFolderKind.DRAFTS},
        append=False,
        delete_draft=True,
    )
    report = str(runtime.test_accounts()["bot"])
    assert "'Drafts' (DRAFTS) missing, blocks delete_draft" in report
    assert (
        runtime.repair_folders(
            "bot", confirm=lambda _: pytest.fail("unexpected preview")
        )
        == {}
    )


@pytest.mark.parametrize(
    "caps,flags,expected",
    [
        (("MOVE", "UIDPLUS"), rb"(\*)", "INBOX-only unarchive"),
        (
            ("MOVE",),
            rb"(\*)",
            "unarchive unavailable or unverified: native MOVE and UIDPLUS",
        ),
        (
            ("IMAP4REV2",),
            b"()",
            "unarchive unavailable or unverified: persistent archive keywords could not be verified",
        ),
    ],
)
def test_unarchive_doctor_is_read_only(monkeypatch, caps, flags, expected) -> None:
    server = MailboxServer()
    server.folders["Archives/2022"] = ""
    server.folders["Trash"] = ""
    monkeypatch.setattr(server, "capabilities", caps)
    monkeypatch.setattr(server, "response", lambda name: (name, [flags]), raising=False)
    runtime = runtime_for(
        server,
        monkeypatch,
        {
            "Archives/{year}": IMAPFolderKind.ACTIVE_ARCHIVE,
            "Trash": IMAPFolderKind.TRASH,
        },
    )
    runtime._policies["bot"].operation_defaults.undelete = IMAPOperationDecision.allow
    runtime._policies["bot"].operation_defaults.unarchive = IMAPOperationDecision.allow
    report = str(runtime.test_accounts()["bot"])
    assert "Archives/2022: " + expected in report
    assert (
        "Trash: "
        + expected.replace("unarchive", "undelete").replace("archive", "trash")
        in report
    )
    assert not server.creates


@pytest.mark.parametrize(
    "code,expected",
    [
        (b"2048", "advertised writable (2048 bytes)"),
        (b"READ-ONLY", "read-only"),
        (b"NONE", "unsupported"),
        (b"2048 NOPRIVATE", "unsupported"),
        (None, "unverified"),
        (b"bogus", "unverified"),
    ],
)
def test_doctor_reports_mailbox_annotations_without_writes(
    monkeypatch, code, expected
) -> None:
    server = MailboxServer()
    server.folders["Trash"] = ""
    monkeypatch.setattr(
        server,
        "capabilities",
        ("IMAP4REV1", "MOVE", "UIDPLUS", "ANNOTATE-EXPERIMENT-1"),
    )
    monkeypatch.setattr(
        server,
        "response",
        lambda name: (name, [code if name == "ANNOTATIONS" else rb"(\*)"]),
        raising=False,
    )
    runtime = runtime_for(server, monkeypatch, {"Trash": IMAPFolderKind.TRASH})
    runtime._policies["bot"].operation_defaults.undelete = IMAPOperationDecision.allow
    report = str(runtime.test_accounts()["bot"])
    if code in (b"2048", b"READ-ONLY"):
        assert "checks the recorded folder" in report
    assert "Trash: Private message annotations" in report
    assert expected in report


def test_quarantine_doctor_checks_capabilities_and_policy_without_repair(monkeypatch):
    server = MailboxServer()
    runtime = runtime_for(server, monkeypatch, {"Isolation": IMAPFolderKind.QUARANTINE})
    monkeypatch.setattr(server, "capabilities", ("MOVE", "UIDPLUS", "OBJECTID"))
    report = str(runtime.test_accounts()["bot"])
    assert "(QUARANTINE) missing" in report
    assert not runtime.repair_folders(
        "bot", confirm=lambda _: pytest.fail("unexpected repair")
    )
    server.folders["Isolation"] = ""

    def search(command, *args):
        if "X-GUID" in args:
            return "BAD", []
        assert (command, args) == ("SEARCH", (None, "ALL"))
        return "OK", [b""]

    monkeypatch.setattr(server, "uid", search, raising=False)
    assert "No accessible source" in str(runtime.test_accounts()["bot"])
    runtime._policies["bot"].operation_defaults.quarantine = IMAPOperationDecision.allow
    assert "undo window 120s" in str(runtime.test_accounts()["bot"])
    monkeypatch.setattr(server, "capabilities", ("MOVE", "UIDPLUS"))
    assert "requires OBJECTID, Gmail message IDs or Dovecot X-GUID" in str(
        runtime.test_accounts()["bot"]
    )
    assert not server.creates


def test_create_folder_on_minimal_account(monkeypatch: pytest.MonkeyPatch) -> None:
    server = MailboxServer()
    server.folders["Sent"] = ""
    names = ("My Drafts", "Trash", "Archives", "Archives/2026")
    runtime = runtime_for(
        server,
        monkeypatch,
        {"My Drafts": IMAPFolderKind.DRAFTS, "Trash": IMAPFolderKind.TRASH},
        create=names,
        append=False,
    )
    runtime.test_accounts()
    assert not server.creates
    for name in names:
        assert runtime.create_folder("bot", name) == {
            "account": "bot",
            "folder": name,
            "created": True,
        }
    with pytest.raises(OperationError) as error:
        runtime.create_folder("bot", "Trash")
    assert error.value.domain_code == "folder_exists"
    assert server.creates == [f'"{name}"' for name in names]


def test_create_folder_only_needs_creation_permission_for_the_leaf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = MailboxServer()
    server.folders["Archives"] = ""
    runtime = runtime_for(server, monkeypatch, {}, create=("Archives/2026",))
    assert runtime.create_folder("bot", "Archives/2026")["created"] is True
    with pytest.raises(OperationError) as error:
        runtime.create_folder("bot", "Archives/2026")
    assert error.value.domain_code == "folder_exists"
    assert server.creates == ['"Archives/2026"']


def test_create_folder_regex_selects_one_complete_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = MailboxServer()
    server.folders["Archives"] = ""
    pattern = r"Archives/[0-9]{4}"
    runtime = runtime_for(
        server, monkeypatch, {}, create=("Trash",), create_regex=pattern
    )
    summary = runtime.account_summaries()["bot"]
    assert isinstance(summary, dict) and summary["create_folders"] == [
        {"allow_exact": "Trash"},
        {"allow_regex": pattern},
    ]
    for name in (
        "Archives",
        "Archives/20260",
        "OtherArchives/2026",
        "Archives/2026/Sub",
    ):
        with pytest.raises(OperationError) as error:
            runtime.create_folder("bot", name)
        assert error.value.domain_code == "operation_denied"
    args = {"account": "bot", "folder": "Archives/2026"}
    assert runtime.check_operation("create_folder", args)["allowed"] is True
    assert not server.creates
    runtime.create_folder(**args)
    with pytest.raises(OperationError) as error:
        runtime.create_folder(**args)
    assert error.value.domain_code == "folder_exists"
    assert server.creates == ['"Archives/2026"']


@pytest.mark.parametrize("pattern", ["", "[", "a{9999999999999999999}"])
def test_create_folder_invalid_regex(
    monkeypatch: pytest.MonkeyPatch, pattern: str
) -> None:
    with pytest.raises(ValueError, match="create_folders"):
        runtime_for(MailboxServer(), monkeypatch, {}, create_regex=pattern)


def test_create_folder_preview_and_denials_are_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = MailboxServer()
    runtime = runtime_for(
        server,
        monkeypatch,
        {"Hidden": IMAPFolderKind.QUARANTINE, "Mail": IMAPFolderKind.INBOX},
        create=("Trash", "Private", "hidden", "Mail"),
        create_regex="Private|hidden|Mail|INbox|A.*",
    )
    monkeypatch.setattr(
        runtime, "_make_client", lambda config: pytest.fail("unexpected connection")
    )
    summary = runtime.account_summaries()["bot"]
    assert isinstance(summary, dict) and summary["create_folders"] == [
        {"allow_exact": "Trash"},
        {"allow_regex": "Private|hidden|Mail|INbox|A.*"},
    ]
    args = {"account": "bot", "folder": "Trash"}
    assert runtime.check_operation("create_folder", args) == {
        "operation": "imap:create_folder",
        "allowed": True,
        "folder": "Trash",
        "server_support_pending": True,
    }
    for folder in (
        "Other",
        "trash",
        "Private",
        "hidden",
        "Mail",
        "INbox",
        "",
        "A\nB",
        "A*",
        "*",
    ):
        args["folder"] = folder
        assert runtime.check_operation("create_folder", args)["allowed"] is False
        with pytest.raises(OperationError):
            runtime.create_folder(**args)
    assert not server.creates


@pytest.mark.parametrize(
    "name", ["", " ", " Work", "A\rB", "Entwürfe", "inbox", "A*", "A%", "{year}"]
)
def test_create_folder_requires_literal_policy_names(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    with pytest.raises(ValueError, match="create_folders"):
        runtime_for(MailboxServer(), monkeypatch, {}, create=(name,))


def test_create_folder_requires_verified_hierarchy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = MailboxServer()
    server.folders.update({"Root": "", "Private": "", "Blocked": r"\Noselect"})
    names = (
        "Missing/Child",
        "Private/Child",
        "Root//Child",
        "Root/",
        "Blocked",
        "Work",
    )
    runtime = runtime_for(server, monkeypatch, {}, create=names)
    for name in names:
        if name == "Work":
            server.hierarchy = []
        with pytest.raises(OperationError) as error:
            runtime.create_folder("bot", name)
        assert error.value.code == "conflict"
        assert error.value.replay == "safe"
    assert not server.creates


@pytest.mark.parametrize("failure", ["refused", "disconnect", "unselectable"])
def test_create_folder_outcomes(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    server = MailboxServer()
    runtime = runtime_for(server, monkeypatch, {}, create=("Work",))
    create = server.create

    def respond(mailbox: str) -> tuple[str, list[bytes]]:
        if failure == "refused":
            server.refuse.add("Work")
        result = create(mailbox)
        if failure == "disconnect":
            raise OSError("private")
        if failure == "unselectable":
            server.folders["Work"] = r"\Noselect"
        return result

    monkeypatch.setattr(server, "create", respond)
    with pytest.raises(OperationError) as error:
        runtime.create_folder("bot", "Work")
    assert server.creates == ['"Work"']
    assert "private" not in str(error.value.to_dict())
    if failure == "refused":
        assert error.value.code == "upstream_rejected" and error.value.replay == "safe"
    else:
        assert error.value.code == "partial_failure" and error.value.replay == "unsafe"

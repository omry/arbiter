from __future__ import annotations

from contextlib import nullcontext
from collections.abc import Sequence

import pytest

from arbiter_server.errors import (
    OperationError,
    PluginPolicyError,
    PluginValidationError,
)
from arbiter_imap import IMAPRuntime
from arbiter_imap.client import IMAPClient
from arbiter_imap.config import (
    IMAPAccessPolicyConfig,
    IMAPConfig,
    IMAPFolderAccessRuleConfig,
    IMAPFolderNameRuleConfig,
    IMAPFolderRenameRuleConfig,
    IMAPFolderOperationPolicyConfig,
    IMAPFlagMode,
    IMAPFolderConfig,
    IMAPFolderKind,
    IMAPOperationDecision,
)


class MailboxServer:
    capabilities = ("IMAP4REV1",)

    def __init__(self) -> None:
        self.folders = {"INBOX": ""}
        self.deletes: list[str] = []
        self.creates: list[str] = []
        self.renames: list[tuple[str, str]] = []
        self.refuse: set[str] = set()
        self.hierarchy = [b'() "/" ""']

    def noop(self) -> tuple[str, list[bytes]]:
        return "OK", []

    def select(self, mailbox: str, *, readonly: bool) -> tuple[str, list[bytes]]:
        assert readonly
        assert mailbox[1:-1] in self.folders
        return "OK", [b"0"]

    def response(self, name: str) -> None:
        assert name in ("LIST", "STATUS")

    def status(self, mailbox: str, fields: str) -> tuple[str, list[bytes]]:
        assert fields == "(MESSAGES)"
        return "OK", [f"{mailbox} (MESSAGES 0)".encode()]

    def delete(self, mailbox: str) -> tuple[str, list[bytes]]:
        self.deletes.append(mailbox)
        del self.folders[mailbox[1:-1]]
        return "OK", []

    def rename(self, source: str, destination: str) -> tuple[str, list[bytes]]:
        self.renames.append((source, destination))
        old, new = source[1:-1], destination[1:-1]
        for name in list(self.folders):
            if name == old or name.startswith(old + "/"):
                self.folders[new + name[len(old) :]] = self.folders.pop(name)
        return "OK", []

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
    rename: Sequence[IMAPFolderRenameRuleConfig] = (),
    delete: Sequence[IMAPFolderNameRuleConfig] = (),
    overrides: dict[str, IMAPFolderOperationPolicyConfig] | None = None,
    append: bool = True,
    delete_draft: bool = False,
    default_folder: str | None = "INBOX",
) -> IMAPRuntime:
    policy = IMAPAccessPolicyConfig(
        rename_folders=list(rename),
        delete_folders=list(delete),
        folders=overrides or {},
        create_folders=[IMAPFolderNameRuleConfig(allow_exact=name) for name in create],
    )
    if create_regex is not None:
        policy.create_folders.append(IMAPFolderNameRuleConfig(allow_regex=create_regex))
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


def rename_rule(source: str, destination: str) -> IMAPFolderRenameRuleConfig:
    return IMAPFolderRenameRuleConfig(
        source=IMAPFolderNameRuleConfig(allow_regex=source),
        destination=IMAPFolderNameRuleConfig(allow_regex=destination),
    )


def test_rename_summary_filters_protected_exact_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exact_pairs = [
        ("Old", "New"),
        ("Home", "Y"),
        ("X", "Home"),
        ("Sent", "X"),
        ("X", "Sent"),
        ("Isolation", "X"),
        ("X", "Isolation"),
        ("Private", "X"),
        ("X", "Private"),
    ]
    rules = [
        IMAPFolderRenameRuleConfig(
            source=IMAPFolderNameRuleConfig(allow_exact=source),
            destination=IMAPFolderNameRuleConfig(allow_exact=destination),
        )
        for source, destination in exact_pairs
    ]
    rules.append(rename_rule(r"Archive/.*", r"Completed/.*"))
    runtime = runtime_for(
        MailboxServer(),
        monkeypatch,
        {"Sent": IMAPFolderKind.SENT, "Isolation": IMAPFolderKind.QUARANTINE},
        rename=rules,
        default_folder="Home",
    )

    summary = runtime.account_summaries()["bot"]
    assert isinstance(summary, dict)
    assert summary["rename_folders"] == [
        {"source": {"allow_exact": "Old"}, "destination": {"allow_exact": "New"}},
        {
            "source": {"allow_regex": r"Archive/.*"},
            "destination": {"allow_regex": r"Completed/.*"},
        },
    ]


@pytest.mark.parametrize(
    ("source", "destination", "setting"),
    [
        ("INBOX", "New", "rename_folders.source"),
        ("Old", "INBOX", "rename_folders.destination"),
    ],
)
def test_rename_exact_inbox_rule_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    destination: str,
    setting: str,
) -> None:
    rule = IMAPFolderRenameRuleConfig(
        source=IMAPFolderNameRuleConfig(allow_exact=source),
        destination=IMAPFolderNameRuleConfig(allow_exact=destination),
    )
    with pytest.raises(ValueError, match=setting):
        runtime_for(MailboxServer(), monkeypatch, {}, rename=[rule])


def test_rename_checks_the_whole_tree_and_preserves_mappings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = MailboxServer()
    server.folders.update(
        {"Old": "", "Old/Child": "", "Old/Child/Deep": "", "Older": "", "Parent": ""}
    )
    runtime = runtime_for(
        server,
        monkeypatch,
        {"Old": None},
        rename=[rename_rule("Old(/.*)?", "Parent/New(/.*)?")],
    )
    args = {"account": "bot", "folder": "Old", "destination_folder": "Parent/New"}
    assert runtime.check_operation("rename_folder", args) == {
        "operation": "imap:rename_folder",
        "allowed": True,
        "folder": "Old",
        "destination_folder": "Parent/New",
        "descendant_checks_pending": True,
        "server_support_pending": True,
    }
    assert runtime.rename_folder(**args) == {**args, "renamed": True}
    assert set(server.folders) == {
        "INBOX",
        "Parent",
        "Parent/New",
        "Parent/New/Child",
        "Parent/New/Child/Deep",
        "Older",
    }
    assert server.renames == [('"Old"', '"Parent/New"')]
    assert not server.creates
    assert set(runtime._accounts["bot"].folders) == {"Old"}


def test_rename_is_independent_and_pairs_cannot_be_combined(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = MailboxServer()
    disabled = runtime_for(server, monkeypatch, {}, create_regex=".*")
    runtime = runtime_for(
        server,
        monkeypatch,
        {},
        rename=[rename_rule("Old", "New"), rename_rule("Work", "Projects")],
    )
    for instance in (disabled, runtime):
        monkeypatch.setattr(
            instance,
            "_make_client",
            lambda config: pytest.fail("unexpected connection"),
        )
    for instance, src, dest in (
        (disabled, "Old", "New"),
        (runtime, "Old", "Projects"),
        (runtime, "Old/X", "New/X"),
        (runtime, "Work", "New"),
        (runtime, "New", "Old"),
    ):
        with pytest.raises(OperationError):
            instance.rename_folder("bot", src, dest)
    assert runtime.check_operation(
        "rename_folder",
        {"account": "bot", "folder": "Old", "destination_folder": "New"},
    )["allowed"]
    with pytest.raises(OperationError):
        runtime.create_folder("bot", "New")


def test_rename_preview_denies_protected_and_invalid_names_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = MailboxServer()
    runtime = runtime_for(
        server,
        monkeypatch,
        {"Sent": IMAPFolderKind.SENT, "Isolation": IMAPFolderKind.QUARANTINE},
        rename=[rename_rule(".*", ".*")],
        default_folder="Home",
    )
    monkeypatch.setattr(
        runtime, "_make_client", lambda config: pytest.fail("unexpected connection")
    )
    for name in (
        "INBox",
        "sent",
        "Isolation",
        "Private",
        "Home",
        "*",
        "X%",
        " X",
        "X\n",
        "New",
    ):
        for source, destination in ((name, "New"), ("New", name)):
            args = {
                "account": "bot",
                "folder": source,
                "destination_folder": destination,
            }
            assert not runtime.check_operation("rename_folder", args)["allowed"]
            with pytest.raises(OperationError):
                runtime.rename_folder(**args)


@pytest.mark.parametrize(
    "override",
    [
        IMAPFolderOperationPolicyConfig(read=IMAPOperationDecision.deny),
        IMAPFolderOperationPolicyConfig(move=True),
        IMAPFolderOperationPolicyConfig(user_flags={"work": IMAPFlagMode.read_write}),
    ],
)
@pytest.mark.parametrize("changed", ["Old", "New", "Old/Child", "New/Child"])
def test_rename_rejects_changed_message_permissions(
    monkeypatch: pytest.MonkeyPatch,
    changed: str,
    override: IMAPFolderOperationPolicyConfig,
) -> None:
    server = MailboxServer()
    server.folders.update({"Old": "", "Old/Child": ""})
    runtime = runtime_for(
        server,
        monkeypatch,
        {},
        rename=[rename_rule(".*", ".*")],
        overrides={changed: override},
    )
    with pytest.raises(OperationError) as exc:
        runtime.rename_folder("bot", "Old", "New")
    assert exc.value.domain_code == "operation_denied"
    assert not server.renames


@pytest.mark.parametrize(
    ("source", "dest", "extra", "code"),
    [
        ("Missing", "New", {}, "folder_not_found"),
        ("Old", "New", {"New": r"\Noselect"}, "folder_exists"),
        ("Old", "New", {"New/Other": ""}, "folder_exists"),
        ("Old", "Old/Sub", {}, "folder_hierarchy_unavailable"),
        ("Old", "Missing/New", {}, "folder_hierarchy_unavailable"),
        ("Old", "Private/New", {"Private": ""}, "folder_hierarchy_unavailable"),
        ("Old", "New", {"Old": r"\HasChildren"}, "folder_hierarchy_unavailable"),
        (
            "Old",
            "New",
            {"Old": r"\NoInferiors", "Old/Child": ""},
            "folder_hierarchy_unavailable",
        ),
        ("Old", "New", {"Old/Child": r"\Sent"}, "operation_denied"),
        ("Old", "New", {"Old/Hidden": ""}, "operation_denied"),
        ("Old", "New", {"Old/Trash": ""}, "operation_denied"),
        ("Old", "New", {"Old/NoRule": ""}, "operation_denied"),
    ],
)
def test_rename_refuses_unverified_or_protected_subtrees(
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    dest: str,
    extra: dict[str, str],
    code: str,
) -> None:
    server = MailboxServer()
    server.folders["Old"] = ""
    server.folders.update(extra)
    before = dict(server.folders)
    runtime = runtime_for(
        server,
        monkeypatch,
        {"Old/Hidden": IMAPFolderKind.QUARANTINE, "New/Trash": IMAPFolderKind.TRASH},
        rename=[rename_rule("Old(/(Child|Trash|Hidden))?|Missing", ".*")],
    )
    with pytest.raises(OperationError) as exc:
        runtime.rename_folder("bot", source, dest)
    assert exc.value.domain_code == code
    assert not server.renames and not server.creates and server.folders == before


@pytest.mark.parametrize(
    "failure", ["refusal", "disconnect", "partial", "unexpected", "hidden"]
)
def test_rename_reports_provider_outcomes(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    server = MailboxServer()
    server.folders.update({"Old": "", "Old/Sub": ""})
    runtime = runtime_for(server, monkeypatch, {}, rename=[rename_rule(".*", ".*")])

    def rename(source: str, destination: str) -> tuple[str, list[bytes]]:
        if failure == "refusal":
            return "NO", [b"private detail"]
        if failure == "disconnect":
            raise OSError("private detail")
        server.folders["New"] = server.folders.pop("Old")
        if failure == "hidden":
            server.folders.pop("Old/Sub")
            server.folders["New/Sub"] = r"\HasChildren"
        if failure == "unexpected":
            server.folders["New/Sub"] = server.folders.pop("Old/Sub")
            server.folders["New/Extra"] = ""
        return "OK", []

    monkeypatch.setattr(server, "rename", rename)
    with pytest.raises(OperationError) as exc:
        runtime.rename_folder("bot", "Old", "New")
    assert "private" not in str(exc.value.to_dict())
    if failure == "refusal":
        assert (
            exc.value.domain_code == "folder_rename_rejected"
            and exc.value.replay == "safe"
        )
    else:
        assert (
            exc.value.domain_code == "folder_rename_unverified"
            and exc.value.replay == "unsafe"
        )


def test_delete_folder_preview_and_protection(monkeypatch: pytest.MonkeyPatch) -> None:
    server = MailboxServer()
    protected = ["Home", "Sent", "Isolation", "Private"]
    selectors = [
        IMAPFolderNameRuleConfig(allow_exact=name) for name in ["Old", *protected]
    ]
    selectors.append(IMAPFolderNameRuleConfig(allow_regex="Tmp/[0-9]+"))
    runtime = runtime_for(
        server,
        monkeypatch,
        {"Sent": IMAPFolderKind.SENT, "Isolation": IMAPFolderKind.QUARANTINE},
        default_folder="Home",
        delete=selectors,
    )
    monkeypatch.setattr(runtime, "_make_client", lambda config: pytest.fail("offline"))
    summary = runtime.account_summaries()["bot"]
    assert isinstance(summary, dict) and summary["delete_folders"] == [
        {"allow_exact": "Old"},
        {"allow_regex": "Tmp/[0-9]+"},
    ]
    for name in ["Old", "Tmp/123"]:
        assert runtime.check_operation(
            "delete_folder", {"account": "bot", "folder": name}
        ) == {
            "operation": "imap:delete_folder",
            "allowed": True,
            "folder": name,
            "descendant_checks_pending": True,
            "message_count_pending": True,
            "server_support_pending": True,
        }
    for name in [*protected, "PreTmp/1", "Tmp/1/Sub", "Tmp/", "INBOX", "Old*"]:
        with pytest.raises(OperationError):
            runtime.delete_folder("bot", name)
        assert not runtime.check_operation(
            "delete_folder", {"account": "bot", "folder": name}
        )["allowed"]


def test_delete_folder_regex_respects_name_and_access_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = MailboxServer()
    server.folders["Tmp/1"] = ""
    runtime = runtime_for(
        server,
        monkeypatch,
        {"Sent": IMAPFolderKind.SENT, "Isolation": IMAPFolderKind.QUARANTINE},
        default_folder="Home",
        delete=[IMAPFolderNameRuleConfig(allow_regex=".*")],
    )
    for name in ["HOME", "sent", "isolation", "Private"]:
        with pytest.raises(PluginPolicyError):
            runtime.delete_folder("bot", name)
    for name in ["inbox", "A*", "A%", "{x}"]:
        with pytest.raises(PluginValidationError):
            runtime.delete_folder("bot", name)
    assert not server.deletes
    assert runtime.delete_folder("bot", "Tmp/1")["deleted"]
    assert server.deletes == ['"Tmp/1"']


def test_delete_folder_is_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    server = MailboxServer()
    server.folders["Old"] = ""
    other = runtime_for(
        server,
        monkeypatch,
        {},
        create=("Old",),
        rename=[rename_rule(".*", ".*")],
        overrides={
            "Old": IMAPFolderOperationPolicyConfig(delete=IMAPOperationDecision.allow)
        },
    )
    with pytest.raises(OperationError, match="delete_folders"):
        other.delete_folder("bot", "Old")
    assert not server.deletes
    runtime = runtime_for(
        server,
        monkeypatch,
        {"Old": None},
        delete=[IMAPFolderNameRuleConfig(allow_exact="Old")],
        append=False,
    )
    with pytest.raises(OperationError):
        runtime.create_folder("bot", "Old")
    with pytest.raises(OperationError):
        runtime.rename_folder("bot", "Old", "New")
    assert runtime.delete_folder("bot", "Old") == {
        "account": "bot",
        "folder": "Old",
        "deleted": True,
    }
    assert server.deletes == ['"Old"']
    with pytest.raises(OperationError) as exc:
        runtime.delete_folder("bot", "Old")
    assert exc.value.domain_code == "folder_not_found"
    assert server.deletes == ['"Old"']


@pytest.mark.parametrize(
    "name,flags,extra,code",
    [
        ("Old", r"\Sent", None, "operation_denied"),
        ("Old", r"\NoSelect", None, "folder_hierarchy_unavailable"),
        ("Old", r"\NonExistent", None, "folder_hierarchy_unavailable"),
        ("Old", r"\HasChildren", None, "folder_has_children"),
        ("Old", r"\HasNoChildren", "Old/Child", "folder_has_children"),
        ("Old", "", "Old/Missing/Leaf", "folder_has_children"),
        ("Old", "", "OLD", "folder_hierarchy_unavailable"),
        ("Old/", "", None, "folder_hierarchy_unavailable"),
    ],
)
def test_delete_folder_requires_selectable_leaf(
    monkeypatch: pytest.MonkeyPatch, name: str, flags: str, extra: str | None, code: str
) -> None:
    server = MailboxServer()
    server.folders[name] = flags
    if extra:
        server.folders[extra] = r"\NoSelect"
    runtime = runtime_for(
        server, monkeypatch, {}, delete=[IMAPFolderNameRuleConfig(allow_regex=".*")]
    )
    with pytest.raises(OperationError) as exc:
        runtime.delete_folder("bot", name)
    assert exc.value.domain_code == code
    assert not server.deletes and not server.renames and not server.creates


@pytest.mark.parametrize(
    "data",
    [
        [None],
        [],
        [b"Other (MESSAGES 0)"],
        [b"Old (UNSEEN 0)"],
        [b"Old (MESSAGES -1)"],
        [b"Old (MESSAGES 0)", b"Old (MESSAGES 1)"],
        [b"Old (MESSAGES 0) extra"],
        [(b"{4}", b"Old"), b" (MESSAGES 0)"],
    ],
)
def test_delete_folder_requires_verified_count(
    monkeypatch: pytest.MonkeyPatch, data: list[object]
) -> None:
    server = MailboxServer()
    server.folders["Old"] = ""
    monkeypatch.setattr(server, "status", lambda *args: ("OK", data))
    runtime = runtime_for(
        server, monkeypatch, {}, delete=[IMAPFolderNameRuleConfig(allow_exact="Old")]
    )
    with pytest.raises(OperationError) as exc:
        runtime.delete_folder("bot", "Old")
    assert exc.value.domain_code == "invalid_response" and exc.value.replay == "safe"
    assert not server.deletes


@pytest.mark.parametrize(
    "result", ["disconnect", "remaining", "no", "placeholder", "list-failed"]
)
def test_delete_folder_outcomes(monkeypatch: pytest.MonkeyPatch, result: str) -> None:
    server = MailboxServer()
    server.folders["Old"] = ""

    def delete(mailbox: str) -> tuple[str, list[bytes]]:
        server.deletes.append(mailbox)
        if result == "disconnect":
            raise OSError("private detail")
        if result == "no":
            return "NO", [b"private detail"]
        if result == "placeholder":
            server.folders["Old"] = r"\Noselect"
        if result == "list-failed":
            monkeypatch.setattr(server, "list", lambda: ("NO", [b"private detail"]))
        return "OK", []

    monkeypatch.setattr(server, "delete", delete)
    runtime = runtime_for(
        server, monkeypatch, {}, delete=[IMAPFolderNameRuleConfig(allow_exact="Old")]
    )
    if result == "placeholder":
        assert runtime.delete_folder("bot", "Old")["deleted"]
    else:
        with pytest.raises(OperationError) as exc:
            runtime.delete_folder("bot", "Old")
        assert "private" not in str(exc.value.to_dict())
        assert exc.value.replay == ("safe" if result == "no" else "unsafe")
        assert exc.value.domain_code == (
            "folder_delete_rejected" if result == "no" else "folder_delete_unverified"
        )
    assert server.deletes == ['"Old"']

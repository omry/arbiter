from contextlib import nullcontext
import pytest

from arbiter_imap import IMAPRuntime, IMAPServicePlugin, _invoke_imap_operation
from arbiter_imap.client import IMAPClient
from arbiter_imap.config import (
    IMAPAccessPolicyConfig,
    IMAPConfig,
    IMAPFlagMode,
    IMAPFolderAccessRuleConfig,
    IMAPFolderConfig,
    IMAPFolderKind,
    IMAPFolderOperationPolicyConfig,
    IMAPOperationDecision,
    IMAPSystemFlagsPolicyConfig,
)
from arbiter_server.errors import OperationError, PluginPolicyError

TARGET = dict(account="me", message_id="42", uid_validity="73")
MESSAGE = "Subject: New draft\r\n\r\nBody"
MARKED = rb"\Draft arbiter-managed"
ALLOW = IMAPOperationDecision.allow
DENY = IMAPOperationDecision.deny


class Mailbox:
    capabilities = ("IMAP4REV1", "UIDPLUS", "MOVE")
    permanent = rb"(\Draft \Seen \*)"
    append_result = b"[APPENDUID 73 43] ok"
    move_status = "OK"
    trash = b'() "/" "Trash"'
    old = MARKED
    new = MARKED
    remove_old_marker = False

    def __init__(self):
        self.writes = []
        self.selected = []

    def list(self, *args):
        return "OK", [b'() "/" "Drafts"', self.trash]

    def noop(self):
        return "OK", []

    def select(self, name, readonly):
        self.selected.append((name, readonly))
        return "OK", [b"1"]

    def response(self, key):
        return key, [self.permanent if key == "PERMANENTFLAGS" else b"73"]

    def append(self, folder, flags, date, message):
        self.writes.append(("APPEND", folder, flags, message))
        if self.remove_old_marker:
            self.old = rb"\Draft"
        return "OK", [self.append_result]

    def uid(self, command, uid, arg):
        if command == "FETCH":
            flags = self.old if uid == "42" else self.new
            return "OK", [
                b"1 (UID 9 FLAGS (" + MARKED + b"))",
                b"2 (UID " + uid.encode() + b" FLAGS (" + flags + b"))",
            ]
        assert command == "MOVE"
        self.writes.append((command, uid, arg))
        return self.move_status, [b"result"]


@pytest.fixture
def drafts(monkeypatch):
    cfg = IMAPConfig(
        folders={
            "Drafts": IMAPFolderConfig(kind=IMAPFolderKind.DRAFTS),
            "Trash": IMAPFolderConfig(kind=IMAPFolderKind.TRASH),
        }
    )
    policy = IMAPAccessPolicyConfig()
    policy.folder_access.rules = [IMAPFolderAccessRuleConfig(allow_glob="*")]
    policy.folders["Drafts"] = IMAPFolderOperationPolicyConfig(
        folder_append=ALLOW,
        delete_draft=ALLOW,
        update_draft=ALLOW,
        system_flags=IMAPSystemFlagsPolicyConfig(
            SEEN=IMAPFlagMode.read_write, DRAFT=IMAPFlagMode.read_write
        ),
    )
    server = Mailbox()
    client = IMAPClient(cfg)
    monkeypatch.setattr(client, "_session", lambda: nullcontext(server))
    return (
        IMAPRuntime({"me": cfg}, {"bot": policy}, lambda _: client),
        server,
        policy,
        cfg,
    )


def _run_save_draft(runtime):
    return _invoke_imap_operation(
        "save_draft",
        lambda: runtime.save_draft(account="me", message=MESSAGE),
    )


def test_managed_lifecycle(drafts):
    runtime, server, policy, cfg = drafts
    saved = runtime.save_draft(account="me", message=MESSAGE)
    assert (
        saved["managed"]
        and saved["message_id"] == "43"
        and saved["uid_validity"] == "73"
    )
    assert server.writes == [
        ("APPEND", '"Drafts"', r"(\Draft \Seen arbiter-managed)", MESSAGE.encode())
    ]
    server.old = rb"\Draft ARBITER-MANAGED"
    info = runtime.get_message_flags("me", "42", "Drafts")
    assert info["managed"] and info["uid_validity"] == "73"
    assert info["flags"] == ["DRAFT"]
    server.writes.clear()
    updated = runtime.update_draft(**TARGET, message=MESSAGE)
    assert updated["message_id"] == "43" and updated["replaced_message_id"] == "42"
    assert updated["permanent"] is False
    assert [op[0] for op in server.writes] == ["APPEND", "MOVE"]
    assert server.writes[-1] == ("MOVE", "42", '"Trash"')
    server.writes.clear()
    assert runtime.delete_draft(**TARGET)["destination_folder"] == "Trash"
    assert server.writes == [("MOVE", "42", '"Trash"')]
    with pytest.raises(PluginPolicyError):
        runtime.delete_message("me", "42", "Drafts", permanent=True)


@pytest.mark.parametrize("managed", [False, True])
def test_save_draft_connection_failure_is_safe_to_retry(drafts, monkeypatch, managed):
    runtime, _, policy, cfg = drafts
    if not managed:
        policy.folders["Drafts"].update_draft = DENY
        policy.folders["Drafts"].delete_draft = DENY
    client = IMAPClient(cfg)

    def fail_connect():
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(client, "_connect", fail_connect)
    monkeypatch.setattr(runtime, "_imap_client_factory", lambda _: client)

    with pytest.raises(OperationError) as error:
        _run_save_draft(runtime)

    assert error.value.code == "upstream_unavailable"
    assert error.value.replay == "safe"


def test_managed_save_select_failure_is_safe_to_retry(drafts, monkeypatch):
    runtime, server, _, cfg = drafts
    client = IMAPClient(cfg)
    monkeypatch.setattr(client, "_session", lambda: nullcontext(server))
    monkeypatch.setattr(runtime, "_imap_client_factory", lambda _: client)
    monkeypatch.setattr(server, "select", lambda name, readonly: ("NO", [b"denied"]))

    with pytest.raises(OperationError) as error:
        _run_save_draft(runtime)

    assert error.value.code == "upstream_rejected"
    assert error.value.replay == "safe"
    assert not server.writes


def test_managed_save_missing_uid_validity_is_safe_to_retry(drafts, monkeypatch):
    runtime, server, _, cfg = drafts
    client = IMAPClient(cfg)
    monkeypatch.setattr(client, "_session", lambda: nullcontext(server))
    monkeypatch.setattr(runtime, "_imap_client_factory", lambda _: client)
    monkeypatch.setattr(
        server,
        "response",
        lambda key: (key, [None] if key == "UIDVALIDITY" else [server.permanent]),
    )

    with pytest.raises(OperationError) as error:
        _run_save_draft(runtime)

    assert error.value.code == "upstream_protocol_error"
    assert error.value.replay == "safe"
    assert not server.writes


def test_managed_save_keeps_ambiguous_append_retry_unknown(drafts, monkeypatch):
    runtime, server, _, cfg = drafts
    client = IMAPClient(cfg)
    monkeypatch.setattr(client, "_session", lambda: nullcontext(server))
    monkeypatch.setattr(runtime, "_imap_client_factory", lambda _: client)

    def lose_append_response(folder, flags, date, message):
        server.writes.append(("APPEND", folder, flags, message))
        raise ConnectionResetError("APPEND response lost")

    monkeypatch.setattr(server, "append", lose_append_response)

    with pytest.raises(OperationError) as error:
        _run_save_draft(runtime)

    assert error.value.code == "upstream_unavailable"
    assert error.value.replay == "unknown"
    assert [write[0] for write in server.writes] == ["APPEND"]


@pytest.mark.parametrize("operation", ["update_draft", "delete_draft"])
def test_draft_change_check_names_invoked_operation_without_drafts(drafts, operation):
    runtime, _, _, cfg = drafts
    del cfg.folders["Drafts"]
    arguments = {**TARGET}
    if operation == "update_draft":
        arguments["message"] = MESSAGE

    result = runtime.check_operation(operation, arguments)

    assert result["allowed"] is False
    assert operation in result["why_not"]
    assert "save_draft" not in result["why_not"]


@pytest.mark.parametrize("response", [[], [None]])
def test_missing_managed_draft_uid_returns_empty_unmanaged_flags(drafts, response):
    runtime, server, _, _ = drafts
    server.uid = lambda command, uid, attributes: ("OK", response)

    result = runtime.get_message_flags("me", "999", "Drafts")
    ordinary = runtime.get_message_flags("me", "999", "Inbox")

    assert result["flags"] == []
    assert result["managed"] is False
    assert result["uid_validity"] == "73"
    assert ordinary["flags"] == []
    assert "managed" not in ordinary
    with pytest.raises(OperationError, match="Draft flags not confirmed"):
        runtime.delete_draft(**TARGET)
    assert not server.writes


@pytest.mark.parametrize(
    "response",
    [
        [b"malformed"],
        [rb"2 (UID 999 FLAGS (\Draft))", rb"3 (UID 999 FLAGS (\Draft))"],
    ],
)
def test_managed_draft_flag_read_rejects_malformed_or_ambiguous_fetch(drafts, response):
    runtime, server, _, _ = drafts
    server.uid = lambda command, uid, attributes: ("OK", response)

    with pytest.raises(OperationError, match="Draft flags not confirmed") as error:
        runtime.get_message_flags("me", "999", "Drafts")

    assert error.value.code == "conflict"


@pytest.mark.parametrize(
    "issue", ["missing", "denied", "not_selectable", "unconfigured"]
)
def test_no_trash_no_changes_but_can_create(drafts, issue):
    runtime, server, policy, cfg = drafts
    if issue == "missing":
        server.trash = b'() "/" "Other"'
    elif issue == "denied":
        policy.folder_access.rules.append(
            IMAPFolderAccessRuleConfig(deny_exact="Trash")
        )
    elif issue == "not_selectable":
        server.trash = b'(\\Noselect) "/" "Trash"'
    else:
        del cfg.folders["Trash"]
    with pytest.raises(OperationError):
        runtime.update_draft(**TARGET, message=MESSAGE)
    with pytest.raises(OperationError):
        runtime.delete_draft(**TARGET)
    assert not server.writes
    assert "TRASH" in runtime.test_accounts()["me"]["message"]
    assert runtime.save_draft(account="me", message=MESSAGE)["managed"]


@pytest.mark.parametrize(
    "flags", [rb"\Draft", b"arbiter-managed", rb"\Deleted " + MARKED, b""]
)
def test_other_uid_cannot_authorize_change(drafts, flags):
    runtime, server, _, _ = drafts
    server.old = flags
    with pytest.raises(OperationError):
        runtime.delete_draft(**TARGET)
    with pytest.raises(OperationError):
        runtime.update_draft(**TARGET, message=MESSAGE)
    assert not server.writes


@pytest.mark.parametrize("operation", ["update_draft", "delete_draft"])
def test_trash_pattern_requires_accessible_live_match(drafts, operation):
    runtime, server, policy, cfg = drafts
    cfg.folders["Tr{[ae]:letter}sh"] = cfg.folders.pop("Trash")
    args = dict(TARGET)
    if operation == "update_draft":
        args["message"] = MESSAGE
    assert runtime.check_operation(operation, args)["trash_check_pending"]
    assert not server.selected
    issues = IMAPServicePlugin().check_config(
        accounts={"me": cfg}, policies={"bot": policy}
    )
    assert not any("require an accessible TRASH" in issue.message for issue in issues)
    change = getattr(runtime, operation)
    server.trash = b'() "/" "Other"'
    with pytest.raises(OperationError):
        change(**args)
    server.trash = Mailbox.trash
    policy.folder_access.rules.append(IMAPFolderAccessRuleConfig(deny_exact="Trash"))
    with pytest.raises(OperationError):
        change(**args)
    assert not server.writes
    policy.folder_access.rules.pop()
    assert operation in runtime.test_accounts()["me"]["message"]
    assert change(**args)["destination_folder"] == "Trash"


def test_scope_and_permissions(drafts):
    runtime, server, policy, cfg = drafts
    assert runtime.check_operation("update_draft", {**TARGET, "message": MESSAGE})[
        "managed_draft_check_pending"
    ]
    assert not server.selected
    for args in (
        {"uid_validity": "99"},
        {"folder": "Trash"},
        {"message_id": "0"},
        {"uid_validity": "*"},
    ):
        with pytest.raises(OperationError):
            runtime.delete_draft(**{**TARGET, **args})
    policy.folders["Drafts"].folder_append = DENY
    assert not runtime.check_operation("update_draft", {**TARGET, "message": MESSAGE})[
        "allowed"
    ]
    assert runtime.check_operation("delete_draft", TARGET)["allowed"]
    policy.folders["Drafts"].delete_draft = DENY
    with pytest.raises(PluginPolicyError):
        runtime.delete_draft(**TARGET)
    policy.folders["Drafts"].folder_append = ALLOW
    policy.folders["Drafts"].update_draft = DENY
    assert not runtime.check_operation("update_draft", {**TARGET, "message": MESSAGE})[
        "allowed"
    ]
    assert not server.writes
    assert "managed" not in runtime.save_draft(account="me", message=MESSAGE)
    assert "arbiter-managed" not in server.writes[0][2]


@pytest.mark.parametrize(
    "marker", ["Arbiter-Managed", "Arbiter-Archived", "Arbiter-Deleted"]
)
def test_reserved_marker(drafts, marker):
    runtime, server, policy, cfg = drafts
    with pytest.raises(OperationError):
        runtime.update_message_flags("me", "42", folder="Drafts", add_flags=[marker])
    with pytest.raises(OperationError):
        runtime.append_message(
            account="me", message=MESSAGE, folder="Drafts", flags=[marker.upper()]
        )
    assert not server.writes
    with pytest.raises(OperationError):
        runtime.update_message_flags("me", "42", folder="Drafts", remove_flags=[marker])
    assert not server.writes
    policy.operation_defaults.user_flags[marker] = IMAPFlagMode.read_write
    with pytest.raises(ValueError, match="reserved"):
        IMAPRuntime({"me": cfg}, {"bot": policy})


@pytest.mark.parametrize(
    "issue",
    [
        "no_uid",
        "wrong_validity",
        "duplicate_uid",
        "unmarked",
        "old_changed",
        "move_failed",
    ],
)
def test_partial_update_never_permanently_deletes(drafts, issue):
    runtime, server, _, _ = drafts
    if issue == "no_uid":
        server.append_result = b"ok"
    if issue == "wrong_validity":
        server.append_result = b"[APPENDUID 89 43] ok"
    if issue == "duplicate_uid":
        server.append_result = b"[APPENDUID 73 42] ok"
    if issue == "unmarked":
        server.new = rb"\Draft"
    if issue == "old_changed":
        server.remove_old_marker = True
    if issue == "move_failed":
        server.move_status = "NO"
    with pytest.raises(OperationError) as error:
        runtime.update_draft(**TARGET, message=MESSAGE)
    assert error.value.code == "partial_failure" and error.value.replay == "unsafe"
    assert [w[0] for w in server.writes] == (
        ["APPEND", "MOVE"] if issue == "move_failed" else ["APPEND"]
    )


def test_doctor_explains_and_never_writes(drafts):
    runtime, server, policy, cfg = drafts
    ready = runtime.test_accounts()["me"]
    assert ready["status"] == "ok"
    assert all(
        word in ready["message"]
        for word in (
            "Drafts",
            "update_draft",
            "delete_draft",
            "arbiter-managed",
            r"\Draft",
            "Trash",
            "plaintext",
        )
    )
    assert all(readonly for _, readonly in server.selected)
    server.permanent = rb"(\Draft \Seen)"
    assert "keyword" in runtime.test_accounts()["me"]["message"]
    server.permanent = b"()"
    assert "could not be verified" in runtime.test_accounts()["me"]["message"]
    server.capabilities = ()
    assert "UIDPLUS" in runtime.test_accounts()["me"]["message"]
    policy.folders["Drafts"].delete = ALLOW
    issues = IMAPServicePlugin().check_config(
        accounts={"me": cfg}, policies={"bot": policy}
    )
    assert any("general deletion" in issue.message for issue in issues)
    assert not server.writes
    assert runtime.save_draft(account="me", message=MESSAGE)["managed"] is False
    assert "arbiter-managed" not in server.writes[0][2]


def test_doctor_reports_only_permitted_actions_and_explains_opt_in(drafts):
    runtime, server, policy, cfg = drafts
    policy.folders["Drafts"].update_draft = DENY
    message = runtime.test_accounts()["me"]["message"]
    assert "delete_draft" in message and "update_draft" not in message
    policy.folders["Drafts"].delete_draft = DENY
    assert "opt in" in runtime.test_accounts()["me"]["message"]
    del cfg.folders["Drafts"]
    assert "kind DRAFTS" in runtime.test_accounts()["me"]["message"]
    assert not server.writes


def test_doctor_separates_existing_drafts_from_save_permission(drafts):
    runtime, server, policy, _ = drafts
    policy.folders["Drafts"].folder_append = DENY
    message = runtime.test_accounts()["me"]["message"]
    assert "available for delete_draft" in message
    assert "update_draft" not in message
    assert "allow folder_append" in message
    server.capabilities = ()
    message = runtime.test_accounts()["me"]["message"]
    assert "UIDPLUS" in message and "allow folder_append" in message
    assert "ordinary draft creation" not in message
    assert not server.writes


def test_unverified_keywords_are_not_a_definitive_no(drafts):
    runtime, server, _, _ = drafts
    server.permanent = b"()"
    report = runtime.test_accounts()["me"]
    assert report["status"] == "warning"
    assert "configured but unverified" in report["message"]
    assert "unavailable" not in report["message"]
    assert not server.writes


def test_doctor_distinguishes_denied_from_missing_and_unsupported(drafts):
    runtime, server, policy, cfg = drafts
    policy.folder_access.rules.append(IMAPFolderAccessRuleConfig(deny_exact="Drafts"))
    assert "allow folder access to Drafts" in runtime.test_accounts()["me"]["message"]
    policy.folder_access.rules.pop()
    policy.folders["Drafts"].delete_draft = DENY
    policy.folders["Drafts"].update_draft = DENY
    server.capabilities = ()
    message = runtime.test_accounts()["me"]["message"]
    assert "UIDPLUS" in message and "opt in" not in message
    assert not server.writes


def test_trash_must_open_before_replacement(drafts, monkeypatch):
    runtime, server, _, _ = drafts
    monkeypatch.setattr(server, "select", lambda name, readonly: ("NO", [b"denied"]))
    with pytest.raises(OperationError):
        runtime.update_draft(**TARGET, message=MESSAGE)
    assert not server.writes

from __future__ import annotations

from typing import Any, cast

import pytest

from arbiter_imap import IMAPRuntime, IMAPServicePlugin
from arbiter_imap.client import IMAPClient, IMAPMessagePage, IMAPOperationError
from arbiter_imap.config import (
    IMAPAccessPolicyConfig,
    IMAPConfig,
    IMAPFolderAccessConfig,
    IMAPFolderAccessRuleConfig,
    IMAPFolderOperationPolicyConfig,
    IMAPOperationDecision,
)
from arbiter_imap.mailbox import IMAPMailbox, parse_list_mailboxes
from arbiter_server.errors import OperationError, PluginPolicyError
from arbiter_server.services import RuntimeRegistry, ServicePluginContext


@pytest.mark.parametrize(
    "data,expected",
    [
        (
            [b'(\\Noselect \\HasChildren) "." "Archives"'],
            IMAPMailbox("Archives", ".", ("\\Noselect", "\\HasChildren")),
        ),
        (
            [b'() "/" "Folder\\"with\\\\escapes "'],
            IMAPMailbox('Folder"with\\escapes ', "/"),
        ),
        ([b"() NIL literal.dot/slash"], IMAPMailbox("literal.dot/slash", None)),
        ([b'() "." NIL'], IMAPMailbox("NIL", ".")),
        ([b'() "/" a}b'], IMAPMailbox("a}b", "/")),
        ([(b'() "." {0004}', b"name"), b""], IMAPMailbox("name", ".")),
        ([(b'() "." {13}', b"Folder space "), b""], IMAPMailbox("Folder space ", ".")),
    ],
)
def test_list_parser_preserves_grammar_and_exact_names(data, expected):
    assert parse_list_mailboxes(data) == [expected]
    assert expected.selectable is ("\\Noselect" not in expected.flags)


@pytest.mark.parametrize(
    "data",
    [
        [b'() "." "unfinished'],
        [b"() bad name"],
        [b'() ".." name'],
        [(b'() "." {2}', b"wrong"), b""],
        [(b'() "." {0003}', b"name"), b""],
        [(b'() "." {+4}', b"name"), b""],
        [b'() "/" a{b'],
        [(b'() "." {4}', b"name")],
        [b'() "." "name" suffix'],
        [b'() "." "bad\x00name"'],
        [b'() "." "same"', b'() "." "same"'],
        [None, b'() "." name'],
    ],
)
def test_list_parser_fails_explicitly_on_malformed_upstream_rows(data):
    with pytest.raises(ValueError):
        parse_list_mailboxes(data)


def make_runtime(monkeypatch, mailboxes, *, denied=()):
    config = IMAPConfig(default_folder="INBOX")
    policy = IMAPAccessPolicyConfig(
        folder_access=IMAPFolderAccessConfig(
            rules=[
                IMAPFolderAccessRuleConfig(allow_glob="*"),
                *[IMAPFolderAccessRuleConfig(deny_exact=name) for name in denied],
            ]
        )
    )
    client = IMAPClient(config)
    monkeypatch.setattr(client, "list_folders", lambda: mailboxes)
    runtime = IMAPRuntime(
        accounts={"test": config},
        policies={"bot": policy},
        imap_client_factory=lambda _: client,
    )
    return runtime, client, policy


@pytest.mark.parametrize("delimiter", [".", "/"])
def test_folder_hierarchy_and_containers_use_server_delimiter(monkeypatch, delimiter):
    root = "Archive "
    child = root + delimiter + "2026"
    grandchild = child + delimiter + "December"
    rows = [
        IMAPMailbox(root, delimiter, ("\\Noselect",)),
        IMAPMailbox(child, delimiter),
        IMAPMailbox(grandchild, delimiter),
        IMAPMailbox("literal.dot/slash", None),
    ]
    runtime, _, _ = make_runtime(monkeypatch, rows)
    top = runtime.list_folders(account="test")
    assert [
        folder["name"] for folder in cast(list[dict[str, Any]], top["folders"])
    ] == [root, "literal.dot/slash"]
    assert cast(list[dict[str, Any]], top["folders"])[0]["selectable"] is False
    assert cast(list[dict[str, Any]], top["folders"])[0]["delimiter"] == delimiter
    assert [
        folder["name"]
        for folder in cast(
            list[dict[str, Any]],
            runtime.list_folders(account="test", root=root)["folders"],
        )
    ] == [child]
    assert [
        folder["name"]
        for folder in cast(
            list[dict[str, Any]],
            runtime.list_folders(account="test", root=root, recursive=True)["folders"],
        )
    ] == [child, grandchild]
    assert (
        cast(
            list[dict[str, Any]],
            runtime.list_folders(account="test", root="Archive")["folders"],
        )
        == []
    )
    assert (
        cast(
            list[dict[str, Any]],
            runtime.list_folders(account="test", root="literal")["folders"],
        )
        == []
    )
    assert [
        folder["name"]
        for folder in cast(
            list[dict[str, Any]],
            runtime.search_folders(account="test", query="December", root=root)[
                "folders"
            ],
        )
    ] == [grandchild]


def test_mixed_namespaces_and_policy_hidden_names_do_not_change_cap(monkeypatch):
    rows = [
        IMAPMailbox("Dot", "."),
        IMAPMailbox("Dot.2026", "."),
        IMAPMailbox("Slash", "/"),
        IMAPMailbox("Slash/2026", "/"),
        IMAPMailbox("private", None),
    ]
    runtime, _, _ = make_runtime(monkeypatch, rows, denied=("private",))
    result = runtime.list_folders(account="test", recursive=True, limit=4)
    assert result["truncated"] is False
    assert "private" not in str(result)
    assert len(cast(list[dict[str, Any]], result["folders"])) == 4
    assert runtime.list_folders(account="test", limit=1)["truncated"] is True


def test_trailing_space_is_preserved_through_read_write_and_policy(monkeypatch):
    rows = [IMAPMailbox("Folder ", "."), IMAPMailbox("Folder", ".")]
    runtime, client, policy = make_runtime(monkeypatch, rows, denied=("Folder",))
    selected = []
    moved = []
    monkeypatch.setattr(
        client,
        "search_messages",
        lambda **kwargs: selected.append(kwargs["folder"]) or IMAPMessagePage([], 0),
    )
    monkeypatch.setattr(client, "move_message", lambda **kwargs: moved.append(kwargs))
    policy.operation_defaults.move = True
    runtime.search_messages(account="test", folder="Folder ", query="invoice")
    runtime.move_message(
        account="test", folder="INBOX", message_id="1", destination_folder="Folder "
    )
    assert selected == ["Folder "]
    assert moved[0]["destination_folder"] == "Folder "
    with pytest.raises(PluginPolicyError):
        runtime.search_messages(account="test", folder="Folder", query="invoice")
    with pytest.raises(PluginPolicyError):
        runtime.move_message(
            account="test", folder="INBOX", message_id="1", destination_folder="Folder"
        )
    policy.folders["Folder "] = IMAPFolderOperationPolicyConfig(
        search=IMAPOperationDecision.deny
    )
    with pytest.raises(PluginPolicyError):
        runtime.search_messages(account="test", folder="Folder ", query="invoice")
    assert selected == ["Folder "] and len(moved) == 1


def test_nonselectable_rejection_has_safe_context_and_no_denied_names(monkeypatch):
    runtime, client, _ = make_runtime(monkeypatch, [])

    class Server:
        def select(self, *args, **kwargs):
            return "NO", [b"private mailbox text"]

        def list(self, *args):
            return "OK", [b'(\\Noselect) "." "Container"', b'() "." "private"']

        def logout(self):
            return "BYE", [b"done"]

    monkeypatch.setattr(client, "_connect", lambda: Server())
    with pytest.raises(IMAPOperationError) as caught:
        client.list_messages(folder="Container", limit=1)
    assert caught.value.domain_code == "folder_not_selectable"
    assert caught.value.details == {"stage": "select_folder", "imap_status": "NO"}
    assert "private" not in str(caught.value.to_dict()) + str(caught.value)


def test_diagnostics_allowlist_codes_and_never_emit_upstream_text(monkeypatch):
    runtime, client, _ = make_runtime(monkeypatch, [])

    def fail(**kwargs):
        client._expect_ok(
            "NO",
            [b"[SERVERBUG] query password body subject secret"],
            "fetch message metadata",
        )

    monkeypatch.setattr(client, "list_messages", fail)
    with pytest.raises(IMAPOperationError):
        fail()
    with pytest.raises(OperationError) as caught:
        IMAPServicePlugin().invoke_operation(
            "list_messages",
            {"account": "test"},
            ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime})),
        )
    error = caught.value.to_dict()["error"]
    assert error["details"] == {
        "stage": "fetch_message_metadata",
        "imap_status": "NO",
        "imap_response_code": "SERVERBUG",
    }
    assert cast(dict[str, object], error["retry"])["replay"] == "safe"
    assert "secret" not in str(error)
    with pytest.raises(IMAPOperationError) as unknown:
        client._expect_ok("NO", [b"[PRIVATECODE] secret"], "search messages")
    assert "imap_response_code" not in unknown.value.details

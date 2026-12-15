from __future__ import annotations

from typing import Any, cast

import pytest

from arbiter_imap import IMAPRuntime, IMAPServicePlugin
from arbiter_imap.client import FetchedIMAPMessage, IMAPClient, IMAPMessagePage
from arbiter_imap.config import (
    IMAPAccessPolicyConfig,
    IMAPConfig,
    IMAPFlagMode,
    IMAPFolderAccessConfig,
    IMAPFolderAccessRuleConfig,
    IMAPFolderOperationPolicyConfig,
    IMAPFolderPolicyDefaultsConfig,
    IMAPSystemFlag,
    IMAPSystemFlagsPolicyConfig,
    default_imap_system_flags_policy,
)
from arbiter_imap.criteria import (
    gmail_query_flags,
    normalize_search,
    search_criteria,
)
from arbiter_server.errors import PluginPolicyError, PluginValidationError
from arbiter_server.services import RuntimeRegistry, ServicePluginContext


def _hidden_seen() -> IMAPSystemFlagsPolicyConfig:
    flags = default_imap_system_flags_policy()
    flags.SEEN = IMAPFlagMode.hidden
    return flags


def _runtime(
    monkeypatch: pytest.MonkeyPatch,
    *,
    hidden_folder: str | None = None,
    seen_mode: IMAPFlagMode = IMAPFlagMode.read_only,
    matched_count: int = 5,
    client: IMAPClient | None = None,
    hidden_flags: tuple[str, ...] = (),
) -> tuple[IMAPRuntime, list[dict[str, Any]]]:
    config = IMAPConfig(default_folder="INBOX")
    client = client or IMAPClient(config)
    calls: list[dict[str, Any]] = []

    def search(**arguments: Any) -> IMAPMessagePage:
        calls.append(arguments)
        return IMAPMessagePage([], matched_count, pagination_supported=True)

    monkeypatch.setattr(client, "search_messages", search)
    defaults = IMAPFolderPolicyDefaultsConfig()
    defaults.system_flags.SEEN = seen_mode
    for flag in hidden_flags:
        setattr(defaults.system_flags, flag, IMAPFlagMode.hidden)
    folders = (
        {}
        if hidden_folder is None
        else {
            hidden_folder: IMAPFolderOperationPolicyConfig(system_flags=_hidden_seen())
        }
    )
    runtime = IMAPRuntime(
        accounts={"test": config},
        policies={
            "bot": IMAPAccessPolicyConfig(
                folder_access=IMAPFolderAccessConfig(
                    rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
                ),
                operation_defaults=defaults,
                folders=folders,
            )
        },
        imap_client_factory=lambda _: client,
    )
    return runtime, calls


def test_seen_key_follows_charset_literals_for_non_ascii_terms():
    criteria = search_criteria(
        normalize_search({"subject": "מסך"}, seen=False),
        utf8_enabled=False,
        seen=False,
    )
    assert criteria[:3] == ("CHARSET", "UTF-8", "SUBJECT")
    assert criteria[-1] == "UNSEEN"


def test_omitted_seen_keeps_existing_criteria_and_validation():
    assert search_criteria({"query": "invoice"}, utf8_enabled=False) == (
        "TEXT",
        '"invoice"',
    )
    with pytest.raises(PluginValidationError):
        normalize_search({})


@pytest.mark.parametrize("seen", [False, True])
def test_runtime_forwards_seen_and_echoes_it(monkeypatch, seen):
    runtime, calls = _runtime(monkeypatch)
    result = IMAPServicePlugin().invoke_operation(
        "search_messages",
        {"account": "test", "folder": "INBOX", "seen": seen, "limit": 2},
        ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime})),
    )
    assert calls[0]["seen"] is seen and calls[0]["folder"] == "INBOX"
    result = cast(dict[str, Any], result)
    assert result["seen"] is seen
    assert result["matched_count"] == 5 and result["truncated"] is True


def test_runtime_omits_seen_when_not_requested(monkeypatch):
    runtime, calls = _runtime(monkeypatch)
    result = runtime.search_messages(account="test", folder="INBOX", query="invoice")
    assert "seen" not in calls[0] and "gmail_query" not in calls[0]
    assert "seen" not in result


def test_runtime_serves_clients_without_seen_or_gmail_query_parameters():
    class LegacyClient:
        def search_messages(
            self,
            *,
            folder: str,
            query: str | None = None,
            limit: int,
            offset: int = 0,
            from_text: str | None = None,
            to_text: str | None = None,
            cc_text: str | None = None,
            subject: str | None = None,
            body: str | None = None,
            since: str | None = None,
            before: str | None = None,
        ) -> IMAPMessagePage:
            return IMAPMessagePage([], 0, pagination_supported=True)

    runtime = IMAPRuntime(
        accounts={"test": IMAPConfig(default_folder="INBOX")},
        policies={
            "bot": IMAPAccessPolicyConfig(
                folder_access=IMAPFolderAccessConfig(
                    rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
                )
            )
        },
        imap_client_factory=lambda _: cast(IMAPClient, LegacyClient()),
    )
    result = runtime.search_messages(account="test", folder="INBOX", query="invoice")
    assert result["matched_count"] == 0


@pytest.mark.parametrize("seen_mode", [IMAPFlagMode.read_only, IMAPFlagMode.read_write])
def test_visible_seen_policy_allows_unread_search(monkeypatch, seen_mode):
    runtime, calls = _runtime(monkeypatch, seen_mode=seen_mode)
    runtime.search_messages(account="test", folder="INBOX", seen=False)
    assert calls and calls[0]["seen"] is False


def test_hidden_seen_policy_denies_seen_filter_before_client(monkeypatch):
    runtime, calls = _runtime(monkeypatch, seen_mode=IMAPFlagMode.hidden)
    with pytest.raises(PluginPolicyError) as caught:
        runtime.search_messages(account="test", folder="INBOX", seen=False)
    assert caught.value.domain_code == "SEEN"
    assert caught.value.code == "policy_denied"
    assert calls == []


def test_hidden_seen_policy_still_allows_searches_without_seen(monkeypatch):
    runtime, calls = _runtime(monkeypatch, seen_mode=IMAPFlagMode.hidden)
    runtime.search_messages(account="test", folder="INBOX", query="invoice")
    assert len(calls) == 1


def test_multi_folder_search_forwards_seen_and_denies_hidden_folder(monkeypatch):
    runtime, calls = _runtime(monkeypatch, hidden_folder="Private")
    result = runtime.search_messages(
        account="test", folder=["INBOX", "Private"], seen=False, limit=1
    )
    pages = cast(dict[str, dict[str, Any]], result["results"])
    assert pages["INBOX"]["seen"] is False
    assert pages["Private"]["error"]["domain_code"] == "SEEN"
    assert "messages" not in pages["Private"]
    assert "matched_count" not in pages["Private"]
    assert [call["folder"] for call in calls] == ["INBOX"]
    assert calls[0]["seen"] is False


def test_account_search_forwards_seen_through_the_plugin(monkeypatch):
    runtime, calls = _runtime(monkeypatch, hidden_folder="Private")
    monkeypatch.setattr(
        runtime, "_account_search_folders", lambda account: ("INBOX", "Private")
    )
    result = IMAPServicePlugin().invoke_operation(
        "search_account",
        {"account": "test", "seen": False},
        ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime})),
    )
    pages = cast(dict[str, dict[str, Any]], cast(dict[str, Any], result)["results"])
    assert pages["INBOX"]["seen"] is False
    assert pages["Private"]["error"]["domain_code"] == "SEEN"
    assert [call["folder"] for call in calls] == ["INBOX"]


def test_account_search_rejects_non_boolean_seen_before_folder_discovery(
    monkeypatch,
):
    runtime, calls = _runtime(monkeypatch)

    def discovery(account: str) -> tuple[str, ...]:
        raise AssertionError("invalid seen must not discover folders")

    monkeypatch.setattr(runtime, "_account_search_folders", discovery)
    with pytest.raises(PluginValidationError):
        runtime.search_account(account="test", seen=cast(Any, "false"))
    assert calls == []


def test_account_search_accepts_seen_as_the_only_criterion(monkeypatch):
    runtime, calls = _runtime(monkeypatch)
    monkeypatch.setattr(runtime, "_account_search_folders", lambda account: ("INBOX",))
    runtime.search_account(account="test", seen=False)
    assert calls[0]["seen"] is False


def test_unread_search_with_zero_matches_reports_an_empty_page(monkeypatch):
    runtime, _ = _runtime(monkeypatch, matched_count=0)
    result = runtime.search_messages(account="test", folder="INBOX", seen=False)
    assert result["messages"] == []
    assert result["matched_count"] == 0 and result["truncated"] is False


def test_personal_inbox_can_find_unread_mail_without_changing_read_state(
    monkeypatch,
):
    # SEEN: read_only with the default mark_read: deny on INBOX.
    client = IMAPClient(IMAPConfig(default_folder="INBOX"))
    runtime, calls = _runtime(monkeypatch, client=client)
    fetched: list[dict[str, str]] = []

    def get_message(*, folder: str, uid: str) -> FetchedIMAPMessage:
        fetched.append({"folder": folder, "uid": uid})
        return FetchedIMAPMessage(
            uid=uid,
            subject="Unread",
            from_addr="sender@example.com",
            to=[],
            cc=[],
            date="",
            flags=[],
            rfc822_message_id=None,
            text_body="body",
            html_body=None,
            snippet="body",
        )

    def mutation(**arguments: Any) -> None:
        raise AssertionError("read status must not change")

    monkeypatch.setattr(client, "get_message", get_message)
    monkeypatch.setattr(client, "mark_message_read", mutation)
    monkeypatch.setattr(client, "update_message_flags", mutation)
    runtime.search_messages(account="test", folder="INBOX", seen=False)
    message = runtime.get_message(account="test", message_id="3", folder="INBOX")
    assert calls[0]["seen"] is False
    assert cast(dict[str, Any], message["message"])["uid"] == "3"
    assert fetched == [{"folder": "INBOX", "uid": "3"}]
    with pytest.raises(PluginPolicyError) as denied_read:
        runtime.mark_message_read(account="test", message_id="3", folder="INBOX")
    assert denied_read.value.domain_code == "mark_message_read"
    for change in ({"add_flags": ["\\Seen"]}, {"remove_flags": ["\\Seen"]}):
        with pytest.raises(PluginPolicyError) as denied_flags:
            runtime.update_message_flags(
                account="test", message_id="3", folder="INBOX", **change
            )
        assert denied_flags.value.domain_code == "flags"


def test_policy_preview_reports_seen_visibility_per_folder(monkeypatch):
    runtime, calls = _runtime(monkeypatch, hidden_folder="Private")
    allowed = runtime.check_operation(
        "search_messages", {"account": "test", "folder": "INBOX", "seen": False}
    )
    denied = runtime.check_operation(
        "search_messages", {"account": "test", "folder": "Private", "seen": False}
    )
    without_seen = runtime.check_operation(
        "search_messages", {"account": "test", "folder": "Private"}
    )
    assert allowed["allowed"] is True
    assert denied["allowed"] is False and denied["failed_gate"] == "SEEN"
    assert without_seen["allowed"] is True
    batch = runtime.check_operation(
        "search_messages",
        {"account": "test", "folder": ["INBOX", "Private"], "seen": False},
    )
    assert batch["allowed"] is False
    checks = {
        item["folder"]: item["check"]
        for item in cast(list[dict[str, Any]], batch["folders"])
    }
    assert checks["INBOX"]["allowed"] is True
    assert checks["Private"]["failed_gate"] == "SEEN"
    assert calls == []


def test_policy_preview_rejects_oversized_gmail_query(monkeypatch):
    runtime, calls = _runtime(monkeypatch)
    result = runtime.check_operation(
        "search_messages",
        {"account": "test", "folder": "INBOX", "gmail_query": "a" * 4097},
    )
    assert result["allowed"] is False
    assert "4096" in str(result["why_not"])
    assert calls == []


def test_policy_preview_keeps_folder_denial_for_invalid_gmail_query(monkeypatch):
    config = IMAPConfig(default_folder="INBOX")
    denied_runtime = IMAPRuntime(
        accounts={"test": config},
        policies={
            "bot": IMAPAccessPolicyConfig(
                folder_access=IMAPFolderAccessConfig(
                    rules=[
                        IMAPFolderAccessRuleConfig(deny_glob="*"),
                        IMAPFolderAccessRuleConfig(allow_glob="INBOX"),
                    ]
                )
            )
        },
        imap_client_factory=lambda _: IMAPClient(config),
    )
    result = denied_runtime.check_operation(
        "search_messages",
        {"account": "test", "folder": "Secret", "gmail_query": "a" * 4097},
    )
    assert result["allowed"] is False
    assert result["failed_gate"] == "folder_access"
    assert "access_rules" in result


def test_policy_preview_rejects_non_boolean_seen(monkeypatch):
    runtime, _ = _runtime(monkeypatch)
    result = runtime.check_operation(
        "search_messages", {"account": "test", "folder": "INBOX", "seen": "no"}
    )
    assert result["allowed"] is False


def test_operation_schemas_expose_boolean_seen_filter():
    from arbiter_imap.operations import SearchAccountInput, SearchMessagesInput
    from arbiter_server.services import operation_input_schema

    for schema_type in (SearchMessagesInput, SearchAccountInput):
        schema = operation_input_schema(schema_type)
        properties = cast(dict[str, dict[str, object]], schema["properties"])
        assert properties["seen"]["type"] == "boolean"
        assert "seen" not in cast(list[str], schema.get("required", []))


SEEN = IMAPSystemFlag.SEEN
FLAGGED = IMAPSystemFlag.FLAGGED
DRAFT = IMAPSystemFlag.DRAFT


@pytest.mark.parametrize(
    ("query", "flags"),
    [
        ("is:unread", {SEEN}),
        ("IS:UNREAD", {SEEN}),
        ("is:read", {SEEN}),
        ("-is:unread", {SEEN}),
        ("from:boss is:unread", {SEEN}),
        ("(is:unread OR from:x)", {SEEN}),
        ("NOT is:read", {SEEN}),
        ("{is:unread from:x}", {SEEN}),
        ("label:unread", {SEEN}),
        ("label:^u", {SEEN}),
        ("l:^u", {SEEN}),
        ("in:unread", {SEEN}),
        ('is:"unread"', {SEEN}),
        ("is: unread", {SEEN}),
        ("is:starred", {FLAGGED}),
        ("in:starred", {FLAGGED}),
        ("label:^t", {FLAGGED}),
        ("has:yellow-star", {FLAGGED}),
        ("has:red-bang", {FLAGGED}),
        ("l:^ss_sy", {FLAGGED}),
        ("is:draft", {DRAFT}),
        ("in:drafts", {DRAFT}),
        ("label:^r", {DRAFT}),
        ("is:unread is:starred", {SEEN, FLAGGED}),
    ],
)
def test_gmail_flag_operators_are_detected(query, flags):
    assert gmail_query_flags(query) == flags


@pytest.mark.parametrize(
    "query",
    [
        None,
        "from:boss",
        "subject:unread",
        "unread",
        "+read",
        "starred",
        "label:reading-list",
        "label:unread-mail",
        "label:drafty",
        "has:attachment",
        "this:unread",
    ],
)
def test_gmail_queries_without_flag_operators_are_not_flagged(query):
    assert gmail_query_flags(query) == frozenset()


def test_hidden_seen_policy_denies_gmail_read_state_query_before_client(monkeypatch):
    runtime, calls = _runtime(monkeypatch, seen_mode=IMAPFlagMode.hidden)
    with pytest.raises(PluginPolicyError) as caught:
        runtime.search_messages(
            account="test", folder="INBOX", gmail_query="from:boss is:unread"
        )
    assert caught.value.domain_code == "SEEN"
    assert calls == []


def test_hidden_seen_policy_allows_gmail_query_without_read_state(monkeypatch):
    runtime, calls = _runtime(monkeypatch, seen_mode=IMAPFlagMode.hidden)
    runtime.search_messages(account="test", folder="INBOX", gmail_query="from:boss")
    assert len(calls) == 1


def test_visible_seen_policy_allows_gmail_read_state_query(monkeypatch):
    runtime, calls = _runtime(monkeypatch)
    runtime.search_messages(account="test", folder="INBOX", gmail_query="is:unread")
    assert calls[0]["gmail_query"] == "is:unread"


def test_multi_folder_search_denies_gmail_read_state_in_hidden_folder(monkeypatch):
    runtime, calls = _runtime(monkeypatch, hidden_folder="Private")
    result = runtime.search_messages(
        account="test", folder=["INBOX", "Private"], gmail_query="label:^u"
    )
    pages = cast(dict[str, dict[str, Any]], result["results"])
    assert pages["Private"]["error"]["domain_code"] == "SEEN"
    assert [call["folder"] for call in calls] == ["INBOX"]


def test_policy_preview_reports_gmail_read_state_per_folder(monkeypatch):
    runtime, calls = _runtime(monkeypatch, hidden_folder="Private")
    denied = runtime.check_operation(
        "search_messages",
        {"account": "test", "folder": "Private", "gmail_query": "is:read"},
    )
    allowed = runtime.check_operation(
        "search_messages",
        {"account": "test", "folder": "Private", "gmail_query": "from:boss"},
    )
    batch = runtime.check_operation(
        "search_messages",
        {"account": "test", "folder": ["INBOX", "Private"], "gmail_query": "is:read"},
    )
    assert denied["allowed"] is False and denied["failed_gate"] == "SEEN"
    assert allowed["allowed"] is True
    assert batch["allowed"] is False
    assert calls == []


@pytest.mark.parametrize(
    ("flag", "query"),
    [("FLAGGED", "is:starred"), ("DRAFT", "in:drafts")],
)
def test_hidden_flag_denies_gmail_query_for_that_flag(monkeypatch, flag, query):
    runtime, calls = _runtime(monkeypatch, hidden_flags=(flag,))
    with pytest.raises(PluginPolicyError) as caught:
        runtime.search_messages(account="test", folder="INBOX", gmail_query=query)
    assert caught.value.domain_code == flag
    preview = runtime.check_operation(
        "search_messages",
        {"account": "test", "folder": "INBOX", "gmail_query": query},
    )
    assert preview["allowed"] is False and preview["failed_gate"] == flag
    runtime.search_messages(account="test", folder="INBOX", gmail_query="is:unread")
    assert [call["gmail_query"] for call in calls] == ["is:unread"]

from __future__ import annotations

from typing import Any, cast
import imaplib

import pytest

from arbiter_imap import IMAPRuntime
from arbiter_imap.client import (
    FetchedIMAPMessage,
    IMAPClient,
    IMAPMessagePage,
    IMAPOperationError,
)
from arbiter_imap.config import (
    IMAPAccessPolicyConfig,
    IMAPConfig,
    IMAPFolderAccessConfig,
    IMAPFolderAccessRuleConfig,
    IMAPFolderOperationPolicyConfig,
    IMAPOperationDecision,
)
from arbiter_server.errors import OperationError, PluginValidationError
from arbiter_imap.mailbox import IMAPMailbox


def make_runtime(monkeypatch, message_id="<shared@example.com>"):
    config = IMAPConfig(default_folder="INBOX")
    client = IMAPClient(config)
    calls: list[dict[str, Any]] = []
    message = FetchedIMAPMessage(
        uid="42",
        subject="Invoice",
        from_addr="Dell <store@example.com>",
        to=[],
        cc=[],
        date="",
        flags=[],
        rfc822_message_id=message_id,
        text_body=None,
        html_body=None,
        snippet="U3011",
    )

    def search(**arguments: Any) -> IMAPMessagePage:
        calls.append(arguments)
        if arguments["folder"] == "Offline":
            raise TimeoutError("private upstream text")
        if arguments["folder"] == "Broken":
            raise IMAPOperationError(
                "private upstream text", details={"stage": "search"}
            )
        if arguments["folder"] == "Unexpected":
            raise RuntimeError("private upstream text")
        return IMAPMessagePage([message], 3, pagination_supported=True)

    monkeypatch.setattr(client, "search_messages", search)
    runtime = IMAPRuntime(
        accounts={"test": config},
        policies={
            "bot": IMAPAccessPolicyConfig(
                folder_access=IMAPFolderAccessConfig(
                    rules=[
                        IMAPFolderAccessRuleConfig(allow_glob="*"),
                        IMAPFolderAccessRuleConfig(deny_exact="Denied"),
                    ]
                )
            )
        },
        imap_client_factory=lambda _: client,
    )
    return runtime, calls


@pytest.mark.parametrize("message_id", ["<shared@example.com>", None])
def test_batch_preserves_each_location_and_existing_page_contract(
    monkeypatch, message_id
):
    runtime, calls = make_runtime(monkeypatch, message_id)
    result = runtime.search_messages_in_folders(
        account="test",
        folders=["INBOX ", "Sent"],
        from_text="dell",
        gmail_query="+invoice",
        body="U3011",
        since="2024-01-01",
        before="2025-01-01",
        limit_per_folder=1,
    )
    pages = cast(list[dict[str, Any]], result["results"])
    assert [page["folder"] for page in pages] == ["INBOX ", "Sent"]
    assert [call["folder"] for call in calls] == ["INBOX ", "Sent"]
    for page, call in zip(pages, calls):
        assert page["account"] == "test"
        assert [message["uid"] for message in page["messages"]] == ["42"]
        assert page["matched_count"] == 3 and page["truncated"] is True
        assert page["pagination_supported"] is True and page["offset"] == 0
        assert page["limit"] == call["limit"] == 1
        assert call["from_text"] == "dell" and call["body"] == "U3011"
        assert call["gmail_query"] == "+invoice" and page["gmail_query"] == "+invoice"
        assert call["since"] == "2024-01-01" and call["before"] == "2025-01-01"


def test_batch_retains_safe_per_folder_errors_and_continues(monkeypatch, caplog):
    runtime, calls = make_runtime(monkeypatch)
    folders = ["INBOX", "Denied", "Offline", "Broken", "Unexpected", "Sent"]
    result = runtime.search_messages_in_folders(
        account="test", folders=folders, query="invoice"
    )
    pages = cast(list[dict[str, Any]], result["results"])
    assert [page["folder"] for page in pages] == folders
    assert [call["folder"] for call in calls] == [
        name for name in folders if name != "Denied"
    ]
    assert "messages" in pages[0] and "messages" in pages[-1]
    errors = [page["error"] for page in pages[1:-1]]
    assert [error["code"] for error in errors] == [
        "policy_denied",
        "upstream_timeout",
        "upstream_protocol_error",
        "internal_error",
    ]
    assert all(error["retry"]["replay"] == "safe" for error in errors)
    assert all(
        "messages" not in page and "matched_count" not in page for page in pages[1:-1]
    )
    assert "private upstream text" not in str(result) + caplog.text


def test_batch_reports_all_failed_folders_without_fake_empty_pages(monkeypatch):
    runtime, calls = make_runtime(monkeypatch)
    result = runtime.search_messages_in_folders(
        account="test", folders=["Denied", "Offline"], query="invoice"
    )
    pages = cast(list[dict[str, Any]], result["results"])
    assert len(pages) == 2 and all("error" in page for page in pages)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"folders": []},
        {"folders": ["INBOX"] * 2},
        {"folders": [str(index) for index in range(11)]},
        {"folders": "INBOX"},
        {"folders": [None]},
        {"folders": [""]},
        {"folders": ["INBOX", "bad\r\nname"]},
        {"folders": ["INBOX", "\ud800"]},
        {"limit_per_folder": 0},
        {"limit_per_folder": 101},
        {"query": ""},
        {"since": "2026-02-30"},
    ],
)
def test_invalid_batch_is_rejected_before_any_search(monkeypatch, changes):
    runtime, calls = make_runtime(monkeypatch)
    arguments: dict[str, Any] = {
        "account": "test",
        "folders": ["INBOX"],
        "query": "invoice",
        **changes,
    }
    with pytest.raises(PluginValidationError):
        runtime.search_messages_in_folders(**arguments)
    assert calls == []


def test_batch_reuses_search_permission_even_for_accessible_folder(monkeypatch):
    runtime, calls = make_runtime(monkeypatch)
    runtime._policies["bot"].folders["NoSearch"] = IMAPFolderOperationPolicyConfig(
        search=IMAPOperationDecision.deny,
    )
    result = runtime.search_messages_in_folders(
        account="test", folders=["NoSearch", "Sent"], query="invoice"
    )
    pages = cast(list[dict[str, Any]], result["results"])
    assert pages[0]["error"]["code"] == "policy_denied"
    assert "messages" in pages[1]
    assert [call["folder"] for call in calls] == ["Sent"]


def test_batch_accepts_ten_folders_and_preserves_empty_unsupported_pages(monkeypatch):
    runtime, calls = make_runtime(monkeypatch)

    def empty_search(**arguments):
        calls.append(arguments)
        return IMAPMessagePage([], 0, pagination_supported=False)

    monkeypatch.setattr(
        runtime._make_client(runtime._accounts["test"]), "search_messages", empty_search
    )
    folders = [f"Folder{index}" for index in range(10)]
    result = runtime.search_messages_in_folders(
        account="test", folders=folders, body="invoice"
    )
    pages = cast(list[dict[str, Any]], result["results"])
    assert [page["folder"] for page in pages] == folders
    assert len(calls) == 10
    assert all(page["messages"] == [] and page["matched_count"] == 0 for page in pages)
    assert all(
        page["pagination_supported"] is False and page["truncated"] is False
        for page in pages
    )


def test_batch_policy_preview_checks_every_folder_without_searching(monkeypatch):
    runtime, calls = make_runtime(monkeypatch)
    result = runtime.check_operation(
        "search_messages_in_folders",
        {
            "account": "test",
            "folders": ["INBOX", "Denied"],
            "query": "invoice",
        },
    )
    assert result["allowed"] is False
    checks = cast(list[dict[str, Any]], result["folders"])
    assert [item["folder"] for item in checks] == ["INBOX", "Denied"]
    assert [item["check"]["allowed"] for item in checks] == [True, False]
    assert calls == []


def test_whole_account_discovers_all_selectable_accessible_folders(monkeypatch):
    runtime, calls = make_runtime(monkeypatch)
    client = runtime._make_client(runtime._accounts["test"])
    names = [
        "INBOX",
        *[f"Archives.{index}" for index in range(148)],
        "Offline",
        "NoSearch",
        "Sent ",
    ]
    runtime._policies["bot"].folders["NoSearch"] = IMAPFolderOperationPolicyConfig(
        search=IMAPOperationDecision.deny,
    )
    discoveries = []

    def discover():
        discoveries.append(True)
        return [
            *[IMAPMailbox(name=name, delimiter=".", flags=()) for name in names],
            IMAPMailbox(name="Denied", delimiter=".", flags=()),
            IMAPMailbox(name="Container", delimiter=".", flags=(r"\Noselect",)),
        ]

    monkeypatch.setattr(client, "list_folders", discover)
    result = runtime.search_messages_in_folders(
        account="test",
        all_folders=True,
        from_text="dell",
        body="invoice",
        limit_per_folder=1,
    )
    pages = cast(list[dict[str, Any]], result["results"])
    assert [page["folder"] for page in pages] == names
    assert [call["folder"] for call in calls] == [
        name for name in names if name != "NoSearch"
    ]
    assert len(discoveries) == 1
    assert pages[-3]["error"]["code"] == "upstream_timeout"
    assert pages[-2]["error"]["code"] == "policy_denied"
    assert pages[-1]["folder"] == "Sent " and pages[-1]["truncated"] is True
    assert all(
        call["from_text"] == "dell" and call["body"] == "invoice" for call in calls
    )


def test_whole_account_empty_account_and_fresh_discovery(monkeypatch):
    runtime, calls = make_runtime(monkeypatch)
    client = runtime._make_client(runtime._accounts["test"])
    listings = iter([[], [IMAPMailbox(name="New", delimiter="/", flags=())]])
    monkeypatch.setattr(client, "list_folders", lambda: next(listings))
    assert (
        runtime.search_messages_in_folders(
            account="test", all_folders=True, query="invoice"
        )["results"]
        == []
    )
    assert calls == []
    runtime.search_messages_in_folders(
        account="test", all_folders=True, query="invoice"
    )
    assert [call["folder"] for call in calls] == ["New"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"all_folders": True, "folders": ["INBOX"]},
        {"all_folders": True, "folders": []},
        {"all_folders": "true"},
        {},
        {"all_folders": True, "since": "2026-02-30"},
        {"all_folders": True, "limit_per_folder": 101},
    ],
)
def test_invalid_whole_account_request_does_not_discover_or_search(
    monkeypatch, arguments
):
    runtime, calls = make_runtime(monkeypatch)
    client = runtime._make_client(runtime._accounts["test"])
    monkeypatch.setattr(
        client,
        "list_folders",
        lambda: pytest.fail("invalid request must not discover folders"),
    )
    with pytest.raises(PluginValidationError):
        runtime.search_messages_in_folders(account="test", query="invoice", **arguments)
    assert calls == []


def test_whole_account_policy_preview_discovers_without_searching(monkeypatch):
    runtime, calls = make_runtime(monkeypatch)
    runtime._policies["bot"].folders["NoSearch"] = IMAPFolderOperationPolicyConfig(
        search=IMAPOperationDecision.deny
    )
    client = runtime._make_client(runtime._accounts["test"])
    monkeypatch.setattr(
        client,
        "list_folders",
        lambda: [
            IMAPMailbox(name=name, delimiter="/", flags=())
            for name in ["INBOX", "NoSearch", "Denied"]
        ],
    )
    result = runtime.check_operation(
        "search_messages_in_folders",
        {"account": "test", "all_folders": True, "query": "invoice"},
    )
    assert result["allowed"] is False
    checks = cast(list[dict[str, Any]], result["folders"])
    assert [item["folder"] for item in checks] == ["INBOX", "NoSearch"]
    assert [item["check"]["allowed"] for item in checks] == [True, False]
    assert calls == []


@pytest.mark.parametrize(
    "exception, code",
    [
        (TimeoutError, "upstream_timeout"),
        (OSError, "upstream_unavailable"),
        (imaplib.IMAP4.abort, "upstream_unavailable"),
        (imaplib.IMAP4.error, "upstream_rejected"),
        (RuntimeError, "internal_error"),
    ],
)
def test_whole_account_discovery_failure_is_safe_for_execution_and_preview(
    monkeypatch, caplog, exception, code
):
    runtime, calls = make_runtime(monkeypatch)
    client = runtime._make_client(runtime._accounts["test"])

    def unavailable():
        raise exception("private upstream diagnostic")

    monkeypatch.setattr(client, "list_folders", unavailable)
    with pytest.raises(OperationError) as caught:
        runtime.search_messages_in_folders(
            account="test", all_folders=True, query="invoice"
        )
    assert caught.value.code == code
    result = runtime.check_operation(
        "search_messages_in_folders",
        {
            "account": "test",
            "all_folders": True,
            "query": "invoice",
        },
    )
    error = cast(dict[str, Any], result["error"])
    assert result["allowed"] is False and error["code"] == code
    assert error["retry"]["replay"] == "safe"
    assert (
        "private upstream diagnostic"
        not in str(result) + str(caught.value) + caplog.text
    )
    assert calls == []

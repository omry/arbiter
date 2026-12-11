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
    result = runtime.search_messages(
        account="test",
        folder=["INBOX ", "Sent"],
        from_text="dell",
        gmail_query="+invoice",
        body="U3011",
        since="2024-01-01",
        before="2025-01-01",
        limit=1,
        offset=1,
    )
    assert list(cast(dict[str, object], result["results"])) == ["INBOX ", "Sent"]
    pages = list(cast(dict[str, dict[str, Any]], result["results"]).values())
    assert [page["folder"] for page in pages] == ["INBOX ", "Sent"]
    assert [call["folder"] for call in calls] == ["INBOX ", "Sent"]
    for page, call in zip(pages, calls):
        assert page["account"] == "test"
        assert [message["uid"] for message in page["messages"]] == ["42"]
        assert page["matched_count"] == 3 and page["truncated"] is True
        assert (
            page["pagination_supported"] is True
            and page["offset"] == call["offset"] == 1
        )
        assert page["limit"] == call["limit"] == 1
        assert call["from_text"] == "dell" and call["body"] == "U3011"
        assert call["gmail_query"] == "+invoice" and page["gmail_query"] == "+invoice"
        assert call["since"] == "2024-01-01" and call["before"] == "2025-01-01"


def test_batch_retains_safe_per_folder_errors_and_continues(monkeypatch, caplog):
    runtime, calls = make_runtime(monkeypatch)
    folders = ["INBOX", "Denied", "Offline", "Broken", "Unexpected", "Sent"]
    result = runtime.search_messages(account="test", folder=folders, query="invoice")
    pages = list(cast(dict[str, dict[str, Any]], result["results"]).values())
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
    result = runtime.search_messages(
        account="test", folder=["Denied", "Offline"], query="invoice"
    )
    pages = list(cast(dict[str, dict[str, Any]], result["results"]).values())
    assert len(pages) == 2 and all("error" in page for page in pages)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"folder": []},
        {"folder": ["INBOX"] * 2},
        {"folder": [None]},
        {"folder": [""]},
        {"folder": ["INBOX", "bad\r\nname"]},
        {"folder": ["INBOX", "\ud800"]},
        {"limit": 0},
        {"limit": 101},
        {"offset": -1},
        {"query": ""},
        {"since": "2026-02-30"},
    ],
)
def test_invalid_batch_is_rejected_before_any_search(monkeypatch, changes):
    runtime, calls = make_runtime(monkeypatch)
    arguments: dict[str, Any] = {
        "account": "test",
        "folder": ["INBOX"],
        "query": "invoice",
        **changes,
    }
    with pytest.raises(PluginValidationError):
        runtime.search_messages(**arguments)
    assert calls == []


def test_catalog_preserves_single_response_and_maps_even_one_folder_list(monkeypatch):
    from arbiter_imap import IMAPServicePlugin
    from arbiter_server.services import (
        OperationCatalog,
        RuntimeRegistry,
        ServicePluginContext,
    )

    runtime, _ = make_runtime(monkeypatch)
    catalog = OperationCatalog(
        [IMAPServicePlugin()],
        ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime})),
        max_account_preview_limit=8,
        max_operation_preview_limit=8,
    )
    single = cast(
        dict[str, Any],
        catalog.invoke_operation(
            "imap:search_messages",
            {"account": "test", "folder": "Sent ", "query": "invoice"},
        ),
    )
    multi = cast(
        dict[str, Any],
        catalog.invoke_operation(
            "imap:search_messages",
            {"account": "test", "folder": ["Sent "], "query": "invoice"},
        ),
    )
    assert "results" not in single
    assert multi == {"account": "test", "results": {"Sent ": single}}


@pytest.mark.parametrize("operation", ["search_messages", "search_account"])
def test_search_unknown_account_names_the_public_operation(monkeypatch, operation):
    runtime, calls = make_runtime(monkeypatch)
    with pytest.raises(PluginValidationError, match=f"{operation} requires"):
        getattr(runtime, operation)(account="unknown", query="invoice")
    assert calls == []


def test_batch_reuses_search_permission_even_for_accessible_folder(monkeypatch):
    runtime, calls = make_runtime(monkeypatch)
    runtime._policies["bot"].folders["NoSearch"] = IMAPFolderOperationPolicyConfig(
        search=IMAPOperationDecision.deny,
    )
    result = runtime.search_messages(
        account="test", folder=["NoSearch", "Sent"], query="invoice"
    )
    pages = list(cast(dict[str, dict[str, Any]], result["results"]).values())
    assert pages[0]["error"]["code"] == "policy_denied"
    assert "messages" in pages[1]
    assert [call["folder"] for call in calls] == ["Sent"]


def test_batch_accepts_150_folders_and_preserves_empty_unsupported_pages(monkeypatch):
    runtime, calls = make_runtime(monkeypatch)

    def empty_search(**arguments):
        calls.append(arguments)
        return IMAPMessagePage([], 0, pagination_supported=False)

    monkeypatch.setattr(
        runtime._make_client(runtime._accounts["test"]), "search_messages", empty_search
    )
    folders = [f"Folder{index}" for index in range(150)]
    result = runtime.search_messages(account="test", folder=folders, body="invoice")
    pages = list(cast(dict[str, dict[str, Any]], result["results"]).values())
    assert [page["folder"] for page in pages] == folders
    assert len(calls) == 150
    assert all(page["messages"] == [] and page["matched_count"] == 0 for page in pages)
    assert all(
        page["pagination_supported"] is False and page["truncated"] is False
        for page in pages
    )


def test_batch_policy_preview_checks_every_folder_without_searching(monkeypatch):
    runtime, calls = make_runtime(monkeypatch)
    result = runtime.check_operation(
        "search_messages",
        {
            "account": "test",
            "folder": ["INBOX", "Denied"],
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
    result = runtime.search_account(
        account="test",
        from_text="dell",
        body="invoice",
        limit_per_folder=1,
    )
    pages = list(cast(dict[str, dict[str, Any]], result["results"]).values())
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
    assert runtime.search_account(account="test", query="invoice")["results"] == {}
    assert calls == []
    runtime.search_account(account="test", query="invoice")
    assert [call["folder"] for call in calls] == ["New"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"since": "2026-02-30"},
        {"limit_per_folder": 101},
        {"body": ""},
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
        runtime.search_account(account="test", query="invoice", **arguments)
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
        "search_account",
        {"account": "test", "query": "invoice"},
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
        runtime.search_account(account="test", query="invoice")
    assert caught.value.code == code
    result = runtime.check_operation(
        "search_account",
        {
            "account": "test",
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

from __future__ import annotations

import imaplib
from typing import Any

import pytest

from arbiter_imap import IMAPRuntime, IMAPServicePlugin
from arbiter_imap.client import IMAPClient, IMAPMessagePage
from arbiter_imap.config import (
    IMAPAccessPolicyConfig,
    IMAPConfig,
    IMAPFolderAccessConfig,
    IMAPFolderAccessRuleConfig,
)
from arbiter_server.errors import OperationError, PluginValidationError
from arbiter_server.services import RuntimeRegistry, ServicePluginContext


class WireIMAP(imaplib.IMAP4):
    """Use stdlib command serialization, capturing bytes instead of a socket."""

    def __init__(self) -> None:
        self.state = "AUTH"
        self.literal = None
        # imaplib uses bytes here; the supported type stubs declare str.
        setattr(self, "tagpre", b"A")
        self.tagnum = 0
        self.tagged_commands = {}
        self.untagged_responses = {}
        self.is_readonly = False
        self._encoding = "ascii"
        self.utf8_enabled = False
        self.debug = 0
        self.wire: list[bytes] = []

    def send(self, data: Any) -> None:
        self.wire.append(bytes(data))

    def _log(self, line: str) -> None:
        pass

    def _get_tagged_response(
        self, tag: bytes, *, expect_bye: bool = False
    ) -> tuple[str, list[bytes]]:
        return "OK", []

    def _get_response(self) -> None:
        return None  # Accept an APPEND literal continuation.

    def shutdown(self) -> None:
        pass


def wire_client(monkeypatch: pytest.MonkeyPatch) -> tuple[IMAPClient, WireIMAP]:
    server = WireIMAP()
    client = IMAPClient(IMAPConfig())
    monkeypatch.setattr(client, "_connect", lambda: server)
    return client, server


INJECTION = "safe\r\nX1 DELETE INBOX\r\nX2 NOOP"
CONTROLS = ["\r", "\n", "\r\n", "\x00", "\t", "\x1f", "\x7f"]


@pytest.mark.parametrize("query", [INJECTION, *[f"a{c}b" for c in CONTROLS]])
def test_search_injection_never_reaches_imap_wire(monkeypatch, query):
    client, server = wire_client(monkeypatch)

    with pytest.raises(PluginValidationError) as caught:
        client.search_messages(folder="INBOX", query=query, limit=1)

    assert server.wire == []
    assert caught.value.to_dict()["error"] == {
        "code": "validation_error",
        "message": "Invalid plugin operation arguments.",
        "plugin": "imap",
        "domain_code": "invalid_arguments",
        "retry": {"transient": "no", "replay": "safe"},
    }
    assert query not in str(caught.value.to_dict())


MAILBOX_OPERATIONS: list[tuple[str, dict[str, Any], str]] = [
    ("test_connection", {"folders": ["INBOX"]}, "folders"),
    ("list_messages", {"folder": "INBOX", "limit": 1}, "folder"),
    ("get_message", {"folder": "INBOX", "uid": "42"}, "folder"),
    ("get_raw_message", {"folder": "INBOX", "uid": "42"}, "folder"),
    (
        "get_attachment",
        {"folder": "INBOX", "uid": "42", "attachment_id": "part-1"},
        "folder",
    ),
    ("search_messages", {"folder": "INBOX", "query": "invoice", "limit": 1}, "folder"),
    (
        "move_message",
        {"source_folder": "INBOX", "destination_folder": "Archive", "uid": "42"},
        "source_folder",
    ),
    (
        "move_message",
        {"source_folder": "INBOX", "destination_folder": "Archive", "uid": "42"},
        "destination_folder",
    ),
    ("mark_message_read", {"folder": "INBOX", "uid": "42", "read": True}, "folder"),
    ("get_message_flags", {"folder": "INBOX", "uid": "42"}, "folder"),
    (
        "update_message_flags",
        {"folder": "INBOX", "uid": "42", "add_flags": ["\\Seen"], "remove_flags": []},
        "folder",
    ),
    ("delete_message", {"folder": "INBOX", "uid": "42"}, "folder"),
    ("append_message", {"folder": "Drafts", "message_bytes": b"body\r\n"}, "folder"),
]


@pytest.mark.parametrize("operation,arguments,argument", MAILBOX_OPERATIONS)
@pytest.mark.parametrize("control", CONTROLS)
def test_mailbox_controls_are_rejected_before_any_command(
    monkeypatch, operation, arguments, argument, control
):
    client, server = wire_client(monkeypatch)
    value = f"INBOX{control}X1 DELETE INBOX"
    arguments = {
        **arguments,
        argument: ["INBOX", value] if argument == "folders" else value,
    }

    with pytest.raises(PluginValidationError):
        getattr(client, operation)(**arguments)

    assert server.wire == []


def test_quotes_and_backslashes_stay_inside_one_search_argument(monkeypatch):
    client, server = wire_client(monkeypatch)
    client.search_messages(folder='My "Inbox"\\Folder', query='a"\\b', limit=1)

    assert server.wire == [
        b'A0 EXAMINE "My \\"Inbox\\"\\\\Folder"\r\n',
        b'A1 UID SEARCH TEXT "a\\"\\\\b"\r\n',
        b"A2 LOGOUT\r\n",
    ]


def test_append_keeps_message_newlines_in_a_literal(monkeypatch):
    client, server = wire_client(monkeypatch)
    message = b"Subject: draft\r\n\r\nX1 DELETE INBOX\r\n"
    client.append_message(folder='My "Drafts"', message_bytes=message)

    assert server.wire == [
        b'A0 APPEND "My \\"Drafts\\"" (\\Seen) {'
        + str(len(message)).encode()
        + b"}\r\n",
        message,
        b"\r\n",
        b"A1 LOGOUT\r\n",
    ]


@pytest.mark.parametrize("argument", ["query", "folder"])
@pytest.mark.parametrize("control", [chr(c) for c in range(32)] + ["\x7f"])
def test_runtime_rejects_controls_before_stripping_and_client_creation(
    argument, control
):
    calls: list[IMAPConfig] = []

    def forbidden_factory(config: IMAPConfig) -> Any:
        calls.append(config)
        raise AssertionError("Invalid arguments must not create an IMAP client")

    runtime = IMAPRuntime(
        accounts={"primary": IMAPConfig()},
        policies={
            "bot": IMAPAccessPolicyConfig(
                folder_access=IMAPFolderAccessConfig(
                    rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
                )
            )
        },
        imap_client_factory=forbidden_factory,
    )
    arguments = {"account": "primary", "folder": "INBOX", "query": "invoice"}
    arguments[argument] = control + arguments[argument] + control

    with pytest.raises(PluginValidationError):
        IMAPServicePlugin().invoke_operation(
            "search_messages",
            arguments,
            ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime})),
        )

    assert calls == []


@pytest.mark.parametrize(
    "operation,arguments",
    [
        (name, {**arguments, "uid": INJECTION})
        for name, arguments, _ in MAILBOX_OPERATIONS
        if "uid" in arguments
    ],
)
def test_uid_injection_never_reaches_imap_wire(monkeypatch, operation, arguments):
    client, server = wire_client(monkeypatch)
    with pytest.raises(PluginValidationError):
        getattr(client, operation)(**arguments)
    assert server.wire == []


@pytest.mark.parametrize("flag", [INJECTION, "tag) (\\Deleted", "flag name"])
@pytest.mark.parametrize("argument", ["add_flags", "remove_flags", "flags"])
def test_invalid_flags_are_rejected_before_any_flag_write(monkeypatch, flag, argument):
    client, server = wire_client(monkeypatch)
    with pytest.raises(PluginValidationError):
        if argument == "flags":
            client.append_message(folder="Drafts", message_bytes=b"body", flags=[flag])
        else:
            arguments = {"add_flags": ["\\Seen"], "remove_flags": []}
            arguments[argument] = [flag]
            client.update_message_flags(folder="INBOX", uid="42", **arguments)
    assert server.wire == []


def test_move_fallback_uses_the_same_safe_mailbox_encoding(monkeypatch):
    client, server = wire_client(monkeypatch)

    def complete(tag: bytes, *, expect_bye: bool = False) -> tuple[str, list[bytes]]:
        if server.wire[-1].startswith(tag + b" UID MOVE "):
            return "BAD", [b"MOVE unsupported"]
        return "OK", []

    monkeypatch.setattr(server, "_get_tagged_response", complete)
    client.move_message(
        source_folder="INBOX", uid="42", destination_folder='My "Archive"\\Folder'
    )

    mailbox = b'"My \\"Archive\\"\\\\Folder"'
    assert server.wire == [
        b'A0 SELECT "INBOX"\r\n',
        b"A1 UID MOVE 42 " + mailbox + b"\r\n",
        b"A2 UID COPY 42 " + mailbox + b"\r\n",
        b"A3 UID STORE 42 +FLAGS.SILENT (\\Deleted)\r\n",
        b"A4 UID EXPUNGE 42\r\n",
        b"A5 LOGOUT\r\n",
    ]


def test_unicode_search_omits_charset_when_utf8_accept_is_already_enabled(monkeypatch):
    client, server = wire_client(monkeypatch)
    server.utf8_enabled = True
    client.search_messages(folder="INBOX", query="מסך", limit=1)
    assert server.wire == [
        b'A0 EXAMINE "INBOX"\r\n',
        b'A1 UID SEARCH TEXT "' + "מסך".encode("utf-8") + b'"\r\n',
        b"A2 LOGOUT\r\n",
    ]


@pytest.mark.parametrize(
    "field,key",
    [
        ("from_text", "FROM"),
        ("to_text", "TO"),
        ("cc_text", "CC"),
        ("subject", "SUBJECT"),
        ("body", "BODY"),
    ],
)
def test_each_field_is_a_literal_substring_not_query_syntax(monkeypatch, field, key):
    client, server = wire_client(monkeypatch)
    arguments: dict[str, Any] = {"folder": "INBOX", "limit": 1, field: 'a" OR ALL \\b'}
    client.search_messages(**arguments)
    assert server.wire[1] == f'A1 UID SEARCH {key} "a\\" OR ALL \\\\b"\r\n'.encode()


def test_combined_native_criteria_use_and_and_internal_date_boundaries(monkeypatch):
    client, server = wire_client(monkeypatch)
    client.search_messages(
        folder="INBOX",
        query=" invoice ",
        from_text="sender",
        to_text="recipient",
        cc_text="copy",
        subject="screen",
        body="order",
        since="2024-02-29",
        before="2024-03-01",
        limit=1,
    )
    assert (
        server.wire[1]
        == b'A1 UID SEARCH TEXT "invoice" FROM "sender" TO "recipient" CC "copy" SUBJECT "screen" BODY "order" SINCE 29-Feb-2024 BEFORE 01-Mar-2024\r\n'
    )


def test_multiple_unicode_fields_in_utf8_mode_use_quoted_values_without_charset(
    monkeypatch,
):
    client, server = wire_client(monkeypatch)
    server.utf8_enabled = True
    client.search_messages(folder="INBOX", from_text="José", subject="מסך", limit=1)
    assert server.wire[1] == 'A1 UID SEARCH FROM "José" SUBJECT "מסך"\r\n'.encode()


@pytest.mark.parametrize(
    "field",
    ["query", "gmail_query", "from_text", "to_text", "cc_text", "subject", "body"],
)
@pytest.mark.parametrize(
    "value", [INJECTION, "", "  ", "bad\x00value", "bad\ud800value"]
)
def test_invalid_filter_is_rejected_before_connection(monkeypatch, field, value):
    client, server = wire_client(monkeypatch)
    with pytest.raises(PluginValidationError):
        client.search_messages(folder="INBOX", limit=1, **{field: value})
    assert server.wire == []


@pytest.mark.parametrize(
    "filters",
    [
        {},
        {"since": "2026-02-29"},
        {"since": "20261211"},
        {"since": "2026-12-11T00:00:00Z"},
        {"before": "2026-13-01"},
        {"since": "2026-02-01", "before": "2026-01-01"},
        {"since": "2026-01-01", "before": "2026-01-01"},
    ],
)
def test_missing_criteria_and_invalid_calendar_ranges_are_rejected_before_connection(
    monkeypatch, filters
):
    client, server = wire_client(monkeypatch)
    with pytest.raises(PluginValidationError):
        client.search_messages(folder="INBOX", limit=1, **filters)
    assert server.wire == []


def test_date_only_search_is_valid_and_uses_internal_date_criteria(monkeypatch):
    client, server = wire_client(monkeypatch)
    client.search_messages(
        folder="INBOX", since="2026-01-01", before="2027-01-01", limit=1
    )
    assert server.wire[1] == b"A1 UID SEARCH SINCE 01-Jan-2026 BEFORE 01-Jan-2027\r\n"


@pytest.mark.parametrize(
    "query",
    [
        "+Dino",
        "from:person@example.com subject:(invoice OR receipt)",
        "has:attachment in:unread",
        'subject:"quoted value" \\folder',
    ],
)
def test_gmail_query_uses_one_native_argument_without_local_parsing(monkeypatch, query):
    from arbiter_imap.wire import quote_imap_string

    client, server = wire_client(monkeypatch)
    server.capabilities = ("IMAP4REV1", "X-GM-EXT-1")
    client.search_messages(folder="INBOX", gmail_query=query, limit=1)
    assert server.wire == [
        b'A0 EXAMINE "INBOX"\r\n',
        b"A1 UID SEARCH X-GM-RAW "
        + quote_imap_string(query, argument="gmail_query").encode()
        + b"\r\n",
        b"A2 LOGOUT\r\n",
    ]


def test_gmail_query_preserves_whitespace_and_combines_with_native_filters(monkeypatch):
    client, server = wire_client(monkeypatch)
    server.capabilities = ("X-GM-EXT-1",)
    client.search_messages(
        folder="INBOX",
        gmail_query=" +Dino ",
        query="invoice",
        subject="receipt",
        limit=1,
    )
    assert (
        server.wire[1]
        == b'A1 UID SEARCH TEXT "invoice" SUBJECT "receipt" X-GM-RAW " +Dino "\r\n'
    )


@pytest.mark.parametrize("utf8_enabled", [False, True])
def test_gmail_unicode_query_uses_existing_utf8_framing(monkeypatch, utf8_enabled):
    client, server = wire_client(monkeypatch)
    server.capabilities = ("X-GM-EXT-1",)
    server.utf8_enabled = utf8_enabled
    query = "subject:מסך +Dino"
    client.search_messages(folder="INBOX", gmail_query=query, limit=1)
    if utf8_enabled:
        assert server.wire[1] == b'A1 UID SEARCH X-GM-RAW "' + query.encode() + b'"\r\n'
    else:
        assert server.wire[1:4] == [
            b"A1 UID SEARCH CHARSET UTF-8 X-GM-RAW {"
            + str(len(query.encode())).encode()
            + b"}\r\n",
            query.encode(),
            b"\r\n",
        ]


@pytest.mark.parametrize(
    "capabilities",
    [
        (),
        ("IMAP4REV1",),
        ("X-GM-RAW",),
        ("X-GM-RAW-PROTOTYPE-1",),
        ("X-GM-RAW-PROTOTYPE-3",),
        ("X-GM-RAW-PROTOTYPE-40",),
    ],
)
def test_gmail_query_requires_supported_capability_without_fallback(
    monkeypatch, capabilities
):
    client, server = wire_client(monkeypatch)
    server.capabilities = capabilities
    with pytest.raises(OperationError) as caught:
        client.search_messages(folder="INBOX", gmail_query="private-query", limit=1)
    assert caught.value.domain_code == "gmail_search_not_supported"
    assert caught.value.details == {
        "required_capabilities": ["X-GM-EXT-1", "X-GM-RAW-PROTOTYPE-4"]
    }
    assert "private-query" not in str(caught.value.to_dict())
    assert server.wire == [b"A0 LOGOUT\r\n"]


@pytest.mark.parametrize("query", ["x" * 4097, "מסך" * 683])
def test_gmail_query_size_is_bounded_by_utf8_bytes_before_connection(
    monkeypatch, query
):
    client, server = wire_client(monkeypatch)
    with pytest.raises(PluginValidationError):
        client.search_messages(folder="INBOX", gmail_query=query, limit=1)
    assert server.wire == []


def test_gmail_query_at_byte_limit_is_accepted(monkeypatch):
    client, server = wire_client(monkeypatch)
    server.capabilities = ("X-GM-EXT-1",)
    client.search_messages(folder="INBOX", gmail_query="x" * 4096, limit=1)
    assert b"X-GM-RAW" in server.wire[1]


@pytest.mark.parametrize("capability", ["X-GM-EXT-1", "X-GM-RAW-PROTOTYPE-4"])
def test_gmail_capability_does_not_change_ordinary_query_semantics(
    monkeypatch, capability
):
    client, server = wire_client(monkeypatch)
    server.capabilities = (capability,)
    client.search_messages(folder="INBOX", query="+Dino", limit=1)
    assert server.wire[1] == b'A1 UID SEARCH TEXT "+Dino"\r\n'


def test_gmail_server_without_partial_extension_rejects_offset_without_search(
    monkeypatch,
):
    client, server = wire_client(monkeypatch)
    server.capabilities = ("X-GM-EXT-1",)
    with pytest.raises(OperationError) as caught:
        client.search_messages(folder="INBOX", gmail_query="+Dino", limit=1, offset=1)
    assert caught.value.domain_code == "pagination_not_supported"
    assert not any(b"UID SEARCH" in line for line in server.wire)


def test_runtime_schema_forwards_gmail_query_and_preserves_policy_and_counts(
    monkeypatch,
):
    calls: list[dict[str, Any]] = []

    def search(**values):
        calls.append(values)
        return IMAPMessagePage([], 7)

    client = IMAPClient(IMAPConfig())
    monkeypatch.setattr(client, "search_messages", search)
    runtime = IMAPRuntime(
        accounts={"primary": IMAPConfig()},
        policies={
            "bot": IMAPAccessPolicyConfig(
                folder_access=IMAPFolderAccessConfig(
                    rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
                )
            )
        },
        imap_client_factory=lambda config: client,
    )
    result = IMAPServicePlugin().invoke_operation(
        "search_messages",
        {"account": "primary", "folder": "INBOX", "gmail_query": "+Dino", "limit": 2},
        ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime})),
    )
    assert calls[0]["gmail_query"] == "+Dino"
    assert isinstance(result, dict)
    assert result["gmail_query"] == "+Dino"
    assert result["matched_count"] == 7 and result["truncated"] is True
    assert result["pagination_supported"] is False


@pytest.mark.parametrize("query", [INJECTION, "", " ", "bad\ud800value", "x" * 4097])
def test_runtime_gmail_validation_precedes_client_creation(query):
    def forbidden(config):
        raise AssertionError("invalid arguments must not create a client")

    runtime = IMAPRuntime(
        accounts={"primary": IMAPConfig()},
        policies={
            "bot": IMAPAccessPolicyConfig(
                folder_access=IMAPFolderAccessConfig(
                    rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
                )
            )
        },
        imap_client_factory=forbidden,
    )
    with pytest.raises(PluginValidationError):
        runtime.search_messages(account="primary", folder="INBOX", gmail_query=query)


def test_gmail_native_syntax_cannot_bypass_folder_policy():
    from arbiter_server.errors import PluginPolicyError

    def forbidden(config):
        raise AssertionError("denied folder must not create a client")

    runtime = IMAPRuntime(
        accounts={"primary": IMAPConfig()},
        policies={
            "bot": IMAPAccessPolicyConfig(
                folder_access=IMAPFolderAccessConfig(
                    rules=[
                        IMAPFolderAccessRuleConfig(deny_glob="*"),
                        IMAPFolderAccessRuleConfig(allow_exact="INBOX"),
                    ]
                )
            )
        },
        imap_client_factory=forbidden,
    )
    with pytest.raises(PluginPolicyError):
        runtime.search_messages(
            account="primary", folder="Private", gmail_query="in:anywhere +Dino"
        )


@pytest.mark.parametrize(("seen", "key"), [(False, "UNSEEN"), (True, "SEEN")])
def test_seen_alone_is_a_valid_search_and_sends_native_key(monkeypatch, seen, key):
    client, server = wire_client(monkeypatch)
    client.search_messages(folder="INBOX", seen=seen, limit=1)
    assert server.wire[0] == b'A0 EXAMINE "INBOX"\r\n'
    assert server.wire[1] == f"A1 UID SEARCH {key}\r\n".encode()


def test_seen_combines_with_other_filters_using_and(monkeypatch):
    client, server = wire_client(monkeypatch)
    client.search_messages(
        folder="INBOX", from_text="store", since="2026-01-01", seen=False, limit=1
    )
    assert server.wire[1] == b'A1 UID SEARCH FROM "store" SINCE 01-Jan-2026 UNSEEN\r\n'


@pytest.mark.parametrize("value", [0, 1, "false", "true", "", [], {}])
def test_non_boolean_seen_is_rejected_before_connection(monkeypatch, value):
    client, server = wire_client(monkeypatch)
    with pytest.raises(PluginValidationError):
        client.search_messages(folder="INBOX", seen=value, limit=1)
    assert server.wire == []

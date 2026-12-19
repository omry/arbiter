from __future__ import annotations

from contextlib import nullcontext
from email import policy
from email.parser import BytesParser
from typing import Any, cast
from unittest.mock import Mock

import pytest

from arbiter_imap import IMAPRuntime
from arbiter_imap.client import IMAPClient
from arbiter_imap.config import (
    IMAPAccessPolicyConfig,
    IMAPConfig,
    IMAPFlagMode,
    IMAPFolderAccessConfig,
    IMAPFolderAccessRuleConfig,
    IMAPFolderConfig,
    IMAPFolderKind,
    IMAPOperationDecision,
)
from arbiter_server.errors import (
    OperationError,
    PluginPolicyError,
    PluginValidationError,
)
from arbiter_server.services import (
    OperationCatalog,
    RuntimeRegistry,
    ServicePluginContext,
)
from arbiter_server.storage import PluginStorage
from arbiter_smtp import SMTPRuntime, SMTPServicePlugin, SentCopyDestination
from arbiter_smtp.config import (
    SMTPConfig,
    SMTPServicePolicyConfig,
    SMTPSentCopyFailureMode,
)

ORIGINAL = b"""From: Alice <alice@example.org>
Reply-To: support@example.org
To: Me <agent@example.com>, Carol <carol@example.org>
Cc: other@example.com, CAROL@example.org, bob@example.org
Bcc: private@example.com
Subject: Re: AW: Fwd: WG: FW: Dinner plans
Message-ID: <original@example.org>
References: <first@example.org> <second@example.org>
List-Id: dinner.example.org
Date: Fri, 11 Dec 2026 15:04:05 +0000
Content-Type: text/plain; charset=utf-8

Dinner at 7?
<please confirm>
"""
REPLY = dict(account="personal", folder="INBOX", message_id="42", text_body="Yes!")
NEW = dict(
    account="personal", to=["alice@example.org"], subject="Hi", text_body="Hello"
)


class Mail:
    def __init__(self, tmp_path):
        self.client = Mock(spec=IMAPClient)
        self.client.read_reply_source.return_value = (ORIGINAL, "17")
        self.smtp = Mock()
        self.copy = Mock()
        self.copy.resolve_destination.return_value = (
            self.copy.check_destination.return_value
        ) = SentCopyDestination("personal", "Sent")
        self.policy = SMTPServicePolicyConfig()
        self.policy.limits.max_messages_per_minute = 1
        self.imap_policy = IMAPAccessPolicyConfig(
            folder_access=IMAPFolderAccessConfig(
                rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
            )
        )
        defaults = self.imap_policy.operation_defaults
        defaults.folder_append = IMAPOperationDecision.allow
        defaults.system_flags.SEEN = defaults.system_flags.DRAFT = (
            defaults.system_flags.ANSWERED
        ) = IMAPFlagMode.read_write
        imap = IMAPRuntime(
            accounts={
                "personal": IMAPConfig(
                    folders={"Drafts": IMAPFolderConfig(kind=IMAPFolderKind.DRAFTS)}
                )
            },
            policies={"bot": self.imap_policy},
            imap_client_factory=lambda _: self.client,
        )
        self.runtime = SMTPRuntime(
            accounts={"personal": SMTPConfig(aliases=["Other@example.com"])},
            policies={"bot": self.policy},
            smtp_client_factory=lambda _: self.smtp,
            plugin_storage=PluginStorage(plugin_name="smtp", root=tmp_path),
            sent_message_appender=self.copy,
        )
        self.catalog = OperationCatalog(
            [SMTPServicePlugin()],
            ServicePluginContext(RuntimeRegistry({"smtp": self.runtime, "imap": imap})),
            max_account_preview_limit=10,
            max_operation_preview_limit=10,
        )

    def run(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return cast(dict[str, Any], self.catalog.invoke_operation("smtp:" + name, args))

    def no_delivery(self):
        self.smtp.send.assert_not_called()
        self.copy.append_sent_message.assert_not_called()
        self.client.mark_answered.assert_not_called()
        assert self.runtime._attempt_timestamps == {}
        assert self.runtime._idempotency_stores == {}


@pytest.fixture
def mail(tmp_path):
    return Mail(tmp_path)


def test_reply_plan_and_delivery(mail):
    args = {
        **REPLY,
        "html_body": "<p>Yes!</p>",
        "remove": ["bob@example.org"],
        "add_cc": ["eve@example.org"],
        "add_bcc": ["hidden@example.org"],
    }
    preview = mail.run("preview_reply", args)
    assert preview["to"] == ["support@example.org", "carol@example.org"]
    assert preview["cc"] == ["eve@example.org"]
    assert preview["bcc"] == ["hidden@example.org"]
    assert preview["subject"] == "Re: Dinner plans"
    assert preview["text_body"].endswith(
        "alice@example.org wrote:\n> Dinner at 7?\n> <please confirm>"
    )
    assert (
        "<blockquote><pre>Dinner at 7?\n&lt;please confirm&gt;" in preview["html_body"]
    )
    assert [r["reason"] for r in preview["recipients"]] == [
        "Reply-To",
        "To",
        "added",
        "added",
    ]
    assert len(preview["warnings"]) == 3
    assert preview["effects"]["sent_copy"]["folder"] == "Sent"
    assert preview["effects"]["mark_answered"]["planned"]
    assert preview["draft"]["folder"] == "Drafts"
    assert preview["send"]["allowed"]
    mail.no_delivery()
    mail.client.append_message.assert_not_called()
    approved = {
        **args,
        "preview_digest": preview["preview_digest"],
        "idempotency_key": "reply",
    }
    result = mail.run("reply_email", approved)
    assert result["submitted"] and result["mark_answered"]["status"] == "succeeded"
    assert result["sent_copy"]["source"] == preview["source"] == result["source"]
    mail.client.mark_answered.assert_called_once_with(
        folder="INBOX", uid="42", uid_validity="17"
    )
    wire = mail.smtp.send.call_args.args[0]
    assert wire == mail.copy.append_sent_message.call_args.kwargs["message_bytes"]
    assert (
        mail.smtp.send.call_args.kwargs["recipients"]
        == preview["to"] + preview["cc"] + preview["bcc"]
    )
    msg = BytesParser(policy=policy.default).parsebytes(wire)
    assert not msg["Bcc"]
    assert msg["In-Reply-To"] == "<original@example.org>"
    assert (
        str(msg["References"]).split()
        == preview["references"]
        == ["<first@example.org>", "<second@example.org>", "<original@example.org>"]
    )
    for part, key in zip(msg.iter_parts(), ("text_body", "html_body")):
        assert part.get_content().replace("\r\n", "\n").rstrip() == preview[key]
    mail.policy.sent_copy.enabled = False
    replay = mail.run("reply_email", approved)
    assert replay == {**result, "idempotency_replayed": True}
    for changed in ({"message_id": "43"}, {"text_body": "No!"}, {"folder": "Other"}):
        with pytest.raises(OperationError, match="different payload"):
            mail.run("reply_email", {**approved, **changed})
    mail.smtp.send.assert_called_once()
    mail.client.mark_answered.assert_called_once()


@pytest.mark.parametrize(
    "original,args,expected_to,expected_cc",
    [
        (
            ORIGINAL.replace(
                b"To: Me <agent@example.com>, Carol <carol@example.org>",
                b"To: undisclosed-recipients:;",
            ),
            REPLY,
            ["support@example.org"],
            ["CAROL@example.org", "bob@example.org"],
        ),
        (
            ORIGINAL.replace(
                b"Cc: other@example.com, CAROL@example.org, bob@example.org",
                b"Cc:",
            ),
            REPLY,
            ["support@example.org", "carol@example.org"],
            [],
        ),
        (
            ORIGINAL.replace(b"Reply-To: support@example.org", b"Reply-To:"),
            {**REPLY, "reply_all": False},
            ["alice@example.org"],
            [],
        ),
    ],
)
def test_empty_reply_address_headers_are_ignored(
    mail, original, args, expected_to, expected_cc
):
    mail.client.read_reply_source.return_value = (original, "17")

    preview = mail.run("preview_reply", args)

    assert preview["to"] == expected_to
    assert preview["cc"] == expected_cc
    mail.no_delivery()


@pytest.mark.parametrize(
    "replacement",
    [
        b"From: Alice <alice@example.org>\nFrom: Other <other@example.net>",
        b"To: Me <agent@example.com>, Carol <carol@example.org>\nTo: Other <other@example.net>",
        b"Cc: abc..def@example.com",
    ],
)
def test_ambiguous_or_defective_reply_address_headers_remain_rejected(
    mail, replacement
):
    name = replacement.split(b":", 1)[0]
    original = ORIGINAL
    if name == b"From":
        original = original.replace(b"From: Alice <alice@example.org>", replacement)
    elif name == b"To":
        original = original.replace(
            b"To: Me <agent@example.com>, Carol <carol@example.org>", replacement
        )
    else:
        original = original.replace(
            b"Cc: other@example.com, CAROL@example.org, bob@example.org", replacement
        )
    mail.client.read_reply_source.return_value = (original, "17")

    with pytest.raises(OperationError) as caught:
        mail.run("preview_reply", REPLY)

    assert caught.value.domain_code == "invalid_reply_recipient"
    mail.no_delivery()


def test_self_authored_reply_without_remaining_to_is_rejected(mail):
    original = (
        ORIGINAL.replace(
            b"From: Alice <alice@example.org>", b"From: Agent <agent@example.com>"
        )
        .replace(
            b"To: Me <agent@example.com>, Carol <carol@example.org>",
            b"To: Me <agent@example.com>",
        )
        .replace(b"Cc: other@example.com, CAROL@example.org, bob@example.org", b"Cc:")
    )
    mail.client.read_reply_source.return_value = (original, "17")

    with pytest.raises(PluginValidationError, match="at least one recipient in to"):
        mail.run("preview_reply", REPLY)

    mail.no_delivery()


@pytest.mark.parametrize(
    "field,value",
    [("aliases", ["not-an-address"]), ("from_email", "not-an-address")],
)
def test_runtime_rejects_invalid_account_mailboxes(field, value):
    config = SMTPConfig()
    setattr(config, field, value)

    with pytest.raises(
        PluginValidationError,
        match=rf"SMTP account personal {field} must contain one valid ASCII mailbox",
    ):
        SMTPRuntime(
            accounts={"personal": config},
            policies={"bot": SMTPServicePolicyConfig()},
            smtp_client_factory=lambda _: Mock(),
        )


def test_reply_excludes_configured_alias(mail):
    original = ORIGINAL.replace(
        b"To: Me <agent@example.com>, Carol <carol@example.org>",
        b"To: Me <agent@example.com>, Other <Other@example.com>, Carol <carol@example.org>",
    )
    mail.client.read_reply_source.return_value = (original, "17")

    preview = mail.run("preview_reply", REPLY)

    assert preview["to"] == ["support@example.org", "carol@example.org"]
    mail.no_delivery()


def _reply_bytes(mail, preview, draft):
    args = {**REPLY, "preview_digest": preview["preview_digest"]}
    if draft:
        mail.run("save_reply_draft", args)
        return mail.client.append_message.call_args.kwargs["message_bytes"]
    mail.run("reply_email", args)
    wire = mail.smtp.send.call_args.args[0]
    assert wire == mail.copy.append_sent_message.call_args.kwargs["message_bytes"]
    return wire


@pytest.mark.parametrize("draft", [False, True])
def test_split_reference_keeps_intact_history_in_preview_and_reply(mail, draft):
    original = (
        b"From: Sender <sender@example.org>\r\n"
        b"Subject: Thread test\r\n"
        b"Message-ID: <parent@example.org>\r\n"
        b"References: <root@example.org> <earlier@example.org> <la\r\n"
        b" st@example.org>\r\n\r\n"
    )
    mail.client.read_reply_source.return_value = (original, "17")
    preview = mail.run("preview_reply", REPLY)
    assert preview["in_reply_to"] == "<parent@example.org>"
    assert preview["references"] == [
        "<root@example.org>",
        "<earlier@example.org>",
        "<parent@example.org>",
    ]
    assert preview["warnings"] == [
        "Skipped invalid entries in References. The direct reply is intact."
    ]
    mail.no_delivery()
    wire = _reply_bytes(mail, preview, draft)
    msg = BytesParser(policy=policy.default).parsebytes(wire)
    assert msg["In-Reply-To"] == preview["in_reply_to"]
    assert str(msg["References"]).split() == preview["references"]


@pytest.mark.parametrize(
    "history, expected, warned",
    [
        (b"References: <a@b>\r\n\t<c@d>", ["<a@b>", "<c@d>"], False),
        (
            b"References: <a@b> broken <original@example.org> <c@d> <a@b>",
            ["<a@b>", "<c@d>"],
            True,
        ),
        pytest.param(
            b"References: <a@b> <" + b"x" * 980 + b"@d>", ["<a@b>"], True, id="oversize"
        ),
        (b"References: ( see <fake@b> )", [], True),
        (b'References: " see <fake@b> "', [], True),
        (b"References: bad\r\nIn-Reply-To: <a@b>", [], True),
        (b"References: <a@b>\r\nReferences: <c@d>", [], True),
        (b"In-Reply-To: <a@b>", ["<a@b>"], False),
        (b"In-Reply-To: <a@b> invalid", [], True),
        (b"In-Reply-To: <a@b> <c@d>", [], True),
        (b"In-Reply-To: <a@b>\r\nIn-Reply-To: <c@d>", [], True),
    ],
)
def test_reply_history_selection(mail, history, expected, warned):
    original = ORIGINAL.replace(
        b"References: <first@example.org> <second@example.org>", history
    )
    mail.client.read_reply_source.return_value = (original, "17")
    preview = mail.run("preview_reply", REPLY)
    assert preview["references"] == [*expected, "<original@example.org>"]
    assert (
        any("thread history" in w or "References" in w for w in preview["warnings"])
        == warned
    )


@pytest.mark.parametrize("draft", [False, True])
def test_long_thread_ids_stay_literal_on_wire(mail, draft):
    parent = b"<" + b"a" * 966 + b"@example.org>"
    history = [b"<%d.%s@example.org>" % (i, b"b" * 88) for i in range(12)]
    original = ORIGINAL.replace(b"<original@example.org>", parent).replace(
        b"<first@example.org> <second@example.org>", b"\r\n ".join(history)
    )
    mail.client.read_reply_source.return_value = (original, "17")
    plan = mail.run("preview_reply", REPLY)
    wire = _reply_bytes(mail, plan, draft)
    headers = wire.split(b"\r\n\r\n", 1)[0]
    assert all(len(line) <= 998 for line in headers.splitlines())
    unfolded = headers.replace(b"\r\n ", b" ").splitlines()
    assert b"In-Reply-To: " + parent in unfolded
    assert b"References: " + b" ".join([*history, parent]) in unfolded


@pytest.mark.parametrize("kind,args", [("email", NEW), ("reply", REPLY)])
def test_save_previewed_draft_only(mail, kind, args):
    args = {
        **args,
        "bcc" if kind == "email" else "add_bcc": ["secret@example.org"],
        "html_body": "<b>Hello</b>",
    }
    preview = mail.run("preview_" + kind, args)
    op = "save_" + kind + "_draft"
    with pytest.raises(OperationError):
        mail.run(op, args)
    with pytest.raises(OperationError, match="Preview changed"):
        mail.run(
            op,
            {
                **args,
                "text_body": "changed",
                "preview_digest": preview["preview_digest"],
            },
        )
    mail.client.append_message.assert_not_called()
    result = mail.run(op, {**args, "preview_digest": preview["preview_digest"]})
    assert result["status"] == "draft_saved" and result["submitted"] is False
    saved = mail.client.append_message.call_args.kwargs
    assert saved["folder"] == "Drafts" and saved["flags"] == (r"\Draft", r"\Seen")
    msg = BytesParser(policy=policy.default).parsebytes(saved["message_bytes"])
    assert msg["Bcc"] == "secret@example.org"
    assert msg["Subject"] == preview["subject"]
    assert msg["In-Reply-To"] == preview["in_reply_to"]
    plain = msg.get_body(("plain",))
    assert plain is not None
    assert plain.get_content().replace("\r\n", "\n").rstrip() == preview["text_body"]
    mail.no_delivery()


def test_reply_to_self_direct_and_no_quote(mail):
    mail.client.read_reply_source.return_value = (
        ORIGINAL.replace(b"alice@example.org", b"other@example.com"),
        "17",
    )
    preview = mail.run("preview_reply", {**REPLY, "reply_all": False, "quote": False})
    assert preview["to"] == ["carol@example.org"]
    assert preview["cc"] == preview["bcc"] == []
    assert preview["text_body"] == "Yes!"


def test_direct_reply_html_only_does_not_include_markup_or_attachment(mail):
    original = b"""From: a@example.org
Message-ID: <first@example.org>
Subject: Forward planning
References: broken
Content-Type: multipart/mixed; boundary=part

--part
Content-Type: text/html

<b>Hi &amp; bye</b><img src="remote"><script>script</script>
--part
Content-Type: text/plain
Content-Disposition: attachment; filename=secret.txt

secret
--part--
"""
    mail.client.read_reply_source.return_value = (original, "17")
    preview = mail.run("preview_reply", {**REPLY, "reply_all": False})
    assert preview["to"] == ["a@example.org"]
    assert preview["text_body"] == "Yes!\n\na@example.org wrote:\n> Hi & bye"
    assert preview["subject"] == "Re: Forward planning"
    assert preview["attachments"] == []
    assert preview["references"] == ["<first@example.org>"]
    assert "thread history" in preview["warnings"][0]


@pytest.mark.parametrize(
    "replacement",
    [b"", b"Message-ID: invalid", b"Message-ID: <a@b>\nMessage-ID: <b@c>"],
)
def test_invalid_parent_rejected(mail, replacement):
    mail.client.read_reply_source.return_value = (
        ORIGINAL.replace(b"Message-ID: <original@example.org>", replacement),
        "17",
    )
    with pytest.raises(OperationError) as caught:
        mail.run("reply_email", REPLY)
    assert caught.value.domain_code == "invalid_reply_message_id"
    mail.no_delivery()


def test_read_draft_and_flag_permissions_are_independent(mail):
    defaults = mail.imap_policy.operation_defaults
    defaults.read = IMAPOperationDecision.deny
    with pytest.raises(PluginPolicyError):
        mail.run("preview_reply", REPLY)
    mail.client.read_reply_source.assert_not_called()
    defaults.read = IMAPOperationDecision.allow
    defaults.folder_append = IMAPOperationDecision.deny
    defaults.system_flags.ANSWERED = IMAPFlagMode.read_only
    plan = mail.run("preview_reply", REPLY)
    assert not plan["effects"]["mark_answered"]["planned"]
    assert not plan["draft"]["allowed"]
    args = {**REPLY, "preview_digest": plan["preview_digest"]}
    with pytest.raises(PluginPolicyError):
        mail.run("save_reply_draft", args)
    mail.client.append_message.assert_not_called()
    assert mail.run("reply_email", args)["mark_answered"]["status"] == "skipped"
    mail.client.mark_answered.assert_not_called()


@pytest.mark.parametrize(
    "kind,args",
    [("email", {**NEW, "to": ["Alice <alice@example.org>"]}), ("reply", REPLY)],
)
def test_preview_denial_and_recheck(mail, kind, args):
    mail.policy.recipient_policy.blocked_domain_patterns = ["example.org"]
    preview = mail.run("preview_" + kind, args)
    assert preview["send"]["failed_gate"] == "blocked_domain"
    assert not preview["draft"]["allowed"]
    with pytest.raises(PluginPolicyError):
        mail.run("send_email" if kind == "email" else "reply_email", args)
    mail.no_delivery()


def test_new_mail_plan_and_drift_do_not_consume_retry_key(mail):
    preview = mail.run("preview_email", NEW)
    mail.policy.sent_copy.enabled = False
    args = {
        **NEW,
        "preview_digest": preview["preview_digest"],
        "idempotency_key": "new",
    }
    with pytest.raises(OperationError, match="Preview changed"):
        mail.run("send_email", args)
    mail.smtp.send.assert_not_called()
    plan = mail.run("preview_email", NEW)
    assert not plan["effects"]["sent_copy"]["planned"]
    mail.run("send_email", {**args, "preview_digest": plan["preview_digest"]})
    msg = BytesParser(policy=policy.default).parsebytes(
        mail.smtp.send.call_args.args[0]
    )
    assert msg["From"] == plan["from"] and msg["Subject"] == plan["subject"]
    assert msg.get_content().strip() == plan["text_body"]
    assert (
        mail.run("preview_email", NEW)["send"]["failed_gate"]
        == "max_messages_per_minute"
    )


def test_sent_copy_and_answered_fail_independently(mail):
    mail.policy.sent_copy.on_failure = SMTPSentCopyFailureMode.fail
    mail.client.mark_answered.side_effect = OSError("private")
    mail.copy.append_sent_message.side_effect = PluginPolicyError(
        "imap", "private", domain_code="flags"
    )
    args = {**REPLY, "idempotency_key": "reply"}
    with pytest.raises(OperationError) as caught:
        mail.run("reply_email", args)
    assert caught.value.details["steps"] == {
        "smtp_submission": "succeeded",
        "sent_copy": "failed",
        "mark_answered": "failed",
    }
    mail.copy.append_sent_message.side_effect = None
    replay = mail.run("reply_email", args)
    assert replay["idempotency_replayed"]
    assert replay["sent_copy"]["status"] == "saved"
    assert replay["sent_copy"]["source"] == replay["source"]
    assert replay["mark_answered"]["status"] == "failed"
    assert "private" not in str(replay)
    mail.smtp.send.assert_called_once()
    mail.client.mark_answered.assert_called_once()


def test_answered_store_checks_mailbox_generation_and_confirmed_uid(monkeypatch):
    server = Mock()
    server.select.return_value = "OK", [b"1"]
    server.response.return_value = "UIDVALIDITY", [b"17"]
    client = IMAPClient(IMAPConfig())
    monkeypatch.setattr(client, "_session", lambda: nullcontext(server))
    with pytest.raises(OperationError):
        client.mark_answered(folder="INBOX", uid="42", uid_validity="99")
    server.uid.assert_not_called()
    server.uid.return_value = "OK", [b"1 (UID 42 FLAGS (\\Answered))"]
    client.mark_answered(folder="INBOX", uid="42", uid_validity="17")
    server.uid.assert_called_once_with("STORE", "42", "+FLAGS", r"(\Answered)")


def test_bound_retry_cannot_redirect_sent_copy(mail):
    mail.copy.append_sent_message.side_effect = PluginPolicyError(
        "imap", "private", domain_code="flags"
    )
    plan = mail.run("preview_reply", REPLY)
    args = {
        **REPLY,
        "preview_digest": plan["preview_digest"],
        "idempotency_key": "reply",
    }
    assert mail.run("reply_email", args)["sent_copy"]["status"] == "failed"
    mail.copy.append_sent_message.side_effect = None
    mail.copy.resolve_destination.return_value = SentCopyDestination(
        "personal", "Other"
    )
    assert mail.run("reply_email", args)["sent_copy"]["status"] == "failed"
    mail.copy.append_sent_message.assert_called_once()
    mail.copy.resolve_destination.return_value = SentCopyDestination("personal", "Sent")
    assert mail.run("reply_email", args)["sent_copy"]["status"] == "saved"
    mail.smtp.send.assert_called_once()


def test_changed_source_or_answered_policy_requires_another_preview(mail):
    plan = mail.run("preview_reply", REPLY)
    args = {
        **REPLY,
        "preview_digest": plan["preview_digest"],
        "idempotency_key": "reply",
    }
    mail.client.read_reply_source.return_value = (ORIGINAL, "18")
    with pytest.raises(OperationError, match="Preview changed"):
        mail.run("reply_email", args)
    mail.client.read_reply_source.return_value = (ORIGINAL, "17")
    mail.imap_policy.operation_defaults.system_flags.ANSWERED = IMAPFlagMode.read_only
    with pytest.raises(OperationError, match="Preview changed"):
        mail.run("reply_email", args)
    mail.smtp.send.assert_not_called()
    mail.client.mark_answered.assert_not_called()


def test_reply_discovery_and_check_do_not_fetch(mail):
    for op in (
        "preview_email",
        "preview_reply",
        "reply_email",
        "send_email",
        "save_reply_draft",
        "save_email_draft",
    ):
        assert mail.catalog.describe_operation("smtp:" + op)
    check = mail.catalog.check_operation("smtp:reply_email", REPLY)
    assert check["allowed"] and check["evidence"]["composition_pending"]
    mail.client.read_reply_source.assert_not_called()


def test_direct_reply_uses_reply_to_and_explicit_role_edits(mail):
    args = {**REPLY, "reply_all": False, "quote": False}
    direct = mail.run("preview_reply", args)
    assert direct["to"] == ["support@example.org"]
    assert direct["cc"] == direct["bcc"] == []
    assert direct["text_body"] == "Yes!"
    edited = mail.run(
        "preview_reply",
        {
            **args,
            "remove": ["SUPPORT@example.org"],
            "add_to": ["new@example.org"],
            "add_cc": ["support@example.org"],
        },
    )
    assert edited["to"] == ["new@example.org"]
    assert edited["cc"] == ["support@example.org"]
    mail.no_delivery()


def test_changed_message_at_same_uid_conflicts_even_without_quoting(mail):
    args = {**REPLY, "quote": False, "idempotency_key": "source"}
    mail.run("reply_email", args)
    mail.client.read_reply_source.return_value = (ORIGINAL + b"changed", "17")
    with pytest.raises(OperationError, match="different payload"):
        mail.run("reply_email", args)
    mail.smtp.send.assert_called_once()


def test_required_sent_copy_denial_still_allows_draft(mail):
    mail.policy.sent_copy.on_failure = SMTPSentCopyFailureMode.fail
    mail.copy.check_destination.side_effect = ValueError("private")
    mail.copy.resolve_destination.side_effect = ValueError("private")
    plan = mail.run("preview_reply", REPLY)
    assert plan["send"]["failed_gate"] == "sent_copy"
    assert "private" not in str(plan)
    assert plan["draft"]["allowed"]
    args = {**REPLY, "preview_digest": plan["preview_digest"]}
    with pytest.raises(OperationError) as caught:
        mail.run("reply_email", args)
    assert caught.value.domain_code == "sent_copy_preflight_failed"
    assert mail.run("save_reply_draft", args)["status"] == "draft_saved"
    mail.no_delivery()


def test_approved_skip_stays_skipped_when_sent_folder_becomes_available(mail):
    mail.copy.check_destination.side_effect = ValueError("missing folder")
    mail.copy.resolve_destination.side_effect = ValueError("missing folder")
    preview = mail.run("preview_reply", REPLY)
    assert not preview["effects"]["sent_copy"]["planned"]
    args = {
        **REPLY,
        "preview_digest": preview["preview_digest"],
        "idempotency_key": "approved-skip",
    }
    submitted = mail.run("reply_email", args)
    assert submitted["sent_copy"]["status"] == "skipped"
    mail.copy.check_destination.side_effect = None
    mail.copy.resolve_destination.side_effect = None
    assert mail.run("reply_email", args) == {**submitted, "idempotency_replayed": True}
    mail.copy.append_sent_message.assert_not_called()
    mail.smtp.send.assert_called_once()
    mail.client.mark_answered.assert_called_once()


@pytest.mark.parametrize("kind,args", [("email", NEW), ("reply", REPLY)])
def test_managed_draft_identity_survives_composition(mail, kind, args):
    mail.imap_policy.operation_defaults.update_draft = IMAPOperationDecision.allow
    mail.client.save_managed_draft.return_value = {
        "managed": True,
        "message_id": "123",
        "uid_validity": "7",
    }
    plan = mail.run("preview_" + kind, args)
    result = mail.run(
        "save_" + kind + "_draft", {**args, "preview_digest": plan["preview_digest"]}
    )
    assert result["managed"] and (result["message_id"], result["uid_validity"]) == (
        "123",
        "7",
    )
    mail.client.save_managed_draft.assert_called_once()
    mail.client.append_message.assert_not_called()
    mail.no_delivery()


@pytest.mark.parametrize("kind,args", [("email", NEW), ("reply", REPLY)])
def test_preview_format_discovery_and_validation(mail, kind, args):
    op = "smtp:preview_" + kind
    field = mail.catalog.describe_operation(op)["input_schema"]["properties"][
        "preview_format"
    ]
    assert field["default"] == "json"
    assert all(
        word in field["description"] for word in ("html", "text", "rendered_preview")
    )
    assert mail.catalog.check_operation(op, {**args, "preview_format": "html"})[
        "allowed"
    ]
    invalid = {**args, "preview_format": "pdf"}
    assert not mail.catalog.check_operation(op, invalid)["allowed"]
    with pytest.raises(PluginValidationError, match="preview_format"):
        mail.run("preview_" + kind, invalid)
    for action in (
        "send_email" if kind == "email" else "reply_email",
        f"save_{kind}_draft",
    ):
        schema = mail.catalog.describe_operation("smtp:" + action)["input_schema"]
        assert "preview_format" not in schema["properties"]
        with pytest.raises(OperationError, match="unknown argument"):
            mail.run(
                action, {**args, "preview_format": "html", "preview_digest": "unused"}
            )
    mail.client.read_reply_source.assert_not_called()
    mail.no_delivery()


@pytest.mark.parametrize("kind,args", [("email", NEW), ("reply", REPLY)])
@pytest.mark.parametrize("mode", ["text", "html"])
def test_display_is_independent_of_composition_and_delivery(mail, kind, args, mode):
    args = {
        **args,
        "html_body": "<p>שלום <strong>there</strong></p>",
        "bcc" if kind == "email" else "add_bcc": ["secret@example.org"],
        "cc" if kind == "email" else "add_cc": ["other@example.org"],
    }
    op = "preview_" + kind
    original = mail.run(op, args)
    assert "rendered_preview" not in original
    assert original == mail.run(op, {**args, "preview_format": "json"})
    result = mail.run(op, {**args, "preview_format": mode})
    assert set(result) == {"rendered_preview", "preview_digest"}
    assert result["preview_digest"] == original["preview_digest"]
    view = result["rendered_preview"]
    for value in (
        "From",
        "agent@example.com",
        "To",
        "Cc",
        "other@example.org",
        "Bcc",
        "secret@example.org",
        "Drafts",
        "Sent",
        original["subject"],
    ):
        assert value in view
    if mode == "html":
        assert view.startswith("<!doctype html>")
        header, message = view.split("</header>")
        assert "secret@example.org" in header and "Drafts" not in header
        assert message.index("שלום <strong>there</strong>") < message.index(
            "Delivery details"
        )
        assert "Sending allowed" in message
        if kind == "reply":
            assert "Reply-To differs" in header
        assert args["text_body"] not in view and "Plain text alternative" not in view
    else:
        assert args["text_body"] in view
        assert "שלום" not in view and "<strong>" not in view
    if kind == "reply":
        assert "Reply-To differs" in view and "will see quoted history" in view
        assert view.count("Dinner at 7?") == 1
        assert "private@example.com" not in view
        assert view.index("Quoted history") < view.index("Dinner at 7?")
        if mode == "html":
            assert "<summary>Quoted history</summary>" in view
            assert "&lt;please confirm&gt;" in view
    mail.no_delivery()
    mail.client.append_message.assert_not_called()
    approved = {**args, "preview_digest": result["preview_digest"]}
    mail.run(f"save_{kind}_draft", approved)
    mail.run("send_email" if kind == "email" else "reply_email", approved)
    for wire in (
        mail.client.append_message.call_args.kwargs["message_bytes"],
        mail.smtp.send.call_args.args[0],
    ):
        msg = BytesParser(policy=policy.default).parsebytes(wire)
        for mime_type in ("html", "plain"):
            part = msg.get_body((mime_type,))
            assert part is not None
            key = "html_body" if mime_type == "html" else "text_body"
            assert part.get_content().replace("\r\n", "\n").rstrip() == original[key]


@pytest.mark.parametrize("mode", ["text", "html"])
@pytest.mark.parametrize("quote", [True, False])
def test_html_only_reply_view(mail, mode, quote):
    body = (
        '<p onclick="run()">Fish &amp; chips<br>Today</p>'
        "<style>private-style-content</style><script>run()</script>"
        '<img alt="Dinner" src="https://example.org/pixel">'
        '<iframe src="https://example.org/embed"></iframe>'
        '<a href="https://menu.example.org">Menu</a>'
        "<blockquote>My own quote</blockquote>"
    )
    preview = mail.run(
        "preview_reply",
        {
            **REPLY,
            "text_body": None,
            "html_body": body,
            "quote": quote,
            "preview_format": mode,
        },
    )
    view = preview["rendered_preview"]
    assert "html_body" not in preview
    assert "My own quote" in view and "[Dinner]" in view
    assert "Menu (https://menu.example.org)" in view
    assert ("Dinner at 7?" in view) == quote
    assert ("Quoted history" in view) == quote
    assert all(
        token not in view
        for token in (
            "run()",
            "private-style-content",
            "<script",
            "onclick",
            "<iframe",
            "<img",
            "href=",
            "/pixel",
            "/embed",
        )
    )
    if mode == "html":
        assert "default-src 'none'" in view and "Fish &amp; chips<br>Today" in view
        assert "<please confirm>" not in view
    else:
        assert "Fish & chips\nToday" in view and "<p" not in view.replace(
            "<please confirm>", ""
        )
    mail.no_delivery()


@pytest.mark.parametrize("mode", ["text", "html"])
def test_plain_preview_with_denial_and_control_characters(mail, mode):
    mail.policy.sent_copy.enabled = False
    mail.policy.recipient_policy.blocked_domain_patterns = ["example.org"]
    args = {
        **NEW,
        "subject": "A & <B>",
        "text_body": "first\n<script>alert(1)</script>\x1b[31m",
    }
    result = mail.run("preview_email", {**args, "preview_format": mode})
    view = result["rendered_preview"]
    assert "Blocked" in view and "blocked by domain policy" in view
    assert "Disabled by SMTP policy" in view and "Unavailable" in view
    assert "text_body" not in result and "\x1b" not in view
    if mode == "html":
        assert "blocked by domain policy" in view.split("</header>")[0]
        assert "Sending allowed" not in view
        assert "A &amp; &lt;B&gt;" in view and "<script>" not in view
        assert "first\n&lt;script&gt;" in view
    else:
        assert "Subject: A & <B>" in view and "first\n<script>" in view
    mail.no_delivery()


@pytest.mark.parametrize("mode", ["text", "html"])
def test_identical_alternatives_appear_once(mail, mode):
    result = mail.run(
        "preview_email", {**NEW, "html_body": "<p>Hello</p>", "preview_format": mode}
    )
    assert result["rendered_preview"].count("Hello") == 1
    assert "HTML converted to text matches" not in result["rendered_preview"]


@pytest.mark.parametrize(
    "container",
    ["<ul><li>one<li>two</ul>", "<table><tr><td>one<td>two</table>"],
)
def test_preview_closes_container_after_optional_end_tags(mail, container):
    result = mail.run(
        "preview_email",
        {**NEW, "preview_format": "html", "html_body": container + "<p>After</p>"},
    )
    closing_tag = container[container.rindex("</") :]
    assert closing_tag + "<p>After</p></article>" in result["rendered_preview"]


@pytest.mark.parametrize("name", ["", "Zoë <Team>"])
def test_mail_reader_sender_is_visible_and_escaped(mail, name):
    mail.runtime._accounts["personal"].from_name = name
    view = mail.run("preview_email", {**NEW, "preview_format": "html"})[
        "rendered_preview"
    ]
    header = view.split("</header>")[0]
    assert "agent@example.com" in header
    assert "<Team>" not in header
    if name:
        assert "Zoë &lt;Team&gt;" in header
    assert "Quoted history" not in view

import asyncio
import json
import threading
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

from omegaconf import OmegaConf
import pytest

from arbiter_imap import IMAPRuntime, IMAPServicePlugin
from arbiter_imap.client import IMAPClient
from arbiter_imap.config import (
    IMAPConfig,
    IMAPAccessPolicyConfig,
    IMAPFolderOperationPolicyConfig,
    IMAPSystemFlagsPolicyConfig,
    IMAPFlagMode,
    IMAPFolderAccessConfig,
    IMAPFolderAccessRuleConfig,
)
from arbiter_smtp import SMTPServicePlugin
from arbiter_smtp.config import SMTPConfig, SMTPServicePolicyConfig
from arbiter_server import live_authority as live
from arbiter_server.artifacts import ClosedArtifactStore
from arbiter_server.config import AppConfig
from arbiter_server.errors import OperationError
from arbiter_server.main import _jsonable, build_server
from arbiter_server.services import plugin_caller
from arbiter_server.version import SourceInfo
from arbiter_imap.policy import validate_imap_policy
from server.tests.unit import test_enrollment_live as enrollment
from server.tests.unit.test_native_http_protocol import ASGIClient

# On Windows an authority needs a private parent directory.
pytestmark = pytest.mark.usefixtures("private_windows_test_parent")


@pytest.mark.parametrize(
    "plugin,account,policy,account_fields,policy_fields",
    [
        (
            SMTPServicePlugin(),
            SMTPConfig(),
            SMTPServicePolicyConfig(),
            {"from_email", "from_name", "sent_copy"},
            {"limits", "idempotency", "recipient_policy", "sent_copy"},
        ),
        (
            IMAPServicePlugin(),
            IMAPConfig(),
            IMAPAccessPolicyConfig(),
            {"default_folder", "folders", "quarantine_undo_seconds"},
            {
                "folder_access",
                "operation_defaults",
                "folders",
                "create_folders",
                "rename_folders",
                "delete_folders",
            },
        ),
    ],
)
def test_mail_projections_ignore_unknown_fields_and_keep_public_policy(
    plugin, account, policy, account_fields, policy_fields
):
    account_cfg = OmegaConf.structured(account)
    policy_cfg = OmegaConf.structured(policy)
    OmegaConf.set_struct(account_cfg, False)
    OmegaConf.set_struct(policy_cfg, False)
    account_cfg.access = "${oc.env:DBB_PRIVATE_VARIABLE_DOES_NOT_EXIST}"
    policy_cfg.access = "${oc.env:DBB_PRIVATE_VARIABLE_DOES_NOT_EXIST}"
    for name in policy_fields:
        node = policy_cfg[name]
        if OmegaConf.is_dict(node) and OmegaConf.get_type(node) is not dict:
            OmegaConf.set_struct(node, False)
            node.access = "${oc.env:DBB_PRIVATE_VARIABLE_DOES_NOT_EXIST}"

    account_projection = plugin.public_account_config(account_cfg)
    policy_projection = plugin.public_policy_config(policy_cfg)
    assert set(account_projection) == account_fields
    assert set(policy_projection) == policy_fields
    assert "access" not in str(account_projection)
    assert "access" not in str(policy_projection).replace("folder_access", "")


@pytest.mark.parametrize("setting", ["create_folders", "delete_folders"])
def test_imap_folder_name_rules_validate_and_project_only_public_selectors(setting):
    plugin = IMAPServicePlugin()

    def load_policy(selectors):
        policy = OmegaConf.merge(
            OmegaConf.structured(IMAPAccessPolicyConfig),
            {
                "folder_access": {"rules": [{"allow_glob": "*"}]},
                setting: selectors,
            },
        )
        plugin.check_config(accounts={}, policies={"bot": policy})
        return policy

    rules = [{"allow_exact": "Trash"}, {"allow_regex": "Archives/[0-9]{4}"}]
    policy = load_policy(rules)
    OmegaConf.set_struct(policy[setting][1], False)
    policy[setting][1].access = "${oc.env:DBB_PRIVATE_VARIABLE_DOES_NOT_EXIST}"
    assert plugin.public_policy_config(policy)[setting] == rules
    for invalid in (
        {},
        {"allow_exact": "Trash", "allow_regex": ".*"},
        {"allow_regex": "["},
    ):
        with pytest.raises(ValueError, match=setting):
            load_policy([invalid])


def test_imap_projection_filters_nested_move_fields_and_serializes_selectors():
    policy = OmegaConf.structured(IMAPAccessPolicyConfig())
    policy.operation_defaults.move = {
        "allowed": True,
        "to_exact": ["Archive"],
        "to_kind": ["TRASH"],
        "access": "${oc.env:DBB_PRIVATE_VARIABLE_DOES_NOT_EXIST}",
    }
    projection = IMAPServicePlugin().public_policy_config(policy)
    wire = json.dumps(_jsonable(projection))
    assert '"to_exact": ["Archive"]' in wire
    assert '"to_kind": ["TRASH"]' in wire
    assert "DBB_PRIVATE" not in wire
    assert '"access"' not in wire


@pytest.mark.parametrize("structured", [False, True])
def test_imap_projection_preserves_partial_flag_overrides(structured):
    policy = IMAPAccessPolicyConfig(
        folders={
            "Drafts": IMAPFolderOperationPolicyConfig(
                system_flags=IMAPSystemFlagsPolicyConfig(SEEN=IMAPFlagMode.read_write)
            )
        }
    )
    projection = IMAPServicePlugin().public_policy_config(
        OmegaConf.structured(policy) if structured else policy
    )
    wire = json.loads(json.dumps(_jsonable(projection)))
    assert wire["folders"]["Drafts"]["system_flags"] == {"SEEN": "read_write"}


@pytest.mark.parametrize(
    "move,allowed",
    [
        ("yes", True),
        (1, True),
        (0, False),
        ("", False),
        ({"to_exact": ["Archive"]}, False),
    ],
)
def test_imap_projection_matches_enforcement_for_scalar_and_mapping_moves(
    move, allowed
):
    policy = IMAPAccessPolicyConfig(
        folder_access=IMAPFolderAccessConfig(
            rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
        ),
        folders={"INBOX": IMAPFolderOperationPolicyConfig(move=move)},
    )
    validate_imap_policy(policy)
    projection = IMAPServicePlugin().public_policy_config(OmegaConf.structured(policy))
    wire = json.loads(json.dumps(_jsonable(projection)))
    assert wire["folders"]["INBOX"]["move"]["allowed"] is allowed


def test_rename_rules_require_both_selectors_and_only_project_public_keys():
    plugin = IMAPServicePlugin()

    def load(pair):
        policy = OmegaConf.merge(
            OmegaConf.structured(IMAPAccessPolicyConfig),
            {
                "folder_access": {"rules": [{"allow_glob": "*"}]},
                "rename_folders": [pair],
            },
        )
        plugin.check_config(accounts={}, policies={"bot": policy})
        return policy

    source = {"allow_exact": "Old"}
    destination = {"allow_regex": "New[0-9]+"}
    pair = {"source": source, "destination": destination}
    policy = load(pair)
    OmegaConf.set_struct(policy.rename_folders[0].source, False)
    policy.rename_folders[0].source.extra = "${oc.env:UNDEFINED_PRIVATE_FIELD}"
    assert plugin.public_policy_config(policy)["rename_folders"] == [pair]
    for invalid in (
        {"source": source},
        {"destination": destination},
        {"source": source, "destination": {"allow_regex": "["}},
        {"source": {**source, **destination}, "destination": destination},
    ):
        with pytest.raises(ValueError, match="rename_folders"):
            load(invalid)


SOURCE = b"""From: Alice <alice@example.org>
To: agent@example.com
Subject: Secret dinner
Message-ID: <original@example.org>
Date: Fri, 11 Dec 2026 15:04:05 +0000
Content-Type: text/plain; charset=utf-8

Private mailbox text
"""
IMAP, SMTP = ("imap", "personal"), ("smtp", "personal")
HIDDEN_WORDS = (b"work", b"relay", b"unused", b"hush")
MAIL = {"to": ["alice@example.org"], "subject": "Hi", "text_body": "Hello"}
REPLY = {"folder": "INBOX", "message_id": "42", "text_body": "Yes!"}
EXPORTS = {"get_attachment", "get_raw_message"}
COMPOSED = {
    "preview_reply",
    "reply_email",
    "save_email_draft",
    "save_reply_draft",
}
LOOKUPS = (
    "plugins",
    "plugins/{0}",
    "plugins/{0}/accounts",
    "plugins/{0}/operations",
    "plugins/{0}/accounts/{1}",
    "plugins/{0}/policies/{1}_policy",
)


def mail_config(tmp_path, *, password="old", names=("personal", "work")):
    """Each mail plugin has these accounts. SMTP also has one without a mailbox."""
    cfg = AppConfig()
    folder_policy = {
        "folder_access": {
            "rules": [
                {"deny_glob": "*"},
                {"allow_exact": "INBOX"},
                {"allow_glob": "S*"},
            ]
        },
        "operation_defaults": {
            "folder_append": "allow",
            "system_flags": {
                name: "read_write" for name in ("SEEN", "DRAFT", "ANSWERED")
            },
        },
    }
    folders = {"Sent": {"kind": "SENT"}, "Saved": {"kind": "DRAFTS"}}

    def account(schema, name, **extra):
        return OmegaConf.merge(
            OmegaConf.structured(schema),
            {
                "policy": f"{name}_policy",
                "description": f"The {name} account.",
                "guidance": "Usual." if name == "personal" else f"hush {name}",
                "host": f"{name}.invalid",
                "password": password,
                **extra,
            },
        )

    cfg.arbiter.account = {
        "imap": {n: account(IMAPConfig, n, folders=folders) for n in names},
        "smtp": {n: account(SMTPConfig, n) for n in (*names, "relay")},
    }
    cfg.arbiter.policy = {
        "imap": {
            f"{n}_policy": OmegaConf.merge(
                OmegaConf.structured(IMAPAccessPolicyConfig), folder_policy
            )
            for n in (*names, "unused")
        },
        "smtp": {
            f"{n}_policy": OmegaConf.structured(SMTPServicePolicyConfig)
            for n in (*names, "relay", "unused")
        },
    }
    cfg.arbiter.storage.plugin_data_dir = str(tmp_path / "plugins")
    cfg.arbiter.storage.server_data_dir = str(tmp_path / "server")
    return OmegaConf.structured(cfg)


class MailServer(enrollment.PrivateServer):
    """Both real mail plugins under one account name. Only the network is not real."""

    def __init__(self, tmp_path, monkeypatch, internal=None, **config):
        self.mailbox, self.delivery = Mock(spec=IMAPClient), Mock()
        self.mailbox.read_reply_source.return_value = (SOURCE, "17")
        self.opened: list[str] = []

        def open_mailbox(account):
            self.opened.append(account.host)
            return self.mailbox

        monkeypatch.setattr("arbiter_imap.client.IMAPClient", open_mailbox)
        monkeypatch.setattr(
            "arbiter_smtp.client.SMTPSubmissionClient", lambda _: self.delivery
        )
        server = build_server(
            mail_config(tmp_path, **config),
            service_plugins=[IMAPServicePlugin(), SMTPServicePlugin()],
            **(internal or {}),
        )
        self.public = ASGIClient(cast(Any, server.app))
        monkeypatch.setattr(enrollment, "_client", lambda *_, **__: self.public)
        # The base class ends its own plugin with this event.
        plugin = SimpleNamespace(finish=threading.Event())
        super().__init__(tmp_path, monkeypatch, plugin=plugin)

    async def get(self, candidate, path):
        head = f"GET /api/v1/{path} HTTP/1.1\r\nHost: a\r\n\r\n"
        return await self.request(candidate, head.encode())

    def call(self, candidate, name, account="personal", **arguments):
        path = f"/api/v1/operations/{name}"
        return self.start(
            candidate, *enrollment.private_post(path, account=account, **arguments)
        )

    async def run(self, candidate, name, account="personal", **arguments):
        stream = self.call(candidate, name, account, **arguments)
        await stream.finished()
        return stream

    async def existing(self, path):
        """What the existing API says to everyone. It needs its own event loop."""
        reply = await asyncio.to_thread(self.public.get, f"/api/v1/{path}")
        assert reply.status_code == 200
        return cast(Any, reply.json())

    async def operations(self, candidate, plugin):
        stream = await self.get(candidate, f"plugins/{plugin}/operations")
        if stream.status == 404:
            return set()
        return {
            operation["id"].partition(":")[2]
            for operation in json.loads(stream.reply)["operations"]
        }


def result(stream):
    assert stream.status == 200, stream.reply
    return json.loads(stream.reply)["result"]


def test_discovery_shows_only_granted_accounts(tmp_path, monkeypatch):
    # The real one asks source control each time, and can time out differently.
    monkeypatch.setattr(
        "arbiter_server.main.source_info",
        lambda *_: SourceInfo(commit="abc", dirty=False),
    )

    async def run():
        async with MailServer(tmp_path, monkeypatch).running() as server:
            missing = (await server.get(server.client(IMAP), "nothing")).reply
            assert b"nothing" not in missing
            for grants in (
                (),
                (IMAP,),
                (SMTP,),
                (IMAP, SMTP),
                (IMAP, ("smtp", "gone")),
            ):
                client = server.client(*grants)
                granted = {plugin for plugin, name in grants if name != "gone"}
                info = await server.get(client, "info")
                assert json.loads(info.reply) == await server.existing("info")
                listed = json.loads((await server.get(client, "plugins")).reply)
                assert {item["id"] for item in listed["plugins"]} == granted
                for plugin in ("imap", "smtp", "echo"):
                    for account in ("personal", "work", "relay", "unused", "gone"):
                        for lookup in LOOKUPS[1:]:
                            path = lookup.format(plugin, account)
                            stream = await server.get(client, path)
                            own = plugin in granted and (
                                "{1}" not in lookup or account == "personal"
                            )
                            assert stream.status == (200 if own else 404), path
                            if not own:
                                assert stream.reply == missing, path
                                continue
                            assert not any(w in stream.reply for w in HIDDEN_WORDS)
                            # What is visible is what the existing API says.
                            reply = json.loads(stream.reply)
                            public = await server.existing(path)
                            if lookup.endswith("/accounts"):
                                public["accounts"] = [
                                    item
                                    for item in public["accounts"]
                                    if item["account"] == "personal"
                                ]
                                assert len(public["accounts"]) == 1
                            if lookup.endswith("/operations") and grants != (
                                IMAP,
                                SMTP,
                            ):
                                public["operations"] = [
                                    item
                                    for item in public["operations"]
                                    if item["id"].partition(":")[2] not in COMPOSED
                                ]
                            assert reply == public, path
                    for operation in (
                        "search_messages",
                        "send_email",
                        "reply_email",
                        "none",
                    ):
                        path = f"operations/{plugin}:{operation}"
                        shown = operation in await server.operations(client, plugin)
                        stream = await server.get(client, path)
                        assert stream.status == (200 if shown else 404), path
                        if shown:
                            public = await server.existing(path)
                            assert json.loads(stream.reply) == public
                        else:
                            assert stream.reply == missing
            assert not server.opened and not server.delivery.mock_calls

    asyncio.run(run())


def test_reply_and_draft_need_both_accounts_of_the_same_name(tmp_path, monkeypatch):
    async def run():
        async with MailServer(tmp_path, monkeypatch).running() as server:
            missing = (await server.get(server.client(IMAP), "nothing")).reply
            for grants in (
                (SMTP,),
                (IMAP,),
                (SMTP, ("imap", "work")),
                (("smtp", "relay"), IMAP),
            ):
                client = server.client(*grants)
                assert not COMPOSED & await server.operations(client, "smtp")
                for name in COMPOSED:
                    for account in ("personal", "work", "relay"):
                        stream = await server.run(client, f"smtp:{name}", account)
                        # Hidden before its body is read.
                        assert (stream.status, stream.reply) == (404, missing)
                        assert len(stream.parts) == 1
            both = server.client(IMAP, SMTP, ("smtp", "work"), ("smtp", "relay"))
            assert COMPOSED < await server.operations(both, "smtp")
            # Discovery shows them for one account. The exact account decides.
            for account in ("work", "relay"):
                stream = await server.run(both, "smtp:reply_email", account, **REPLY)
                assert (stream.status, stream.reply) == (404, missing)
            assert not server.opened and not server.delivery.mock_calls
            preview = result(await server.run(both, "smtp:preview_reply", **REPLY))
            assert "Private mailbox text" in preview["text_body"]
            assert preview["draft"]["folder"] == "Saved"
            digest = {"preview_digest": preview["preview_digest"]}
            sent = result(await server.run(both, "smtp:reply_email", **REPLY, **digest))
            assert sent["submitted"] and sent["sent_copy"]["status"] == "saved"
            assert set(server.opened) == {"personal.invalid"}

    asyncio.run(run())


@pytest.mark.parametrize("copy", ["saved", "unknown", "off"])
def test_smtp_account_alone_sends_with_the_owners_sent_copy(
    tmp_path, monkeypatch, copy
):
    async def run():
        async with MailServer(tmp_path, monkeypatch).running() as server:
            client = server.client(SMTP)
            if copy == "unknown":
                server.mailbox.append_message.side_effect = OSError("secret detail")
            name = "relay" if copy == "off" else "personal"
            if copy == "off":  # No mailbox of this name at all.
                client = server.client(("smtp", "relay"))
            preview = result(
                await server.run(client, "smtp:preview_email", name, **MAIL)
            )
            # The Sent copy is all that it says about a mailbox. The draft part is
            # what a server without any mailbox says.
            assert preview["draft"] == {
                "allowed": False,
                "reason": "No matching IMAP draft support.",
            }
            assert set(preview["effects"]) == {"sent_copy", "mark_answered"}
            assert preview["effects"]["mark_answered"] == {
                "planned": False,
                "reason": "New message.",
            }
            planned = {"status": "resolved", "planned": True, "folder": "Sent"}
            if copy == "off":
                reason = "Sent-copy destination could not be resolved."
                planned = {"status": "skipped", "planned": False, "reason": reason}
            shown = preview["effects"]["sent_copy"]
            assert shown.pop("error_type", None) == (
                "ValueError" if copy == "off" else None
            )
            assert shown == {**planned, "account": name, "on_failure": "warn"}
            assert "Saved" not in json.dumps(preview)
            assert not server.opened
            sent = await server.run(client, "smtp:send_email", name, **MAIL)
            assert b"secret detail" not in sent.reply
            server.delivery.send.assert_called_once()
            outcome = result(sent)["sent_copy"]
            assert outcome["status"] == ("skipped" if copy == "off" else copy)
            assert outcome["account"] == name
            assert set(outcome) <= {
                "status",
                "account",
                "folder",
                "reason",
                "error_type",
            }
            calls = [name for name, _, _ in server.mailbox.mock_calls]
            assert calls == ([] if copy == "off" else ["append_message"])
            if copy != "off":
                call = server.mailbox.append_message.call_args
                assert call.kwargs["folder"] == outcome["folder"] == "Sent"

    asyncio.run(run())


@pytest.mark.parametrize(
    "operation,holder,place",
    [
        ("reply_email", "both", "source"),
        ("reply_email", "both", "delivery"),
        ("send_email", "both", "delivery"),
        ("send_email", "smtp-only", "delivery"),
    ],
)
def test_removal_of_the_mailbox_while_mail_is_sent(
    tmp_path, monkeypatch, operation, holder, place
):
    reply = operation == "reply_email"

    async def run():
        async with MailServer(tmp_path, monkeypatch).running() as server:
            client = server.client(*((IMAP, SMTP) if holder == "both" else (SMTP,)))
            other = server.client(IMAP, SMTP)
            entered, finish = threading.Event(), threading.Event()

            def wait(*_args, **_kwargs):
                entered.set()
                assert finish.wait(10)
                return SOURCE, "17"

            target = server.mailbox.read_reply_source
            if place == "delivery":
                target = server.delivery.send
            target.side_effect = wait
            arguments = REPLY if reply else MAIL
            streams = [server.call(client, f"smtp:{operation}", **arguments)]
            assert await asyncio.to_thread(entered.wait, 10)
            await enrollment.change_grant(server, "remove", client, "imap/personal")
            finish.set()
            await streams[0].finished()
            # The mail may be out. A client that could reach the mailbox gets no
            # result. One without that account only used its own SMTP account.
            assert streams[0].status == (None if holder == "both" else 200)
            stream = await server.run(client, "smtp:reply_email", **REPLY)
            assert stream.status == 404
            assert (await server.run(client, "smtp:send_email", **MAIL)).status == 200
            # Another client keeps both.
            again = await server.run(other, "smtp:preview_reply", **REPLY)
            assert again.status == 200

    asyncio.run(run())


@pytest.mark.parametrize("path", ["plugins", "plugins/smtp/operations"])
@pytest.mark.parametrize("removed", ["imap/personal", "smtp/personal", "imap/work"])
def test_removal_during_discovery_stops_the_reply(tmp_path, monkeypatch, path, removed):
    entered, finish = threading.Event(), threading.Event()
    original = SMTPServicePlugin.describe_operations

    def describe(self, context):
        if "imap" in context.runtimes.keys() and armed:
            entered.set()
            assert finish.wait(10)
        return original(self, context)

    armed: list[bool] = []
    monkeypatch.setattr(SMTPServicePlugin, "describe_operations", describe)

    async def run():
        async with MailServer(tmp_path, monkeypatch).running() as server:
            client = server.client(IMAP, SMTP, ("imap", "work"))
            armed.append(True)
            stream = server.start(
                client, f"GET /api/v1/{path} HTTP/1.1\r\nHost: a\r\n\r\n".encode()
            )
            assert await asyncio.to_thread(entered.wait, 10)
            await enrollment.change_grant(server, "remove", client, removed)
            finish.set()
            await stream.finished()
            # The reply about SMTP does not depend on the other mailbox.
            unrelated = path != "plugins" and removed == "imap/work"
            assert stream.status == (200 if unrelated else None)

    asyncio.run(run())


def test_private_caller_text_schema_and_folder_rules_stay_as_they_are(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ARBITER_LITERAL_TEST", "server-value")

    async def run():
        async with MailServer(tmp_path, monkeypatch).running() as server:
            client = server.client(IMAP, SMTP)
            details = json.loads(
                (await server.get(client, "operations/imap:search_messages")).reply
            )
            assert details["input_schema"]["properties"]["folder"]["anyOf"] == [
                {"type": "string"},
                {"items": {"type": "string"}, "type": "array"},
            ]
            for text in (
                "${oc.env:ARBITER_LITERAL_TEST}",
                "???",
                "Cost is ${price}; ${",
            ):
                arguments = {**MAIL, "subject": text, "text_body": text}
                stream = await server.run(client, "smtp:preview_email", **arguments)
                assert result(stream)["subject"] == text
                assert result(stream)["text_body"].rstrip() == text
                stream = await server.run(client, "smtp:preview_email", text, **MAIL)
                assert stream.status == 404 and b"server-value" not in stream.reply
            # The policy of the account still decides about its folders.
            refused = await server.run(
                client, "smtp:preview_reply", **{**REPLY, "folder": "Archive"}
            )
            assert refused.status == 403 and not server.opened
            policy = await server.get(client, "plugins/imap/policies/personal_policy")
            assert b"INBOX" in policy.reply and b"Archive" not in policy.reply

    asyncio.run(run())


def test_grants_belong_to_the_configured_name(tmp_path, monkeypatch):
    """A new password or host keeps the grants. A name that is gone hides them."""

    async def run():
        first = MailServer(tmp_path, monkeypatch)
        async with first.running() as server:
            client = server.client(IMAP, SMTP)
            assert COMPOSED < await server.operations(client, "smtp")
            monkeypatch.setattr(enrollment.a, "initialize_authority", Mock())
        for names, status in (
            (("personal",), 200),
            (("work",), 404),
            (("work", "personal"), 200),
        ):
            changed = MailServer(tmp_path, monkeypatch, password="new", names=names)
            async with changed.running() as server:
                for path in ("plugins/imap/accounts/personal", "plugins/smtp"):
                    stream = await server.get(client, path)
                    assert stream.status == status
                preview = await server.run(client, "smtp:preview_reply", **REPLY)
                assert preview.status == status
                assert bool(server.opened) == (status == 200)

    asyncio.run(run())


def test_token_depends_on_what_the_caller_sees():
    configured = {IMAP, SMTP, ("imap", "work"), ("smtp", "work")}
    held = [IMAP, SMTP, ("imap", "work"), ("smtp", "gone")]

    async def run():
        for start, used in (
            (lambda token: token.bind("smtp", "personal", configured), {IMAP, SMTP}),
            (lambda token: token.bind("imap", "work", configured), {("imap", "work")}),
            (lambda token: token.bind("smtp", "work", configured), set()),
            (lambda token: token.bind("smtp", "gone", configured), set()),
            (lambda token: token.bind("smtp", None, configured), set()),
            (lambda token: token.discover(configured, "smtp"), {IMAP, SMTP}),
            (lambda token: token.discover(configured), {*held[:3]}),
            (lambda token: token.discover(configured, "echo"), set()),
        ):
            owner = live.Coordinator()
            token = owner.admit("one", 0, enrollment.fake_carrier(), held)
            assert await start(token) == token.grants == used
            # A removal that has started goes first, but only if it matters.
            for grant in held:
                token = owner.admit("one", 0, enrollment.fake_carrier(), held)
                owner.barrier = ("one", grant)
                if grant in used:
                    with pytest.raises(OperationError, match="try again"):
                        await start(token)
                else:
                    assert await start(token) == used
                owner.barrier = None

    asyncio.run(run())


def test_private_lookup_without_a_caller_is_an_error(tmp_path, monkeypatch):
    server = MailServer(tmp_path, monkeypatch)
    private = ASGIClient(server.app.state.private_application)
    for lookup in LOOKUPS:
        with pytest.raises(KeyError, match="arbiter.caller"):
            private.get("/api/v1/" + lookup.format("imap", "personal"))


@pytest.mark.parametrize("error", [RuntimeError, ValueError])
def test_unexpected_error_of_a_plugin_has_no_detail(tmp_path, monkeypatch, error):
    async def run():
        async with MailServer(tmp_path, monkeypatch).running() as server:
            client = server.client(SMTP)
            with monkeypatch.context() as patch:
                patch.setattr(
                    SMTPServicePlugin,
                    "describe_operations",
                    Mock(side_effect=error("secret detail")),
                )
                for stream in (
                    await server.get(client, "plugins"),
                    await server.run(client, "smtp:send_email", **MAIL),
                ):
                    code, status = (
                        ("internal_error", 500)
                        if error is RuntimeError
                        else ("not_found", 404)
                    )
                    assert stream.status == status
                    assert json.loads(stream.reply)["error"]["code"] == code
                    assert b"secret" not in stream.reply
            assert not server.delivery.mock_calls
            # The worker and the slot are free again.
            assert (await server.get(client, "plugins")).status == 200

    asyncio.run(run())


@pytest.mark.parametrize("error", [ValueError, KeyError, RuntimeError, OperationError])
def test_failure_between_both_checks_of_a_call_has_no_detail(
    tmp_path, monkeypatch, error
):
    """The plugin describes itself before the body, and again for the account."""
    original = SMTPServicePlugin.describe_operations
    calls: list[int] = []

    def describe(self, context):
        calls.append(1)
        if len(calls) == 2:
            if error is OperationError:
                raise OperationError("not_found", "secret detail")
            raise error("secret detail")
        return original(self, context)

    async def run():
        async with MailServer(tmp_path, monkeypatch).running() as server:
            client = server.client(SMTP)
            monkeypatch.setattr(SMTPServicePlugin, "describe_operations", describe)
            stream = await server.run(client, "smtp:send_email", **MAIL)
            hidden = error in (ValueError, KeyError)
            assert stream.status == (404 if hidden else 500)
            assert json.loads(stream.reply)["error"]["code"] == (
                "not_found" if hidden else "internal_error"
            )
            assert b"secret" not in stream.reply and len(calls) == 2
            assert not server.delivery.mock_calls
            assert (await server.run(client, "smtp:send_email", **MAIL)).status == 200

    asyncio.run(run())


def test_slow_description_before_the_body_blocks_only_its_own_request(
    tmp_path, monkeypatch
):
    entered, finish = threading.Event(), threading.Event()
    original = SMTPServicePlugin.describe_operations

    def describe(self, context):
        if threading.current_thread() is loop_thread[0]:
            raise AssertionError("a plugin ran on the event loop")
        entered.set()
        assert finish.wait(10)
        return original(self, context)

    loop_thread: list[threading.Thread] = []
    visible = live.Token.visible

    def on_loop(self, configured):
        # A removal can change the token at any time on the event loop.
        assert threading.current_thread() is loop_thread[0]
        return visible(self, configured)

    monkeypatch.setattr(live.Token, "visible", on_loop)

    async def run():
        loop_thread.append(threading.current_thread())
        async with MailServer(tmp_path, monkeypatch).running() as server:
            client, other = server.client(SMTP), server.client(IMAP)
            monkeypatch.setattr(SMTPServicePlugin, "describe_operations", describe)
            stream = server.call(client, "smtp:send_email", **MAIL)
            assert await asyncio.to_thread(entered.wait, 10)
            assert (await server.get(other, "plugins")).status == 200
            finish.set()
            await stream.finished()
            assert stream.status == 200

    asyncio.run(run())


def test_plugin_list_does_not_look_at_accounts(tmp_path, monkeypatch):
    async def run():
        async with MailServer(tmp_path, monkeypatch).running() as server:
            client = server.client(IMAP)
            monkeypatch.setattr(
                IMAPRuntime, "account_summaries", Mock(side_effect=RuntimeError)
            )
            assert (await server.get(client, "plugins")).status == 200

    asyncio.run(run())


def test_closed_files_are_gone_for_private_clients(tmp_path, monkeypatch):
    """No export is shown, called or reachable, and no mailbox is opened."""

    async def run():
        internal = {"artifact_store": ClosedArtifactStore()}
        server = MailServer(tmp_path, monkeypatch, internal=internal)
        async with server.running():
            client = server.client(IMAP, SMTP)
            shown = await server.operations(client, "imap")
            assert "search_messages" in shown and not shown & EXPORTS
            missing = (await server.get(client, "nothing")).reply
            for name in EXPORTS:
                assert (await server.get(client, f"operations/imap:{name}")).reply == (
                    missing
                )
                stream = await server.run(
                    client, f"imap:{name}", folder="INBOX", message_id="42"
                )
                assert stream.status == 404 and stream.reply == missing
            for path in ("artifacts/a?nonce=b", "artifacts/a/content?nonce=b"):
                assert (await server.get(client, path)).reply == missing
            assert not server.opened
            assert not list(tmp_path.rglob("artifacts"))

    asyncio.run(run())


@pytest.mark.parametrize("routes", [True, False])
def test_private_clients_get_files_only_with_store_and_routes(
    tmp_path, monkeypatch, routes
):
    """Tests of the legacy download pass both. Production passes neither."""

    async def run():
        server = MailServer(
            tmp_path, monkeypatch, internal={"private_artifact_routes": routes}
        )
        server.mailbox.get_raw_message.return_value = b"original"
        async with server.running():
            client = server.client(IMAP)
            stream = await server.run(
                client, "imap:get_raw_message", folder="INBOX", message_id="42"
            )
            (artifact,) = json.loads(stream.reply)["artifacts"]
            # A download uses the worker that its request already owns.
            shared = Mock(side_effect=AssertionError("took another worker"))
            monkeypatch.setattr(server.app.state.http_work, "run", shared)
            path = artifact["content_url"].removeprefix("/api/v1/")
            metadata = await server.get(client, path.replace("/content", ""))
            assert metadata.status == (200 if routes else 404)
            content = await server.get(client, path)
            assert content.status == (200 if routes else 404)
            assert (content.reply == b"original") is routes
            # It can be read once, and its worker is free again.
            again = await server.get(client, path)
            assert again.status == (410 if routes else 404)
            assert (await server.get(client, "plugins")).status == 200

    asyncio.run(run())


def test_plugin_knows_the_private_caller_and_account(tmp_path, monkeypatch):
    seen: list[Any] = []

    async def run():
        async with MailServer(tmp_path, monkeypatch).running() as server:
            original = SMTPServicePlugin.invoke_operation

            def invoke(self, operation, arguments, context):
                seen.append(plugin_caller())
                return original(self, operation, arguments, context)

            monkeypatch.setattr(SMTPServicePlugin, "invoke_operation", invoke)
            clients = [server.client(SMTP), server.client(("smtp", "work"))]
            for client, account in zip(clients, ("personal", "work")):
                stream = await server.run(client, "smtp:send_email", account, **MAIL)
                assert stream.status == 200
            for caller, client, account in zip(seen, clients, ("personal", "work")):
                assert (caller.server_id, caller.agent_id, caller.enrollment_id) == (
                    client.server_id,
                    client.agent_id,
                    client.enrollment_id,
                )
                assert caller.account == account
            # The existing API proves no caller.
            body = {"args": {"account": "personal", **MAIL}}
            await asyncio.to_thread(
                lambda: server.public.post(
                    "/api/v1/operations/smtp:send_email", json=body
                )
            )
            assert seen[2:] == [None]

    asyncio.run(run())

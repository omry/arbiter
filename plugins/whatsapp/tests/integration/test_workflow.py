"""Installed entry points, real CLI configuration and synthetic HTTP exchanges."""

from contextlib import nullcontext
from dataclasses import asdict
from importlib.metadata import version
import io
from itertools import product
import json
import subprocess
import sys
from typing import Any

from omegaconf import OmegaConf
import pytest

from arbiter_server import main as cli
from arbiter_server.artifacts import ArtifactConsumed, ArtifactStore
from arbiter_server.errors import OperationError
from arbiter_server.plugins import discover_service_plugins
from arbiter_server.services import OperationCatalog, ServicePluginContext
from arbiter_whatsapp.config import WhatsAppPolicy
from plugins.whatsapp.tests.unit.test_enrollment import (
    Clock,
    operator_prepared_windows_parent,
    page,
)
from plugins.whatsapp.tests.unit.test_media import ARGS, CONTENT, metadata
from plugins.whatsapp.tests.unit.test_messages import arguments, success
from plugins.whatsapp.tests.unit.test_transport import wire_endpoint
from plugins.whatsapp.tests.unit.test_updates import envelope, message
from plugins.whatsapp.tests.unit.test_upload import artifact_input


def open_catalog(conf, dependencies):
    cfg = cli.compose_config(config_dir=conf, config_name="arbiter-server")
    app = cli.build_app(cfg, runtime_dependencies=dependencies)
    assert set(app.runtime_registry.keys()) == {"whatsapp"}
    return OperationCatalog(
        discover_service_plugins(names=["whatsapp"]),
        ServicePluginContext(app.runtime_registry),
        max_account_preview_limit=8,
        max_operation_preview_limit=8,
    )


@pytest.fixture
def installation(
    tmp_path, operator_prepared_windows_parent, wire_endpoint, monkeypatch
):
    client, requests, responses, _ = wire_endpoint
    clock = Clock()
    client.clock = clock.now
    conf = tmp_path / "conf"
    base = ["--config-dir", str(conf)]
    select = ["--plugin", "whatsapp", "--account", "first"]
    assert cli.main([*base, "bootstrap", "--server"]) == 0
    assert cli.main([*base, "bootstrap", *select]) == 0
    path = conf / "arbiter-server.yaml"
    config = OmegaConf.load(path)
    OmegaConf.update(
        config,
        "arbiter.storage.plugin_data_dir",
        (tmp_path / "state").as_posix(),
        force_add=True,
    )
    path.write_text(OmegaConf.to_yaml(config), encoding="utf-8")
    assert cli.main([*base, "env", "bootstrap"]) == 0
    store = ArtifactStore(
        root=tmp_path / "artifacts", base_url="https://127.0.0.1:8075/api/v1/artifacts"
    )
    deps = {
        "whatsapp_client": client,
        "whatsapp_clock": clock.now,
        "whatsapp_wait": clock.wait,
        "artifact_store": store,
    }
    original = cli._service_runtime_context

    def context(cfg, plugin, dependencies=None):
        return original(cfg, plugin, {**deps, **(dependencies or {})})

    monkeypatch.setattr(cli, "_service_runtime_context", context)
    challenges = []

    class Terminal(io.StringIO):
        def write(self, text):
            if text.startswith("Send the next line to your agent in WhatsApp"):
                return super().write(text)
            challenges.append(text.strip())
            responses.append((200, page(text=challenges[-1]).body, {}))
            return super().write(text)

    monkeypatch.setattr(cli, "_open_operator_terminal", lambda: nullcontext(Terminal()))

    def activate(action, token):
        monkeypatch.setattr(sys, "stdin", io.StringIO(token + "\n"))
        return cli.main([*base, "config", "activate", *select, action, "--token-stdin"])

    responses.append((204, b"", {}))
    assert activate("--enroll", "initial-canary") == 0
    assert len(challenges) == 1 and challenges[0].startswith("Arbiter enrollment ")
    assert len(requests) == 2 and not responses
    assert activate("--enroll", "unused-canary") == 0
    assert len(requests) == 2 and len(challenges) == 1
    return conf, deps, store, activate, challenges


def test_installed_account_lifecycle(installation, wire_endpoint, capsys, caplog):
    conf, deps, store, activate, challenges = installation
    _, requests, responses, hosts = wire_endpoint
    enrollment = capsys.readouterr()
    assert cli.main(["--config-dir", str(conf), "plugins", "list"]) == 0
    listing = capsys.readouterr()
    assert listing.out.splitlines() == ["imap", "smtp", "whatsapp"]
    assert not listing.err
    plugins = {plugin.name: plugin for plugin in discover_service_plugins()}
    for name in ("smtp", "imap", "whatsapp"):
        assert plugins[name].version == version("arbiter-" + name)
        assert plugins[name].server_api_version == "0.9"
    catalog = open_catalog(conf, deps)
    operations = catalog.describe_capability("whatsapp")["operations"]
    assert isinstance(operations, list)
    assert {op["name"] for op in operations} == {
        "receive_updates",
        "send_message",
        "mark_read",
        "typing",
        "get_media",
        "download_media",
        "upload_media",
        "delete_media",
    }

    def call(operation, args):
        result = catalog.invoke_operation(operation, args)
        assert isinstance(result, dict)
        return result

    account = {"account": "first"}
    incoming = envelope(17, messages=[message(), message(id="inbound-2")])
    body = json.dumps(incoming).encode()
    responses.append((200, body, {}))
    batch = call("whatsapp:receive_updates", {**account, "offset": 0})
    assert batch["next_offset"] == 17
    messages = batch["updates"][0]["entry"][0]["changes"][0]["value"]["messages"]
    src, second = messages
    reply = arguments(participant_id=src["from"], reply_to_message_id=src["id"])
    responses.append((200, success().body, {}))
    sent = call("whatsapp:send_message", reply)
    assert sent["delivery"] == "accepted" and not sent["idempotency_replayed"]
    assert json.loads(requests[-1][2])["to"] == src["from"]
    responses.append((200, body, {}))
    replay = call("whatsapp:receive_updates", {**account, "offset": 0, "replay": True})
    assert replay == {**batch, "replay": True}
    count = len(requests)
    assert call("whatsapp:send_message", reply) == {
        **sent,
        "idempotency_replayed": True,
    }
    assert len(requests) == count

    status = {**account, "message_id": src["id"]}
    for name, args in (("mark_read", status), ("typing", {**status, "active": True})):
        responses.append((200, b'{"success":true}', {}))
        assert call("whatsapp:" + name, args) == {"status": "accepted"}
        assert json.loads(requests[-1][2])["message_id"] == src["id"]

    source = artifact_input(store, CONTENT)
    upload = {**account, "media_type": "text/plain", "content": source}
    responses.append((200, b'{"id":"media-1"}', {}))
    media = call("whatsapp:upload_media", upload)
    assert media == {"media_id": "media-1"}
    assert CONTENT in requests[-1][2] and b"private-canary" not in requests[-1][2]
    count = len(requests)
    with pytest.raises(OperationError) as consumed:
        call("whatsapp:upload_media", upload)
    assert consumed.value.domain_code == "artifact_unavailable"
    assert len(requests) == count

    document = {"type": "document", "document": {"id": media["media_id"]}}
    media_reply = arguments(message=document, reply_to_message_id=second["id"])
    responses.append((200, success(message_id="wamid.document").body, {}))
    assert call("whatsapp:send_message", media_reply)["delivery"] == "accepted"
    assert json.loads(requests[-1][2])["document"] == document["document"]
    responses.extend(
        [(200, metadata().body, {}), (200, metadata().body, {}), (200, CONTENT, {})]
    )
    info = call("whatsapp:get_media", ARGS)
    assert "url" not in info
    downloaded = call("whatsapp:download_media", ARGS)["artifact"]
    assert downloaded["sha256"] == info["sha256"]
    assert hosts[-1] == "lookaside.fbsbx.com"
    assert requests[-1][0].endswith("/content?signature=opaque-canary")
    reader = store.for_plugin("imap")

    def read_download():
        return reader.read_once(
            downloaded["id"],
            downloaded["url"],
            allowed_content_types={"text/plain"},
            max_bytes=len(CONTENT),
        )

    assert read_download().content == CONTENT
    with pytest.raises(ArtifactConsumed):
        read_download()
    responses.append((200, b'{"success":true}', {}))
    assert call("whatsapp:delete_media", ARGS) == {"status": "deleted"}
    assert requests[-1][0] == "DELETE"

    responses.append((200, page().body, {}))
    assert activate("--replace-credential", "replacement-canary") == 0
    assert len(challenges) == 1
    assert cli.main(["--config-dir", str(conf), "config", "show"]) == 0
    reopened = open_catalog(conf, deps)
    responses.append((204, b"", {}))
    assert reopened.invoke_operation("whatsapp:receive_updates", account) == {
        "updates": [],
        "next_offset": 17,
        "replay": False,
    }
    assert requests[-1] == (
        "/agent/v1/updates?offset=17&limit=100&timeout=15",
        "Bearer replacement-canary",
    )
    assert not responses
    assert all(host in {"api.whatsapp.com", "lookaside.fbsbx.com"} for host in hosts)

    # A separate interpreter has no in-memory reply cache and no provider access.
    restart = subprocess.run(
        [sys.executable, "-I", "-c", RESTART, str(conf)],
        input=json.dumps([reply, media_reply]),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert json.loads(restart.stdout) == ["wamid.sent", "wamid.document"]
    output = capsys.readouterr()
    diagnostics = (
        enrollment.out
        + enrollment.err
        + output.out
        + output.err
        + caplog.text
        + restart.stderr
        + json.dumps(consumed.value.to_dict())
    )
    for secret in (
        *challenges,
        "initial-canary",
        "replacement-canary",
        "unused-canary",
        "provider-1",
        "opaque-canary",
        source["url"],
        downloaded["url"],
    ):
        assert secret not in diagnostics


def test_rejected_replacement_and_poll_conflict_preserve_account(
    installation, wire_endpoint, capsys, caplog
):
    conf, deps, _, activate, challenges = installation
    _, requests, responses, _ = wire_endpoint
    catalog = open_catalog(conf, deps)
    responses.append((200, page(19).body, {}))
    catalog.invoke_operation(
        "whatsapp:receive_updates", {"account": "first", "offset": 0}
    )
    responses.append((200, page(provider="different-provider").body, {}))
    assert activate("--replace-credential", "wrong-account-canary") == 1
    assert len(challenges) == 1
    responses.extend([(409, b'{"message":"conflict-canary"}', {}), (204, b"", {})])
    reopened = open_catalog(conf, deps)
    with pytest.raises(OperationError) as conflict:
        reopened.invoke_operation("whatsapp:receive_updates", {"account": "first"})
    assert conflict.value.domain_code == "poll_replaced"
    assert len(responses) == 1
    assert reopened.invoke_operation(
        "whatsapp:receive_updates", {"account": "first"}
    ) == {"updates": [], "next_offset": 19, "replay": False}
    assert (
        requests[-2:]
        == [
            (
                "/agent/v1/updates?offset=19&limit=100&timeout=15",
                "Bearer initial-canary",
            )
        ]
        * 2
    )
    output = capsys.readouterr()
    diagnostics = (
        output.out + output.err + caplog.text + json.dumps(conflict.value.to_dict())
    )
    for secret in (
        *challenges,
        "initial-canary",
        "wrong-account-canary",
        "different-provider",
        "conflict-canary",
    ):
        assert secret not in diagnostics


def test_composed_policy_and_reset(installation, wire_endpoint):
    conf, deps, store, _, _ = installation
    _, requests, responses, _ = wire_endpoint
    policy = conf / "arbiter/policy/whatsapp/first_policy.yaml"
    original = policy.read_text(encoding="utf-8")
    blocked = original.replace(": true", ": false")
    policy.write_text(blocked, encoding="utf-8")
    catalog = open_catalog(conf, deps)
    content = artifact_input(store, CONTENT)
    upload = {"account": "first", "content": content, "media_type": "text/plain"}
    status = {"account": "first", "message_id": "inbound-1"}
    actions = {
        "receive_updates": {"account": "first", "offset": 0},
        "send_message": arguments(reply_to_message_id=None),
        "mark_read": status,
        "typing": {**status, "active": True},
        "get_media": ARGS,
        "download_media": ARGS,
        "upload_media": upload,
        "delete_media": ARGS,
    }
    count = len(requests)
    for name, args in actions.items():
        for method in (catalog.check_operation, catalog.invoke_operation):
            with pytest.raises(OperationError) as denied:
                method("whatsapp:" + name, args)
            assert denied.value.code == "policy_denied"
    assert len(requests) == count

    # Omitted fields revert to allow. Ingress, sends and downloads remain denied.
    policy.write_text(
        blocked.replace("updates: false\n", "").replace("media_egress: false\n", ""),
        encoding="utf-8",
    )
    reopened = open_catalog(conf, deps)
    incoming = envelope(messages=[message("document")])
    responses.append((200, json.dumps(incoming).encode(), {}))
    result = reopened.invoke_operation(
        "whatsapp:receive_updates", actions["receive_updates"]
    )
    assert isinstance(result, dict)
    value = result["updates"][0]["entry"][0]["changes"][0]["value"]
    assert value["messages"][0]["document"] == {"withheld": True}
    assert "media-1" not in json.dumps(result)
    responses.append((200, b'{"id":"media-1"}', {}))
    assert reopened.invoke_operation("whatsapp:upload_media", upload) == {
        "media_id": "media-1"
    }
    with pytest.raises(OperationError) as denied:
        reopened.invoke_operation("whatsapp:send_message", actions["send_message"])
    assert denied.value.code == "policy_denied"
    assert len(requests) == count + 2


def test_complete_policy_matrix_through_the_installed_catalog(
    installation, wire_endpoint
):
    conf, deps, store, _, _ = installation
    _, requests, _, _ = wire_endpoint
    policy = conf / "arbiter/policy/whatsapp/first_policy.yaml"
    original = policy.read_text(encoding="utf-8")
    fields = [name for name in asdict(WhatsAppPolicy())]
    assert len(fields) == 8 and all(f"{name}: true" in original for name in fields)
    status = {"account": "first", "message_id": "inbound-1"}
    media = {"type": "audio", "audio": {"id": "a"}}
    calls = [
        ("receive_updates", {"account": "first", "offset": 0}, {"updates"}),
        ("send_message", arguments(reply_to_message_id=None), {"send_messages"}),
        (
            "send_message",
            arguments(reply_to_message_id=None, message=media),
            {"send_messages", "media_egress"},
        ),
        ("mark_read", status, {"read_receipts"}),
        ("typing", {**status, "active": True}, {"typing", "read_receipts"}),
        ("get_media", ARGS, {"media_ingress"}),
        ("download_media", ARGS, {"media_ingress", "media_download"}),
        (
            "upload_media",
            {
                "account": "first",
                "content": artifact_input(store, CONTENT),
                "media_type": "text/plain",
            },
            {"media_egress"},
        ),
        ("delete_media", ARGS, {"media_delete"}),
    ]
    count = len(requests)
    catalog = open_catalog(conf, deps)
    runtime: Any = catalog._context.runtimes.require_object("whatsapp")
    name = runtime.accounts["first"].policy
    for values in product([True, False], repeat=8):
        chosen = dict(zip(fields, values))
        runtime.policies[name] = WhatsAppPolicy(**chosen)
        for operation, args, effects in calls:
            allowed = all(chosen[effect] for effect in effects)
            try:
                catalog.check_operation("whatsapp:" + operation, args)
            except OperationError as error:
                assert not allowed and error.code == "policy_denied"
            else:
                assert allowed, (operation, chosen)
    assert len(requests) == count
    # Removing every field restores the allow defaults.
    policy.write_text(
        "\n".join(line for line in original.splitlines() if ": true" not in line)
        + "\n",
        encoding="utf-8",
    )
    reset = open_catalog(conf, deps)
    for operation, args, _ in calls:
        reset.check_operation("whatsapp:" + operation, args)


RESTART = """
import json, sys
from arbiter_server.main import compose_config, build_app
from arbiter_server.plugins import discover_service_plugins
from arbiter_server.services import OperationCatalog, ServicePluginContext

class Offline:
    def request(self, *args, **kwargs):
        raise AssertionError("a replay must not contact the provider")

cfg = compose_config(config_dir=sys.argv[1], config_name="arbiter-server")
app = build_app(cfg, runtime_dependencies={"whatsapp_client": Offline()})
catalog = OperationCatalog(discover_service_plugins(names=["whatsapp"]),
    ServicePluginContext(app.runtime_registry),
    max_account_preview_limit=8, max_operation_preview_limit=8)
ids = []
for args in json.load(sys.stdin):
    result = catalog.invoke_operation("whatsapp:send_message", args)
    assert result["idempotency_replayed"]
    ids.append(result["provider_message_id"])
print(json.dumps(ids))
"""

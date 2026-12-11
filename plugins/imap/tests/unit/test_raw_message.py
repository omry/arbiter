from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any, cast
from urllib.parse import parse_qs, urlparse

import pytest

from arbiter_imap import IMAPRuntime, IMAPServicePlugin
from arbiter_imap.client import IMAPClient, IMAPOperationError
from arbiter_imap.config import (
    IMAPAccessPolicyConfig,
    IMAPConfig,
    IMAPFolderAccessConfig,
    IMAPFolderAccessRuleConfig,
    IMAPFolderOperationPolicyConfig,
    IMAPOperationDecision,
)
from arbiter_server.artifacts import ArtifactConsumed, ArtifactNotFound, ArtifactStore
from arbiter_server.errors import (
    OperationError,
    PluginPolicyError,
    PluginValidationError,
)
from arbiter_server.services import RuntimeRegistry, ServicePluginContext


RAW_MESSAGE = (
    b"Received: from original.example by mailbox.example; Tue, 03 Mar 2026\r\n"
    b"Received: from sender.example by original.example; Tue, 03 Mar 2026\r\n"
    b"DKIM-Signature: v=1; d=example.com;\r\n\tb=unverified-signature\r\n"
    b"Authentication-Results: mailbox.example; dkim=pass\r\n"
    b"From: Sender <sender@example.com>\r\n"
    b"Content-Type: text/plain; charset=iso-8859-1\r\n"
    b"Content-Transfer-Encoding: quoted-printable\r\n\r\n"
    b"Original=E9 body with trailing spaces  \r\n"
)


def _runtime(tmp_path, monkeypatch, *, store_options=None):
    calls = []

    def fetch(_client, *, folder, uid):
        calls.append((folder, uid))
        return RAW_MESSAGE

    monkeypatch.setattr(IMAPClient, "get_raw_message", fetch)
    store = ArtifactStore(
        root=tmp_path, base_url="https://localhost", **(store_options or {})
    )
    policy = IMAPAccessPolicyConfig(
        folder_access=IMAPFolderAccessConfig(
            rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
        )
    )
    runtime = IMAPRuntime(
        accounts={"personal": IMAPConfig(default_folder="INBOX")},
        policies={"bot": policy},
        imap_client_factory=IMAPClient,
        artifact_store=store.for_plugin("imap"),
    )
    return runtime, store, policy, calls


def _invoke(runtime):
    return cast(
        dict[str, Any],
        IMAPServicePlugin().invoke_operation(
            "get_raw_message",
            {"account": "personal", "message_id": "42"},
            ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime})),
        ),
    )


def test_raw_export_preserves_original_bytes_and_metadata(tmp_path, monkeypatch):
    runtime, store, _, calls = _runtime(tmp_path, monkeypatch)
    before = datetime.now(timezone.utc)
    result = _invoke(runtime)
    after = datetime.now(timezone.utc)

    assert calls == [("INBOX", "42")]
    assert result["account"] == "personal"
    assert result["folder"] == "INBOX"
    assert result["message_id"] == "42"
    assert before <= datetime.fromisoformat(result["fetched_at"]) <= after
    artifact = result["artifact"]
    assert result["delivery"] == "arbiter_artifact"
    assert artifact["filename"] == "message-42.eml"
    assert artifact["content_type"] == "message/rfc822"
    assert artifact["size"] == len(RAW_MESSAGE)
    assert artifact["sha256"] == hashlib.sha256(RAW_MESSAGE).hexdigest()
    assert artifact["one_time"] is True
    assert artifact["handling"]["prefer_inline"] is False
    assert artifact["handling"]["save_requires_explicit_user_request"] is True
    assert "Original=E9" not in json.dumps(result)
    assert "unverified-signature" not in json.dumps(result)
    nonce = parse_qs(urlparse(artifact["url"]).query)["nonce"][0]
    exported = store.open_once(artifact["id"], nonce)
    assert exported.path.read_bytes() == RAW_MESSAGE
    metadata = json.loads(exported.path.with_name("metadata.json").read_text())
    assert metadata["source"] == {
        name: result[name] for name in ("account", "folder", "message_id", "fetched_at")
    }
    with pytest.raises(ArtifactConsumed):
        store.open_once(artifact["id"], nonce)


def test_raw_export_expires_through_existing_artifact_store(tmp_path, monkeypatch):
    clock = [1700000000.0]
    monkeypatch.setattr("arbiter_server.artifacts.time.time", lambda: clock[0])
    runtime, store, _, _ = _runtime(
        tmp_path, monkeypatch, store_options={"idle_ttl_seconds": 1}
    )
    artifact = _invoke(runtime)["artifact"]
    nonce = parse_qs(urlparse(artifact["url"]).query)["nonce"][0]
    clock[0] += 2
    with pytest.raises(ArtifactNotFound):
        store.open_once(artifact["id"], nonce)


@pytest.mark.parametrize("denial", ["read", "folder_access"])
def test_raw_export_policy_and_check_deny_before_fetch(tmp_path, monkeypatch, denial):
    runtime, _, policy, calls = _runtime(tmp_path, monkeypatch)
    if denial == "read":
        policy.folders["INBOX"] = IMAPFolderOperationPolicyConfig(
            read=IMAPOperationDecision.deny
        )
    else:
        policy.folder_access.rules = [IMAPFolderAccessRuleConfig(deny_glob="*")]
    assert (
        runtime.check_operation(
            "get_raw_message", {"account": "personal", "message_id": "42"}
        )["allowed"]
        is False
    )
    with pytest.raises(PluginPolicyError):
        _invoke(runtime)
    assert calls == []
    assert not list(tmp_path.rglob("payload"))


def test_raw_export_requires_artifact_delivery_and_is_hidden_without_it():
    runtime = IMAPRuntime(
        accounts={"personal": IMAPConfig(default_folder="INBOX")},
        policies={
            "bot": IMAPAccessPolicyConfig(
                folder_access=IMAPFolderAccessConfig(
                    rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
                )
            )
        },
        imap_client_factory=lambda _: pytest.fail("must not fetch without storage"),
    )
    context = ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime}))
    names = {d.name for d in IMAPServicePlugin().describe_operations(context)}
    assert "get_raw_message" not in names
    assert "get_attachment" not in names
    with pytest.raises(PluginValidationError):
        _invoke(runtime)


def test_failed_raw_fetch_creates_no_artifact_and_is_safe_to_retry(
    tmp_path, monkeypatch
):
    runtime, _, _, _ = _runtime(tmp_path, monkeypatch)

    def missing(_client, **kwargs):
        raise IMAPOperationError(
            "private upstream context",
            code="not_found",
            domain_code="message_not_found",
        )

    monkeypatch.setattr(IMAPClient, "get_raw_message", missing)
    with pytest.raises(OperationError) as caught:
        _invoke(runtime)
    assert caught.value.code == "not_found"
    assert caught.value.replay == "safe"
    assert caught.value.transient == "no"
    assert "private upstream" not in str(caught.value.to_dict())
    assert not list(tmp_path.rglob("payload"))


@pytest.mark.parametrize(
    "failure", ["artifact_size", "storage_capacity", "storage_exhausted", "disk_error"]
)
def test_raw_export_respects_artifact_limits_and_sanitizes_storage_failures(
    tmp_path, monkeypatch, failure
):
    options = {}
    if failure == "artifact_size":
        options["max_artifact_bytes"] = 1
    elif failure == "storage_capacity":
        options["max_artifact_storage_bytes"] = len(RAW_MESSAGE)
    elif failure == "storage_exhausted":
        options["max_artifact_count"] = 1
    runtime, store, _, _ = _runtime(tmp_path, monkeypatch, store_options=options)
    if failure == "storage_exhausted":
        store.create(
            plugin="imap",
            content=b"seed",
            filename=None,
            content_type="text/plain",
            source={},
        )
    if failure == "disk_error":

        def fail_create(*args, **kwargs):
            raise OSError("private filesystem path")

        monkeypatch.setattr(ArtifactStore, "create", fail_create)
    with pytest.raises(OperationError) as caught:
        _invoke(runtime)
    expected = {
        "artifact_size": "policy_denied",
        "storage_capacity": "policy_denied",
        "storage_exhausted": "resource_exhausted",
        "disk_error": "plugin_error",
    }
    assert caught.value.code == expected[failure]
    assert "private filesystem" not in str(caught.value.to_dict())
    assert len(list(tmp_path.rglob("payload"))) == (
        1 if failure == "storage_exhausted" else 0
    )

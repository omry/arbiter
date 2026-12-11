from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, cast
from unittest.mock import Mock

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
from arbiter_server.artifacts import PluginArtifactStore
from arbiter_server.errors import OperationError, PluginPolicyError
from arbiter_server.services import RuntimeRegistry, ServicePluginContext


RAW_MESSAGE = (
    b"Received: first\r\nReceived: second\r\n"
    b"DKIM-Signature: v=1;\r\n\tb=original-signature\r\n"
    b"Content-Type: text/plain; charset=iso-8859-1\r\n"
    b"Content-Transfer-Encoding: quoted-printable\r\n\r\nOriginal=E9 body  \r\n"
)


def _runtime(monkeypatch):
    fetch = Mock(return_value=RAW_MESSAGE)
    monkeypatch.setattr(IMAPClient, "get_raw_message", fetch)
    store = Mock(spec=PluginArtifactStore)
    store.deliver.return_value = {"artifact": {"id": "stored-message"}}
    policy = IMAPAccessPolicyConfig(
        folder_access=IMAPFolderAccessConfig(
            rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
        )
    )
    runtime = IMAPRuntime(
        accounts={"personal": IMAPConfig(default_folder="INBOX")},
        policies={"bot": policy},
        imap_client_factory=IMAPClient,
        artifact_store=cast(PluginArtifactStore, store),
    )
    return runtime, store, policy, fetch


def _invoke(runtime):
    return cast(
        dict[str, Any],
        IMAPServicePlugin().invoke_operation(
            "get_raw_message",
            {"account": "personal", "message_id": "42"},
            ServicePluginContext(runtimes=RuntimeRegistry({"imap": runtime})),
        ),
    )


def test_raw_export_hands_original_bytes_and_source_to_generic_delivery(monkeypatch):
    runtime, store, _, fetch = _runtime(monkeypatch)
    before = datetime.now(timezone.utc)
    result = _invoke(runtime)
    assert (
        before
        <= datetime.fromisoformat(result["fetched_at"])
        <= datetime.now(timezone.utc)
    )
    fetch.assert_called_once_with(folder="INBOX", uid="42")
    source = {
        name: result[name] for name in ("account", "folder", "message_id", "fetched_at")
    }
    assert (source["account"], source["folder"], source["message_id"]) == (
        "personal",
        "INBOX",
        "42",
    )
    store.deliver.assert_called_once_with(
        content=RAW_MESSAGE,
        filename="message-42.eml",
        content_type="message/rfc822",
        source=source,
        replay="safe",
    )
    assert result["artifact"] is store.deliver.return_value["artifact"]
    assert "content" not in result


@pytest.mark.parametrize("denial", ["read", "folder_access"])
def test_raw_export_policy_denies_before_fetch_or_delivery(monkeypatch, denial):
    runtime, store, policy, fetch = _runtime(monkeypatch)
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
    fetch.assert_not_called()
    store.deliver.assert_not_called()


def test_missing_message_never_reaches_artifact_delivery(monkeypatch):
    runtime, store, _, fetch = _runtime(monkeypatch)
    fetch.side_effect = IMAPOperationError(
        "private upstream context", code="not_found", domain_code="message_not_found"
    )
    with pytest.raises(OperationError) as caught:
        _invoke(runtime)
    assert (caught.value.code, caught.value.replay, caught.value.transient) == (
        "not_found",
        "safe",
        "no",
    )
    store.deliver.assert_not_called()

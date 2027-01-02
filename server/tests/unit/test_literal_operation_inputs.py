"""Caller text stays literal at the shared operation-input boundary."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from email import policy as email_policy
from email.parser import BytesParser
from pathlib import Path
from typing import cast

import pytest
from omegaconf import OmegaConf

from arbiter_server.config import AppConfig, _register_resolvers
from arbiter_server.errors import OperationValidationError
from arbiter_server.main import build_server
from arbiter_server.services import (
    OperationCatalog,
    RuntimeRegistry,
    ServicePluginContext,
    _validate_dataclass_operation_arguments,
)
from arbiter_smtp import SMTPServicePlugin
from arbiter_smtp.config import SMTPConfig, SMTPServicePolicyConfig
from server.tests.unit.conftest import enrolled_app
from server.tests.unit.test_native_http_protocol import (
    ASGIClient,
    enrolled_client,
)
from server.tests.unit.test_services import ExamplePlugin


@pytest.fixture
def resolver_calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[bool]]:
    calls: list[bool] = []
    monkeypatch.setenv("ARBITER_LITERAL_TEST", "synthetic-server-value")
    OmegaConf.register_resolver(
        "literal_input_probe", lambda: calls.append(True) or "resolved", replace=True
    )
    try:
        yield calls
    finally:
        OmegaConf.clear_resolver("literal_input_probe")


def _catalog() -> OperationCatalog:
    return OperationCatalog(
        [ExamplePlugin()],
        ServicePluginContext(runtimes=RuntimeRegistry({})),
        max_account_preview_limit=8,
        max_operation_preview_limit=8,
    )


@pytest.mark.parametrize(
    "text",
    [
        "${oc.env:ARBITER_LITERAL_TEST}",
        "${literal_input_probe:}",
        "Cost is ${price}",
        "${",
        "???",
        r"\???",
        r"\\${oc.env:ARBITER_LITERAL_TEST}",
    ],
)
def test_catalog_preserves_literal_strings_and_lists(
    text: str, resolver_calls: list[bool]
) -> None:
    arguments = {"name": text, "tags": [text], "limit": "5", "enabled": "false"}
    assert _catalog().invoke_operation("example:run", arguments) == {
        "name": text,
        "tags": [text],
        "limit": 5,
        "enabled": False,
    }
    assert arguments == {
        "name": text,
        "tags": [text],
        "limit": "5",
        "enabled": "false",
    }
    assert resolver_calls == []


@pytest.mark.parametrize(
    "field_name,value",
    [("limit", "${literal_input_probe:}"), ("limit", "???"), ("enabled", "${")],
)
def test_literal_text_does_not_bypass_typed_validation(
    field_name: str, value: str, resolver_calls: list[bool]
) -> None:
    with pytest.raises(OperationValidationError, match="invalid argument"):
        _catalog().invoke_operation("example:run", {"name": "ok", field_name: value})
    assert resolver_calls == []


@dataclass(frozen=True)
class NestedText:
    body: str


@dataclass(frozen=True)
class NestedInput:
    child: NestedText
    messages: list[NestedText] = field(default_factory=list)
    optional: NestedText | None = None


def test_shared_constructor_preserves_nested_caller_values(
    resolver_calls: list[bool],
) -> None:
    arguments = {
        "child": {"body": "${literal_input_probe:}"},
        "messages": [{"body": "???"}, {"body": "${"}],
    }
    # This checks construction only; exposing nested client schemas is separate.
    assert _validate_dataclass_operation_arguments(
        "example:nested", NestedInput, arguments
    ) == {**arguments, "optional": None}
    with pytest.raises(OperationValidationError):
        _validate_dataclass_operation_arguments(
            "example:nested", NestedInput, {"child": {}}
        )
    assert resolver_calls == []


def test_http_preserves_caller_text_and_validation_errors(
    tmp_path: Path, resolver_calls: list[bool]
) -> None:
    client = enrolled_client(tmp_path)
    text = "Cost is ${price}; ${literal_input_probe:}; ???; ${"
    response = client.post(
        "/api/v1/operations/echo:repeat",
        json={"args": {"account": "primary", "text": text, "times": "2"}},
    )
    assert response.status_code == 200
    assert response.json()["result"] == {"text": text * 2}
    invalid = client.post(
        "/api/v1/operations/echo:repeat",
        json={
            "args": {
                "account": "primary",
                "text": "ok",
                "times": "${literal_input_probe:}",
            }
        },
    )
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "validation_error"
    assert resolver_calls == []


def test_smtp_http_submission_preserves_literal_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolver_calls: list[bool]
) -> None:
    submitted: list[bytes] = []

    class SMTPClient:
        def send(
            self, message_bytes: bytes, sender: str, recipients: list[str]
        ) -> None:
            submitted.append(message_bytes)

    monkeypatch.setattr(
        "arbiter_smtp.client.SMTPSubmissionClient", lambda _config: SMTPClient()
    )
    cfg = AppConfig()
    smtp_policy = SMTPServicePolicyConfig()
    smtp_policy.sent_copy.enabled = False
    cfg.arbiter.account = {"smtp": {"primary": SMTPConfig()}}
    cfg.arbiter.policy = {"smtp": {"bot": smtp_policy}}
    cfg.arbiter.storage.plugin_data_dir = str(tmp_path)
    cfg.arbiter.storage.server_data_dir = str(tmp_path / "server")
    server = build_server(
        OmegaConf.structured(cfg), service_plugins=[SMTPServicePlugin()]
    )
    root = tmp_path / "server" / "authority"
    client = ASGIClient(enrolled_app(server.app, root, [("smtp", "primary")]))
    _register_resolvers()
    secret = tmp_path / "synthetic-secret.txt"
    secret.write_text("SYNTHETIC-FILE-SECRET", encoding="utf-8")
    text = (
        "${oc.env:ARBITER_LITERAL_TEST}\n"
        f"${{secret_file:{secret}}}\n"
        "${literal_input_probe:}\nCost is ${price}\n???\n${"
    )
    response = client.post(
        "/api/v1/operations/smtp:send_email",
        json={
            "args": {
                "account": "primary",
                "to": ["recipient@example.com"],
                "subject": "Cost is ${price}",
                "text_body": text,
            }
        },
    )
    assert response.status_code == 200
    assert len(submitted) == 1
    message = BytesParser(policy=email_policy.default).parsebytes(submitted[0])
    assert message["Subject"] == "Cost is ${price}"
    assert message.get_content().splitlines() == text.splitlines()
    assert resolver_calls == []


def test_operation_checks_and_server_config_keep_separate_semantics(
    resolver_calls: list[bool],
) -> None:
    result = cast(
        dict[str, object],
        _catalog().check_operation("example:run", {"name": "${literal_input_probe:}"}),
    )
    assert result["allowed"] is None
    assert resolver_calls == []

    @dataclass
    class ActiveDefault:
        value: str = "${literal_input_probe:}"

    with pytest.raises(OperationValidationError, match="disabled in from_input"):
        _validate_dataclass_operation_arguments("example:default", ActiveDefault, {})
    assert resolver_calls == []
    config = OmegaConf.create(
        {
            "environment": "${oc.env:ARBITER_LITERAL_TEST}",
            "custom": "${literal_input_probe:}",
        }
    )
    assert config.environment == "synthetic-server-value"
    assert config.custom == "resolved"
    assert resolver_calls == [True]

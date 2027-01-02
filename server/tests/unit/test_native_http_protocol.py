from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
import json
import logging
import math
import threading
import time
import pytest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qs, quote, urlparse

from h11 import RemoteProtocolError
from omegaconf import OmegaConf
from OpenSSL import SSL

from arbiter_server.artifacts import (
    ArtifactStore,
    ClosedArtifactStore,
    PluginArtifactStore,
)
from arbiter_server.blocking import BlockingOperationPool
from arbiter_server.config import AppConfig
from arbiter_server.http_work import HTTPWork
from arbiter_server.main import build_server
from arbiter_server.errors import OperationError, OperationValidationError
from arbiter_server import native_http
from arbiter_server.native_http import _PrivateRequest, serve_request
from arbiter_server.services import (
    CapabilityDescriptor,
    OperationDescriptor,
    OperationCatalog,
    RuntimeRegistry,
    ServicePlugin,
    ServicePluginContext,
    ServiceRuntimeContext,
)

from server.tests.unit.conftest import enrolled_app

ASGIMessage = dict[str, Any]
ASGIApp = Callable[
    [
        Mapping[str, Any],
        Callable[[], Awaitable[ASGIMessage]],
        Callable[[ASGIMessage], Awaitable[None]],
    ],
    Awaitable[None],
]


@dataclass(frozen=True)
class RepeatInput:
    account: str = field(metadata={"description": "Account of the caller."})
    text: str = field(metadata={"description": "Text to repeat."})
    times: int = field(default=1, metadata={"description": "Repeat count."})


@dataclass(frozen=True)
class ConstructorValidatedInput:
    account: str
    text: str

    def __post_init__(self) -> None:
        raise ValueError(f"Invalid submitted text: {self.text}")


@dataclass(frozen=True)
class ArtifactInput:
    account: str = field(metadata={"description": "Account of the caller."})
    content: str = field(metadata={"description": "Artifact content."})
    filename: str = field(
        default="message.txt",
        metadata={"description": "Artifact filename."},
    )


class FakeRuntime:
    def __init__(self, artifact_store: PluginArtifactStore | None) -> None:
        self.artifact_store = artifact_store


class FakePlugin:
    name = "echo"
    version = "0.9.2.dev1"
    server_api_version = "0.9"

    def register_configs(self, _config_store: Any) -> None:
        return None

    def bootstrap_config(self, *, kind: str, name: str) -> object | None:
        return None

    def build_runtime(
        self,
        accounts: Mapping[str, object],
        policies: Mapping[str, object],
        context: ServiceRuntimeContext,
    ) -> FakeRuntime:
        artifact_store = context.dependencies.get("artifact_store")
        return FakeRuntime(
            artifact_store if isinstance(artifact_store, PluginArtifactStore) else None
        )

    def describe_capability(
        self,
        context: ServicePluginContext,
    ) -> CapabilityDescriptor:
        return CapabilityDescriptor(
            name="echo",
            description="Echo text and create test artifacts.",
        )

    def describe_operations(
        self,
        context: ServicePluginContext,
    ) -> Sequence[OperationDescriptor]:
        return (
            OperationDescriptor(
                name="make_artifact",
                description="Create a streamed text artifact.",
                input_schema=ArtifactInput,
            ),
            OperationDescriptor(
                name="repeat",
                description="Repeat text.",
                input_schema=RepeatInput,
            ),
        )

    def invoke_operation(
        self,
        operation: str,
        arguments: Mapping[str, Any],
        context: ServicePluginContext,
    ) -> object:
        if operation == "repeat":
            return {
                "text": str(arguments["text"]) * int(arguments["times"]),
            }
        if operation == "make_artifact":
            runtime = context.runtimes.require("echo", FakeRuntime)
            if runtime.artifact_store is None:
                raise RuntimeError("artifact store unavailable")
            artifact = runtime.artifact_store.create(
                content=str(arguments["content"]).encode("utf-8"),
                filename=str(arguments["filename"]),
                content_type="text/plain",
                source={"operation": "echo:make_artifact"},
            )
            return {"artifact": artifact.to_dict()}
        raise ValueError(f"unknown operation: echo:{operation}")


@dataclass(frozen=True)
class ASGIResponse:
    status_code: int
    headers: Mapping[str, str]
    content: bytes

    def json(self) -> Any:
        return json.loads(self.content.decode("utf-8"))


class ASGIClient:
    def __init__(self, app: ASGIApp, store: Any = None) -> None:
        self._app = app
        self.store = store  # The one that a private test gave its server.

    def get(self, target: str) -> ASGIResponse:
        return asyncio.run(
            asyncio.wait_for(_asgi_request(self._app, "GET", target), timeout=3)
        )

    def post(self, target: str, *, json: object) -> ASGIResponse:
        return asyncio.run(
            asyncio.wait_for(
                _asgi_request(self._app, "POST", target, json_body=json),
                timeout=3,
            )
        )

    def head(self, target: str) -> ASGIResponse:
        return asyncio.run(
            asyncio.wait_for(_asgi_request(self._app, "HEAD", target), timeout=3)
        )


async def refused(app: ASGIApp, method: str, target: str, **options: Any) -> Any:
    """A full pool ends a private connection without a reply or a body read."""
    options.setdefault("on_receive", lambda: pytest.fail("read the body"))

    async def silent(scope: Any, receive: Any, _send: Any) -> None:
        async def send(message: Any) -> None:
            pytest.fail(f"sent a reply: {message}")

        await app(scope, receive, send)

    with pytest.raises(OperationError) as busy:
        await _asgi_request(silent, method, target, **options)
    assert busy.value.code == "resource_exhausted"
    return busy.value


def test_blocking_plugin_keeps_health_responsive_on_the_same_event_loop(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    class BlockingPlugin(FakePlugin):
        def invoke_operation(self, operation, arguments, context):
            entered.set()
            assert release.wait(timeout=5)
            return super().invoke_operation(operation, arguments, context)

    client = enrolled_client(tmp_path, plugin=BlockingPlugin())

    async def exercise():
        operation = asyncio.create_task(
            _asgi_request(
                client._app,
                "POST",
                "/api/v1/operations/echo:repeat",
                json_body={"args": {"account": "primary", "text": "held"}},
            )
        )
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            response = await _asgi_request(client._app, "GET", "/_health_")
            assert response.status_code == 200
            assert not release.is_set(), "health waited for the blocking operation"
        finally:
            release.set()
            assert (await operation).status_code == 200

    # A separate thread releases the old synchronous implementation even when
    # it blocks the event loop, so the regression fails instead of hanging.
    watchdog = threading.Timer(3, release.set)
    watchdog.start()
    try:
        asyncio.run(exercise())
    finally:
        release.set()
        watchdog.cancel()
        watchdog.join()


async def _asgi_request(
    app: ASGIApp,
    method: str,
    target: str,
    *,
    json_body: object | None = None,
    body_chunks: Sequence[bytes] | None = None,
    extra_headers: Sequence[tuple[bytes, bytes]] = (),
    on_receive: Callable[[], None] | None = None,
    on_send: Callable[[ASGIMessage], Awaitable[None]] | None = None,
    before_receive: Callable[[], Awaitable[None]] | None = None,
) -> ASGIResponse:
    parsed = urlparse(target)
    body = b""
    headers: list[tuple[bytes, bytes]] = []
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        headers.append((b"content-type", b"application/json"))
    headers.extend(extra_headers)
    chunks = list(body_chunks) if body_chunks is not None else [body]
    messages: list[ASGIMessage] = []
    received = 0
    response_finished = asyncio.Event()

    async def receive() -> ASGIMessage:
        nonlocal received
        if before_receive is not None:
            await before_receive()
        if on_receive is not None:
            on_receive()
        if received >= len(chunks):
            await response_finished.wait()
            return {"type": "http.disconnect"}
        chunk = chunks[received]
        received += 1
        return {
            "type": "http.request",
            "body": chunk,
            "more_body": received < len(chunks),
        }

    async def send(message: ASGIMessage) -> None:
        if on_send is not None:
            await on_send(message)
        messages.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            response_finished.set()

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "path": parsed.path,
            "raw_path": parsed.path.encode("ascii"),
            "query_string": parsed.query.encode("ascii"),
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
            "scheme": "http",
        },
        receive,
        send,
    )
    start = next(
        message for message in messages if message["type"] == "http.response.start"
    )
    response_body = b"".join(
        cast(bytes, message.get("body", b""))
        for message in messages
        if message["type"] == "http.response.body"
    )
    response_headers = {
        key.decode("latin-1"): value.decode("latin-1")
        for key, value in cast(Sequence[tuple[bytes, bytes]], start["headers"])
    }
    return ASGIResponse(
        status_code=cast(int, start["status"]),
        headers=response_headers,
        content=response_body,
    )


def _client(
    tmp_path: Path,
    *,
    private_value: object = None,
    plugin: FakePlugin | None = None,
    max_request_body_bytes: int | None = None,
    max_artifact_bytes: int | None = None,
    max_artifact_storage_bytes: int | None = None,
    max_artifact_count: int | None = None,
    max_blocking_workers: int | None = None,
    native_transport: Any = None,
    accounts: tuple[str, ...] = ("primary",),
    enrolled: bool = False,
    **internal: Any,
) -> ASGIClient:
    cfg = AppConfig()
    if native_transport is not None:
        cfg.arbiter.limits.native_transport = native_transport
    if max_request_body_bytes is not None:
        cfg.arbiter.limits.max_request_body_bytes = max_request_body_bytes
    if max_artifact_bytes is not None:
        cfg.arbiter.limits.max_artifact_bytes = max_artifact_bytes
    if max_artifact_storage_bytes is not None:
        cfg.arbiter.limits.max_artifact_storage_bytes = max_artifact_storage_bytes
    if max_artifact_count is not None:
        cfg.arbiter.limits.max_artifact_count = max_artifact_count
    if max_blocking_workers is not None:
        cfg.arbiter.limits.max_blocking_workers = max_blocking_workers
    cfg.arbiter.account = {
        "echo": {
            account: {
                "policy": "primary_policy",
                "description": "Primary echo account.",
                "guidance": "Use for smoke tests.",
                "password": "${oc.env:ARB_TEST_PASSWORD_DOES_NOT_EXIST}",
                "access": private_value,
            }
            for account in accounts
        }
    }
    cfg.arbiter.policy = {
        "echo": {
            "primary_policy": {
                "rules": {
                    "repeat": "allow",
                    "idempotency": {"cache_dir": "/tmp/arbiter-cache"},
                },
                "api_key": "${oc.env:ARB_TEST_POLICY_API_KEY_DOES_NOT_EXIST}",
                "access": private_value,
            }
        }
    }
    cfg.arbiter.storage.plugin_data_dir = str(tmp_path)
    cfg.arbiter.storage.server_data_dir = str(tmp_path / "server")
    if enrolled:  # Private tests give both. The product gives neither.
        internal.setdefault("private_artifact_routes", True)
        if "artifact_store" not in internal:
            limits = cfg.arbiter.limits
            internal["artifact_store"] = ArtifactStore(
                root=tmp_path,
                base_url="https://127.0.0.1:8075/api/v1/artifacts",
                max_artifact_bytes=limits.max_artifact_bytes,
                max_artifact_storage_bytes=limits.max_artifact_storage_bytes,
                max_artifact_count=limits.max_artifact_count,
            )
    server = build_server(
        OmegaConf.structured(cfg),
        service_plugins=[cast(ServicePlugin, plugin or FakePlugin())],
        **internal,
    )
    app: Any = server.app
    if enrolled:
        grants = [("echo", account) for account in accounts]
        app = enrolled_app(app, tmp_path / "server" / "authority", grants)
    return ASGIClient(cast(ASGIApp, app), internal.get("artifact_store"))


def enrolled_client(tmp_path: Path, **options: Any) -> ASGIClient:
    """The same server, called by one enrolled client with every account."""
    return _client(tmp_path, enrolled=True, **options)


def test_default_worker_capacity_rejects_ninth_operation_without_invoking_it(tmp_path):
    release = threading.Event()
    all_entered = threading.Event()
    count_lock = threading.Lock()
    entered = 0

    class BlockingPlugin(FakePlugin):
        def invoke_operation(self, operation, arguments, context):
            nonlocal entered
            with count_lock:
                entered += 1
                if entered == 8:
                    all_entered.set()
            assert release.wait(timeout=5)
            return super().invoke_operation(operation, arguments, context)

    client = enrolled_client(tmp_path, plugin=BlockingPlugin())

    async def exercise():
        operations = [
            asyncio.create_task(
                _asgi_request(
                    client._app,
                    "POST",
                    "/api/v1/operations/echo:repeat",
                    json_body={"args": {"account": "primary", "text": "held"}},
                )
            )
            for _ in range(8)
        ]
        try:
            assert await asyncio.to_thread(all_entered.wait, 2)
            busy = await refused(
                client._app, "POST", "/api/v1/operations/echo:make_artifact"
            )
            assert busy.details == {"max_blocking_workers": 8}
            assert entered == 8
            assert (
                await _asgi_request(client._app, "GET", "/_health_")
            ).status_code == 200
        finally:
            release.set()
            assert all(
                response.status_code == 200
                for response in await asyncio.gather(*operations)
            )

    asyncio.run(asyncio.wait_for(exercise(), timeout=6))


def test_cancelled_request_keeps_capacity_until_its_underlying_work_finishes(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    calls = 0

    class BlockingPlugin(FakePlugin):
        def invoke_operation(self, operation, arguments, context):
            nonlocal calls
            calls += 1
            if arguments["text"] == "held":
                entered.set()
                assert release.wait(timeout=5)
            return super().invoke_operation(operation, arguments, context)

    client = enrolled_client(tmp_path, plugin=BlockingPlugin(), max_blocking_workers=1)

    async def exercise():
        operation = asyncio.create_task(
            _asgi_request(
                client._app,
                "POST",
                "/api/v1/operations/echo:repeat",
                json_body={"args": {"account": "primary", "text": "held"}},
            )
        )
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await operation
            busy = await refused(client._app, "POST", "/api/v1/operations/echo:repeat")
            assert busy.details == {"max_blocking_workers": 1}
            assert calls == 1
        finally:
            release.set()
            if not operation.done():
                await operation

        async def retry_until_available():
            while True:
                with suppress(OperationError):
                    return await _asgi_request(
                        client._app,
                        "POST",
                        "/api/v1/operations/echo:repeat",
                        json_body={"args": {"account": "primary", "text": "next"}},
                    )
                # Let the worker thread finish and return its capacity slot.
                await asyncio.sleep(0.001)

        response = await asyncio.wait_for(retry_until_available(), timeout=2)
        assert response.status_code == 200
        assert calls == 2

    asyncio.run(asyncio.wait_for(exercise(), timeout=6))


def test_worker_failure_releases_capacity_and_preserves_the_error_envelope(tmp_path):
    calls = 0

    class FailOncePlugin(FakePlugin):
        def invoke_operation(self, operation, arguments, context):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OperationError(
                    "upstream_unavailable",
                    "Upstream temporarily unavailable.",
                    plugin="echo",
                    domain_code="temporary_failure",
                    transient="yes",
                    replay="safe",
                )
            return super().invoke_operation(operation, arguments, context)

    client = enrolled_client(tmp_path, plugin=FailOncePlugin(), max_blocking_workers=1)
    failed = client.post(
        "/api/v1/operations/echo:repeat",
        json={"args": {"account": "primary", "text": "first"}},
    )
    assert failed.status_code == 503
    assert failed.json()["error"]["domain_code"] == "temporary_failure"
    assert failed.json()["error"]["retry"] == {"transient": "yes", "replay": "safe"}
    passed = client.post(
        "/api/v1/operations/echo:repeat",
        json={"args": {"account": "primary", "text": "next"}},
    )
    assert passed.status_code == 200
    assert calls == 2


@pytest.mark.usefixtures("private_windows_test_parent")
def test_server_shutdown_does_not_block_the_loop_on_running_worker(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    class BlockingPlugin(FakePlugin):
        def invoke_operation(self, operation, arguments, context):
            entered.set()
            assert release.wait(timeout=5)
            return super().invoke_operation(operation, arguments, context)

    client = enrolled_client(tmp_path, plugin=BlockingPlugin())

    async def exercise():
        operation = None
        try:
            async with cast(Any, client._app).router.lifespan_context(client._app):
                operation = asyncio.create_task(
                    _asgi_request(
                        client._app,
                        "POST",
                        "/api/v1/operations/echo:repeat",
                        json_body={"args": {"account": "primary", "text": "held"}},
                    )
                )
                assert await asyncio.to_thread(entered.wait, 2)
            assert not release.is_set(), "shutdown blocked on the worker"
        finally:
            release.set()
            if operation is not None:
                assert (await operation).status_code == 200

    watchdog = threading.Timer(3, release.set)
    watchdog.start()
    try:
        asyncio.run(exercise())
    finally:
        release.set()
        watchdog.cancel()
        watchdog.join()


@pytest.mark.parametrize("maximum", [0, -1, True, None, "8", 1.5])
def test_invalid_worker_capacity_is_rejected_before_runtime_creation(maximum):
    cfg = AppConfig()
    cast(Any, cfg.arbiter.limits).max_blocking_workers = maximum
    with pytest.raises(
        ValueError, match="max_blocking_workers must be a positive integer"
    ):
        build_server(cfg, service_plugins=[], prepare_tls=False)


@pytest.mark.parametrize("container", ["scalar", "mapping", "list"])
@pytest.mark.parametrize("source", ["literal", "oc.env", "secret_file"])
def test_discovery_never_serializes_unknown_private_fields(
    tmp_path, monkeypatch, container, source
):
    secret = "dbb-private-credential-value"
    if source == "oc.env":
        monkeypatch.setenv("DBB_TEST_ACCESS", secret)
        value = "${oc.env:DBB_TEST_ACCESS}"
    elif source == "secret_file":
        secret_path = tmp_path / "private-value"
        secret_path.write_text(secret)
        value = "${secret_file:" + str(secret_path) + "}"
    else:
        value = secret
    private_value = (
        {"value": value}
        if container == "mapping"
        else [value] if container == "list" else value
    )
    client = enrolled_client(tmp_path, private_value=private_value)

    for path in (
        "/api/v1/plugins/echo/accounts",
        "/api/v1/plugins/echo/accounts/primary",
        "/api/v1/plugins/echo/policies/primary_policy",
    ):
        response = client.get(path)
        assert response.status_code == 200
        assert secret.encode() not in response.content
        assert b"access" not in response.content
        assert b"${" not in response.content


def test_discovery_does_not_evaluate_private_resolvers(tmp_path):
    calls = []

    def resolve() -> str:
        calls.append(True)
        return "dbb-private-resolved-value"

    OmegaConf.register_new_resolver("dbb_private", resolve, replace=True)
    try:
        client = enrolled_client(tmp_path, private_value="${dbb_private:}")
        assert client.get("/api/v1/plugins/echo/accounts/primary").status_code == 200
        assert (
            client.get("/api/v1/plugins/echo/policies/primary_policy").status_code
            == 200
        )
        assert calls == []
    finally:
        OmegaConf.clear_resolver("dbb_private")


def test_discovery_keeps_only_explicit_plugin_projections(tmp_path, monkeypatch):
    class PublicPlugin(FakePlugin):
        def public_account_config(self, config: object) -> Mapping[str, object]:
            return {"purpose": "smoke testing"}

        def public_policy_config(self, config: object) -> Mapping[str, object]:
            return {"repeat": "allow"}

    monkeypatch.setenv("DBB_TEST_ACCESS", "dbb-private-credential-value")
    client = enrolled_client(
        tmp_path, private_value="${oc.env:DBB_TEST_ACCESS}", plugin=PublicPlugin()
    )
    account = client.get("/api/v1/plugins/echo/accounts/primary").json()
    policy = client.get("/api/v1/plugins/echo/policies/primary_policy").json()
    assert account["config"] == {"purpose": "smoke testing"}
    assert account["policy"] == policy
    assert policy["rules"] == {"repeat": "allow"}


def test_discovery_rejects_raw_config_as_a_public_projection(tmp_path):
    class UnsafePlugin(FakePlugin):
        def public_account_config(self, config: object) -> object:
            return config

    response = enrolled_client(tmp_path, plugin=UnsafePlugin()).get(
        "/api/v1/plugins/echo/accounts/primary"
    )
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert b"ARB_TEST_PASSWORD" not in response.content


@pytest.mark.parametrize("kind", ["omegaconf", "dataclass"])
@pytest.mark.parametrize("container", ["mapping", "list", "tuple"])
@pytest.mark.parametrize("detail", ["account", "policy"])
def test_discovery_rejects_nested_raw_config_projections(
    tmp_path, monkeypatch, kind, container, detail
):
    from dataclasses import dataclass

    secret = "nested-projection-private-credential"
    monkeypatch.setenv("ARB_TEST_PASSWORD_DOES_NOT_EXIST", secret)
    monkeypatch.setenv("ARB_TEST_POLICY_API_KEY_DOES_NOT_EXIST", secret)

    @dataclass
    class PrivateConfig:
        credential: str = secret

    def project(config):
        raw = config if kind == "omegaconf" else PrivateConfig()
        nested = (
            {"raw": raw}
            if container == "mapping"
            else [raw] if container == "list" else (raw,)
        )
        return {"public": nested}

    class UnsafePlugin(FakePlugin):
        public_account_config = staticmethod(project)
        public_policy_config = staticmethod(project)

    path = (
        "/api/v1/plugins/echo/accounts/primary"
        if detail == "account"
        else "/api/v1/plugins/echo/policies/primary_policy"
    )
    response = enrolled_client(tmp_path, plugin=UnsafePlugin()).get(path)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert secret.encode() not in response.content


def test_discovery_rejects_nested_omegaconf_without_resolving_it(tmp_path):
    calls = []

    def resolve() -> str:
        calls.append(True)
        return "nested-private-resolved-value"

    class UnsafePlugin(FakePlugin):
        def public_account_config(self, config: object) -> Mapping[str, object]:
            return {"public": OmegaConf.create([{"access": "${dbb_nested:}"}])}

    OmegaConf.register_new_resolver("dbb_nested", resolve, replace=True)
    try:
        response = enrolled_client(tmp_path, plugin=UnsafePlugin()).get(
            "/api/v1/plugins/echo/accounts/primary"
        )
        assert response.status_code == 500
        assert response.json()["error"]["code"] == "internal_error"
        assert calls == []
        assert b"nested-private-resolved-value" not in response.content
    finally:
        OmegaConf.clear_resolver("dbb_nested")


def test_native_http_protocol_exposes_health_info_and_progressive_discovery(
    tmp_path,
) -> None:
    client = enrolled_client(tmp_path)

    assert client.get("/_health_").json() == {"status": "ok"}

    info = client.get("/api/v1/info").json()
    assert info["name"] == "arbiter"
    assert info["deployment_scope"] == "unknown"
    assert set(info["source"]) == {"commit", "dirty", "build_time"}

    plugins = client.get("/api/v1/plugins").json()
    assert plugins == {
        "plugins": [
            {
                "id": "echo",
                "summary": "Echo text and create test artifacts.",
            }
        ]
    }

    plugin = client.get("/api/v1/plugins/echo").json()
    assert plugin == {
        "id": "echo",
        "summary": "Echo text and create test artifacts.",
    }

    accounts = client.get("/api/v1/plugins/echo/accounts").json()
    assert accounts == {
        "plugin": "echo",
        "accounts": [
            {
                "plugin": "echo",
                "account": "primary",
                "description": "Primary echo account.",
                "guidance": "Use for smoke tests.",
                "policy": "primary_policy",
            }
        ],
    }

    account = client.get("/api/v1/plugins/echo/accounts/primary").json()
    assert account["kind"] == "account"
    assert account["plugin"] == "echo"
    assert account["account"] == "primary"
    assert account["description"] == "Primary echo account."
    assert account["guidance"] == "Use for smoke tests."
    assert account["config"] == {}
    assert account["policy"] == {
        "kind": "policy",
        "plugin": "echo",
        "policy": "primary_policy",
        "rules": {},
    }

    policy = client.get("/api/v1/plugins/echo/policies/primary_policy").json()
    assert policy == account["policy"]

    operations = client.get("/api/v1/plugins/echo/operations").json()
    assert operations == {
        "plugin": "echo",
        "operations": [
            {
                "id": "echo:make_artifact",
                "summary": "Create a streamed text artifact.",
                "when_to_use": "Create a streamed text artifact.",
            },
            {
                "id": "echo:repeat",
                "summary": "Repeat text.",
                "when_to_use": "Repeat text.",
            },
        ],
    }

    details = client.get("/api/v1/operations/echo:repeat").json()
    assert details["id"] == "echo:repeat"
    assert details["plugin"] == "echo"
    assert details["input_schema"]["required"] == ["account", "text"]
    assert details["artifact_policy"] == {
        "inline_max_bytes": 5120,
        "max_artifact_bytes": 50 * 1024 * 1024,
        "max_artifact_storage_bytes": 1024 * 1024 * 1024,
        "max_artifact_count": 2000,
        "supports_uploads": False,
    }


@pytest.mark.parametrize("declared_length", [None, "0", "1", "1000000"])
def test_operation_body_limit_rejects_oversize_before_json_parsing_or_plugin(
    tmp_path, monkeypatch, declared_length
):
    calls = []

    class RecordingPlugin(FakePlugin):
        def invoke_operation(self, operation, arguments, context):
            calls.append(operation)
            return super().invoke_operation(operation, arguments, context)

    client = enrolled_client(
        tmp_path, plugin=RecordingPlugin(), max_request_body_bytes=64
    )
    parse_calls = []
    original_loads = json.loads

    def record_loads(*args, **kwargs):
        # The server also reads its own state, which has no such text.
        if "x" * 100 in str(args[0]):
            parse_calls.append(True)
        return original_loads(*args, **kwargs)

    monkeypatch.setattr(json, "loads", record_loads)
    headers = (
        []
        if declared_length is None
        else [(b"content-length", declared_length.encode())]
    )
    body = b'{"args":{"text":"' + b"x" * 100 + b'"}}'
    response = asyncio.run(
        _asgi_request(
            client._app,
            "POST",
            "/api/v1/operations/echo:repeat",
            body_chunks=[body[:32], body[32:]],
            extra_headers=headers,
        )
    )
    assert response.status_code == 413
    assert calls == []
    assert parse_calls == []
    assert response.json() == {
        "error": {
            "code": "validation_error",
            "message": "Operation request body exceeds the configured size limit.",
            "details": {"max_request_body_bytes": 64},
        }
    }


@pytest.mark.parametrize("delta,expected_status", [(-1, 413), (0, 200), (1, 200)])
def test_operation_body_limit_counts_encoded_bytes_and_accepts_boundary(
    tmp_path, delta, expected_status
):
    body = json.dumps(
        {"args": {"account": "primary", "text": "caf\u00e9"}}, ensure_ascii=False
    ).encode("utf-8")
    client = enrolled_client(tmp_path, max_request_body_bytes=len(body) + delta)
    response = asyncio.run(
        _asgi_request(
            client._app,
            "POST",
            "/api/v1/operations/echo:repeat",
            body_chunks=[body[:10], body[10:]],
        )
    )
    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.json()["result"]["text"] == "caf\u00e9"


def test_operation_body_limit_does_not_read_past_oversized_chunk(tmp_path):
    client = enrolled_client(tmp_path, max_request_body_bytes=64)
    reads = []
    response = asyncio.run(
        _asgi_request(
            client._app,
            "POST",
            "/api/v1/operations/echo:repeat",
            body_chunks=[b"x" * 65, b"must not be read"],
            on_receive=lambda: reads.append(True),
        )
    )
    assert response.status_code == 413
    assert len(reads) == 1


@pytest.mark.parametrize("declared_length", ["65", "9" * 5000])
def test_operation_body_limit_rejects_oversized_length_without_reading(
    tmp_path, declared_length
):
    client = enrolled_client(tmp_path, max_request_body_bytes=64)
    reads = []
    response = asyncio.run(
        _asgi_request(
            client._app,
            "POST",
            "/api/v1/operations/echo:repeat",
            body_chunks=[b"{}"],
            extra_headers=[(b"content-length", declared_length.encode())],
            on_receive=lambda: reads.append(True),
        )
    )
    assert response.status_code == 413
    assert reads == []


@pytest.mark.parametrize("declared_length", ["-1", "abc", "1.5", "\u0661", ""])
def test_operation_body_limit_rejects_invalid_content_length(tmp_path, declared_length):
    client = enrolled_client(tmp_path, max_request_body_bytes=64)
    response = asyncio.run(
        _asgi_request(
            client._app,
            "POST",
            "/api/v1/operations/echo:repeat",
            body_chunks=[b"{}"],
            extra_headers=[(b"content-length", declared_length.encode("utf-8"))],
        )
    )
    assert response.status_code == 400


def test_operation_body_limit_default_is_one_mib(tmp_path):
    client = enrolled_client(tmp_path)
    response = client.post(
        "/api/v1/operations/echo:repeat",
        json={"args": {"account": "primary", "text": "x" * (1024 * 1024)}},
    )
    assert response.status_code == 413
    assert response.json()["error"]["details"]["max_request_body_bytes"] == 1024 * 1024


@pytest.mark.parametrize("limit", [0, -1])
def test_server_rejects_unbounded_request_body_configuration(limit):
    cfg = AppConfig()
    cfg.arbiter.limits.max_request_body_bytes = limit
    with pytest.raises(
        ValueError, match="max_request_body_bytes must be a positive integer"
    ):
        build_server(OmegaConf.structured(cfg), service_plugins=[], prepare_tls=False)


def test_native_http_protocol_invokes_operations_and_returns_error_envelopes(
    tmp_path,
) -> None:
    client = enrolled_client(tmp_path)

    response = client.post(
        "/api/v1/operations/echo:repeat",
        json={"args": {"account": "primary", "text": "ha", "times": 3}},
    )
    assert response.status_code == 200
    assert response.json() == {
        "result": {"text": "hahaha"},
        "artifacts": [],
        "warnings": [],
    }

    # Without an account, nothing tells whether the operation exists.
    unnamed = client.post("/api/v1/operations/echo:repeat", json={"args": {}})
    assert unnamed.status_code == 404

    error = client.post(
        "/api/v1/operations/echo:repeat", json={"args": {"account": "primary"}}
    )
    assert error.status_code == 422
    assert error.json()["error"]["code"] == "validation_error"

    malformed_request = client.post("/api/v1/operations/echo:repeat", json=[])
    assert malformed_request.status_code == 400
    assert malformed_request.json()["error"]["code"] == "validation_error"

    missing = client.get("/api/v1/operations/echo:missing")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


@pytest.mark.parametrize(
    "code,status",
    [
        ("policy_denied", 403),
        ("upstream_auth_failed", 500),
        ("upstream_timeout", 504),
        ("partial_failure", 500),
        ("plugin_error", 500),
        ("rate_limited", 429),
    ],
)
def test_native_http_preserves_plugin_classification(
    tmp_path, monkeypatch, code, status
):
    error = OperationError(
        code,
        "Selected public explanation.",
        plugin="echo",
        domain_code="plugin_owned_reason",
        details={"steps": {"first": "succeeded", "second": "failed"}},
        transient="yes",
        replay="unknown",
    )

    def fail(*_args):
        raise error

    monkeypatch.setattr(FakePlugin, "invoke_operation", fail)
    response = enrolled_client(tmp_path).post(
        "/api/v1/operations/echo:repeat",
        json={"args": {"account": "primary", "text": "hello"}},
    )
    assert response.status_code == status
    assert response.json() == error.to_dict()


def test_native_http_sanitizes_dataclass_constructor_validation(
    tmp_path, monkeypatch, caplog
):
    secret = "submitted-credential-42a7"

    def describe_operations(*_args):
        return (
            OperationDescriptor(
                name="repeat",
                description="Validate submitted text.",
                input_schema=ConstructorValidatedInput,
            ),
        )

    monkeypatch.setattr(FakePlugin, "describe_operations", describe_operations)
    response = enrolled_client(tmp_path).post(
        "/api/v1/operations/echo:repeat",
        json={"args": {"account": "primary", "text": secret}},
    )
    assert response.status_code == 422
    assert response.json()["error"]["message"] == "Invalid operation arguments."
    assert secret not in response.content.decode()
    assert secret not in "\n".join(caplog.messages)

    catalog = OperationCatalog(
        [cast(ServicePlugin, FakePlugin())],
        ServicePluginContext(runtimes=RuntimeRegistry({})),
        max_account_preview_limit=8,
        max_operation_preview_limit=8,
    )
    with pytest.raises(OperationValidationError, match=secret):
        catalog.invoke_operation("echo:repeat", {"account": "primary", "text": secret})


@pytest.mark.parametrize(
    "arguments,fields",
    [
        (
            {"account": "primary", "text": "hello", "extra": "private-value-7c9e"},
            ["extra"],
        ),
        (
            {"account": "primary", "text": "hello", "times": "private-value-7c9e"},
            ["times"],
        ),
    ],
)
def test_native_http_validation_identifies_fields_without_values(
    tmp_path, arguments, fields
):
    response = enrolled_client(tmp_path).post(
        "/api/v1/operations/echo:repeat", json={"args": arguments}
    )
    assert response.status_code == 422
    assert response.json()["error"]["details"] == {"fields": fields}
    assert "private-value-7c9e" not in response.content.decode()


def test_native_http_renders_typed_error_surrogates_and_unicode(tmp_path, monkeypatch):
    surrogate = "\ud800"
    error = OperationError(
        "plugin_error",
        f"Public café {surrogate}",
        plugin=f"echo-{surrogate}",
        domain_code=f"remote-{surrogate}",
        details={"summary": f"Details café {surrogate}"},
        transient="no",
        replay="safe",
    )

    def fail(*_args):
        raise error

    monkeypatch.setattr(FakePlugin, "invoke_operation", fail)
    response = enrolled_client(tmp_path).post(
        "/api/v1/operations/echo:repeat",
        json={"args": {"account": "primary", "text": "hello"}},
    )

    assert response.status_code == 500
    assert response.json() == error.to_dict()
    assert b"\\ud800" in response.content
    assert b"caf\\u00e9" in response.content


@pytest.mark.parametrize(
    "exception_type", [ValueError, KeyError, RuntimeError, OSError]
)
def test_unexpected_plugin_errors_do_not_escape_to_response_or_logs(
    tmp_path, monkeypatch, caplog, exception_type
):
    exception_secret = "native-operation-secret-7f9a"
    local_only_sentinel = "native-operation-local-91bd"

    def fail(*_args):
        private_local = local_only_sentinel
        raise exception_type(exception_secret)  # source-only-marker-2c4e

    monkeypatch.setattr(FakePlugin, "invoke_operation", fail)
    caplog.set_level(logging.ERROR, logger="arbiter_server.services")

    response = enrolled_client(tmp_path).post(
        "/api/v1/operations/echo:repeat",
        json={"args": {"account": "primary", "text": "hello"}},
    )

    assert response.status_code == 500
    assert response.json() == {
        "error": {
            "code": "internal_error",
            "message": "Internal Arbiter server error.",
            "plugin": "echo",
            "retry": {"transient": "unknown", "replay": "unknown"},
        }
    }
    log_text = "\n".join(caplog.messages)
    assert exception_type.__name__ in log_text
    assert "fail" in log_text
    assert exception_secret not in log_text
    assert local_only_sentinel not in log_text
    assert "source-only-marker-2c4e" not in log_text


@pytest.mark.parametrize(
    "limit,content,status",
    [
        (3, "abcd", 403),
        (4, "abcd", 200),
        (3, "\u00e9\u00e9", 403),
        (4, "\u00e9\u00e9", 200),
    ],
)
def test_core_artifact_limit_is_enforced_and_published(
    tmp_path, limit, content, status
):
    client = enrolled_client(tmp_path, max_artifact_bytes=limit)
    details = client.get("/api/v1/operations/echo:make_artifact").json()
    assert details["artifact_policy"]["max_artifact_bytes"] == limit
    response = client.post(
        "/api/v1/operations/echo:make_artifact",
        json={"args": {"account": "primary", "content": content}},
    )
    assert response.status_code == status
    if status == 403:
        assert response.json() == {
            "error": {
                "code": "policy_denied",
                "message": "Artifact exceeds the configured size limit.",
                "details": {"max_artifact_bytes": limit},
                "retry": {"transient": "no", "replay": "unknown"},
            }
        }
        assert list(tmp_path.glob("*/artifacts/*/payload")) == []
    else:
        artifact = response.json()["artifacts"][0]
        assert client.get(artifact["content_url"]).content == content.encode("utf-8")


def test_request_body_limit_does_not_limit_artifact_download_bytes(tmp_path):
    class ProducingPlugin(FakePlugin):
        def invoke_operation(self, operation, arguments, context):
            runtime = context.runtimes.require("echo", FakeRuntime)
            assert runtime.artifact_store is not None
            artifact = runtime.artifact_store.create(
                content=b"x" * 1024,
                filename="result.txt",
                content_type="text/plain",
                source={},
            )
            return {"artifact": artifact.to_dict()}

    client = enrolled_client(
        tmp_path,
        plugin=ProducingPlugin(),
        max_request_body_bytes=64,
        max_artifact_bytes=1024,
    )
    response = client.post(
        "/api/v1/operations/echo:make_artifact",
        json={"args": {"account": "primary", "content": "seed"}},
    )
    assert response.status_code == 200
    content_url = response.json()["artifacts"][0]["content_url"]
    assert client.get(content_url).content == b"x" * 1024


@pytest.mark.parametrize("content", ["x" * 2048, "x"])
def test_artifact_that_exceeds_empty_store_capacity_is_nontransient(tmp_path, content):
    client = enrolled_client(tmp_path, max_artifact_storage_bytes=256)
    response = client.post(
        "/api/v1/operations/echo:make_artifact",
        json={"args": {"account": "primary", "content": content}},
    )
    assert response.status_code == 403
    assert response.json() == {
        "error": {
            "code": "policy_denied",
            "message": "Artifact exceeds the configured storage limit.",
            "details": {"max_artifact_storage_bytes": 256},
            "retry": {"transient": "no", "replay": "unknown"},
        }
    }
    assert list(tmp_path.glob("*/artifacts/*")) == []


def test_artifact_count_is_published_and_full_store_remains_downloadable(tmp_path):
    client = enrolled_client(tmp_path, max_artifact_count=1)
    details = client.get("/api/v1/operations/echo:make_artifact").json()
    assert details["artifact_policy"]["max_artifact_count"] == 1
    first = client.post(
        "/api/v1/operations/echo:make_artifact",
        json={"args": {"account": "primary", "content": "first"}},
    )
    assert first.status_code == 200
    content_url = first.json()["artifacts"][0]["content_url"]
    assert client.get(content_url).content == b"first"
    # Downloading consumes the token, but retained files still occupy a slot.
    second = client.post(
        "/api/v1/operations/echo:make_artifact",
        json={"args": {"account": "primary", "content": "second"}},
    )
    assert second.status_code == 503
    assert second.json() == {
        "error": {
            "code": "resource_exhausted",
            "message": "Artifact storage exhausted; try again later.",
            "details": {
                "max_artifact_storage_bytes": 1024 * 1024 * 1024,
                "max_artifact_count": 1,
            },
            "retry": {"transient": "yes", "replay": "unknown"},
        }
    }
    assert len(list(tmp_path.glob("*/artifacts/*/metadata.json"))) == 1


@pytest.mark.parametrize("limit", [0, -1])
def test_server_rejects_unbounded_artifact_count(limit):
    cfg = AppConfig()
    cfg.arbiter.limits.max_artifact_count = limit
    with pytest.raises(
        ValueError, match="max_artifact_count must be a positive integer"
    ):
        build_server(OmegaConf.structured(cfg), service_plugins=[], prepare_tls=False)


def test_total_artifact_quota_is_published_and_returns_retryable_error(tmp_path):
    cap = 13000
    client = enrolled_client(tmp_path, max_artifact_storage_bytes=cap)
    details = client.get("/api/v1/operations/echo:make_artifact").json()
    assert details["artifact_policy"]["max_artifact_storage_bytes"] == cap
    first = client.post(
        "/api/v1/operations/echo:make_artifact",
        json={"args": {"account": "primary", "content": "x" * 10000}},
    )
    assert first.status_code == 200
    second = client.post(
        "/api/v1/operations/echo:make_artifact",
        json={"args": {"account": "primary", "content": "y" * 10000}},
    )
    assert second.status_code == 503
    assert second.json() == {
        "error": {
            "code": "resource_exhausted",
            "message": "Artifact storage exhausted; try again later.",
            "details": {"max_artifact_storage_bytes": cap},
            "retry": {"transient": "yes", "replay": "unknown"},
        }
    }
    # Rejection does not consume or damage the previously stored artifact.
    content_url = first.json()["artifacts"][0]["content_url"]
    assert client.get(content_url).content == b"x" * 10000
    assert len(list(tmp_path.glob("*/artifacts/*/payload"))) == 1


@pytest.mark.parametrize("limit", [0, -1])
def test_server_rejects_unbounded_total_artifact_quota(limit):
    cfg = AppConfig()
    cfg.arbiter.limits.max_artifact_storage_bytes = limit
    with pytest.raises(
        ValueError, match="max_artifact_storage_bytes must be a positive integer"
    ):
        build_server(OmegaConf.structured(cfg), service_plugins=[], prepare_tls=False)


@pytest.mark.parametrize("limit", [0, -1])
def test_server_rejects_unbounded_artifact_configuration(limit):
    cfg = AppConfig()
    cfg.arbiter.limits.max_artifact_bytes = limit
    with pytest.raises(
        ValueError, match="max_artifact_bytes must be a positive integer"
    ):
        build_server(OmegaConf.structured(cfg), service_plugins=[], prepare_tls=False)


def test_artifact_url_returns_the_file(
    tmp_path,
) -> None:
    client = enrolled_client(tmp_path)

    operation = client.post(
        "/api/v1/operations/echo:make_artifact",
        json={"args": {"account": "primary", "content": "hello artifact"}},
    ).json()
    artifact_url = operation["result"]["artifact"]["url"]
    parsed = urlparse(artifact_url)
    assert operation["artifacts"] == [
        {
            "id": operation["result"]["artifact"]["id"],
            "name": "message.txt",
            "mime_type": "text/plain",
            "size": len("hello artifact"),
            "sha256": operation["result"]["artifact"]["sha256"],
            "content_url": (
                f"/api/v1/artifacts/{operation['result']['artifact']['id']}"
                f"?{parsed.query}"
            ),
            "inline": {
                "encoding": "utf-8",
                "data": "hello artifact",
            },
        }
    ]

    content = client.get(f"{parsed.path}?{parsed.query}")
    assert content.status_code == 200
    assert content.content == b"hello artifact"
    assert content.headers["content-type"].startswith("text/plain")
    assert (
        content.headers["x-arbiter-artifact-sha256"]
        == operation["result"]["artifact"]["sha256"]
    )
    assert client.get(operation["artifacts"][0]["content_url"]).status_code == 410


@pytest.mark.parametrize(
    "content_type", ["text/plain", "message/rfc822", "application/octet-stream"]
)
def test_generic_delivery_keeps_small_artifacts_out_of_operation_results(
    tmp_path, content_type
):
    class DeliveringPlugin(FakePlugin):
        def invoke_operation(self, operation, arguments, context):
            runtime = context.runtimes.require("echo", FakeRuntime)
            assert runtime.artifact_store is not None
            return runtime.artifact_store.deliver(
                content=b"private original bytes",
                filename="result.bin",
                content_type=content_type,
                source={"operation": "echo:make_artifact"},
            )

    client = enrolled_client(tmp_path, plugin=DeliveringPlugin())
    response = client.post(
        "/api/v1/operations/echo:make_artifact",
        json={"args": {"account": "primary", "content": "seed"}},
    )
    assert response.status_code == 200
    operation = response.json()
    artifact = operation["artifacts"][0]
    assert "inline" not in artifact
    assert "private original bytes" not in response.content.decode()
    assert (
        operation["result"]["artifact"]["handling"][
            "save_requires_explicit_user_request"
        ]
        is True
    )
    content = client.get(artifact["content_url"])
    assert content.status_code == 200
    assert content.content == b"private original bytes"
    assert content.headers["x-arbiter-artifact-sha256"] == artifact["sha256"]


@pytest.mark.parametrize("cap_delta", [0, -1], ids=["exact-cap", "below-usage"])
def test_native_http_protocol_keeps_legacy_artifact_access_at_lowered_quota(
    tmp_path, cap_delta
) -> None:
    client = enrolled_client(tmp_path)
    operation = client.post(
        "/api/v1/operations/echo:make_artifact",
        json={"args": {"account": "primary", "content": "legacy artifact"}},
    ).json()
    artifact_url = operation["result"]["artifact"]["url"]
    parsed = urlparse(artifact_url)
    metadata_path = next(tmp_path.glob("*/artifacts/*/metadata.json"))
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["last_accessed_at"] = None
    metadata["last_accessed_at_iso"] = None
    metadata["access_count"] = 0
    metadata_path.write_text(json.dumps(metadata, sort_keys=True), encoding="utf-8")
    retained_before = sum(
        path.stat().st_size for path in tmp_path.glob("*/artifacts/*/*")
    )
    cap = retained_before + cap_delta
    capped = enrolled_client(tmp_path, max_artifact_storage_bytes=cap)

    for _ in range(3):
        head = capped.head(f"{parsed.path}?{parsed.query}")
        assert head.status_code == 200
        retained_after_access = sum(
            path.stat().st_size for path in tmp_path.glob("*/artifacts/*/*")
        )
        assert retained_after_access <= retained_before

    rejected = capped.post(
        "/api/v1/operations/echo:make_artifact",
        json={"args": {"account": "primary", "content": "new artifact"}},
    )
    # The cap is below a new artifact's reserved metadata allocation.
    assert rejected.status_code == 403
    assert rejected.json()["error"]["code"] == "policy_denied"
    assert rejected.json()["error"]["retry"]["transient"] == "no"

    content = capped.get(f"{parsed.path}?{parsed.query}")
    assert content.status_code == 200
    assert content.content == b"legacy artifact"
    consumed = capped.get(f"{parsed.path}?{parsed.query}")
    assert consumed.status_code == 410
    assert consumed.json()["error"]["code"] == "artifact_consumed"


def test_native_http_protocol_escapes_artifact_content_disposition_filename(
    tmp_path,
) -> None:
    client = enrolled_client(tmp_path)
    filename = 'weird "name"\\ \r\nsnowman ☃.txt'

    operation = client.post(
        "/api/v1/operations/echo:make_artifact",
        json={
            "args": {
                "account": "primary",
                "content": "hello artifact",
                "filename": filename,
            }
        },
    ).json()
    content = client.get(operation["artifacts"][0]["content_url"])

    assert content.status_code == 200
    content_disposition = content.headers["content-disposition"]
    assert "\r" not in content_disposition
    assert "\n" not in content_disposition
    assert 'filename="weird \\"name\\"\\\\ __snowman _.txt"' in (content_disposition)
    assert f"filename*=UTF-8''{quote(filename, safe='')}" in content_disposition


class PrivateStream:
    """The two ends of a verified private stream, in memory."""

    def __init__(self, *parts, hang=False):
        self.parts, self.hang = list(parts), hang
        self.sent, self.reads, self.closed = bytearray(), 0, False
        self.holds, self.carrier, self.lease = 0, self, self
        self.discard_input, self.token = False, cast(Any, None)
        self.remaining_seconds, self.deadlines = 7.0, []

    def set_deadline(self, seconds):
        self.deadlines.append(seconds)

    def hold(self):
        self.holds += 1

        def release():
            self.holds -= 1

        return release

    async def read(self):
        self.reads += 1
        if self.parts:
            return self.parts.pop(0)
        if self.hang:
            await asyncio.Event().wait()
        return b""

    async def write(self, data):
        assert not self.closed
        self.sent += data

    async def close(self):
        self.closed = True

    def abort(self):
        """A real carrier also cancels its task."""


class Sink:
    """An isolated application. It cannot reach a plugin."""

    def __init__(self, read=True):
        self.read, self.scopes, self.bodies = read, [], []

    async def __call__(self, scope, receive, send):
        self.scopes.append(scope)

        def step(bridge):
            body = b""
            while self.read:
                message = bridge.call(receive())
                body += message["body"]
                if not message["more_body"]:
                    self.bodies.append(body)
                    break
            return threading.get_ident()

        first = await scope["arbiter.work"].run(step)
        second = await scope["arbiter.work"].run(lambda _: threading.get_ident())
        assert first == second != threading.get_ident()
        headers = [(b"content-length", b"4"), (b"connection", b"keep-alive")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"done"})
        assert (await receive())["type"] == "http.disconnect"


def serve_private(stream, sink, *, workers=1, max_body=64, max_headers=1024):
    async def exercise():
        work = HTTPWork(BlockingOperationPool(workers))
        try:
            await asyncio.wait_for(
                serve_request(
                    _PrivateRequest(cast(Any, stream), max_headers, max_body),
                    sink,
                    work,
                ),
                5,
            )
        finally:
            work.close()
        assert not stream.holds

    asyncio.run(exercise())


PRIVATE_HEAD = b"POST /api/v1/x%20y?q=1 HTTP/1.1\r\nHost: a\r\n"
PRIVATE_FAILURES: Any = (ValueError, RemoteProtocolError)
PRIVATE_CHUNKED = PRIVATE_HEAD + b"Transfer-Encoding: chunked\r\n\r\n"


@pytest.mark.parametrize("piece", [1, 7, 10_000])
@pytest.mark.parametrize(
    "request_bytes, body",
    [
        (b"GET /api/v1/x%20y?q=1 HTTP/1.1\r\nHost: a\r\n\r\n", b""),
        (PRIVATE_HEAD + b"Content-Length: 0\r\n\r\n", b""),
        (PRIVATE_HEAD + b"Content-Length: 5\r\n\r\nhello", b"hello"),
        (PRIVATE_HEAD + b"Content-Length: 64\r\n\r\n" + b"x" * 64, b"x" * 64),
        (PRIVATE_CHUNKED + b"2\r\nhe\r\n3;a=b\r\nllo\r\n0\r\n\r\n", b"hello"),
    ],
    ids=["get", "empty", "length", "largest", "chunked"],
)
def test_private_request_reaches_the_application_once(request_bytes, body, piece):
    parts = [
        request_bytes[at : at + piece] for at in range(0, len(request_bytes), piece)
    ]
    stream, sink = PrivateStream(*parts), Sink()
    serve_private(stream, sink)
    assert sink.bodies == [body] and len(sink.scopes) == 1
    scope = sink.scopes[0]
    assert scope["path"] == "/api/v1/x y" and scope["query_string"] == b"q=1"
    assert not any(key.startswith("arbiter.") for key in scope if key != "arbiter.work")
    head, _, reply = bytes(stream.sent).partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200 ") and reply == b"done"
    assert head.lower().count(b"connection:") == 1 and b"connection: close" in head
    assert stream.closed and not stream.discard_input
    # No limit from the end of the request, one for each write, none between
    # them, and the same one until a slow client has taken the end.
    assert stream.deadlines == [None, 300, None, 300, None, None, 300]


@pytest.mark.parametrize(
    "request_bytes",
    [
        b"",
        b"GET / HTTP/1.1\r\nHost: a\r\n",
        b"\x16\x03\x01\r\n\r\n",
        b"GET / HTTP/1.0\r\n\r\n",
        b"GET / HTTP/1.1\r\n\r\n",
        b"GET https://a/ HTTP/1.1\r\nHost: a\r\n\r\n",
        b"OPTIONS * HTTP/1.1\r\nHost: a\r\n\r\n",
        b"CONNECT a:1 HTTP/1.1\r\nHost: a\r\n\r\n",
        b"GET / HTTP/1.1\r\nHost: a\r\nConnection: Upgrade\r\nUpgrade: x\r\n\r\n",
        PRIVATE_HEAD + b"Content-Length: 65\r\n\r\n",
        PRIVATE_HEAD + b"Content-Length: 1\r\nContent-Length: 2\r\n\r\nab",
        PRIVATE_HEAD + b"Content-Length: -1\r\n\r\n",
        PRIVATE_HEAD + b"Transfer-Encoding: gzip, chunked\r\n\r\n0\r\n\r\n",
        PRIVATE_HEAD
        + b"Content-Length: 5\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
        PRIVATE_HEAD + b"X: " + b"x" * 1024 + b"\r\n\r\n",
    ],
)
def test_private_request_header_is_refused_before_any_work(request_bytes):
    for parts in ([request_bytes], [bytes([byte]) for byte in request_bytes]):
        stream, sink = PrivateStream(*parts), Sink()
        with pytest.raises(PRIVATE_FAILURES):
            serve_private(stream, sink)
        assert not sink.scopes and not stream.sent and not stream.closed


@pytest.mark.parametrize(
    "request_bytes",
    [
        PRIVATE_HEAD + b"Content-Length: 5\r\n\r\nhelloGET / HTTP/1.1\r\n",
        PRIVATE_CHUNKED + b"41\r\n" + b"x" * 65 + b"\r\n0\r\n\r\n",
        PRIVATE_CHUNKED + b"zz\r\n",
        PRIVATE_CHUNKED + b"1\r\na\r\n0\r\nX-Route: b\r\n\r\n",
    ],
    ids=["second", "oversize", "bad-chunk", "trailer"],
)
@pytest.mark.parametrize("swallow", [False, True])
def test_private_request_with_a_broken_body_gets_no_reply(request_bytes, swallow):
    failures = []

    async def app(scope, receive, send):
        try:
            while (await receive())["more_body"]:
                pass
        except Exception as error:
            failures.append(error)
            if not swallow:
                raise
        # An application that answers anyway must not be heard.
        with pytest.raises(ValueError, match="failed"):
            await send({"type": "http.response.start", "status": 200, "headers": []})

    stream = PrivateStream(request_bytes)
    with pytest.raises(PRIVATE_FAILURES):
        serve_private(stream, app)
    assert failures and not stream.sent and not stream.closed


@pytest.mark.parametrize("end", ["tls-close", "lost"])
def test_private_client_that_hangs_up_is_a_disconnect(end):
    seen = []

    async def app(scope, receive, send):
        for _ in range(3):
            seen.append(await receive())
        # What the operation route does after a disconnect.
        await send({"type": "http.response.start", "status": 400, "headers": []})
        await send({"type": "http.response.body", "body": b"nobody hears this"})

    class Lost(PrivateStream):
        async def read(self):
            if end == "lost" and not self.parts:
                self.closed = True
                raise ValueError("Pairing carrier is closed")
            return await super().read()

    stream = Lost(PRIVATE_HEAD + b"Content-Length: 5\r\n\r\nhell")
    with pytest.raises(ValueError, match="no complete reply"):
        serve_private(stream, app)
    assert seen[0]["body"] == b"hell"
    assert seen[1:] == [{"type": "http.disconnect"}] * 2 and not stream.sent


def test_private_receive_waits_for_the_end_of_a_started_reply():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        listening = asyncio.create_task(receive())
        await asyncio.sleep(0)
        await send({"type": "http.response.body", "body": b"early"})
        assert await listening == {"type": "http.disconnect"}

    stream = PrivateStream(PRIVATE_HEAD + b"Content-Length: 5\r\n\r\n")
    serve_private(stream, app)
    assert b"early" in stream.sent and stream.reads == 1 and stream.discard_input


def test_private_continue_is_only_for_a_body():
    stream = PrivateStream(PRIVATE_HEAD + b"Expect: 100-continue\r\n\r\n")
    serve_private(stream, Sink())
    assert stream.sent.startswith(b"HTTP/1.1 200 ")


def test_admission_cancelled_before_it_starts_still_ends_once():
    async def exercise():
        pool, ended = BlockingOperationPool(1), []
        work = HTTPWork(pool)

        async def request():
            async with work.admit(on_finished=lambda: ended.append(True)):
                raise AssertionError("not reached")

        before = asyncio.all_tasks()
        task = asyncio.create_task(request())
        await asyncio.sleep(0)
        # As at a forced shutdown: every task is cancelled at once.
        for other in asyncio.all_tasks() - before:
            other.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ended == [True] and await pool.run(lambda: "free") == "free"
        work.close()

    asyncio.run(asyncio.wait_for(exercise(), 5))


@pytest.mark.parametrize("mode", ["early-reply", "shutdown"])
def test_private_request_on_a_real_carrier(mode):
    """The discard phase and a shutdown, without a Go client."""
    # These modules import this one.
    from server.tests.unit.test_native_stream import Peer, _accept, _finish, _stream

    async def exercise():
        pool = BlockingOperationPool(1)
        work, entered, release = HTTPWork(pool), asyncio.Event(), threading.Event()
        loop: Any = asyncio.get_running_loop()

        async def app(scope, receive, send):
            def step(bridge):
                loop.call_soon_threadsafe(entered.set)
                if mode == "shutdown":
                    release.wait(5)

            await scope["arbiter.work"].run(step)
            await send({"type": "http.response.start", "status": 404, "headers": []})
            await send({"type": "http.response.body", "body": b"n" * 1000})

        async def handler(carrier):
            stream = await _accept(carrier)
            await serve_request(_PrivateRequest(stream, 1024, 1 << 20), app, work)

        owner, carrier, transport, client = _stream(handler)
        instance = []
        owner.handoff_instance(lambda: instance.append("released"))
        peer = Peer(carrier, transport, client)
        with suppress(SSL.WantReadError):
            peer.tls.do_handshake()
        peer.flush()

        def connected():
            try:
                peer.tls.do_handshake()
            except SSL.WantReadError:
                return False
            return True

        await peer.until(connected)
        peer.tls.send(PRIVATE_HEAD + b"Content-Length: 900000\r\n\r\n" + b"x" * 9000)
        peer.flush()
        if mode == "early-reply":
            await peer.until(lambda: peer.closed)
            assert peer.ended and peer.data.count(b"n") >= 1000
            while not carrier.discarding:
                await asyncio.sleep(0)
            for junk in (b"x" * 200_000, b"\x89\x80aaaa" * 100, b"\xff" * 50):
                carrier.data_received(junk)
            assert not transport.output and not carrier.staged and not carrier.held
            assert not carrier.closed and owner._leases
            carrier.eof_received()
        else:
            await asyncio.wait_for(entered.wait(), 5)
            transport.output.clear()  # What TLS itself sent after its handshake.
            carrier.shutdown()
            work.close()
            owner.close()
            task = cast(Any, carrier.task)
            await asyncio.gather(task, return_exceptions=True)
            # The worker cannot be stopped. It keeps its slot, the lease and the
            # instance until it ends, although the server is already closed.
            assert carrier.closed and pool._pending and not transport.output
            assert len(owner._leases) == 1 and not instance
            release.set()
        await _finish(owner, carrier)
        while pool._pending:
            await asyncio.sleep(0.001)
        assert instance == ["released"]
        work.close()

    asyncio.run(asyncio.wait_for(exercise(), 15))


def test_private_body_in_tiny_chunks_is_few_messages():
    size, messages = 20_000, []

    async def app(scope, receive, send):
        while True:
            message = await receive()
            messages.append(len(message["body"]))
            if not message["more_body"]:
                break
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body"})

    wire = PRIVATE_CHUNKED + b"1\r\nx\r\n" * size + b"0\r\n\r\n"
    parts = [wire[at : at + 16384] for at in range(0, len(wire), 16384)]
    serve_private(PrivateStream(*parts), app, max_body=size)
    assert sum(messages) == size and len(messages) <= len(parts)


def test_private_receive_ends_when_a_started_reply_fails():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        stream.closed = True  # The next write fails.
        with pytest.raises(AssertionError):
            await send({"type": "http.response.body", "body": b"x"})
        assert await receive() == {"type": "http.disconnect"}

    stream = PrivateStream(b"GET / HTTP/1.1\r\nHost: a\r\n\r\n")
    with pytest.raises(ValueError, match="no complete reply"):
        serve_private(stream, app)


@pytest.mark.parametrize(
    "mode", ["silent", "drip", "late-end", "stalled-reader", "slow-end"]
)
def test_private_deadlines_on_a_real_carrier(mode, monkeypatch):
    """Both clocks end a slow request, and a reply that nobody reads."""
    # These modules import this one.
    from server.tests.unit.test_native_stream import Peer, _accept, _finish, _stream

    monkeypatch.setattr(native_http, "IDLE_TIMEOUT", 5 if mode == "slow-end" else 0.5)
    monkeypatch.setattr(native_http, "EXCHANGE_TIMEOUT", 0.1)

    async def exercise():
        work, calls = HTTPWork(BlockingOperationPool(1)), []

        async def app(scope, receive, send):
            while (message := await receive())["type"] == "http.request":
                if not message["more_body"]:
                    break
            else:
                return
            calls.append("dispatched")
            # Longer than both limits, and neither applies to running work.
            await asyncio.sleep(1.2)
            calls.append("worked")
            await send({"type": "http.response.start", "status": 200, "headers": []})
            size = 1000 if mode == "slow-end" else 4_000_000
            await send({"type": "http.response.body", "body": b"y" * size})
            calls.append("replied")

        async def handler(carrier):
            stream = await _accept(carrier)
            await serve_request(_PrivateRequest(stream, 1024, 1 << 20), app, work)

        owner, carrier, transport, client = _stream(
            # Only the first three modes wait for this one.
            handler,
            request_receive_timeout=(
                8 if mode in {"stalled-reader", "slow-end"} else 0.8
            ),
        )
        peer = Peer(carrier, transport, client)
        with suppress(SSL.WantReadError):
            peer.tls.do_handshake()
        peer.flush()

        def connected():
            try:
                peer.tls.do_handshake()
            except SSL.WantReadError:
                return False
            return True

        await peer.until(connected)
        started = time.monotonic()
        peer.tls.send(PRIVATE_HEAD + b"Content-Length: 100\r\n\r\n")
        peer.flush()
        if mode == "slow-end":
            peer.tls.send(b"x" * 100)
            await peer.until(lambda: peer.closed)
            # Everything is written, but a slow client can still be taking it.
            await asyncio.sleep(0.5)
            assert calls[-1] == "replied" and not carrier.closed
            await _finish(owner, carrier)
            work.close()
            return
        if mode == "stalled-reader":
            peer.tls.send(b"x" * 100)
            peer.flush()
            while calls != ["dispatched", "worked"]:
                assert not carrier.closed and time.monotonic() - started < 8
                await asyncio.sleep(0.01)
            carrier.pause_writing()  # The client takes nothing more.
        elif mode == "late-end":
            await asyncio.sleep(0.1)
            # The last byte arrives, but only after the lease clock has ended.
            cast(Any, carrier.lease).deadline = 0.0
            peer.tls.send(b"x" * 100)
            peer.flush()
        while not carrier.closed:
            assert time.monotonic() - started < 8
            if mode == "drip" and not carrier.closed:
                peer.tls.send(b"x")
                peer.flush()
            await asyncio.sleep(0.02)
        elapsed = time.monotonic() - started
        assert "replied" not in calls
        if mode == "stalled-reader":
            assert calls == ["dispatched", "worked"] and elapsed >= 1.7
        else:
            assert calls == [] and (mode == "late-end" or elapsed >= 0.7)
        await _finish(owner, carrier)
        work.close()

    asyncio.run(asyncio.wait_for(exercise(), 20))


def test_a_passed_deadline_cannot_be_extended():
    # These modules import this one.
    from server.tests.unit.test_native_stream import _finish, _idle, _stream

    async def exercise():
        owner, real, _transport, _client = _stream(_idle, request_receive_timeout=9)
        carrier = cast(Any, real)
        lease = carrier.lease
        carrier.begin_stream()
        assert 8 < lease.remaining_seconds <= 9
        carrier.set_deadline(None)
        assert lease.remaining_seconds == math.inf and carrier.timer.cancelled()
        carrier.set_deadline(5)
        assert 4 < lease.remaining_seconds <= 5 and not carrier.timer.cancelled()
        lease.deadline = 0.0  # It has passed. The timer has not fired yet.
        for seconds in (None, 60):
            with pytest.raises(ValueError):
                carrier.set_deadline(seconds)
        await _finish(owner, carrier)

    asyncio.run(asyncio.wait_for(exercise(), 10))


def test_held_work_counts_once():
    from arbiter_server.enrollment import EnrollmentRequests
    from arbiter_server.limits import NativeTransportLimitsConfig
    from arbiter_server.pairing import PairingResponder

    owner = PairingResponder(EnrollmentRequests(), NativeTransportLimitsConfig())
    lease = owner.reserve()
    first, second = lease.hold(), lease.hold()
    lease.close()
    first()
    first()
    assert owner._leases == {lease}
    second()
    assert not owner._leases
    owner.close()


def test_private_connection_serves_no_second_request():
    one = b"GET / HTTP/1.1\r\nHost: a\r\n\r\n"
    # Sent together it is a broken request. Sent later nobody reads it.
    together, later, sink = PrivateStream(one + one), PrivateStream(one, one), Sink()
    with pytest.raises(PRIVATE_FAILURES):
        serve_private(together, sink)
    assert not sink.scopes
    serve_private(later, sink)
    assert len(sink.scopes) == 1 and later.parts == [one]


def test_private_header_limit_is_exact():
    for extra in (0, 1):
        head = b"GET / HTTP/1.1\r\nHost: a\r\nX: "
        head += b"x" * (1024 - len(head) - 4 + extra) + b"\r\n\r\n"
        sink = Sink()
        if extra:
            with pytest.raises(PRIVATE_FAILURES):
                serve_private(PrivateStream(head), sink)
        else:
            serve_private(PrivateStream(head), sink)
        assert len(sink.scopes) == 1 - extra


def test_private_continue_waits_for_the_application_to_read():
    seen = []

    async def app(scope, receive, send):
        seen.append(bytes(stream.sent))
        message = await receive()
        seen.append(bytes(stream.sent))
        assert message["body"] == b"hello" and not message["more_body"]
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body"})

    stream = PrivateStream(
        PRIVATE_HEAD + b"Expect: 100-continue\r\nContent-Length: 5\r\n\r\n", b"hello"
    )
    serve_private(stream, app)
    assert seen[0] == b"" and seen[1].startswith(b"HTTP/1.1 100 ")


def test_private_request_without_a_free_worker_gets_nothing():
    async def exercise():
        pool = BlockingOperationPool(1)
        work, release = HTTPWork(pool), threading.Event()
        busy = asyncio.create_task(pool.run(release.wait))
        await asyncio.sleep(0)
        sink = Sink()
        stream = PrivateStream(
            PRIVATE_HEAD + b"Expect: 100-continue\r\nContent-Length: 5\r\n\r\n",
            b"hello",
        )
        try:
            with pytest.raises(OperationError, match="capacity is full"):
                await serve_request(
                    _PrivateRequest(cast(Any, stream), 1024, 64), sink, work
                )
            assert stream.reads == 1 and not stream.sent and not stream.closed
            assert not sink.scopes and not stream.holds
        finally:
            release.set()
            await busy
            work.close()

    asyncio.run(asyncio.wait_for(exercise(), 5))


@pytest.mark.parametrize("unread", [False, True])
def test_private_early_reply_marks_unread_input(unread):
    length = b"5" if unread else b"0"
    stream = PrivateStream(PRIVATE_HEAD + b"Content-Length: " + length + b"\r\n\r\n")
    serve_private(stream, Sink(read=False))
    assert stream.closed and stream.discard_input is unread and stream.reads == 1
    # A client cannot leave the receipt deadline by provoking an early reply.
    assert stream.deadlines == (
        [7] if unread else [None, 300, None, 300, None, None, 300]
    )


@pytest.mark.parametrize("blocked", ["receive", "operation"])
def test_cancelled_private_request_keeps_its_worker_until_it_ends(blocked):
    async def exercise():
        pool = BlockingOperationPool(1)
        work, entered, release = HTTPWork(pool), asyncio.Event(), threading.Event()
        loop: Any = asyncio.get_running_loop()

        async def app(scope, receive, send):
            def step(bridge):
                loop.call_soon_threadsafe(entered.set)
                if blocked == "receive":
                    bridge.call(receive())
                else:
                    release.wait()

            await scope["arbiter.work"].run(step)

        stream = PrivateStream(PRIVATE_HEAD + b"Content-Length: 5\r\n\r\n", hang=True)
        task = asyncio.create_task(
            serve_request(_PrivateRequest(cast(Any, stream), 1024, 64), app, work)
        )
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        if blocked == "operation":
            assert stream.holds == 1
            with pytest.raises(OperationError, match="capacity is full"):
                await pool.run(lambda: None)
            release.set()
        while stream.holds:
            await asyncio.sleep(0.001)
        while pool._pending:
            await asyncio.sleep(0.001)
        assert await pool.run(lambda: "free") == "free" and not stream.sent
        work.close()

    asyncio.run(asyncio.wait_for(exercise(), 5))


def test_private_request_without_a_complete_reply_fails():
    async def silent(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})

    stream = PrivateStream(b"GET / HTTP/1.1\r\nHost: a\r\n\r\n")
    with pytest.raises(ValueError, match="no complete reply"):
        serve_private(stream, silent)
    assert not stream.closed


def test_private_head_reply_has_no_body():
    stream = PrivateStream(b"HEAD / HTTP/1.1\r\nHost: a\r\n\r\n")
    serve_private(stream, Sink())
    assert stream.sent.endswith(b"\r\n\r\n") and b"done" not in stream.sent


def test_production_serves_no_private_requests(tmp_path):
    protocol = cast(Any, enrolled_client(tmp_path)._app).state.native_websocket_protocol

    async def exercise():
        state = SimpleNamespace(connections=set(), tasks=set())
        carrier = protocol(None, state, {})
        assert carrier.continue_control is not None and carrier.continue_stream is None
        assert carrier.limits.request_receive_timeout == 30
        # One carrier can lower its own limits. Others keep the configured ones.
        carrier.limits.max_handshake_bytes = 1
        assert protocol(None, state, {}).limits.max_handshake_bytes == 256 * 1024

    asyncio.run(exercise())


class ForgingPlugin(FakePlugin):
    """It returns what it is told to, for example a descriptor that it made up."""

    result: object = None

    def invoke_operation(self, operation, arguments, context):
        return self.result


def stored(root):
    """Every file of the plugins. The enrollment of the caller is elsewhere."""
    return {
        path: path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
        and path.relative_to(root).parts[0] not in {"server", "operator.json"}
    }


@pytest.fixture
def closed(tmp_path, monkeypatch):
    """A server with closed files, over the storage of one that served them."""
    old = enrolled_client(tmp_path)
    made = old.post(
        "/api/v1/operations/echo:make_artifact",
        json={"args": {"account": "primary", "content": "secret"}},
    ).json()["result"]["artifact"]
    assert old.get(made["url"]).status_code == 200
    before = stored(tmp_path)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("a closed server used the artifact store")

    for name in ("__init__", "_storage_lock", "create", "inspect", "open_once"):
        monkeypatch.setattr(ArtifactStore, name, forbidden)
    yield (
        lambda plugin=None: enrolled_client(
            tmp_path,
            plugin=plugin,
            artifact_store=ClosedArtifactStore(max_artifact_bytes=9),
        ),
        made,
    )
    assert stored(tmp_path) == before


def test_closed_files_have_no_route_and_no_way_to_be_made(closed):
    build, made = closed
    client = build()
    url = urlparse(made["url"])
    for path in (url.path, url.path + "/content", url.path + "/", url.path + "/raw"):
        for target in (path, f"{path}?{url.query}"):
            assert client.get(target).status_code == 404
            assert client.head(target).status_code == 404
    reply = client.post(
        "/api/v1/operations/echo:make_artifact",
        json={"args": {"account": "primary", "content": "new"}},
    )
    assert reply.status_code == 403
    assert reply.json()["error"] == {
        "code": "policy_denied",
        "message": "This server does not return files yet.",
        "plugin": "echo",
        "domain_code": "artifact_unavailable",
        "retry": {"transient": "no", "replay": "unknown"},
    }
    policy = client.get("/api/v1/operations/echo:make_artifact").json()[
        "artifact_policy"
    ]
    assert policy["available"] is False and policy["max_artifact_bytes"] == 9
    # Everything else works as before.
    repeated = client.post(
        "/api/v1/operations/echo:repeat",
        json={"args": {"account": "primary", "text": "a", "times": 2}},
    )
    assert repeated.json() == {
        "result": {"text": "aa"},
        "artifacts": [],
        "warnings": [],
    }


@pytest.mark.parametrize(
    "place",
    [
        lambda file: [file],
        lambda file: {"messages": [{"files": [[file]]}]},
        lambda file: {"artifact": {"artifact": file}},
        lambda file: {"artifacts": {"artifacts": [file]}},
        lambda file: {"artifact": {**file, "id": 7}},
        lambda file: {"artifact": {"content_url": file["url"]}},
        lambda file: {"file": {"url": file["url"].replace("?nonce", "?NONCE")}},
        lambda file: {"file": {"url": file["url"].replace("?nonce", "#nonce")}},
        lambda file: {"file": {"url": "https://other.invalid" + file["url"]}},
        lambda file: {"account": "a", "delivery": "arbiter_artifact"},
    ],
)
def test_closed_server_finds_a_file_reference_at_any_place(closed, place):
    build, made = closed
    plugin = ForgingPlugin()
    path = made["url"][made["url"].index("/api/") :]
    plugin.result = place({**made, "url": path})
    reply = build(plugin).post(
        "/api/v1/operations/echo:repeat",
        json={"args": {"account": "primary", "text": "a"}},
    )
    assert reply.status_code == 403
    error = reply.json()["error"]
    assert error["domain_code"] == "artifact_unavailable"
    assert error["retry"] == {"transient": "no", "replay": "unsafe"}
    assert made["id"].encode() not in reply.content


@pytest.mark.parametrize("place", ["artifact", "artifacts", "second"])
@pytest.mark.parametrize("change", [{}, {"size": "?"}, {"handling": None}])
def test_closed_server_refuses_a_descriptor_that_a_plugin_returns(
    closed, place, change
):
    build, made = closed
    plugin = ForgingPlugin()
    descriptor = {**made, **change}
    plugin.result = {
        "artifact": {"artifact": descriptor},
        "artifacts": {"artifacts": [descriptor]},
        "second": {"artifact": {"id": "x"}, "artifacts": ["x", descriptor]},
    }[place]
    reply = build(plugin).post(
        "/api/v1/operations/echo:repeat",
        json={"args": {"account": "primary", "text": "a"}},
    )
    assert reply.status_code == 403
    error = reply.json()["error"]
    # The plugin did its work, so the client must not simply try again.
    assert error["domain_code"] == "artifact_unavailable"
    assert error["retry"] == {"transient": "no", "replay": "unsafe"}
    for secret in (made["id"], parse_qs(urlparse(made["url"]).query)["nonce"][0]):
        assert secret.encode() not in reply.content


@pytest.mark.parametrize(
    "result",
    [
        {"artifact": "a word"},
        {"artifacts": 3},
        {"artifacts": [{"id": "a"}]},
        {"id": "a", "url": "https://example.org/artifacts/1?nonce=b"},
        {"text": "See /api/v1/artifacts/a?nonce=b", "delivery": "mail"},
        [{"url": None}, "/api/v1/artifacts/a?nonce=b"],
    ],
)
def test_closed_server_returns_ordinary_results_with_these_names(closed, result):
    build, _ = closed
    plugin = ForgingPlugin()
    plugin.result = result
    reply = build(plugin).post(
        "/api/v1/operations/echo:repeat",
        json={"args": {"account": "primary", "text": "a"}},
    )
    assert reply.json() == {"result": result, "artifacts": [], "warnings": []}


@pytest.mark.parametrize("client", [_client, enrolled_client])
def test_ordinary_server_says_nothing_new_about_files(tmp_path, client):
    policy = (
        client(tmp_path)
        .get("/api/v1/operations/echo:make_artifact")
        .json()["artifact_policy"]
    )
    assert "available" not in policy

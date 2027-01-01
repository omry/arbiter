from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, cast

import pytest

from arbiter_server.errors import OperationError
from arbiter_server.services import (
    CapabilityDescriptor,
    OperationCatalog,
    OperationDescriptor,
    PluginCaller,
    RuntimeRegistry,
    ServicePluginContext,
    ServiceRuntimeContext,
    ServicePlugin,
    operation_input_schema,
    plugin_caller,
)


@dataclass(frozen=True)
class ExampleInput:
    name: str = field(metadata={"description": "Item name."})
    limit: int = field(
        default=10,
        metadata={
            "description": "Maximum items.",
            "minimum": 1,
            "maximum": 100,
        },
    )
    enabled: bool = field(
        default=True,
        metadata={"description": "Whether the operation is enabled."},
    )
    tags: list[str] = field(
        default_factory=list,
        metadata={"description": "Tags to attach."},
    )


class ExamplePlugin(ServicePlugin):
    name = "example"
    version = "0.9.0"
    server_api_version = "0.9"

    def register_configs(self, config_store: object) -> None:
        return None

    def bootstrap_config(self, *, kind: str, name: str) -> object | None:
        return None

    def build_runtime(
        self,
        accounts: Mapping[str, object],
        policies: Mapping[str, object],
        context: ServiceRuntimeContext,
    ) -> object:
        return object()

    def describe_capability(
        self,
        context: ServicePluginContext,
    ) -> CapabilityDescriptor:
        return CapabilityDescriptor(
            name=self.name,
            description="Example plugin.",
        )

    def describe_operations(
        self,
        context: ServicePluginContext,
    ) -> tuple[OperationDescriptor, ...]:
        return (
            OperationDescriptor(
                name="run",
                description="Run an example operation.",
                input_schema=ExampleInput,
            ),
        )

    def invoke_operation(
        self,
        operation: str,
        arguments: Mapping[str, Any],
        context: ServicePluginContext,
    ) -> object:
        return dict(arguments)


def test_dataclass_operation_input_schema_describes_client_schema() -> None:
    assert operation_input_schema(ExampleInput) == {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Item name.",
            },
            "limit": {
                "type": "integer",
                "description": "Maximum items.",
                "minimum": 1,
                "maximum": 100,
                "default": 10,
            },
            "enabled": {
                "type": "boolean",
                "description": "Whether the operation is enabled.",
                "default": True,
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Tags to attach.",
                "default": [],
            },
        },
        "required": ["name"],
        "additionalProperties": False,
    }


def test_operation_catalog_validates_and_coerces_dataclass_input() -> None:
    plugin = ExamplePlugin()
    catalog = OperationCatalog(
        [plugin],
        ServicePluginContext(runtimes=RuntimeRegistry({})),
        max_account_preview_limit=8,
        max_operation_preview_limit=8,
    )

    assert catalog.invoke_operation(
        "example:run",
        {"name": "demo", "limit": "5", "enabled": "false"},
    ) == {
        "name": "demo",
        "limit": 5,
        "enabled": False,
        "tags": [],
    }


def test_operation_catalog_rejects_invalid_dataclass_input() -> None:
    plugin = ExamplePlugin()
    catalog = OperationCatalog(
        [plugin],
        ServicePluginContext(runtimes=RuntimeRegistry({})),
        max_account_preview_limit=8,
        max_operation_preview_limit=8,
    )

    with pytest.raises(
        ValueError,
        match="example:run missing required argument\\(s\\): name",
    ):
        catalog.invoke_operation("example:run", {"limit": 5})

    with pytest.raises(
        ValueError,
        match="example:run received unknown argument\\(s\\): extra",
    ):
        catalog.invoke_operation("example:run", {"name": "demo", "extra": True})

    with pytest.raises(ValueError, match="example:run invalid argument"):
        catalog.invoke_operation("example:run", {"name": "demo", "limit": "many"})


@dataclass(frozen=True)
class NestedPayload:
    body: str = field(metadata={"description": "Payload text."})
    preview: bool = False


@dataclass(frozen=True)
class NestedInput:
    payload: NestedPayload
    quote: NestedPayload | None = None
    items: list[NestedPayload] = field(default_factory=list)


@dataclass(frozen=True)
class RecursiveInput:
    child: RecursiveInput | None = None


def test_nested_catalog_schema_preserves_fields_requiredness_and_null():
    schema: Any = operation_input_schema(NestedInput)
    nested = schema["properties"]["payload"]
    assert nested == {
        "type": "object",
        "properties": {
            "body": {"type": "string", "description": "Payload text."},
            "preview": {"type": "boolean", "default": False},
        },
        "required": ["body"],
        "additionalProperties": False,
    }
    assert schema["required"] == ["payload"]
    assert schema["properties"]["quote"] == {"anyOf": [nested, {"type": "null"}]}
    assert schema["properties"]["items"]["items"] == nested


def test_recursion_and_depth_limits_apply_inside_unions():
    from dataclasses import make_dataclass

    recursive = make_dataclass("RecursiveUnion", [("child", int)])
    recursive.__annotations__["child"] = recursive | int
    with pytest.raises(TypeError, match="acyclic"):
        operation_input_schema(recursive)
    schema = NestedPayload
    for index in range(7):
        schema = make_dataclass(f"UnionLevel{index}", [("child", schema | int)])
    operation_input_schema(schema)
    schema = make_dataclass("UnionTooDeep", [("child", schema | int)])
    with pytest.raises(TypeError, match="8 objects deep"):
        operation_input_schema(schema)


def test_recursive_and_excessively_deep_schemas_reject_before_publication():
    from dataclasses import make_dataclass

    with pytest.raises(TypeError, match="acyclic"):
        operation_input_schema(RecursiveInput)
    schema = NestedPayload
    for index in range(7):
        schema = make_dataclass(f"Level{index}", [("child", schema)])
    operation_input_schema(schema)
    schema = make_dataclass("TooDeep", [("child", schema)])
    with pytest.raises(TypeError, match="8 objects"):
        operation_input_schema(schema)


def test_existing_validator_accepts_nested_dataclasses_and_rejects_unknown_fields():
    from arbiter_server.services import _validate_operation_arguments
    from arbiter_server.errors import OperationValidationError

    assert _validate_operation_arguments(
        "example:nested", NestedInput, {"payload": {"body": "ok"}}
    ) == {
        "payload": {"body": "ok", "preview": False},
        "quote": None,
        "items": [],
    }
    for arguments in [
        {"payload": {"body": "ok", "unexpected": True}},
        {"payload": {"body": "ok"}, "quote": {"unexpected": "bad"}},
        {"payload": {"body": "ok"}, "items": [{"body": "ok", "unexpected": True}]},
    ]:
        with pytest.raises(OperationValidationError):
            _validate_operation_arguments("example:nested", NestedInput, arguments)


def test_last_check_comes_directly_before_the_plugin() -> None:
    events: list[object] = []

    class Recording(ExamplePlugin):
        def invoke_operation(self, operation, arguments, context):  # type: ignore[no-untyped-def]
            events.append("plugin")
            return super().invoke_operation(operation, arguments, context)

    catalog = OperationCatalog(
        [Recording()],
        ServicePluginContext(runtimes=RuntimeRegistry({"example": 1, "imap": 2})),
        max_account_preview_limit=8,
        max_operation_preview_limit=8,
    )
    catalog.invoke_operation(
        "example:run", {"name": "demo"}, enter=lambda: events.append("enter")
    )
    assert events == ["enter", "plugin"]

    def refuse() -> None:
        events.append("refused")
        raise OperationError("resource_exhausted", "Try again.", transient="yes")

    with pytest.raises(OperationError, match="Try again"):
        catalog.invoke_operation("example:run", {"name": "demo"}, enter=refuse)
    # Wrong arguments fail before the permission is even asked for.
    with pytest.raises(ValueError):
        catalog.invoke_operation("example:run", {"wrong": 1}, enter=refuse)
    assert events[2:] == ["refused"]


class NamedRuntime:
    def __init__(self, *accounts: str) -> None:
        self.accounts = accounts

    def account_summaries(self) -> dict[str, object]:
        return {name: {"description": f"about {name}"} for name in self.accounts}

    def test_accounts(self) -> dict[str, object]:
        return {name: {"status": "ok"} for name in self.accounts}


class ContextPlugin(ExamplePlugin):
    """It has one operation for every runtime that it can see."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.contexts: list[list[str]] = []

    def describe_capability(self, context):  # type: ignore[no-untyped-def]
        return CapabilityDescriptor(self.name, f"The {self.name} plugin.")

    def describe_operations(self, context):  # type: ignore[no-untyped-def]
        return tuple(
            replace(super(ContextPlugin, self).describe_operations(context)[0], name=n)
            for n in sorted(context.runtimes.keys())
        )

    def invoke_operation(self, operation, arguments, context):  # type: ignore[no-untyped-def]
        self.contexts.append(sorted(context.runtimes.keys()))

    def check_operation(self, operation, arguments, context):  # type: ignore[no-untyped-def]
        return sorted(context.runtimes.keys())


@pytest.mark.parametrize(
    "grants,operations",
    [
        ([], {}),
        ([("a", "one")], {"a": ["a"]}),
        ([("a", "one"), ("b", "two")], {"a": ["a"], "b": ["b"]}),
        ([("a", "one"), ("b", "one")], {"a": ["a", "b"], "b": ["a", "b"]}),
        (
            [("a", "one"), ("a", "two"), ("b", "two"), ("c", "other")],
            {"a": ["a", "b"], "b": ["a", "b"], "c": ["c"]},
        ),
        # A grant for something that is not there adds nothing.
        ([("a", "one"), ("gone", "one")], {"a": ["a"]}),
    ],
)
def test_scoped_catalog_shows_only_what_the_grants_reach(grants, operations) -> None:
    plugins = [ContextPlugin(name) for name in "abc"]
    runtimes = {name: NamedRuntime("one", "two", "three") for name in "abc"}
    catalog = OperationCatalog(
        plugins,
        ServicePluginContext(RuntimeRegistry(runtimes)),
        max_account_preview_limit=2,
        max_operation_preview_limit=8,
    )
    complete = catalog.describe_capabilities()
    scoped = catalog.scoped(grants)
    assert scoped.list_capabilities() == {"capabilities": sorted(operations)}
    for plugin in plugins:
        for other in "abcx":
            reference = f"{plugin.name}:{other}"
            reached = other in operations.get(plugin.name, ())
            assert scoped.has_operation(reference) is reached
            if reached:
                scoped.invoke_operation(reference, {"name": "x"})
                assert plugin.contexts.pop() == operations[plugin.name]
                assert (
                    scoped.check_operation(reference, {"name": "x"})
                    == operations[plugin.name]
                )
            else:
                with pytest.raises(ValueError, match="unknown"):
                    scoped.invoke_operation(reference, {"name": "x"})
                assert not plugin.contexts
    for name in operations:
        own = sorted(
            account
            for plugin_name, account in grants
            if plugin_name == name and account != "other"
        )
        details = cast(dict[str, Any], scoped.info(kind="plugin", plugin=name))
        assert details["account_count"] == len(own)
        assert [item["name"] for item in details["accounts"]] == own
        tests = cast(dict[str, Any], scoped.info(kind="test", plugin=name))
        assert [item["account"] for item in tests["accounts"]] == own
    for hidden in {"a", "b", "c"} - set(operations):
        with pytest.raises(ValueError, match="unknown"):
            scoped.info(kind="plugin", plugin=hidden)
    # The complete catalog did not change, and its plugins still see everything.
    assert catalog.describe_capabilities() == complete
    catalog.invoke_operation("a:c", {"name": "x"})
    assert plugins[0].contexts == [["a", "b", "c"]]
    assert not catalog.has_operation("a") and catalog.has_operation("a:c")


CALLER = PluginCaller("server", "agent", "enrollment", "one")


@pytest.mark.parametrize("error", [None, RuntimeError, OperationError])
def test_plugin_sees_its_caller_only_during_the_call(error) -> None:
    seen: list[object] = []

    class Asking(ExamplePlugin):
        def invoke_operation(self, operation, arguments, context):  # type: ignore[no-untyped-def]
            seen.append(plugin_caller())
            if error is OperationError:
                raise OperationError("not_found", "no")
            if error is not None:
                raise error("no")

    catalog = OperationCatalog(
        [Asking()],
        ServicePluginContext(RuntimeRegistry({"example": object(), "imap": object()})),
        max_account_preview_limit=8,
        max_operation_preview_limit=8,
    )

    def call(caller: PluginCaller | None) -> None:
        try:
            catalog.invoke_operation(
                "example:run",
                {"name": "x"},
                enter=lambda: seen.append(plugin_caller()),
                caller=caller,
            )
        except OperationError:
            assert error is not None
        assert plugin_caller() is None

    # One worker thread serves one caller after another, and calls without one.
    with ThreadPoolExecutor(1) as worker:
        for caller in (CALLER, None, replace(CALLER, account="two"), None):
            worker.submit(call, caller).result()
    assert seen == [None, CALLER, None, None, None, replace(CALLER, account="two")] + [
        None,
        None,
    ]


def test_descriptors_ask_no_plugin_about_accounts() -> None:
    class Silent(NamedRuntime):
        def account_summaries(self) -> dict[str, object]:
            raise AssertionError("asked for accounts")

    catalog = OperationCatalog(
        [ContextPlugin("b"), ContextPlugin("a")],
        ServicePluginContext(RuntimeRegistry({"a": Silent(), "b": Silent()})),
        max_account_preview_limit=8,
        max_operation_preview_limit=8,
    )
    for view in (catalog, catalog.scoped([("a", "one"), ("b", "two")])):
        assert [(item.name, item.description) for item in view.descriptors()] == [
            ("a", "The a plugin."),
            ("b", "The b plugin."),
        ]
    assert [item.name for item in catalog.scoped([("b", "one")]).descriptors()] == ["b"]

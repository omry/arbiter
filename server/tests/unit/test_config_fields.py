from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, cast

from omegaconf import MISSING
import pytest

from arbiter_server.config_fields import (
    ConfigField,
    installed_config_fields,
    plugin_config_fields,
)
from arbiter_server.plugins import installed_service_names


class Color(Enum):
    red = "RED"
    blue = "BLUE"


@dataclass
class Part:
    size: int | None = field(default=1, metadata={"help": "Size."})
    key: str = field(default="", metadata={"help": "Key.", "secret": True})


@dataclass
class Account:
    color: Color = Color.blue
    ratio: float = cast(float, MISSING)
    tags: list[str] = field(default_factory=lambda: ["a"])
    exact: Any = field(default=5, metadata={"type": int})
    anything: Any = None
    part: Part = field(default_factory=lambda: Part(size=7))
    maybe: Part | None = None
    missing: Part = cast(Part, MISSING)
    parts: dict[str, Part] = field(default_factory=dict)
    colors: dict[str, Color] = field(default_factory=dict)
    rules: list[Part] = field(default_factory=list)
    tokens: dict[str, str] = field(default_factory=dict, metadata={"secret": True})


class _Plugin:
    name = "sample"

    def register_configs(self, config_store: Any) -> None:
        config_store.store(
            group="arbiter/account/sample", name="schema", node=Account, provider="x"
        )
        config_store.store(group="arbiter/account/sample", name="example", node=Part)


def _find(root: ConfigField, *keys: str) -> ConfigField:
    found = root.find(keys)
    assert found is not None
    return found


def test_fields_come_from_the_config_types() -> None:
    fields = plugin_config_fields(cast(Any, _Plugin()))
    root = fields["account"]
    assert fields["policy"].kind == "other"
    assert [(item.name, item.kind, item.default) for item in root.fields] == [
        ("color", "choice", "blue"),
        ("ratio", "number", None),
        ("tags", "list", ("a",)),
        ("exact", "integer", 5),
        ("anything", "other", None),
        ("part", "section", None),
        ("maybe", "section", None),
        ("missing", "section", None),
        ("parts", "map", None),
        ("colors", "map", None),
        ("rules", "other", ()),
        ("tokens", "map", None),
    ]
    assert _find(root, "color").choices == ("red", "blue")


def test_nested_fields() -> None:
    root = plugin_config_fields(cast(Any, _Plugin()))["account"]
    # The section that contains a part can set another default.
    assert _find(root, "part", "size").default == 7
    assert _find(root, "maybe").optional
    assert _find(root, "maybe", "size").default == 1
    entry = _find(root, "parts", "any.name")
    assert entry.kind == "section"
    assert _find(root, "parts", "any.name", "size").optional
    assert _find(root, "parts", "any.name", "key").secret
    assert _find(root, "colors", "any").kind == "choice"
    assert _find(root, "rules", "0", "size").name == "rules"
    assert root.find(["part", "missing"]) is None
    assert _find(root, "missing", "size").default == 1
    assert _find(root, "tokens", "any").secret


def _all_fields(
    item: ConfigField, path: tuple[str, ...] = ()
) -> Iterator[tuple[str, ConfigField]]:
    for child in item.fields:
        yield ".".join([*path, child.name]), child
        yield from _all_fields(child, (*path, child.name))
    if item.entry is not None:
        yield from _all_fields(item.entry, (*path, "*"))


@pytest.mark.parametrize("plugin", ["imap", "smtp", "whatsapp"])
def test_every_field_of_the_included_plugins_has_help(plugin: str) -> None:
    if plugin not in installed_service_names():
        pytest.skip(f"{plugin} is not installed")
    secrets: list[str] = []
    for kind, root in installed_config_fields(plugin).items():
        assert root.kind == "section"
        for path, item in _all_fields(root):
            assert item.help.endswith("."), f"{plugin} {kind}: {path}"
            secrets.extend([path] if item.secret else [])
    assert secrets == ([] if plugin == "whatsapp" else ["password"])

"""Describe the fields of a plugin's config types, for a setup interface.

Everything comes from the dataclasses that the plugin registers as its account
and policy schemas. A field can carry metadata next to its definition:

- ``help``: a short text for the operator.
- ``secret``: the value belongs in the env file and is never shown.
- ``type``: the real type of a field that is declared as ``Any``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import MISSING, dataclass, fields, is_dataclass, replace
from enum import Enum
from functools import lru_cache
from types import NoneType, UnionType
from typing import Any, Literal, Union, cast, get_args, get_origin, get_type_hints

from omegaconf import OmegaConf

from .config_files import BootstrapObjectKind
from .plugins import discover_service_plugins
from .services import ServicePlugin

FieldKind = Literal[
    "text",
    "integer",
    "number",
    "boolean",
    "choice",
    "list",  # A list of texts.
    "section",  # A fixed group of fields.
    "map",  # Named entries. Every entry has the same shape.
    "other",  # Only for a text editor.
]
_KINDS: dict[object, FieldKind] = {
    str: "text",
    int: "integer",
    float: "number",
    bool: "boolean",
}


@dataclass(frozen=True)
class ConfigField:
    name: str
    kind: FieldKind
    help: str = ""
    secret: bool = False
    # Whether the field accepts null.
    optional: bool = False
    default: object = None
    choices: tuple[str, ...] = ()
    # The fields of a section.
    fields: tuple[ConfigField, ...] = ()
    # The shape of every entry of a map.
    entry: ConfigField | None = None

    def find(self, keys: Sequence[str]) -> ConfigField | None:
        """Find a nested field. In a map, any key leads to the entry shape.

        Everything inside a secret field is secret too.
        """
        found: ConfigField | None = self
        secret = self.secret
        for key in keys:
            if found is None or found.kind in {"list", "other"}:
                break
            if found.kind == "map":
                found = found.entry
            else:
                found = next((item for item in found.fields if item.name == key), None)
            secret = secret or (found is not None and found.secret)
        if found is not None and secret and not found.secret:
            return replace(found, secret=True)
        return found


class _Schemas:
    """Collect the registered types without changing Hydra's global registry."""

    def __init__(self) -> None:
        self.nodes: dict[str, object] = {}

    def store(self, *, name: str, node: object, group: str = "", **_: object) -> None:
        if name == "schema":
            self.nodes[group] = node


def plugin_config_fields(
    plugin: ServicePlugin,
) -> Mapping[BootstrapObjectKind, ConfigField]:
    schemas = _Schemas()
    plugin.register_configs(schemas)
    kinds: tuple[BootstrapObjectKind, ...] = ("account", "policy")
    return {
        kind: _schema_field(schemas.nodes.get(f"arbiter/{kind}/{plugin.name}"))
        for kind in kinds
    }


@lru_cache
def installed_config_fields(
    plugin_name: str,
) -> Mapping[BootstrapObjectKind, ConfigField]:
    plugins = discover_service_plugins(names=[plugin_name])
    if not plugins:
        raise ValueError(f"plugin is not installed: {plugin_name}")
    return plugin_config_fields(plugins[0])


def _schema_field(schema: object) -> ConfigField:
    if OmegaConf.is_config(schema):
        schema = OmegaConf.get_type(schema)
    if not is_dataclass(schema):
        return ConfigField("", "other")
    hint = schema if isinstance(schema, type) else type(schema)
    value = None if isinstance(schema, type) else schema
    return _field("", hint, value, {}, ())


def _field(
    name: str,
    hint: Any,
    default: object,
    metadata: Mapping[str, Any],
    parents: tuple[type, ...],
) -> ConfigField:
    hint, optional = _without_none(metadata.get("type", hint))
    if default == "???":
        default = None
    kind: FieldKind = "other"
    choices: tuple[str, ...] = ()
    nested: tuple[ConfigField, ...] = ()
    entry: ConfigField | None = None
    if hint in _KINDS:
        kind = _KINDS[hint]
    elif isinstance(hint, type) and issubclass(hint, Enum):
        kind, choices = "choice", tuple(cast(type[Enum], hint).__members__)
    elif get_origin(hint) is list and get_args(hint) == (str,):
        kind = "list"
    elif isinstance(hint, type) and is_dataclass(hint) and hint not in parents:
        kind = "section"
        nested = _nested_fields(hint, default, (*parents, hint))
        default = None
    elif get_origin(hint) is dict and get_args(hint)[0] is str:
        kind = "map"
        entry = _field("", get_args(hint)[1], None, {}, parents)
    if isinstance(default, Enum):
        default = default.name
    elif isinstance(default, list):
        default = tuple(default)
    elif isinstance(default, dict):
        default = None
    return ConfigField(
        name=name,
        kind=kind,
        help=str(metadata.get("help", "")),
        secret=bool(metadata.get("secret", False)),
        optional=optional,
        default=default,
        choices=choices,
        fields=nested,
        entry=entry,
    )


def _nested_fields(
    owner: type, instance: object, parents: tuple[type, ...]
) -> tuple[ConfigField, ...]:
    hints = get_type_hints(owner)
    result: list[ConfigField] = []
    for item in fields(owner):
        if instance is not None:
            # The section that contains this one can set its own defaults.
            default = getattr(instance, item.name)
        elif item.default_factory is not MISSING:
            default = item.default_factory()
        else:
            default = None if item.default is MISSING else item.default
        result.append(
            _field(item.name, hints[item.name], default, item.metadata, parents)
        )
    return tuple(result)


def _without_none(hint: Any) -> tuple[Any, bool]:
    if get_origin(hint) in {Union, UnionType}:
        rest = [item for item in get_args(hint) if item is not NoneType]
        if len(rest) == 1:
            return rest[0], len(get_args(hint)) == 2
    return hint, False

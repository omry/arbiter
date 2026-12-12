"""Bind filesystem values before Hydra merges away their declaring file."""

from __future__ import annotations

from collections.abc import Iterator
from copy import copy, deepcopy
from pathlib import Path
from typing import Any, cast

from hydra._internal.config_loader_impl import ConfigLoaderImpl
from hydra._internal.config_repository import IConfigRepository
from hydra._internal.core_plugins.file_config_source import FileConfigSource
from hydra.core.default_element import ResultDefault
from hydra.core.global_hydra import GlobalHydra
from hydra.core.override_parser.types import Quote, QuotedString
from hydra.plugins.config_source import ConfigResult
from omegaconf import DictConfig, ListConfig
from omegaconf.experimental import escape_value
from omegaconf.grammar.gen.OmegaConfGrammarParser import OmegaConfGrammarParser
from omegaconf.grammar_parser import parse


_PATH_SETTINGS = {
    ("arbiter", "env_file"),
    ("arbiter", "server", "tls", "cert_file"),
    ("arbiter", "server", "tls", "key_file"),
    ("arbiter", "storage", "server_data_dir"),
    ("arbiter", "storage", "plugin_data_dir"),
}


def resolve_config_path(base: str, value: str | None) -> str | None:
    if value is None or value == "":
        return value
    if not isinstance(value, str):
        raise TypeError("configured filesystem path must be a string")
    path = Path(value).expanduser()
    return str(path if path.is_absolute() else Path(base) / path)


def _quoted_directory(base: str) -> str:
    # The directory is literal data, including any `${...}` in its filename.
    # Native quoting preserves Windows backslashes and Unicode characters.
    return QuotedString(escape_value(base), Quote.double).with_quotes()


def interpolation_resolvers(
    value: str,
) -> Iterator[OmegaConfGrammarParser.InterpolationResolverContext]:
    if "${" not in value:
        return

    def visit(
        tree: Any,
    ) -> Iterator[OmegaConfGrammarParser.InterpolationResolverContext]:
        if isinstance(tree, OmegaConfGrammarParser.InterpolationResolverContext):
            yield tree
        for child in getattr(tree, "children", None) or []:
            yield from visit(child)

    yield from visit(parse(value))


def _bind_secret_paths(value: str, base: str) -> str:
    # Use the native grammar without resolving quoted, escaped or nested values.
    insertions: list[int] = []
    for tree in interpolation_resolvers(value):
        sequence = tree.sequence()
        name = tree.resolverName()
        if (
            name is not None
            and name.getText() == "secret_file"
            and sequence is not None
            and len(sequence.element()) == 1
        ):
            assert tree.stop is not None
            insertions.append(tree.stop.start)
    for position in sorted(insertions, reverse=True):
        value = value[:position] + "," + _quoted_directory(base) + value[position:]
    return value


def _bind_value(value: str, base: str, *, filesystem_path: bool) -> str:
    value = _bind_secret_paths(value, base)
    if not filesystem_path or value in ("", "???"):
        return value
    tree = cast(OmegaConfGrammarParser.ConfigValueContext, parse(value))
    text = tree.text()
    assert text is not None
    if text.getChildCount() == 1 and isinstance(
        text.getChild(0), OmegaConfGrammarParser.InterpolationContext
    ):
        argument = value
    elif "${" in value:
        argument = QuotedString(value, Quote.double).with_quotes()
    else:
        return escape_value(resolve_config_path(base, value) or "")
    return "${arbiter.config_path:" + _quoted_directory(base) + "," + argument + "}"


def _bind_paths(
    cfg: DictConfig | ListConfig, base: str, prefix: tuple[str, ...] = ()
) -> None:
    keys = cfg.keys() if isinstance(cfg, DictConfig) else range(len(cfg))
    # OmegaConf accepts mapping keys and list indices through separate overloads.
    container = cast(Any, cfg)
    for key in keys:
        node = container._get_node(key)
        path = (*prefix, str(key))
        if isinstance(node, (DictConfig, ListConfig)):
            _bind_paths(node, base, path)
        elif node is not None and isinstance(node._value(), str):
            value = node._value()
            bound = _bind_value(value, base, filesystem_path=path in _PATH_SETTINGS)
            if bound != value:
                container[key] = bound


class _DeclaringFileConfigLoader(ConfigLoaderImpl):
    def _load_single_config(
        self, default: ResultDefault, repo: IConfigRepository
    ) -> ConfigResult:
        result = super()._load_single_config(default, repo)
        if result.path.startswith("file://"):
            assert default.config_path is not None
            filename = FileConfigSource._normalize_file_name(default.config_path)
            base = (Path(result.path[len("file://") :]) / filename).resolve().parent
            result = copy(result)
            result.config = deepcopy(result.config)
            assert isinstance(result.config, (DictConfig, ListConfig))
            _bind_paths(result.config, str(base))
        return result


def use_declaring_file_paths() -> None:
    """Use an instance-scoped Hydra adapter inside initialize_config_dir.

    Hydra still owns defaults, search paths, packages, schema validation, and
    overrides. CLI value overrides replace bound YAML values normally, keeping
    their existing working-directory-relative interpretation.
    """
    hydra = GlobalHydra.instance().hydra
    assert hydra is not None
    hydra.config_loader = _DeclaringFileConfigLoader(
        config_search_path=hydra.config_loader.get_search_path()
    )

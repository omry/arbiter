"""Resolve configured filesystem values from one operator-selected directory."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, cast

from hydra.core.override_parser.overrides_parser import OverridesParser
from hydra.core.override_parser.types import Quote, QuotedString
from omegaconf import DictConfig, ListConfig, OmegaConf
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


def resolve_config_path(
    base: str, value: str | None, deployment_root: str | None = None
) -> str | None:
    if value is None or value == "":
        return value
    if not isinstance(value, str):
        raise TypeError("configured filesystem path must be a string")
    if value.startswith("@/"):
        path = Path(value[2:])
        if path.is_absolute() or path.drive:
            raise ValueError(
                "the path after @/ must be relative to the deployment root"
            )
        return str(Path(deployment_root or Path(base).parent) / path)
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


def _bind_secret_paths(value: str, base: str, deployment_root: str) -> str:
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
        value = (
            value[:position]
            + ","
            + _quoted_directory(base)
            + ","
            + _quoted_directory(deployment_root)
            + value[position:]
        )
    return value


def _bind_value(
    value: str,
    base: str,
    deployment_root: str,
    *,
    filesystem_path: bool,
    cli_value: bool,
) -> str:
    value = _bind_secret_paths(value, base, deployment_root)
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
        if cli_value and not value.startswith("@/"):
            return value
        return escape_value(resolve_config_path(base, value, deployment_root) or "")
    return (
        "${arbiter.config_path:"
        + _quoted_directory(base)
        + ","
        + argument
        + ","
        + _quoted_directory(deployment_root)
        + "}"
    )


def _bind_paths(
    cfg: DictConfig | ListConfig,
    base: str,
    deployment_root: str,
    cli_paths: set[tuple[str, ...]],
    prefix: tuple[str, ...] = (),
) -> None:
    keys = cfg.keys() if isinstance(cfg, DictConfig) else range(len(cfg))
    # OmegaConf accepts mapping keys and list indices through separate overloads.
    container = cast(Any, cfg)
    for key in keys:
        node = container._get_node(key)
        path = (*prefix, str(key))
        if isinstance(node, (DictConfig, ListConfig)):
            _bind_paths(node, base, deployment_root, cli_paths, path)
        elif node is not None and isinstance(node._value(), str):
            value = node._value()
            cli_value = any(path[: len(item)] == item for item in cli_paths)
            bound = _bind_value(
                value,
                str(Path.cwd()) if cli_value else base,
                deployment_root,
                filesystem_path=path in _PATH_SETTINGS,
                cli_value=cli_value,
            )
            if bound != value:
                container[key] = bound


def bind_config_paths(
    cfg: DictConfig, config_dir: Path, overrides: Sequence[str] = ()
) -> None:
    """Bind the composed config without depending on individual YAML origins.

    Native config-group selections still use the config directory. Explicit
    value overrides retain their existing working-directory-relative behavior.
    The @/ marker always selects the parent of the selected config directory.
    """

    def value_paths(value: Any, path: tuple[str, ...]) -> Iterator[tuple[str, ...]]:
        # Hydra merges dictionary overrides; untouched YAML siblings keep their base.
        if isinstance(value, dict):
            for key, child in value.items():
                yield from value_paths(child, (*path, str(key)))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                yield from value_paths(child, (*path, str(index)))
        else:
            yield path

    cli_paths: set[tuple[str, ...]] = set()
    raw_config = OmegaConf.to_container(cfg, resolve=False)
    for item in OverridesParser.create().parse_overrides(list(overrides)):
        if item.package is not None or "/" in item.key_or_group or item.is_delete():
            continue
        value = item.value()
        path = tuple(item.key_or_group.split("."))
        node = raw_config
        for key in path:
            if isinstance(node, dict):
                node = node.get(key)
            elif isinstance(node, list) and key.isdigit() and int(key) < len(node):
                node = node[int(key)]
            else:
                node = None
                break
        if isinstance(value, str) and isinstance(node, (dict, list)):
            continue  # A config-group choice, rather than a scalar value override.
        cli_paths.update(value_paths(value, path))
    _bind_paths(cfg, str(config_dir), str(config_dir.parent), cli_paths)

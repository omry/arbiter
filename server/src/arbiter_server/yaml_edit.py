"""Change one value in a YAML text and keep every other character.

The parser reports where each value starts and ends, so an edit replaces only
that part of the text. Each result is parsed again. If anything other than the
requested value changed, the edit is refused and the text stays as it was.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from copy import deepcopy
import json
from typing import cast

from omegaconf import OmegaConf
from omegaconf.errors import OmegaConfBaseException
import yaml

Scalar = str | int | float | bool | None
# An empty mapping adds an entry without settings.
YamlValue = Scalar | Sequence[Scalar] | Mapping[str, Scalar]


class YamlEditError(ValueError):
    """The text needs a text editor for this change."""


def parse_yaml(text: str) -> dict[str, object]:
    """Read one config file as Arbiter does, without resolving references."""
    try:
        values = OmegaConf.to_container(OmegaConf.create(text), resolve=False)
    except (yaml.YAMLError, OmegaConfBaseException, ValueError) as exc:
        # The parser error can quote the file, and a file can hold a secret.
        raise YamlEditError("the file is not valid YAML") from exc
    if not isinstance(values, dict):
        raise YamlEditError("the file is not a YAML mapping")
    return cast(dict[str, object], values)


def set_yaml_value(text: str, keys: Sequence[str], value: YamlValue) -> str:
    """Set the value at ``keys``. Add missing keys at the end of their section."""
    expected = parse_yaml(text)
    section = expected
    for key in keys[:-1]:
        child = section.get(key)
        if child is None:
            child = section[key] = {}
        if not isinstance(child, dict):
            raise YamlEditError(f"{'.'.join(keys)} is not inside a section")
        section = child
    if isinstance(value, Mapping):
        if value or section.get(keys[-1]):
            raise YamlEditError(f"cannot replace the section {'.'.join(keys)}")
        section[keys[-1]] = {}
    else:
        section[keys[-1]] = value if _is_scalar(value) else list(cast(Sequence, value))
    return _verified(_set(text, keys, value), expected)


def unset_yaml_value(text: str, keys: Sequence[str]) -> str:
    """Remove the value at ``keys``, and a section that becomes empty."""
    expected = parse_yaml(text)
    depth = len(keys)
    while depth > 1 and len(_section(expected, keys[: depth - 1])) == 1:
        depth -= 1
    removed = keys[:depth]
    section = _section(expected, removed[:-1])
    if keys[-1] not in _section(expected, keys[:-1]):
        return text
    del section[removed[-1]]
    path = _path(_root(text), removed)
    parent, (key_node, value_node) = path[-1]
    start = _line_start(text, key_node.start_mark.index)
    if parent.flow_style or text[start : key_node.start_mark.index].strip():
        raise YamlEditError(f"cannot remove {'.'.join(keys)} from this layout")
    end = _line_end(text, _content_end(text, value_node))
    return _verified(text[:start] + text[end:], expected)


def _is_scalar(value: object) -> bool:
    return value is None or isinstance(value, str | int | float | bool)


def _section(values: dict[str, object], keys: Sequence[str]) -> dict[str, object]:
    for key in keys:
        child = values.get(key)
        if not isinstance(child, dict):
            return {}
        values = child
    return values


def _verified(text: str, expected: dict[str, object]) -> str:
    # Compare the representation: in Python, True equals 1.
    if repr(parse_yaml(text)) != repr(expected):
        raise YamlEditError("this change would affect other settings in the file")
    return text


def _root(text: str) -> yaml.MappingNode | None:
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    return root if isinstance(root, yaml.MappingNode) else None


_Entry = tuple[yaml.Node, yaml.Node]


def _path(
    root: yaml.MappingNode | None, keys: Sequence[str]
) -> list[tuple[yaml.MappingNode, _Entry]]:
    """Return the entries that exist along ``keys``."""
    path: list[tuple[yaml.MappingNode, _Entry]] = []
    node: yaml.Node | None = root
    for key in keys:
        if not isinstance(node, yaml.MappingNode):
            break
        entry = next((item for item in node.value if item[0].value == key), None)
        if entry is None:
            break
        path.append((node, entry))
        node = entry[1]
    return path


def _set(text: str, keys: Sequence[str], value: YamlValue) -> str:
    root = _root(text)
    path = _path(root, keys)
    if len(path) == len(keys):
        return _replace(text, path[-1][1][1], value)
    missing = keys[len(path) :]
    section = path[-1][1][1] if path else root
    if section is None:
        return f"{text}{_newline(text)}{_block(missing, value, indent=0)}"
    if not isinstance(section, yaml.MappingNode) or not section.value:
        # An empty section, written as nothing, null or {}.
        indent = path[-1][1][0].start_mark.column + 2 if path else 0
        head = text[: section.start_mark.index].rstrip(" ")
        block = _block(missing, value, indent=indent).removesuffix("\n")
        return f"{head}{_newline(head)}{block}{text[section.end_mark.index :]}"
    if section.flow_style:
        raise YamlEditError(f"cannot add {'.'.join(keys)} to this layout")
    last = _content_end(text, section.value[-1][1])
    end = _line_end(text, max(last, section.value[-1][0].end_mark.index))
    indent = section.value[0][0].start_mark.column
    head = text[:end]
    return f"{head}{_newline(head)}{_block(missing, value, indent)}{text[end:]}"


def _replace(text: str, node: yaml.Node, value: YamlValue) -> str:
    start, end = node.start_mark.index, _content_end(text, node)
    if isinstance(node, yaml.MappingNode) and node.value:
        raise YamlEditError("cannot replace a section with one value")
    if isinstance(node, yaml.SequenceNode) and not node.flow_style:
        if "#" in text[start:end]:
            raise YamlEditError("cannot replace a list that has comments")
        if not _is_scalar(value) and value:
            separator = "\n" + " " * node.start_mark.column
            items = [f"- {_scalar(item)}" for item in cast(Sequence, value)]
            return text[:start] + separator.join(items) + text[end:]
        # Without items, the value moves up to the line of its key.
        return f"{text[:start].rstrip()} {_value(value)}{text[end:]}"
    space = " " if start == end and text[start - 1 : start] == ":" else ""
    return f"{text[:start]}{space}{_value(value)}{text[end:]}"


def _block(keys: Sequence[str], value: YamlValue, indent: int) -> str:
    lines = [
        f"{' ' * (indent + 2 * depth)}{_scalar(key)}:" for depth, key in enumerate(keys)
    ]
    return "\n".join(lines) + f" {_value(value)}\n"


def _value(value: YamlValue) -> str:
    if _is_scalar(value):
        return _scalar(cast(Scalar, value))
    if isinstance(value, Mapping):
        return "{}"
    items = [_scalar(item, flow=True) for item in cast(Sequence, value)]
    return f"[{', '.join(items)}]"


def _scalar(value: Scalar, *, flow: bool = False) -> str:
    if not isinstance(value, str):
        return json.dumps(value)
    template = "v: [{}]" if flow else "v: {}"
    expected = {"v": [value] if flow else value}
    try:
        plain = "\n" not in value and parse_yaml(template.format(value)) == expected
    except YamlEditError:
        plain = False
    return value if plain else json.dumps(value, ensure_ascii=False)


def _content_end(text: str, node: yaml.Node) -> int:
    """Return where the content ends. A block ends before the next key."""
    if isinstance(node, yaml.CollectionNode) and not node.flow_style and node.value:
        last = node.value[-1]
        if isinstance(last, tuple):
            return max(last[0].end_mark.index + 1, _content_end(text, last[1]))
        return _content_end(text, last)
    end = node.end_mark.index
    if isinstance(node, yaml.ScalarNode) and node.style in ("|", ">"):
        end = len(text[:end].rstrip())
    return end


def _line_start(text: str, index: int) -> int:
    return text.rfind("\n", 0, index) + 1


def _line_end(text: str, index: int) -> int:
    end = text.find("\n", index)
    return len(text) if end == -1 else end + 1


def _newline(text: str) -> str:
    return "" if not text or text.endswith("\n") else "\n"


def yaml_leaves(
    value: object, prefix: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], str]]:
    """List every value, except null, as text with its path."""
    if isinstance(value, dict | list):
        items = value.items() if isinstance(value, dict) else enumerate(value)
        for key, child in items:
            yield from yaml_leaves(child, (*prefix, str(key)))
    elif value is not None:
        yield prefix, str(value)

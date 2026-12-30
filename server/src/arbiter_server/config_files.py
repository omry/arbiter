"""Read, change and write the Arbiter config files and the env file.

The command line and the setup interface share these rules. The functions that
change content take text and return text. Only the ``write_*`` functions write.
"""

from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path, PurePath
import re
from tempfile import mkstemp
from typing import Literal, cast

from omegaconf import DictConfig, OmegaConf

from .config import set_config_dir
from .yaml_edit import parse_yaml, set_yaml_value

BootstrapObjectKind = Literal["account", "policy"]
ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ENV_REFERENCE_PATTERN = re.compile(r"\$\{oc\.env:(?P<name>[^,}\s]+)(?:,[^}]*)?\}")
ENV_FILE_CONFIG_KEY = "arbiter.env_file"
DEFAULT_ENV_FILE_NAME = "../.arbiter.env"
CONFIG_FILE_MODE = 0o640
ENV_FILE_MODE = 0o600
GROUP_SELECTION_PATTERN = re.compile(
    r"^\s*-\s*(?P<item>[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?)\s*(?:#.*)?$"
)


def encode_text(content: str) -> bytes:
    """Return the bytes that ``write_text_with_mode`` writes."""
    return content.replace("\r\n", "\n").replace("\n", os.linesep).encode()


def write_text_with_mode(path: Path, content: str, mode: int) -> None:
    write_bytes_with_mode(path, encode_text(content), mode)


def write_bytes_with_mode(path: Path, content: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        file_descriptor, temporary_name = mkstemp(
            prefix=f".{path.name}.",
            dir=path.parent,
        )
    except PermissionError:
        if not path.exists() or path.is_symlink() or not path.is_file():
            raise
        path.chmod(mode)
        path.write_bytes(content)
        path.chmod(mode)
        return
    temporary_path = Path(temporary_name)
    try:
        os.fchmod(file_descriptor, mode)
        with os.fdopen(file_descriptor, "wb") as handle:
            file_descriptor = -1
            handle.write(content)
        os.replace(temporary_path, path)
        path.chmod(mode)
    except BaseException:
        if file_descriptor != -1:
            os.close(file_descriptor)
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass
        raise


def strip_env_comment(value: str) -> str:
    in_single_quotes = False
    in_double_quotes = False
    escaped = False
    for index, char in enumerate(value):
        if escaped:
            escaped = False
            continue
        if char == "\\" and in_double_quotes:
            escaped = True
            continue
        if char == "'" and not in_double_quotes:
            in_single_quotes = not in_single_quotes
            continue
        if char == '"' and not in_single_quotes:
            in_double_quotes = not in_double_quotes
            continue
        if (
            char == "#"
            and not in_single_quotes
            and not in_double_quotes
            and (index == 0 or value[index - 1].isspace())
        ):
            return value[:index].rstrip()
    return value


_ENV_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}


def decode_double_quoted_env_value(value: str) -> str:
    # Decode in one pass, so that an escaped backslash never joins the next letter.
    return re.sub(r'\\([nrt"\\])', lambda match: _ENV_ESCAPES[match[1]], value)


def parse_env_value(value: str) -> str:
    stripped = strip_env_comment(value.strip()).strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] == "'":
        return stripped[1:-1]
    if len(stripped) >= 2 and stripped[0] == stripped[-1] == '"':
        return decode_double_quoted_env_value(stripped[1:-1])
    return stripped


def _env_assignment(line: str, *, line_number: int, env_file: Path) -> str | None:
    """Return the variable name that a line sets, or None for other lines."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    line = line.removeprefix("export ").lstrip()
    if "=" not in line:
        raise ValueError(
            f"invalid env file line {line_number} in "
            f"{display_config_path(env_file)}: expected KEY=VALUE"
        )
    name = line.split("=", 1)[0].strip()
    if not ENV_NAME_PATTERN.fullmatch(name):
        raise ValueError(
            f"invalid env variable name on line {line_number} in "
            f"{display_config_path(env_file)}: {name}"
        )
    return name


def env_text_values(text: str, *, env_file: Path) -> dict[str, str]:
    """Return the values as written, including their quotes."""
    values: dict[str, str] = {}
    for line_number, line in enumerate(text.splitlines(), start=1):
        name = _env_assignment(line, line_number=line_number, env_file=env_file)
        if name is not None:
            values[name] = strip_env_comment(line.split("=", 1)[1].strip()).strip()
    return values


def read_env_file_values(env_file: Path, *, missing_ok: bool = False) -> dict[str, str]:
    env_file_path = env_file.expanduser()
    if not display_path_exists(env_file_path, label="env file"):
        if missing_ok:
            return {}
        raise ValueError(f"env file not found: {display_config_path(env_file_path)}")
    return env_text_values(
        read_display_path_text(env_file_path, label="env file"),
        env_file=env_file_path,
    )


def set_env_text_value(text: str, name: str, value: str, *, env_file: Path) -> str:
    """Set one variable. Keep every line that does not set this variable."""
    if not ENV_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"invalid env variable name: {name}")
    lines = text.splitlines(keepends=True)
    matches = [
        index
        for index, line in enumerate(lines)
        if _env_assignment(line, line_number=index + 1, env_file=env_file) == name
    ]
    prefix, suffix, ending = f"{name}=", "", "\n"
    if matches:
        # The last assignment wins, so an earlier one is only an old secret.
        line = lines[matches[-1]]
        content = line.splitlines()[0]
        before, after = content.split("=", 1)
        prefix, suffix = f"{before}=", after[len(strip_env_comment(after)) :]
        ending = line[len(content) :]
    elif lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    for old, new in (("\n", "\\n"), ("\r", "\\r"), ("\t", "\\t")):
        escaped = escaped.replace(old, new)
    for encoded in (value, f"'{value}'", f'"{escaped}"'):
        # Use the first form that reads back as exactly this value.
        line = f"{prefix}{encoded}{suffix}"
        if len(line.splitlines()) != 1:
            continue
        stored = env_text_values(line, env_file=env_file)[name]
        if parse_env_value(stored) == value:
            break
    else:
        raise ValueError(f"the value of {name} has characters that cannot be stored")
    if not matches:
        return "".join([*lines, f"{line}\n"])
    lines[matches[-1]] = f"{line}{ending}"
    return "".join(
        content for index, content in enumerate(lines) if index not in matches[:-1]
    )


def unset_env_text_value(text: str, name: str, *, env_file: Path) -> str:
    return "".join(
        line
        for index, line in enumerate(text.splitlines(keepends=True))
        if _env_assignment(line, line_number=index + 1, env_file=env_file) != name
    )


def configured_env_file(
    *,
    config_dir: Path,
    config_name: str,
    text: str | None = None,
) -> Path | None:
    """Find the env file. ``text`` replaces the main config file on disk."""
    config_file = config_dir / f"{config_name}.yaml"
    if text is not None:
        root = cast(DictConfig, OmegaConf.create(text))
    elif not display_path_exists(config_file, label="config file"):
        return None
    else:
        root = load_config_file(config_file)
    set_config_dir(root, config_dir)
    env_file = OmegaConf.select(root, ENV_FILE_CONFIG_KEY)
    if env_file in (None, ""):
        return None
    if not isinstance(env_file, str):
        raise ValueError(f"{ENV_FILE_CONFIG_KEY} must be a string path")
    env_file_path = Path(env_file).expanduser()
    if env_file_path.is_absolute():
        return env_file_path
    return (config_dir / env_file_path).resolve(strict=False)


def display_config_path(path: PurePath) -> str:
    display_dir = os.environ.get("REPLOY_CONFIG_DISPLAY_DIR")
    if not display_dir:
        if not path.is_absolute():
            return str(path).replace("\\", "/")
        return str(path)
    container_dir = os.environ.get("REPLOY_CONFIG_CONTAINER_DIR", "/config")
    container_dir = container_dir.replace("\\", "/").rstrip("/") or "/"
    path_text = str(path).replace("\\", "/")
    if path_text == container_dir:
        return display_dir
    prefix = container_dir + "/"
    if path_text.startswith(prefix):
        display_dir = display_dir.rstrip("/\\")
        if not display_dir:
            return path_text[len(prefix) :]
        return display_dir + "/" + path_text[len(prefix) :]
    container_parent, container_name = container_dir.rsplit("/", 1)
    display_dir_normalized = display_dir.replace("\\", "/").rstrip("/")
    if "/" in display_dir_normalized:
        display_parent, display_name = display_dir_normalized.rsplit("/", 1)
    else:
        display_parent, display_name = "", display_dir_normalized
    if container_parent and display_name == container_name:
        parent_prefix = container_parent.rstrip("/") + "/"
        if path_text.startswith(parent_prefix):
            relative_path = path_text[len(parent_prefix) :]
            if display_parent in ("", "."):
                return relative_path
            return display_parent + "/" + relative_path
    return str(path)


def file_access_reason(exc: OSError) -> str:
    return exc.strerror or str(exc) or exc.__class__.__name__


def display_path_access_error(
    path: Path,
    exc: OSError,
    *,
    label: str,
) -> ValueError:
    return ValueError(
        f"cannot read {label}: {display_config_path(path)}: "
        f"{file_access_reason(exc)}"
    )


def display_path_exists(path: Path, *, label: str) -> bool:
    try:
        return path.exists()
    except OSError as exc:
        raise display_path_access_error(path, exc, label=label) from exc


def read_display_path_text(path: Path, *, label: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise display_path_access_error(path, exc, label=label) from exc


def load_config_file(path: Path) -> DictConfig:
    try:
        return cast(DictConfig, OmegaConf.load(path))
    except OSError as exc:
        raise display_path_access_error(path, exc, label="config file") from exc


def bootstrap_object_path(
    *,
    config_dir: Path,
    plugin: str,
    kind: BootstrapObjectKind,
    name: str,
) -> Path:
    return config_dir / "arbiter" / kind / plugin / f"{name}.yaml"


def config_group_for_kind(kind: BootstrapObjectKind) -> str:
    return f"arbiter/{kind}"


def config_group_item(plugin: str, name: str) -> str:
    return f"{plugin}/{name}"


def config_file_path(config_dir: Path, config_name: str) -> Path:
    return config_dir / f"{config_name}.yaml"


def plugins_config_file_path(config_dir: Path) -> Path:
    return config_dir / "plugins.yaml"


def add_env_file_setting(text: str) -> str:
    """Set ``arbiter.env_file`` in the main config to the default file."""
    arbiter = parse_yaml(text).get("arbiter")
    if isinstance(arbiter, dict) and "env_file" in arbiter:
        return set_yaml_value(text, ["arbiter", "env_file"], DEFAULT_ENV_FILE_NAME)
    lines = text.splitlines(keepends=True)
    env_line = f"  env_file: {DEFAULT_ENV_FILE_NAME}\n"
    for index, line in enumerate(lines):
        if line.strip() == "arbiter:":
            lines[index + 1 : index + 1] = [env_line]
            return "".join(lines)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] = f"{lines[-1]}\n"
    if lines and lines[-1].strip():
        lines.append("\n")
    lines.extend(["arbiter:\n", env_line])
    return "".join(lines)


def defaults_lines(text: str, *, config_file: Path, config_label: str) -> list[str]:
    lines = text.splitlines(keepends=True)
    if "defaults:\n" not in lines:
        raise ValueError(
            f"{config_label} does not contain a defaults list: "
            f"{display_config_path(config_file)}"
        )
    return lines


def read_defaults_config_lines(config_file: Path, *, config_label: str) -> list[str]:
    if not display_path_exists(config_file, label="config file"):
        raise ValueError(
            f"{config_label} not found: "
            f"{display_config_path(config_file)}; run bootstrap --server first"
        )
    return defaults_lines(
        read_display_path_text(config_file, label="config file"),
        config_file=config_file,
        config_label=config_label,
    )


def find_defaults_group(lines: Sequence[str], group: str) -> tuple[int, int] | None:
    start_index = None
    for index, line in enumerate(lines):
        if line == f"  - {group}: []\n" or line == f"  - {group}:\n":
            start_index = index
            break
    if start_index is None:
        return None
    end_index = len(lines)
    for index in range(start_index + 1, len(lines)):
        if lines[index].startswith("  - "):
            end_index = index
            break
    return start_index, end_index


def insert_defaults_group(lines: list[str], group: str, items: Sequence[str]) -> None:
    if "  - _self_\n" not in lines:
        raise ValueError("defaults list must contain _self_")
    self_index = lines.index("  - _self_\n")
    lines[self_index:self_index] = [
        f"  - {group}:\n",
        *[f"    - {item}\n" for item in items],
    ]


def active_group_items(lines: Sequence[str], group: str) -> list[str]:
    group_span = find_defaults_group(lines, group)
    if group_span is None:
        return []
    start_index, end_index = group_span
    if lines[start_index] == f"  - {group}: []\n":
        return []
    items: list[str] = []
    for line in lines[start_index + 1 : end_index]:
        match = GROUP_SELECTION_PATTERN.match(line.strip())
        if match is not None:
            items.append(match.group("item"))
    return items


def set_group_items(lines: list[str], group: str, items: Sequence[str]) -> bool:
    group_span = find_defaults_group(lines, group)
    unique_items = list(dict.fromkeys(items))
    if group_span is None:
        if not unique_items:
            return False
        insert_defaults_group(lines, group, unique_items)
        return True
    start_index, end_index = group_span
    replacement = (
        []
        if not unique_items
        else [f"  - {group}:\n", *[f"    - {item}\n" for item in unique_items]]
    )
    if lines[start_index:end_index] == replacement:
        return False
    lines[start_index:end_index] = replacement
    return True


def add_group_item(lines: list[str], group: str, item: str) -> bool:
    items = active_group_items(lines, group)
    if item in items:
        return False
    items.append(item)
    return set_group_items(lines, group, items)


def remove_group_item(lines: list[str], group: str, item: str) -> bool:
    items = active_group_items(lines, group)
    if item not in items:
        return False
    return set_group_items(
        lines, group, [existing for existing in items if existing != item]
    )


def active_default_configs(
    lines: Sequence[str],
    *,
    plugin: str,
    kind: BootstrapObjectKind,
) -> list[str]:
    prefix = f"{plugin}/"
    return [
        item.removeprefix(prefix)
        for item in active_group_items(lines, config_group_for_kind(kind))
        if item.startswith(prefix)
    ]

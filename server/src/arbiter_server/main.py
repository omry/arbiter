from __future__ import annotations

import argparse
import ast
import base64
import datetime as dt
import inspect
import json
import logging
import os
import re
import shutil
import sys
import threading
import textwrap
import time
from collections.abc import (
    AsyncGenerator,
    Callable,
    Collection,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import asdict, dataclass, is_dataclass
from contextlib import ExitStack, asynccontextmanager
from ipaddress import ip_address
from pathlib import Path, PurePath
from tempfile import mkstemp
from typing import TYPE_CHECKING, Any, Literal, TextIO, cast
from urllib.parse import parse_qs, quote, unquote, urlparse

from hydra import compose, initialize_config_dir
from hydra.errors import CompactHydraException
from omegaconf import DictConfig, ListConfig, OmegaConf
from omegaconf.errors import InterpolationResolutionError

from .account_listing import AccountListing, list_accounts
from .app import ArbiterApp
from .artifacts import (
    ArtifactConsumed,
    ArtifactExpired,
    ArtifactNotFound,
    ArtifactStore,
    ArtifactUnavailable,
    ClosedArtifactStore,
)
from .cli_errors import print_cli_error
from .blocking import BlockingOperationPool, validate_worker_limit
from .http_work import AdmittedWork, BlockingStreamingResponse, HTTPWork, LoopBridge
from .config import (
    AppConfig,
    ArbiterConfig,
    DeploymentScope,
    ServerTlsSource,
    StorageConfig,
    config_for_display,
    configured_service_names,
    display_config_select,
    display_config_yaml,
    register_configs,
    service_accounts_for,
    service_policies_for,
    set_config_dir,
)
from .file_protection import ensure_runtime_config_permissions
from .errors import ERROR_STATUS, OperationError, log_unexpected
from .plugins import discover_service_plugins, installed_service_names
from .plugin_selection import selected_service_names
from .services import (
    SERVER_API_VERSION,
    SERVER_VERSION,
    ConfigCheckError,
    ConfigCheckIssue,
    OperationCatalog,
    PluginCaller,
    RuntimeRegistry,
    SERVICE_PLUGIN_ENTRY_POINT_GROUP,
    ServicePlugin,
    ServicePluginContext,
    ServicePluginFactory,
    ServiceRuntimeContext,
    administer_service_account,
    check_service_plugin_config,
    service_plugin_runtime_info,
    validate_service_plugin_compatibility,
    validate_service_plugins,
)
from .storage import PluginStorage, default_plugin_data_root, default_server_data_root
from .version import arbiter_server_version, source_info

if TYPE_CHECKING:
    from .live_authority import Caller

LOGGER = logging.getLogger(__name__)
TransportMode = Literal["https"]
HydraConfig = AppConfig | DictConfig
BootstrapObjectKind = Literal["account", "policy"]
CLI_COMMANDS = {
    "serve",
    "config",
    "plugins",
    "bootstrap",
    "env",
    "version",
    "authority",
    "tui",
}
BOOTSTRAP_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ENV_FILE_CONFIG_KEY = "arbiter.env_file"
ENV_REFERENCE_PATTERN = re.compile(r"\$\{oc\.env:(?P<name>[^,}\s]+)(?:,[^}]*)?\}")
ENV_REFERENCE_FULL_VALUE_PATTERN = re.compile(
    r"^\$\{oc\.env:(?P<name>[^,}\s]+)(?:,[^}]*)?\}$"
)
DEFAULT_ENV_FILE_NAME = "../.arbiter.env"
DEFAULT_CONFIG_DIR = "conf"
DEFAULT_SERVER_CONFIG_NAME = "arbiter-server"
CONFIG_FILE_MODE = 0o640
ENV_FILE_MODE = 0o600
API_ROUTE_PREFIX = "/api/v1"
ARTIFACT_ROUTE_PREFIX = f"{API_ROUTE_PREFIX}/artifacts"
_ARTIFACT_ACCESS_PATH = re.compile(re.escape(ARTIFACT_ROUTE_PREFIX) + r"(?:/|$)")
HEALTH_ROUTE = "/_health_"
INLINE_ARTIFACT_MAX_BYTES = 5 * 1024
BUILD_TIME_ENV_VAR = "ARBITER_BUILD_TIME"
GROUP_SELECTION_PATTERN = re.compile(
    r"^\s*-\s*(?P<item>[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?)\s*(?:#.*)?$"
)
MISC_ENV_BLOCK = "miscellaneous"
MAIN_CONFIG_TEMPLATE = """defaults:
# Arbiter composes runtime config from these defaults.
  - arbiter_app_config_schema
  - plugins
  - _self_

arbiter:
  server:
    name: arbiter
    transport: https
    bind:
      host: 127.0.0.1
      port: 8075
      path: ""
    tls:
      source: SELF_SIGNED
  deployment_scope: unknown
  env_file: ../.arbiter.env
  discovery:
    max_account_preview_limit: 25
    max_operation_preview_limit: 25
"""
PLUGINS_CONFIG_TEMPLATE = """defaults:
  - _self_
"""


@dataclass(frozen=True)
class EnvReference:
    name: str
    block: str
    default: str | None = None


@dataclass(frozen=True)
class NativeHTTPServer:
    app: object
    host: str
    port: int
    ssl_certfile: str
    ssl_keyfile: str
    websocket_protocol: type[Any] | None = None
    http_protocol: type[Any] | None = None
    max_headers_bytes: int = 32 * 1024


@dataclass(frozen=True)
class ConfigCheckReport:
    components: tuple["ConfigCheckComponentReport", ...]

    @property
    def summary(self) -> str:
        return "\n".join(self.lines)

    @property
    def lines(self) -> tuple[str, ...]:
        lines = [*_config_check_tree_lines(self.components)]
        for component in self.components:
            lines.extend(component.issue_lines)
        return tuple(lines)

    @property
    def failed(self) -> bool:
        return any(component.status == "fail" for component in self.components)


@dataclass(frozen=True)
class ConfigCheckComponentReport:
    name: str
    account_results: tuple["ConfigCheckAccountResult", ...] = ()
    warnings: tuple[ConfigCheckIssue, ...] = ()
    errors: tuple[ConfigCheckIssue, ...] = ()

    @property
    def status(self) -> str:
        if self.errors:
            return "fail"
        if any(result.status == "fail" for result in self.account_results):
            return "fail"
        if self.warnings:
            return "warn"
        if any(result.status == "warn" for result in self.account_results):
            return "warn"
        return "pass"

    @property
    def lines(self) -> tuple[str, ...]:
        return (*_config_check_tree_lines((self,)), *self.issue_lines)

    @property
    def summary_lines(self) -> tuple[str, ...]:
        return (f"{self.name}: {self.status}",)

    @property
    def issue_lines(self) -> tuple[str, ...]:
        lines: list[str] = []
        issue_lines = [
            ("fail", issue)
            for issue in self.errors
            if not _config_check_issue_has_account(issue)
        ]
        issue_lines.extend(
            ("warn", issue)
            for issue in self.warnings
            if not _config_check_issue_has_account(issue)
        )
        for severity, issue in issue_lines:
            message = _config_check_issue_message(issue)
            message_lines = message.splitlines() or [""]
            lines.append(f"- {severity}: {message_lines[0]}")
            lines.extend(f"  {line}" for line in message_lines[1:])
        return tuple(lines)

    @property
    def table_rows(self) -> tuple["_ConfigCheckTableRow", ...]:
        rows = [
            _ConfigCheckTableRow(
                plugin=self.name,
                account=result.account,
                policy=result.policy or "",
                result=result.status,
                message=result.message or "",
            )
            for result in self.account_results
        ]
        rows.extend(
            _config_check_issue_table_row(
                plugin=self.name,
                result="fail",
                issue=issue,
            )
            for issue in self.errors
            if _config_check_issue_has_account(issue)
        )
        rows.extend(
            _config_check_issue_table_row(
                plugin=self.name,
                result="warn",
                issue=issue,
            )
            for issue in self.warnings
            if _config_check_issue_has_account(issue)
        )
        return tuple(rows)


@dataclass(frozen=True)
class ConfigCheckAccountResult:
    account: str
    status: Literal["pass", "warn", "fail"]
    policy: str | None = None
    message: str | None = None


@dataclass(frozen=True)
class _ConfigCheckTableRow:
    plugin: str
    account: str
    policy: str
    result: Literal["pass", "warn", "fail"]
    message: str


_CONFIG_CHECK_STATUS_COLORS = {
    "pass": "32",
    "warn": "33",
    "fail": "31",
}
_CONFIG_CHECK_COMPONENT_COLOR = "94"
_CONFIG_CHECK_STRUCTURE_COLOR = "90"
_CONFIG_CHECK_COLUMN_SEPARATOR = " │ "
_CONFIG_CHECK_COLUMN_SEPARATOR_PATTERN = r" [|│] "
_CONFIG_CHECK_PROGRESS_FRAMES = ("|", "/", "-", "\\")
_CONFIG_ACTIVATION_ENABLED_ICON = "✓"
_CONFIG_ACTIVATION_DISABLED_ICON = "✗"


def _config_check_color_enabled(output: object) -> bool:
    color = os.environ.get("ARBITER_COLOR", "").lower()
    if color == "always":
        return True
    if color == "never":
        return False
    if os.environ.get("NO_COLOR"):
        return False
    isatty = getattr(output, "isatty", None)
    return bool(callable(isatty) and isatty())


def _config_check_progress_enabled(output: object) -> bool:
    isatty = getattr(output, "isatty", None)
    return bool(callable(isatty) and isatty())


def _config_check_progress_mode(
    output: object,
    *,
    live: bool,
) -> Literal["off", "line", "spinner"]:
    if _config_check_progress_enabled(output):
        return "spinner"
    if live:
        return "line"
    return "off"


def _config_check_unicode_tree_enabled(output: object) -> bool:
    encoding = getattr(output, "encoding", None)
    if not isinstance(encoding, str) or not encoding:
        return True
    try:
        "├──└──│".encode(encoding)
    except UnicodeEncodeError:
        return False
    except LookupError:
        return True
    return True


def _color_config_check_status(status: str) -> str:
    color = _CONFIG_CHECK_STATUS_COLORS.get(status)
    if color is None:
        return status
    return f"\033[{color}m{status}\033[0m"


def _color_config_check_message(status: str, message: str) -> str:
    color = _CONFIG_CHECK_STATUS_COLORS.get(status)
    if color is None or not message:
        return message
    return f"\033[{color}m{message}\033[0m"


def _color_config_check_structure(status: str, value: str) -> str:
    if not value:
        return value
    return f"\033[{_CONFIG_CHECK_STRUCTURE_COLOR}m{value}\033[0m"


def _color_config_check_component(component: str, status: str | None = None) -> str:
    color = _CONFIG_CHECK_STATUS_COLORS.get(status or "")
    if color is None:
        color = _CONFIG_CHECK_COMPONENT_COLOR
    return f"\033[{color}m{component}\033[0m"


def _activation_status_icon(*, enabled: bool, color: bool) -> str:
    icon = (
        _CONFIG_ACTIVATION_ENABLED_ICON if enabled else _CONFIG_ACTIVATION_DISABLED_ICON
    )
    if not color:
        return icon
    status = "pass" if enabled else "fail"
    color_code = _CONFIG_CHECK_STATUS_COLORS[status]
    return f"\033[{color_code}m{icon}\033[0m"


def _format_activation_plugin_status(
    plugin: str,
    *,
    enabled: bool,
    color: bool,
) -> str:
    return f"{_activation_status_icon(enabled=enabled, color=color)} {plugin}"


def _format_activation_account_row(
    account: str,
    *,
    installed_plugins: Sequence[str],
    active_plugins: Sequence[str],
    color: bool,
) -> str:
    active_plugin_set = set(active_plugins)
    plugin_statuses = [
        _format_activation_plugin_status(
            plugin,
            enabled=plugin in active_plugin_set,
            color=color,
        )
        for plugin in installed_plugins
    ]
    return f"  {account}: {'  '.join(plugin_statuses)}"


class _ConfigCheckProgress:
    def __init__(
        self,
        output: object,
        *,
        color: bool,
        mode: Literal["off", "line", "spinner"],
        interval: float = 0.1,
    ) -> None:
        self._output = output
        self._color = color
        self._mode = mode
        self._interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._label: str | None = None
        self._lock = threading.Lock()

    def start(self, component: str, account: str | None = None) -> None:
        if self._mode == "off":
            return
        self.finish()
        self._label = f"{component}/{account}" if account is not None else component
        if self._mode == "line":
            self._write_line()
            return
        self._stop.clear()
        self._write_frame(_CONFIG_CHECK_PROGRESS_FRAMES[0])
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def finish(self) -> None:
        if self._mode == "off":
            return
        if self._mode == "line":
            self._label = None
            return
        thread = self._thread
        if thread is not None:
            self._stop.set()
            thread.join()
            self._thread = None
        if self._label is not None:
            with self._lock:
                self._write("\r\033[2K")
            self._label = None

    def _run(self) -> None:
        frame_index = 1
        while not self._stop.wait(self._interval):
            self._write_frame(
                _CONFIG_CHECK_PROGRESS_FRAMES[
                    frame_index % len(_CONFIG_CHECK_PROGRESS_FRAMES)
                ]
            )
            frame_index += 1

    def _write_frame(self, frame: str) -> None:
        label = self._label
        if label is None:
            return
        if self._color:
            label = _color_config_check_component(label)
        with self._lock:
            self._write(f"\r\033[2K{label}: testing {frame}")

    def _write_line(self) -> None:
        label = self._label
        if label is None:
            return
        if self._color:
            label = _color_config_check_component(label)
        self._write(f"{label}: testing\n")

    def _write(self, value: str) -> None:
        write = getattr(self._output, "write", None)
        if callable(write):
            write(value)
        flush = getattr(self._output, "flush", None)
        if callable(flush):
            flush()


def _color_config_check_line(
    line: str, *, continuation_status: str | None = None
) -> str:
    match = re.fullmatch(r"([^:]+): (pass|warn|fail)", line)
    if match is not None:
        return (
            f"{_color_config_check_component(match.group(1), match.group(2))}"
            f"{_color_config_check_structure(match.group(2), ': ')}"
            f"{_color_config_check_status(match.group(2))}"
        )
    match = re.fullmatch(r"([A-Za-z0-9_.-]+)", line)
    if match is not None:
        return _color_config_check_component(match.group(1))
    match = re.fullmatch(r"([├└]── )([A-Za-z0-9_.-]+)", line)
    if match is not None:
        return f"{match.group(1)}{_color_config_check_component(match.group(2))}"
    match = re.fullmatch(
        rf"((?:│   |    )?[├└]── )([^|│]*?)"
        rf"({_CONFIG_CHECK_COLUMN_SEPARATOR_PATTERN})"
        rf"(pass|warn|fail)( *[|│] )(.*)",
        line,
    )
    if match is not None:
        return (
            f"{_color_config_check_structure(match.group(4), match.group(1))}"
            f"{_color_config_check_component(match.group(2).rstrip(), match.group(4))}"
            f"{match.group(2)[len(match.group(2).rstrip()):]}"
            f"{_color_config_check_structure(match.group(4), match.group(3))}"
            f"{_color_config_check_status(match.group(4))}"
            f"{_color_config_check_structure(match.group(4), match.group(5))}"
            f"{_color_config_check_message(match.group(4), match.group(6))}"
        )
    match = re.fullmatch(
        rf"((?:│   |    )?[├└]── )([^|│]*?)"
        rf"({_CONFIG_CHECK_COLUMN_SEPARATOR_PATTERN})(pass|warn|fail)",
        line,
    )
    if match is not None:
        label = match.group(2)
        trimmed_label = label.rstrip()
        return (
            f"{_color_config_check_structure(match.group(4), match.group(1))}"
            f"{_color_config_check_component(trimmed_label, match.group(4))}"
            f"{label[len(trimmed_label):]}"
            f"{_color_config_check_structure(match.group(4), match.group(3))}"
            f"{_color_config_check_status(match.group(4))}"
        )
    match = re.fullmatch(
        rf"([^|│]*?)({_CONFIG_CHECK_COLUMN_SEPARATOR_PATTERN})"
        rf"(pass|warn|fail)( *[|│] )(.*)",
        line,
    )
    if match is not None:
        return (
            f"{_color_config_check_component(match.group(1).rstrip(), match.group(3))}"
            f"{match.group(1)[len(match.group(1).rstrip()):]}"
            f"{_color_config_check_structure(match.group(3), match.group(2))}"
            f"{_color_config_check_status(match.group(3))}"
            f"{_color_config_check_structure(match.group(3), match.group(4))}"
            f"{_color_config_check_message(match.group(3), match.group(5))}"
        )
    match = re.fullmatch(
        rf"([^|│]*?)({_CONFIG_CHECK_COLUMN_SEPARATOR_PATTERN})(pass|warn|fail)",
        line,
    )
    if match is not None:
        return (
            f"{_color_config_check_component(match.group(1).rstrip(), match.group(3))}"
            f"{match.group(1)[len(match.group(1).rstrip()):]}"
            f"{_color_config_check_structure(match.group(3), match.group(2))}"
            f"{_color_config_check_status(match.group(3))}"
        )
    match = re.fullmatch(r"(pass|warn|fail)( +[|│] .*[|│] )(.*)", line)
    if match is not None:
        return (
            f"{_color_config_check_status(match.group(1))}"
            f"{_color_config_check_structure(match.group(1), match.group(2))}"
            f"{_color_config_check_message(match.group(1), match.group(3))}"
        )
    match = re.fullmatch(r"(pass|warn|fail)( +[|│] .*)", line)
    if match is not None:
        return (
            f"{_color_config_check_status(match.group(1))}"
            f"{_color_config_check_structure(match.group(1), match.group(2))}"
        )
    match = re.fullmatch(r"(- )(pass|warn|fail):(.*)", line)
    if match is not None:
        return (
            f"{_color_config_check_structure(match.group(2), match.group(1))}"
            f"{_color_config_check_status(match.group(2))}"
            f"{_color_config_check_structure(match.group(2), ':')}"
            f"{_color_config_check_message(match.group(2), match.group(3))}"
        )
    if continuation_status is not None:
        match = re.fullmatch(r"(\s+)(.*)", line)
        if match is not None:
            return (
                f"{match.group(1)}"
                f"{_color_config_check_message(continuation_status, match.group(2))}"
            )
    return line


def _config_check_line_status(line: str) -> Literal["pass", "warn", "fail"] | None:
    match = re.search(
        rf"(?:^|{_CONFIG_CHECK_COLUMN_SEPARATOR_PATTERN})"
        rf"(pass|warn|fail)(?:$|{_CONFIG_CHECK_COLUMN_SEPARATOR_PATTERN})",
        line,
    )
    if match is None:
        return None
    return cast(Literal["pass", "warn", "fail"], match.group(1))


def _config_check_worst_status(
    statuses: Iterable[str],
) -> Literal["pass", "warn", "fail"]:
    worst: Literal["pass", "warn", "fail"] = "pass"
    for status in statuses:
        if status == "fail":
            return "fail"
        if status == "warn":
            worst = "warn"
    return worst


def _config_check_tree_lines(
    components: Sequence[ConfigCheckComponentReport],
    *,
    unicode_tree: bool = True,
    width: int | None = None,
) -> tuple[str, ...]:
    if not components:
        return ()
    last_branch = "└──" if unicode_tree else "`--"
    mid_branch = "├──" if unicode_tree else "|--"
    mid_prefix = "│   " if unicode_tree else "|   "
    column_separator = _CONFIG_CHECK_COLUMN_SEPARATOR if unicode_tree else " | "

    server_components = tuple(
        component for component in components if component.name == "server"
    )
    plugin_components = tuple(
        component for component in components if component.name != "server"
    )
    tree_rows: list[tuple[str, str, str]] = [
        ("server", component.status, "") for component in server_components
    ]
    if plugin_components:
        tree_rows.append(
            (
                "Plugins",
                _config_check_worst_status(
                    component.status for component in plugin_components
                ),
                "",
            )
        )
    for plugin_index, component in enumerate(plugin_components):
        plugin_is_last = plugin_index == len(plugin_components) - 1
        plugin_branch = last_branch if plugin_is_last else mid_branch
        row_prefix = "    " if plugin_is_last else mid_prefix
        tree_rows.append((f"{plugin_branch} {component.name}", component.status, ""))
        plugin_rows = component.table_rows
        for index, row in enumerate(plugin_rows):
            branch = last_branch if index == len(plugin_rows) - 1 else mid_branch
            tree_rows.append(
                (
                    f"{row_prefix}{branch} {_config_check_row_account_policy(row)}",
                    row.result,
                    row.message,
                )
            )
    label_width = max(len(label) for label, _, _ in tree_rows)
    status_width = max(len(status) for _, status, _ in tree_rows)
    lines: list[str] = []
    for label, status, message in tree_rows:
        lines.extend(
            _format_config_check_tree_row(
                label=label,
                status=status,
                message=message,
                label_width=label_width,
                status_width=status_width,
                column_separator=column_separator,
                width=width,
            )
        )
    return tuple(lines)


def _format_config_check_tree_row(
    *,
    label: str,
    status: str,
    message: str,
    label_width: int,
    status_width: int,
    column_separator: str,
    width: int | None,
) -> tuple[str, ...]:
    prefix = f"{label:<{label_width}}{column_separator}{status:<{status_width}}"
    if not message:
        return (prefix.rstrip(),)
    message_prefix = f"{prefix}{column_separator}"
    continuation_prefix = " " * len(message_prefix)
    if width is None or width <= len(message_prefix) + 1:
        return tuple(
            ((message_prefix if index == 0 else continuation_prefix) + line).rstrip()
            for index, line in enumerate(message.splitlines())
        )
    wrapped: list[str] = []
    available = max(1, width - len(message_prefix))
    for index, message_line in enumerate(message.splitlines() or [""]):
        line_parts = textwrap.wrap(
            message_line,
            width=available,
            break_long_words=True,
            break_on_hyphens=False,
        ) or [""]
        for part_index, part in enumerate(line_parts):
            prefix_for_part = (
                message_prefix
                if index == 0 and part_index == 0
                else continuation_prefix
            )
            wrapped.append(f"{prefix_for_part}{part}".rstrip())
    return tuple(wrapped)


def _config_check_row_account_policy(row: _ConfigCheckTableRow) -> str:
    return row.account if not row.policy else f"{row.account}/{row.policy}"


def _config_check_issue_has_account(issue: ConfigCheckIssue) -> bool:
    return issue.account is not None


def _config_check_issue_table_row(
    *,
    plugin: str,
    result: Literal["warn", "fail"],
    issue: ConfigCheckIssue,
) -> _ConfigCheckTableRow:
    account = issue.account
    if account is None:
        raise ValueError("config check issue table rows require an account")
    return _ConfigCheckTableRow(
        plugin=plugin,
        account=account,
        policy=issue.policy or "",
        result=result,
        message=issue.message,
    )


def _color_config_check_lines(
    lines: Sequence[str],
    *,
    color: bool,
) -> tuple[str, ...]:
    if not color:
        return tuple(lines)
    colored: list[str] = []
    continuation_status: Literal["pass", "warn", "fail"] | None = None
    for line in lines:
        status = _config_check_line_status(line)
        colored.append(
            _color_config_check_line(
                line,
                continuation_status=continuation_status if status is None else None,
            )
        )
        if status is not None:
            continuation_status = status
        elif not line.startswith(" "):
            continuation_status = None
    return tuple(colored)


def _config_check_output_width(output: object) -> int | None:
    columns = _config_check_columns_env()
    if columns is not None:
        return columns
    isatty = getattr(output, "isatty", None)
    if not callable(isatty) or not isatty():
        return None
    return shutil.get_terminal_size(fallback=(120, 24)).columns


def _config_check_columns_env() -> int | None:
    try:
        columns = int(os.environ.get("COLUMNS", ""))
    except ValueError:
        return None
    if columns < 20:
        return None
    return columns


def _config_check_issue_message(issue: ConfigCheckIssue) -> str:
    subject_parts = []
    if issue.account is not None:
        subject_parts.append(f"account={issue.account}")
    if issue.policy is not None:
        subject_parts.append(f"policy={issue.policy}")
    if not subject_parts:
        return issue.message
    return f"{' '.join(subject_parts)}: {issue.message}"


def _service_plugin_map(
    service_plugins: Sequence[ServicePlugin],
) -> dict[str, ServicePlugin]:
    validate_service_plugins(service_plugins)
    return {service_plugin.name: service_plugin for service_plugin in service_plugins}


def _configured_service_plugins(
    cfg: HydraConfig,
    service_plugins: Sequence[ServicePlugin],
) -> list[ServicePlugin]:
    available_plugins = _service_plugin_map(service_plugins)
    active_service_plugins: list[ServicePlugin] = []
    for service_name in configured_service_names(cfg.arbiter.account):
        service_plugin = available_plugins.get(service_name)
        if service_plugin is None:
            raise RuntimeError(
                f"configured service plugin is not installed: {service_name}"
            )
        active_service_plugins.append(service_plugin)
    return active_service_plugins


def build_app(
    cfg: HydraConfig,
    service_plugins: Sequence[ServicePlugin] | None = None,
    runtime_dependencies: dict[str, object] | None = None,
) -> ArbiterApp:
    available_plugins = (
        discover_service_plugins(names=configured_service_names(cfg.arbiter.account))
        if service_plugins is None
        else service_plugins
    )
    active_service_plugins = _configured_service_plugins(cfg, available_plugins)
    shared_runtime_dependencies = runtime_dependencies or {}
    runtimes: dict[str, object] = {}
    for service_plugin in active_service_plugins:
        accounts = service_accounts_for(cfg, service_plugin.name)
        if accounts is None:
            raise RuntimeError(
                f"service config is not configured: {service_plugin.name}"
            )
        policies = service_policies_for(cfg, service_plugin.name)
        runtime_context = _service_runtime_context(
            cfg, service_plugin, shared_runtime_dependencies
        )
        runtimes[service_plugin.name] = service_plugin.build_runtime(
            accounts=accounts,
            policies=policies,
            context=runtime_context,
        )
    _configure_sent_message_appender(cfg, runtimes)
    return ArbiterApp(RuntimeRegistry(runtimes))


def _service_runtime_context(
    cfg: HydraConfig,
    service_plugin: ServicePlugin,
    dependencies: Mapping[str, object] | None = None,
) -> ServiceRuntimeContext:
    shared = dict(dependencies or {})
    plugin_dependencies = {
        **shared,
        "plugin_storage": PluginStorage(
            plugin_name=service_plugin.name,
            root=_plugin_data_root(_storage_config(cfg)).expanduser().absolute(),
        ),
    }
    artifact_store = shared.get("artifact_store")
    if isinstance(artifact_store, ArtifactStore | ClosedArtifactStore):
        plugin_dependencies["artifact_store"] = artifact_store.for_plugin(
            service_plugin.name
        )
    return ServiceRuntimeContext(dependencies=plugin_dependencies)


@dataclass(frozen=True)
class _SentCopyDestination:
    account: str
    folder: str


class _IMAPSentMessageAppender:
    def __init__(
        self,
        *,
        imap_accounts: Mapping[str, object],
        imap_runtime: object,
    ) -> None:
        self._imap_accounts = imap_accounts
        self._imap_runtime = imap_runtime

    def _destination_from_config(
        self,
        *,
        account: str,
        folder: str | None,
    ) -> _SentCopyDestination:
        imap_config = self._imap_accounts.get(account)
        if imap_config is None:
            raise ValueError(f"matching IMAP account is not configured: {account}")

        folders = _config_mapping_value(imap_config, "folders")
        if folder is not None:
            return _SentCopyDestination(account=account, folder=folder)

        sent_folders = [
            folder_name
            for folder_name, folder_config in sorted(folders.items())
            if _folder_kind_value(folder_config) == "SENT"
        ]
        if len(sent_folders) == 1:
            return _SentCopyDestination(account=account, folder=sent_folders[0])
        if not sent_folders:
            raise ValueError(
                f"IMAP account has no folder configured with kind=SENT: {account}"
            )
        raise ValueError(
            f"IMAP account has multiple folders configured with kind=SENT: {account}"
        )

    def check_destination(
        self,
        *,
        account: str,
        folder: str | None,
    ) -> _SentCopyDestination:
        destination = self._destination_from_config(account=account, folder=folder)
        check_sent_copy = getattr(self._imap_runtime, "check_sent_copy", None)
        if not callable(check_sent_copy):
            raise RuntimeError("IMAP runtime does not support sent-copy checks")
        check_sent_copy(account=destination.account, folder=destination.folder)
        return destination

    def resolve_destination(
        self,
        *,
        account: str,
        folder: str | None,
    ) -> _SentCopyDestination:
        return self.check_destination(account=account, folder=folder)

    def append_sent_message(
        self,
        *,
        account: str,
        folder: str,
        message_bytes: bytes,
    ) -> None:
        append_sent_message = getattr(self._imap_runtime, "append_sent_message", None)
        if not callable(append_sent_message):
            raise RuntimeError("IMAP runtime does not support sent-copy append")
        append_sent_message(
            account=account,
            folder=folder,
            message_bytes=message_bytes,
        )


def _configure_sent_message_appender(
    cfg: HydraConfig,
    runtimes: Mapping[str, object],
) -> None:
    smtp_runtime = runtimes.get("smtp")
    configure = getattr(smtp_runtime, "configure_sent_message_appender", None)
    if not callable(configure):
        return
    imap_runtime = runtimes.get("imap")
    imap_accounts = service_accounts_for(cfg, "imap")
    if imap_runtime is None or imap_accounts is None:
        return
    configure(
        _IMAPSentMessageAppender(
            imap_accounts=imap_accounts,
            imap_runtime=imap_runtime,
        )
    )


def _config_mapping_value(config: object, key: str) -> Mapping[str, object]:
    value = config.get(key, {}) if isinstance(config, Mapping) else getattr(config, key)
    if isinstance(value, Mapping):
        return value
    raise TypeError(f"config value must be a mapping: {key}")


def _folder_kind_value(folder_config: object) -> str | None:
    kind = (
        folder_config.get("kind")
        if isinstance(folder_config, Mapping)
        else getattr(folder_config, "kind", None)
    )
    if kind is None:
        return None
    value = getattr(kind, "value", kind)
    return str(value)


def _storage_config(cfg: HydraConfig) -> StorageConfig | Any | None:
    if OmegaConf.is_config(cfg):
        return OmegaConf.select(cast(Any, cfg), "arbiter.storage")
    return getattr(cfg.arbiter, "storage", None)


def _plugin_data_root(storage_config: StorageConfig | Any | None) -> Path:
    if storage_config is None:
        return default_plugin_data_root()
    if OmegaConf.is_config(storage_config):
        plugin_data_dir = OmegaConf.select(cast(Any, storage_config), "plugin_data_dir")
    else:
        plugin_data_dir = getattr(storage_config, "plugin_data_dir", None)
    if plugin_data_dir is not None:
        return Path(str(plugin_data_dir)).expanduser().resolve()
    return default_plugin_data_root()


def _server_data_root(storage_config: StorageConfig | Any | None) -> Path:
    if storage_config is None:
        return default_server_data_root()
    if OmegaConf.is_config(storage_config):
        server_data_dir = OmegaConf.select(cast(Any, storage_config), "server_data_dir")
    else:
        server_data_dir = getattr(storage_config, "server_data_dir", None)
    if server_data_dir is not None:
        return Path(str(server_data_dir)).expanduser().resolve()
    return default_server_data_root()


def _server_tls_source(cfg: HydraConfig) -> ServerTlsSource:
    source = cfg.arbiter.server.tls.source
    if isinstance(source, ServerTlsSource):
        return source
    source_value = str(source)
    try:
        return ServerTlsSource[source_value]
    except KeyError:
        return ServerTlsSource(source_value)


def _server_tls_config_string(cfg: HydraConfig, key: str) -> str | None:
    value = (
        OmegaConf.select(cast(Any, cfg), f"arbiter.server.tls.{key}")
        if OmegaConf.is_config(cfg)
        else getattr(cfg.arbiter.server.tls, key, None)
    )
    if value in (None, ""):
        return None
    return str(value)


def _server_tls_default_dir(cfg: HydraConfig) -> Path:
    return _server_data_root(_storage_config(cfg)) / "tls"


def _server_tls_default_cert_file(cfg: HydraConfig) -> Path:
    return _server_tls_default_dir(cfg) / "arbiter-self-signed.crt"


def _server_tls_default_key_file(cfg: HydraConfig) -> Path:
    return _server_tls_default_dir(cfg) / "arbiter-self-signed.key"


def _server_tls_configured_files(cfg: HydraConfig) -> tuple[Path, Path]:
    cert_file = _server_tls_config_string(cfg, "cert_file")
    key_file = _server_tls_config_string(cfg, "key_file")
    if cert_file is None or key_file is None:
        raise ValueError(
            "arbiter.server.tls.cert_file and key_file are required "
            "when arbiter.server.tls.source=CERT_FILES"
        )
    cert_path = Path(cert_file).expanduser().resolve()
    key_path = Path(key_file).expanduser().resolve()
    if not cert_path.is_file():
        raise ValueError(f"TLS certificate file not found: {cert_path}")
    if not key_path.is_file():
        raise ValueError(f"TLS private key file not found: {key_path}")
    _ensure_tls_private_key_permissions(key_path)
    return cert_path, key_path


def _server_tls_self_signed_files(cfg: HydraConfig) -> tuple[Path, Path]:
    cert_file = _server_tls_config_string(cfg, "cert_file")
    key_file = _server_tls_config_string(cfg, "key_file")
    cert_path = (
        Path(cert_file).expanduser().resolve()
        if cert_file is not None
        else _server_tls_default_cert_file(cfg)
    )
    key_path = (
        Path(key_file).expanduser().resolve()
        if key_file is not None
        else _server_tls_default_key_file(cfg)
    )
    return cert_path, key_path


def _ensure_tls_private_key_permissions(path: Path) -> None:
    if os.name == "nt":
        return
    mode = path.stat().st_mode
    if mode & 0o077:
        raise ValueError(f"TLS private key must not be group/world accessible: {path}")


def _server_tls_subject_names(cfg: HydraConfig) -> tuple[str, ...]:
    names = {
        "localhost",
        str(cfg.arbiter.server.bind.host),
        str(cfg.arbiter.server.public.host),
    }
    public_base_url = str(cfg.arbiter.server.public.base_url)
    if "${" not in public_base_url:
        parsed = urlparse(public_base_url)
        if parsed.hostname:
            names.add(parsed.hostname)
    return tuple(sorted(name for name in names if name and name != "0.0.0.0"))


def _generate_self_signed_tls_certificate(
    *,
    cert_path: Path,
    key_path: Path,
    names: Sequence[str],
) -> None:
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "self-signed TLS certificates require the cryptography package"
        ) from exc

    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        cert_path.parent.chmod(0o700)
        key_path.parent.chmod(0o700)

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.timezone.utc)
    subject_name = names[0] if names else "localhost"
    subject = issuer = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, subject_name)]
    )
    san_entries: list[x509.GeneralName] = []
    for name in names:
        try:
            san_entries.append(x509.IPAddress(ip_address(name)))
        except ValueError:
            san_entries.append(x509.DNSName(name))
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .sign(key, hashes.SHA256())
    )
    key_bytes = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_bytes = certificate.public_bytes(serialization.Encoding.PEM)
    _write_bytes_with_mode(key_path, key_bytes, 0o600)
    _write_bytes_with_mode(cert_path, cert_bytes, 0o644)


def _write_bytes_with_mode(path: Path, content: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = mkstemp(
        prefix=f".{path.name}.",
        dir=path.parent,
    )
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


def _server_tls_files(
    cfg: HydraConfig,
    *,
    generate_self_signed: bool,
) -> tuple[Path, Path]:
    source = _server_tls_source(cfg)
    if source == ServerTlsSource.CERT_FILES:
        return _server_tls_configured_files(cfg)
    if source != ServerTlsSource.SELF_SIGNED:
        raise ValueError(f"unsupported Arbiter TLS source: {source}")
    cert_path, key_path = _server_tls_self_signed_files(cfg)
    if cert_path.exists() and key_path.exists():
        _ensure_tls_private_key_permissions(key_path)
        return cert_path, key_path
    if not generate_self_signed:
        return cert_path, key_path
    _generate_self_signed_tls_certificate(
        cert_path=cert_path,
        key_path=key_path,
        names=_server_tls_subject_names(cfg),
    )
    return cert_path, key_path


def _csv_or_none(values: list[str]) -> str:
    return ",".join(values) if values else "none"


def _service_accounts_summary(cfg: HydraConfig) -> str:
    summaries: list[str] = []
    for service_name in configured_service_names(cfg.arbiter.account):
        accounts = cfg.arbiter.account.get(service_name, {})
        account_names = sorted(str(account_name) for account_name in accounts)
        summaries.append(f"{service_name}:{_csv_or_none(account_names)}")
    return ";".join(summaries) if summaries else "none"


def _server_url(cfg: HydraConfig) -> str:
    return _server_base_url(cfg)


def _server_base_url(cfg: HydraConfig) -> str:
    public_base_url = cfg.arbiter.server.public.base_url.strip()
    if "${" in public_base_url:
        public_port = str(cfg.arbiter.server.public.port)
        if "${" in public_port:
            public_port = str(cfg.arbiter.server.bind.port)
        public_base_url = (
            f"{cfg.arbiter.server.public.scheme}://"
            f"{cfg.arbiter.server.public.host}:"
            f"{public_port}"
        )
    if not public_base_url:
        raise ValueError("arbiter.server.public.base_url must be non-empty")
    if urlparse(public_base_url).scheme != "https":
        raise ValueError("arbiter.server.public.base_url must use https")
    return public_base_url.rstrip("/")


def _artifact_base_url(cfg: HydraConfig) -> str:
    return f"{_server_base_url(cfg)}{ARTIFACT_ROUTE_PREFIX}"


def _deployment_scope_value(deployment_scope: DeploymentScope | str) -> str:
    if isinstance(deployment_scope, DeploymentScope):
        return deployment_scope.value
    return str(deployment_scope)


def log_startup_summary(cfg: HydraConfig) -> None:
    active_services = configured_service_names(cfg.arbiter.account)

    LOGGER.info(
        "Arbiter starting version=%s deployment_scope=%s transport=%s bind=%s:%s%s "
        "url=%s services=%s service_accounts=%s",
        arbiter_server_version(),
        _deployment_scope_value(cfg.arbiter.deployment_scope),
        cfg.arbiter.server.transport,
        cfg.arbiter.server.bind.host,
        cfg.arbiter.server.bind.port,
        cfg.arbiter.server.bind.path,
        _server_url(cfg),
        _csv_or_none(active_services),
        _service_accounts_summary(cfg),
    )
    LOGGER.warning(
        "Caller authentication is absent: every reachable client can use all "
        "configured accounts and permitted operations. Use only trusted local clients."
    )
    host = str(cfg.arbiter.server.bind.host)
    try:
        local_bind = ip_address(host).is_loopback
    except ValueError:
        local_bind = False
    if not local_bind:
        LOGGER.warning(
            "Arbiter bind address %s is not a literal loopback address. "
            "Remote/shared access is unsupported until authentication exists. "
            "For Docker, check the host published address: an internal wildcard "
            "bind does not establish host exposure; publish only to 127.0.0.1.",
            host,
        )


def _installed_plugin_summary(
    service_plugins: Sequence[ServicePlugin] | None = None,
) -> str:
    names = (
        installed_service_names()
        if service_plugins is None
        else service_plugin_names(service_plugins)
    )
    return ", ".join(names) if names else "none"


def ensure_runnable_config(
    cfg: HydraConfig,
    service_plugins: Sequence[ServicePlugin] | None = None,
) -> None:
    if not configured_service_names(cfg.arbiter.account):
        raise ValueError(
            "config must define at least one service account before Arbiter can run\n"
            f"currently installed arbiter plugins: "
            f"{_installed_plugin_summary(service_plugins)}\n"
            "use `arbiter-server --config-dir DIR bootstrap --plugin PLUGIN "
            "--account NAME` to create an account config"
        )


def check_config(
    cfg: HydraConfig,
    service_plugins: Sequence[ServicePlugin] | None = None,
) -> ConfigCheckReport:
    return config_check_report(cfg, service_plugins=service_plugins)


def config_check_summary(
    cfg: HydraConfig,
    service_plugins: Sequence[ServicePlugin] | None = None,
) -> str:
    return config_check_report(cfg, service_plugins=service_plugins).summary


def _account_policy_name(account_config: object) -> str | None:
    policy = (
        account_config.get("policy")
        if isinstance(account_config, Mapping)
        else getattr(account_config, "policy", None)
    )
    return None if policy is None else str(policy)


def _format_live_check_message(message: object) -> str:
    if isinstance(message, bytes):
        return message.decode("utf-8", errors="replace")
    if isinstance(message, BaseException):
        if not message.args:
            return str(message)
        return ": ".join(_format_live_check_message(arg) for arg in message.args)
    if isinstance(message, tuple):
        return ": ".join(_format_live_check_message(item) for item in message)
    if isinstance(message, list):
        return ", ".join(_format_live_check_message(item) for item in message)
    if isinstance(message, str):
        decoded = _format_legacy_byte_string_message(message)
        if decoded is not None:
            return decoded
    return str(message)


def _format_legacy_byte_string_message(message: str) -> str | None:
    if "b'" not in message and 'b"' not in message:
        return None
    try:
        value = ast.literal_eval(message)
    except (SyntaxError, ValueError):
        return None
    if isinstance(value, bytes):
        return _format_live_check_message(value)
    if isinstance(value, tuple | list) and any(
        isinstance(item, bytes) for item in value
    ):
        return _format_live_check_message(value)
    return None


def _call_live_account_tests(
    test_accounts: Callable[..., object],
    *,
    progress: Callable[[str], None] | None,
) -> object:
    if progress is None:
        return test_accounts()
    signature = inspect.signature(test_accounts)
    accepts_progress = "progress" in signature.parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )
    if not accepts_progress:
        return test_accounts()
    return test_accounts(progress=progress)


def _live_account_test_result(
    *,
    account_name: str,
    account_config: object,
    result: object,
) -> ConfigCheckAccountResult:
    policy = _account_policy_name(account_config)
    if not isinstance(result, Mapping):
        return ConfigCheckAccountResult(
            account=account_name,
            policy=policy,
            status="fail",
            message=f"live account test result must be a mapping: {type(result).__name__}",
        )
    status = str(result.get("status", "failed"))
    if status == "ok":
        return ConfigCheckAccountResult(
            account=account_name,
            policy=policy,
            status="pass",
            message=_format_live_check_message(
                result.get("message") or "live account check passed"
            ),
        )
    severity: Literal["warn", "fail"] = (
        "warn" if status in {"skipped", "warn", "warning"} else "fail"
    )
    reason = result.get("message") or result.get("reason")
    if reason is None:
        reason = f"live account test {status}"
    reason = _format_live_check_message(reason)
    return ConfigCheckAccountResult(
        account=account_name,
        policy=policy,
        status=severity,
        message=reason,
    )


def _live_config_check_report(
    app: ArbiterApp,
    *,
    cfg: HydraConfig,
    service_plugin: ServicePlugin,
    progress: Callable[[str], None] | None = None,
) -> ConfigCheckComponentReport:
    runtime = app.runtime_registry.require_object(service_plugin.name)
    test_accounts = getattr(runtime, "test_accounts", None)
    if not callable(test_accounts):
        return ConfigCheckComponentReport(
            name=service_plugin.name,
            warnings=(
                ConfigCheckIssue(
                    message="runtime does not implement live account tests"
                ),
            ),
        )
    accounts = service_accounts_for(cfg, service_plugin.name) or {}
    try:
        test_results = _call_live_account_tests(test_accounts, progress=progress)
    except Exception as exc:
        return ConfigCheckComponentReport(
            name=service_plugin.name,
            errors=(ConfigCheckIssue(message=_format_live_check_message(exc)),),
        )
    if not isinstance(test_results, Mapping):
        return ConfigCheckComponentReport(
            name=service_plugin.name,
            errors=(
                ConfigCheckIssue(
                    message=(
                        "live account tests must return a mapping: "
                        f"{type(test_results).__name__}"
                    )
                ),
            ),
        )
    account_results: list[ConfigCheckAccountResult] = []
    for account_name, account_config in sorted(accounts.items()):
        result = test_results.get(account_name)
        if result is None:
            account_results.append(
                ConfigCheckAccountResult(
                    account=str(account_name),
                    policy=_account_policy_name(account_config),
                    status="fail",
                    message="live account test result is missing",
                )
            )
            continue
        account_results.append(
            _live_account_test_result(
                account_name=str(account_name),
                account_config=account_config,
                result=result,
            )
        )
    return ConfigCheckComponentReport(
        name=service_plugin.name,
        account_results=tuple(account_results),
    )


def _account_policy_pair_results(
    accounts: Mapping[str, object],
    policies: Mapping[str, object],
) -> tuple[ConfigCheckAccountResult, ...]:
    results: list[ConfigCheckAccountResult] = []
    for account_name, account_config in sorted(accounts.items()):
        policy = _account_policy_name(account_config)
        if policy is None:
            results.append(
                ConfigCheckAccountResult(
                    account=str(account_name),
                    status="fail",
                    message="account policy is missing",
                )
            )
        elif policy not in policies:
            results.append(
                ConfigCheckAccountResult(
                    account=str(account_name),
                    policy=policy,
                    status="fail",
                    message="account references an unknown policy",
                )
            )
        else:
            results.append(
                ConfigCheckAccountResult(
                    account=str(account_name),
                    policy=policy,
                    status="pass",
                    message="account/policy pair valid",
                )
            )
    return tuple(results)


def _merge_config_check_component_reports(
    base: ConfigCheckComponentReport,
    extra: ConfigCheckComponentReport,
) -> ConfigCheckComponentReport:
    return ConfigCheckComponentReport(
        name=base.name,
        account_results=extra.account_results,
        warnings=(*base.warnings, *extra.warnings),
        errors=(*base.errors, *extra.errors),
    )


def config_check_components(
    cfg: HydraConfig,
    service_plugins: Sequence[ServicePlugin] | None = None,
    *,
    live: bool = False,
    target_plugin: str | None = None,
    progress: Callable[[str, str | None], None] | None = None,
) -> Iterator[ConfigCheckComponentReport]:
    def start_progress(component: str, account: str | None = None) -> None:
        if progress is not None:
            progress(component, account)

    start_progress("server")
    try:
        ensure_runnable_config(cfg, service_plugins=service_plugins)
        available_service_plugins = (
            discover_service_plugins(
                names=configured_service_names(cfg.arbiter.account)
            )
            if service_plugins is None
            else service_plugins
        )
        active_service_plugins = _configured_service_plugins(
            cfg,
            available_service_plugins,
        )
    except Exception as exc:
        yield ConfigCheckComponentReport(
            name="server",
            errors=(ConfigCheckIssue(message=str(exc)),),
        )
        return

    # Only the selected plugin runs checks. Strict SMTP Sent copies also
    # need the matching IMAP runtime for local policy validation.
    targets = [
        plugin
        for plugin in active_service_plugins
        if target_plugin is None or plugin.name == target_plugin
    ]
    if not targets:
        yield ConfigCheckComponentReport(
            name="server",
            errors=(
                ConfigCheckIssue(
                    message=f"Unknown configured plugin {target_plugin!r}"
                ),
            ),
        )
        return
    service_errors = False
    service_components: list[ConfigCheckComponentReport] = []
    for service_plugin in targets:
        accounts = service_accounts_for(cfg, service_plugin.name)
        if accounts is None:
            service_errors = True
            service_components.append(
                ConfigCheckComponentReport(
                    name=service_plugin.name,
                    errors=(
                        ConfigCheckIssue(
                            message=(
                                "service config is not configured: "
                                f"{service_plugin.name}"
                            )
                        ),
                    ),
                )
            )
            continue
        policies = service_policies_for(cfg, service_plugin.name)
        account_results = _account_policy_pair_results(accounts, policies)
        if any(result.status == "fail" for result in account_results):
            service_errors = True
        try:
            warnings = check_service_plugin_config(
                service_plugin,
                accounts=accounts,
                policies=policies,
            )
        except ConfigCheckError as exc:
            service_errors = True
            service_components.append(
                ConfigCheckComponentReport(
                    name=service_plugin.name,
                    account_results=account_results,
                    errors=exc.issues,
                )
            )
            continue
        except Exception as exc:
            service_errors = True
            service_components.append(
                ConfigCheckComponentReport(
                    name=service_plugin.name,
                    account_results=account_results,
                    errors=(ConfigCheckIssue(message=str(exc)),),
                )
            )
            continue
        service_components.append(
            ConfigCheckComponentReport(
                name=service_plugin.name,
                account_results=account_results,
                warnings=tuple(warnings),
            )
        )

    server_error = False
    server_component = ConfigCheckComponentReport(name="server")
    if not service_errors:
        try:
            build_server(
                cfg,
                service_plugins=active_service_plugins,
                prepare_tls=False,
            )
        except Exception as exc:
            server_error = True
            server_component = ConfigCheckComponentReport(
                name="server",
                errors=(ConfigCheckIssue(message=str(exc)),),
            )
    if service_errors or server_error or not live:
        yield server_component
        yield from service_components
        return

    try:
        app = build_app(cfg, service_plugins=active_service_plugins)
    except Exception as exc:
        yield ConfigCheckComponentReport(
            name="server",
            errors=(ConfigCheckIssue(message=str(exc)),),
        )
        return

    yield server_component
    service_components_by_name = {
        component.name: component for component in service_components
    }
    for service_plugin in targets:
        component = service_components_by_name[service_plugin.name]
        start_progress(service_plugin.name)

        def account_progress(
            account_name: str,
            *,
            plugin_name: str = service_plugin.name,
        ) -> None:
            start_progress(plugin_name, account_name)

        live_component = _live_config_check_report(
            app,
            cfg=cfg,
            service_plugin=service_plugin,
            progress=account_progress,
        )
        yield _merge_config_check_component_reports(component, live_component)


def config_check_report(
    cfg: HydraConfig,
    service_plugins: Sequence[ServicePlugin] | None = None,
    *,
    live: bool = False,
) -> ConfigCheckReport:
    return ConfigCheckReport(
        components=tuple(
            config_check_components(
                cfg,
                service_plugins=service_plugins,
                live=live,
            )
        )
    )


def service_plugin_names(
    service_plugins: Sequence[ServicePlugin] | None = None,
) -> list[str]:
    if service_plugins is None:
        return installed_service_names()
    validate_service_plugins(service_plugins)
    return sorted(service_plugin.name for service_plugin in service_plugins)


def service_plugin_infos(
    service_plugins: Sequence[ServicePlugin] | None = None,
) -> list[dict[str, str]]:
    plugins = discover_service_plugins() if service_plugins is None else service_plugins
    validate_service_plugins(plugins)
    return [
        {
            "name": info.name,
            "version": info.version,
            "server_api_version": info.server_api_version,
        }
        for info in sorted(
            (service_plugin_runtime_info(service_plugin) for service_plugin in plugins),
            key=lambda plugin_info: plugin_info.name,
        )
    ]


def runtime_version_info(
    service_plugins: Sequence[ServicePlugin] | None = None,
    *,
    deployment_scope: DeploymentScope | str = DeploymentScope.unknown,
) -> dict[str, object]:
    source = source_info()
    build_time = os.environ.get(BUILD_TIME_ENV_VAR) or None
    if isinstance(deployment_scope, DeploymentScope):
        deployment_scope_value = deployment_scope.value
    else:
        deployment_scope_value = deployment_scope
    return {
        "server": {
            "version": SERVER_VERSION,
            "api_version": SERVER_API_VERSION,
        },
        "deployment_scope": deployment_scope_value,
        "source": {
            "commit": source.commit,
            "dirty": source.dirty,
            "build_time": build_time,
        },
        "plugins": service_plugin_infos(service_plugins),
    }


def _print_runtime_version_info(
    service_plugins: Sequence[ServicePlugin] | None = None,
    *,
    as_json: bool,
) -> None:
    version_info = runtime_version_info(service_plugins)
    if as_json:
        print(json.dumps(version_info))
        return

    server_info = cast(dict[str, str], version_info["server"])
    print(f"server {server_info['version']} (api {server_info['api_version']})")
    deployment_scope = version_info["deployment_scope"]
    if deployment_scope in {
        DeploymentScope.staged.value,
        DeploymentScope.installed.value,
    }:
        print(f"deployment scope {deployment_scope}")
    source = cast(dict[str, object], version_info["source"])
    if source["commit"] is not None:
        dirty = " dirty" if source["dirty"] else ""
        print(f"source {source['commit']}{dirty}")
    print("plugins:")
    plugins = cast(list[dict[str, str]], version_info["plugins"])
    if not plugins:
        print("  none")
        return
    for plugin in plugins:
        print(
            f"  {plugin['name']} {plugin['version']} "
            f"(server api {plugin['server_api_version']})"
        )


def _jsonable(value: object) -> object:
    if is_dataclass(value) and not isinstance(value, type):
        return _jsonable(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set):
        return [_jsonable(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, str | int | float | bool):
        return enum_value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _native_response(payload: object, *, status_code: int = 200) -> object:
    from starlette.responses import JSONResponse

    return JSONResponse(_jsonable(payload), status_code=status_code)


def _native_error_payload(
    *,
    code: str,
    message: str,
    details: Mapping[str, object] | None = None,
) -> dict[str, object]:
    error: dict[str, object] = {
        "code": code,
        "message": message,
    }
    if details:
        error["details"] = dict(details)
    return {"error": error}


def _native_error_response(
    *,
    status_code: int,
    code: str,
    message: str,
    details: Mapping[str, object] | None = None,
) -> object:
    return _native_response(
        _native_error_payload(code=code, message=message, details=details),
        status_code=status_code,
    )


def _native_exception_response(
    exc: BaseException,
    *,
    validation_status_code: int = 400,
) -> object:
    if isinstance(exc, OperationError):
        from starlette.responses import Response

        body = json.dumps(
            exc.to_dict(),
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return Response(
            body,
            status_code=ERROR_STATUS[exc.code],
            media_type="application/json",
        )
    if isinstance(exc, ArtifactConsumed):
        return _native_error_response(
            status_code=410,
            code="artifact_consumed",
            message="Artifact is no longer available.",
        )
    if isinstance(exc, ArtifactExpired):
        return _native_error_response(
            status_code=410,
            code="artifact_expired",
            message="Artifact has expired.",
        )
    if isinstance(exc, ArtifactNotFound):
        return _native_error_response(
            status_code=404,
            code="artifact_not_found",
            message="Artifact was not found.",
        )
    if isinstance(exc, KeyError):
        return _native_error_response(
            status_code=404,
            code="not_found",
            message=str(exc.args[0]) if exc.args else str(exc),
        )
    if isinstance(exc, ValueError):
        message = str(exc)
        status_code = 404 if message.startswith("unknown ") else validation_status_code
        code = "not_found" if status_code == 404 else "validation_error"
        return _native_error_response(
            status_code=status_code,
            code=code,
            message=message,
        )
    log_unexpected(LOGGER, exc)
    return _native_error_response(
        status_code=500,
        code="internal_error",
        message="Internal Arbiter server error.",
    )


def _operation_details_payload(
    catalog: OperationCatalog,
    operation_ref: str,
    *,
    artifact_store: ArtifactStore | ClosedArtifactStore,
) -> object:
    details = catalog.describe_operation(operation_ref)
    plugin = details.get("capability", "")
    description = str(details.get("description", ""))
    return {
        "id": details["id"],
        "plugin": plugin,
        "name": details["name"],
        "summary": description,
        "description": description,
        "input_schema": details["input_schema"],
        "output_schema": {},
        "artifact_policy": {
            "inline_max_bytes": INLINE_ARTIFACT_MAX_BYTES,
            "max_artifact_bytes": artifact_store.max_artifact_bytes,
            "max_artifact_storage_bytes": artifact_store.max_artifact_storage_bytes,
            "max_artifact_count": artifact_store.max_artifact_count,
            "supports_uploads": False,
            **(
                {"available": False}
                if isinstance(artifact_store, ClosedArtifactStore)
                else {}
            ),
        },
    }


def _operation_response_payload(
    result: object,
    *,
    plugin: str,
    artifact_store: ArtifactStore | ClosedArtifactStore,
) -> dict[str, object]:
    json_result = _jsonable(result)
    if isinstance(artifact_store, ClosedArtifactStore):
        _refuse_returned_files(json_result, plugin=plugin)
    return {
        "result": json_result,
        "artifacts": _operation_artifacts(
            json_result, plugin=plugin, artifact_store=artifact_store
        ),
        "warnings": [],
    }


def _refuse_returned_files(result: object, *, plugin: str) -> None:
    """Files are closed, so no reference to one should leave at any depth.

    This catches the mistake of a plugin, by the names that a delivery uses. It
    is not what keeps files in: without an open store there is no route to one.
    """
    waiting = [result]
    while waiting:
        item = waiting.pop()
        if isinstance(item, Mapping):
            links = [item.get(name) for name in ("url", "content_url")]
            if item.get("delivery") == "arbiter_artifact" or any(
                isinstance(link, str) and f"{ARTIFACT_ROUTE_PREFIX}/" in link
                for link in links
            ):
                # The plugin has done its work, so do not invite a repetition.
                raise ArtifactUnavailable(plugin, replay="unsafe")
            waiting.extend(item.values())
        elif isinstance(item, list):
            waiting.extend(item)


def _operation_artifacts(
    result: object,
    *,
    plugin: str,
    artifact_store: ArtifactStore | ClosedArtifactStore,
) -> list[dict[str, object]]:
    if not isinstance(result, Mapping):
        return []
    candidates: list[object] = []
    if "artifact" in result:
        candidates.append(result["artifact"])
    artifact_items = result.get("artifacts")
    if isinstance(artifact_items, Sequence) and not isinstance(
        artifact_items,
        str | bytes | bytearray,
    ):
        candidates.extend(artifact_items)
    artifacts: list[dict[str, object]] = []
    seen: set[str] = set()
    for candidate in candidates:
        artifact = _native_artifact_from_descriptor(
            candidate,
            plugin=plugin,
            artifact_store=artifact_store,
        )
        if artifact is None:
            continue
        artifact_id = str(artifact["id"])
        if artifact_id in seen:
            continue
        seen.add(artifact_id)
        artifacts.append(artifact)
    return artifacts


def _native_artifact_from_descriptor(
    descriptor: object,
    *,
    plugin: str,
    artifact_store: ArtifactStore | ClosedArtifactStore,
) -> dict[str, object] | None:
    if not isinstance(descriptor, Mapping):
        return None
    artifact_id = _string_or_none_value(descriptor.get("id"))
    nonce = _artifact_nonce_from_url(_string_or_none_value(descriptor.get("url")))
    if artifact_id is None or nonce is None:
        return None
    if isinstance(artifact_store, ClosedArtifactStore):
        raise ArtifactUnavailable(plugin, replay="unsafe")
    content_type = _string_or_none_value(descriptor.get("content_type"))
    size = descriptor.get("size")
    sha256 = _string_or_none_value(descriptor.get("sha256"))
    if not isinstance(size, int) or size < 0 or sha256 is None:
        return None

    artifact: dict[str, object] = {
        "id": artifact_id,
        "name": descriptor.get("filename"),
        "mime_type": content_type or "application/octet-stream",
        "size": size,
        "sha256": sha256,
        "content_url": _native_artifact_content_url(artifact_id, nonce),
    }
    handling = descriptor.get("handling")
    if isinstance(handling, Mapping) and handling.get("prefer_inline") is False:
        return artifact
    inline = _inline_artifact_payload(
        artifact_id,
        nonce,
        artifact_store=artifact_store,
    )
    if inline is not None:
        artifact["inline"] = inline
    return artifact


def _artifact_nonce_from_url(url: str | None) -> str | None:
    if url is None:
        return None
    values = parse_qs(urlparse(url).query).get("nonce", [])
    if not values or values[0] == "":
        return None
    return values[0]


def _inline_artifact_payload(
    artifact_id: str,
    nonce: str,
    *,
    artifact_store: ArtifactStore,
) -> dict[str, object] | None:
    try:
        artifact = artifact_store.inspect(artifact_id, nonce)
    except (ArtifactConsumed, ArtifactExpired, ArtifactNotFound):
        return None
    if artifact.size > INLINE_ARTIFACT_MAX_BYTES:
        return None
    try:
        content = artifact.path.read_bytes()
    except OSError:
        return None
    if len(content) > INLINE_ARTIFACT_MAX_BYTES:
        return None
    if _is_textual_artifact_content_type(artifact.content_type):
        try:
            return {
                "encoding": "utf-8",
                "data": content.decode("utf-8"),
            }
        except UnicodeDecodeError:
            pass
    return {
        "encoding": "base64",
        "data": base64.b64encode(content).decode("ascii"),
    }


def _is_textual_artifact_content_type(content_type: str) -> bool:
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type.startswith("text/"):
        return True
    return (
        media_type
        in {
            "application/json",
            "application/ld+json",
            "application/xml",
            "application/yaml",
            "application/x-yaml",
            "application/toml",
            "application/javascript",
        }
        or media_type.endswith("+json")
        or media_type.endswith("+xml")
    )


def _string_or_none_value(value: object) -> str | None:
    return value if isinstance(value, str) and value != "" else None


def _config_field_string(config: object, field_name: str) -> str:
    if isinstance(config, Mapping):
        value = config.get(field_name, "")
    else:
        value = getattr(config, field_name, "")
    return value if isinstance(value, str) else ""


def _native_plugin_capability(
    catalog: OperationCatalog,
    plugin: str,
) -> Mapping[str, object] | None:
    capabilities = cast(
        Sequence[Mapping[str, object]],
        catalog.describe_capabilities(
            operation_preview_limit=0,
            account_preview_limit=0,
        )["capabilities"],
    )
    for capability in capabilities:
        if capability.get("id") == plugin:
            return capability
    return None


def _native_plugin_payload(
    catalog: OperationCatalog,
    plugin: str,
) -> dict[str, object]:
    capability = _native_plugin_capability(catalog, plugin)
    if capability is None:
        raise KeyError(f"unknown plugin: {plugin}")
    return {
        "id": capability["id"],
        "summary": capability.get("description", ""),
    }


def _native_account_summary_payload(
    *,
    plugin: str,
    account: str,
    account_config: object,
) -> dict[str, object]:
    return {
        "plugin": plugin,
        "account": account,
        "description": _config_field_string(account_config, "description"),
        "guidance": _config_field_string(account_config, "guidance"),
        "policy": _account_policy_name(account_config),
    }


def _visible_accounts(
    cfg: HydraConfig, plugin: str, visible: Collection[tuple[str, str]] | None
) -> Mapping[Any, Any] | None:
    """The accounts of one plugin. ``visible`` limits them for one caller."""
    accounts = service_accounts_for(cfg, plugin)
    if accounts is None or visible is None:
        return accounts
    return {
        account: config
        for account, config in accounts.items()
        if (plugin, str(account)) in visible
    } or None


def _native_plugin_accounts_payload(
    cfg: HydraConfig,
    plugin: str,
    visible: Collection[tuple[str, str]] | None = None,
) -> dict[str, object]:
    accounts = _visible_accounts(cfg, plugin, visible)
    if accounts is None:
        raise KeyError(f"unknown plugin or no accounts configured: {plugin}")
    return {
        "plugin": plugin,
        "accounts": [
            _native_account_summary_payload(
                plugin=plugin,
                account=str(account),
                account_config=account_config,
            )
            for account, account_config in sorted(accounts.items())
        ],
    }


def _native_policy_payload(
    cfg: HydraConfig,
    catalog: OperationCatalog,
    plugin: str,
    policy: str,
    visible: Collection[tuple[str, str]] | None = None,
) -> dict[str, object]:
    policies = service_policies_for(cfg, plugin)
    accounts = _visible_accounts(cfg, plugin, visible) or {}
    if policy not in policies or (
        visible is not None
        and policy not in {_account_policy_name(value) for value in accounts.values()}
    ):
        raise KeyError(f"unknown policy: {plugin}/{policy}")
    return {
        "kind": "policy",
        "plugin": plugin,
        "policy": policy,
        "rules": catalog.public_config_projection(plugin, "policy", policies[policy]),
    }


def _native_account_detail_payload(
    cfg: HydraConfig,
    catalog: OperationCatalog,
    plugin: str,
    account: str,
    visible: Collection[tuple[str, str]] | None = None,
) -> dict[str, object]:
    accounts = _visible_accounts(cfg, plugin, visible)
    if accounts is None or account not in accounts:
        raise KeyError(f"unknown account: {plugin}/{account}")
    account_config = accounts[account]
    policy = _account_policy_name(account_config)
    policy_payload = None
    if policy is not None:
        policy_payload = _native_policy_payload(cfg, catalog, plugin, policy)
    return {
        "kind": "account",
        "plugin": plugin,
        "account": account,
        "description": _config_field_string(account_config, "description"),
        "guidance": _config_field_string(account_config, "guidance"),
        "config": catalog.public_config_projection(plugin, "account", account_config),
        "policy": policy_payload,
    }


class _RequestBodyTooLarge(ValueError):
    pass


def _check_operation_content_length(request: object, *, max_body_bytes: int) -> None:
    http_request = cast(Any, request)
    content_length = http_request.headers.get("content-length")
    if content_length is not None:
        declared = content_length.strip()
        if not declared.isascii() or not declared.isdecimal():
            raise ValueError("Content-Length must be a nonnegative integer")
        # Compare decimal strings without allocating an arbitrarily large int.
        declared = declared.lstrip("0") or "0"
        maximum = str(max_body_bytes)
        if (len(declared), declared) > (len(maximum), maximum):
            raise _RequestBodyTooLarge


async def _read_operation_body(request: object, *, max_body_bytes: int) -> bytearray:
    http_request = cast(Any, request)
    body = bytearray()
    async for chunk in http_request.stream():
        if len(body) + len(chunk) > max_body_bytes:
            raise _RequestBodyTooLarge
        body.extend(chunk)
    return body


def _parse_operation_arguments(body: bytearray) -> Mapping[str, Any]:
    from json import JSONDecodeError

    try:
        payload = json.loads(body)
    except JSONDecodeError as exc:
        raise ValueError("request body must be valid JSON") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("request body must be a JSON object")
    args = payload.get("args", {})
    if args is None:
        args = {}
    if not isinstance(args, Mapping):
        raise ValueError("operation args must be a JSON object")
    return cast(Mapping[str, Any], args)


def _native_artifact_content_url(artifact_id: str, nonce: str) -> str:
    encoded_id = quote(artifact_id, safe="")
    encoded_nonce = quote(nonce, safe="")
    return f"{ARTIFACT_ROUTE_PREFIX}/{encoded_id}?nonce={encoded_nonce}"


def _attachment_content_disposition(filename: str | None) -> str:
    if filename is None:
        return "attachment"
    fallback = "".join(char if 0x20 <= ord(char) <= 0x7E else "_" for char in filename)
    fallback = fallback.replace("\\", "\\\\").replace('"', '\\"')
    encoded = quote(filename, safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


def _create_native_http_app(
    *,
    cfg: HydraConfig,
    catalog: OperationCatalog,
    service_plugins: Sequence[ServicePlugin],
    deployment_scope: DeploymentScope | str,
    artifact_store: ArtifactStore | ClosedArtifactStore,
    private_artifact_routes: bool,
    max_request_body_bytes: int,
    max_blocking_workers: int,
) -> object:
    import asyncio

    from starlette.applications import Starlette
    from starlette.requests import ClientDisconnect, Request
    from starlette.responses import Response
    from starlette.routing import Route
    from .enrollment import (
        EnrollmentRequests,
        MAX_ADVERTISEMENT_BYTES,
        REGISTRATION_TIMEOUT,
    )

    operation_pool = BlockingOperationPool(max_blocking_workers)
    http_work = HTTPWork(operation_pool)
    enrollment_requests = EnrollmentRequests(cfg.arbiter.limits.max_pending_enrollments)
    from .live_authority import add_grant
    from .pairing import PairingResponder
    from .pairing_carrier import PairingChannel, http_protocol_factory, protocol_factory
    from .limits import NativeTransportLimitsConfig

    native_limits = NativeTransportLimitsConfig(
        **{
            name: getattr(cfg.arbiter.limits.native_transport, name)
            for name in NativeTransportLimitsConfig.__dataclass_fields__
        }
    )
    pairing_responder = PairingResponder(enrollment_requests, native_limits)

    async def continue_pairing(channel: PairingChannel) -> None:
        await channel.prove(
            _server_data_root(_storage_config(cfg)) / "authority", enrollment_accounts
        )

    async def continue_control(carrier: Any) -> None:
        from .control_tls import ControlTLS

        channel = await ControlTLS.accept(
            carrier, _server_data_root(_storage_config(cfg)) / "authority"
        )
        from .enrollment_receipt import dispatch

        await dispatch(channel, _server_data_root(_storage_config(cfg)) / "authority")

    def enrollment_accounts() -> set[tuple[str, str]]:
        return {
            (plugin, str(account))
            for plugin in configured_service_names(cfg.arbiter.account)
            for account in (service_accounts_for(cfg, plugin) or {})
        }

    configured = frozenset(enrollment_accounts())

    def enrollment_control(
        command: str, arguments: dict[str, object]
    ) -> dict[str, object]:
        if command == "grant-add":
            return add_grant(
                _server_data_root(_storage_config(cfg)) / "authority",
                arguments,
                enrollment_accounts(),
            )
        return enrollment_requests.control(
            command,
            arguments,
            enrollment_accounts(),
            root=_server_data_root(_storage_config(cfg)) / "authority",
        )

    @asynccontextmanager
    async def lifespan(_app: object) -> AsyncGenerator[None, None]:
        from .authority import running_instance
        from .local_control import running

        root = _server_data_root(_storage_config(cfg)) / "authority"
        with ExitStack() as instance:
            instance.enter_context(running_instance(root))
            release_instance = instance.pop_all().close
            try:
                pairing_responder.handoff_instance(release_instance)
            except BaseException:
                release_instance()
                raise
            try:
                enrollment_requests.reset()
                async with running(root, enrollment_control):
                    yield
            finally:
                try:
                    enrollment_requests.reset()
                finally:
                    try:
                        http_work.close()
                    finally:
                        pairing_responder.close()

    async def register_enrollment(request: Request) -> object:
        limit = min(MAX_ADVERTISEMENT_BYTES, max_request_body_bytes)

        def register(bridge: LoopBridge) -> object:
            enrollment_requests.require_open()
            _check_operation_content_length(request, max_body_bytes=limit)
            body = bridge.call(
                asyncio.wait_for(
                    _read_operation_body(request, max_body_bytes=limit),
                    REGISTRATION_TIMEOUT,
                )
            )
            try:
                pending = enrollment_requests.register(body, version=2)
            except OperationError as exc:
                if exc.code != "validation_error":
                    raise
                raise OperationError(
                    "validation_error",
                    "Invalid enrollment format. Update the client for v2 enrollment; "
                    "keep saved identities and use resume for a previously committed enrollment.",
                    transient="no",
                    replay="safe",
                ) from exc
            return _native_response(
                {
                    "selector": pending.advertisement.selector,
                    "request_digest": pending.advertisement.digest,
                    "status": "pending",
                }
            )

        try:
            return await http_work.run(register)
        except _RequestBodyTooLarge:
            return _native_error_response(
                status_code=413,
                code="validation_error",
                message="Enrollment advertisement exceeds the size limit.",
            )
        except (ClientDisconnect, asyncio.TimeoutError):
            return _native_error_response(
                status_code=400,
                code="validation_error",
                message="Enrollment advertisement was not received completely in time.",
            )
        except Exception as exc:
            return _native_exception_response(exc)

    async def health(_request: Request) -> object:
        return _native_response({"status": "ok"})

    # Each lookup sees the catalog and the accounts that its caller may see. The
    # public API passes the complete catalog and no limit.
    Visible = Collection[tuple[str, str]] | None

    def info(_request: Request, _catalog: OperationCatalog, _visible: Visible) -> Any:
        version_info = runtime_version_info(
            service_plugins,
            deployment_scope=deployment_scope,
        )
        server_info = cast(Mapping[str, object], version_info["server"])
        return {
            "name": "arbiter",
            "version": server_info["version"],
            "api_version": server_info["api_version"],
            "deployment_scope": version_info["deployment_scope"],
            "source": version_info["source"],
        }

    def plugins(_request: Request, catalog: OperationCatalog, _visible: Visible) -> Any:
        return {
            "plugins": [
                {"id": capability.name, "summary": capability.description}
                for capability in catalog.descriptors()
            ]
        }

    def plugin_details(
        request: Request, catalog: OperationCatalog, _visible: Visible
    ) -> Any:
        return _native_plugin_payload(catalog, request.path_params["plugin_id"])

    def plugin_accounts(
        request: Request, _catalog: OperationCatalog, visible: Visible
    ) -> Any:
        return _native_plugin_accounts_payload(
            cfg, request.path_params["plugin_id"], visible
        )

    def account_details(
        request: Request, catalog: OperationCatalog, visible: Visible
    ) -> Any:
        return _native_account_detail_payload(
            cfg,
            catalog,
            request.path_params["plugin_id"],
            request.path_params["account"],
            visible,
        )

    def policy_details(
        request: Request, catalog: OperationCatalog, visible: Visible
    ) -> Any:
        return _native_policy_payload(
            cfg,
            catalog,
            request.path_params["plugin_id"],
            request.path_params["policy"],
            visible,
        )

    def plugin_operations(
        request: Request, catalog: OperationCatalog, _visible: Visible
    ) -> Any:
        plugin = request.path_params["plugin_id"]
        payload = catalog.info(kind="ops", plugin=plugin)
        operations = cast(Sequence[Mapping[str, object]], payload["operations"])
        return {
            "plugin": plugin,
            "operations": [
                {
                    "id": operation["id"],
                    "summary": operation.get("description", ""),
                    "when_to_use": operation.get("description", ""),
                }
                for operation in operations
            ],
        }

    def operation_details(
        request: Request, catalog: OperationCatalog, _visible: Visible
    ) -> Any:
        return _operation_details_payload(
            catalog,
            request.path_params["operation_id"],
            artifact_store=artifact_store,
        )

    lookups = {
        "/info": info,
        "/plugins": plugins,
        "/plugins/{plugin_id}": plugin_details,
        "/plugins/{plugin_id}/accounts": plugin_accounts,
        "/plugins/{plugin_id}/accounts/{account}": account_details,
        "/plugins/{plugin_id}/policies/{policy}": policy_details,
        "/plugins/{plugin_id}/operations": plugin_operations,
        "/operations/{operation_id}": operation_details,
    }

    def public_lookup(lookup: Callable[..., Any]) -> Callable[..., Any]:
        async def endpoint(request: Request) -> object:
            try:
                return _native_response(lookup(request, catalog, None))
            except Exception as exc:
                return _native_exception_response(exc)

        return endpoint

    def private_lookup(lookup: Callable[..., Any]) -> Callable[..., Any]:
        async def endpoint(request: Request) -> object:
            # A missing caller is an error here. It never means everything.
            caller, work = (
                request.scope["arbiter.caller"],
                request.scope["arbiter.work"],
            )
            operation = request.path_params.get("operation_id")
            plugin = (
                request.path_params.get("plugin_id")
                if operation is None
                else operation.partition(":")[0]
            )

            def answer(bridge: LoopBridge) -> object:
                try:
                    visible = bridge.call(caller.token.discover(configured, plugin))
                except OperationError as exc:
                    return _native_exception_response(exc)
                try:
                    return _native_response(
                        lookup(request, catalog.scoped(visible), visible)
                    )
                except Exception as exc:
                    return private_failure(request, exc)

            return await work.run(answer)

        return endpoint

    async def invoke_operation(request: Request) -> object:
        return await run_operation(request, http_work)

    async def invoke_private_operation(request: Request) -> object:
        caller = request.scope["arbiter.caller"]
        # Before the body: some account that has this operation. After it: the
        # exact account, and the operation with what the caller has for it.
        # A plugin describes itself for it, so that belongs on the worker.
        # The token itself belongs to the event loop.
        work = request.scope["arbiter.work"]
        visible = caller.token.visible(configured)

        def refusal(_bridge: LoopBridge) -> object | None:
            try:
                known = catalog.scoped(visible).has_operation(
                    request.path_params["operation_id"]
                )
            except Exception as exc:
                return private_failure(request, exc)
            return None if known else hidden(request)

        if (refused := await work.run(refusal)) is not None:
            return refused
        return await run_operation(request, work, caller)

    def hidden(_request: Request, _exc: Exception | None = None) -> Any:
        """The one reply for everything that this caller may not know about."""
        return _native_error_response(
            status_code=404, code="not_found", message="Not found."
        )

    def private_failure(request: Request, exc: Exception) -> Any:
        """A plugin failed to describe itself. Its text can name something."""
        if isinstance(exc, (KeyError, ValueError)):
            return hidden(request)
        log_unexpected(LOGGER, exc)
        return _native_error_response(
            status_code=500,
            code="internal_error",
            message="Internal Arbiter server error.",
        )

    async def run_operation(
        request: Request, work: HTTPWork | AdmittedWork, caller: Caller | None = None
    ) -> object:
        operation_id_value = request.path_params["operation_id"]
        try:
            _check_operation_content_length(
                request, max_body_bytes=max_request_body_bytes
            )
        except _RequestBodyTooLarge:
            return _native_error_response(
                status_code=413,
                code="validation_error",
                message="Operation request body exceeds the configured size limit.",
                details={"max_request_body_bytes": max_request_body_bytes},
            )
        except Exception as exc:
            return _native_exception_response(exc)

        def invoke_and_prepare_response(bridge: LoopBridge) -> object:
            try:
                body = bridge.call(
                    _read_operation_body(request, max_body_bytes=max_request_body_bytes)
                )
                args = _parse_operation_arguments(body)
            except ClientDisconnect:
                return _native_error_response(
                    status_code=400,
                    code="validation_error",
                    message="Client disconnected before completing the request body.",
                )
            except _RequestBodyTooLarge:
                return _native_error_response(
                    status_code=413,
                    code="validation_error",
                    message="Operation request body exceeds the configured size limit.",
                    details={"max_request_body_bytes": max_request_body_bytes},
                )
            except Exception as exc:
                return _native_exception_response(exc)
            try:
                plugin = operation_id_value.partition(":")[0]
                view, enter, plugin_caller = catalog, None, None
                if caller is not None:
                    token = caller.token
                    grants = bridge.call(
                        token.bind(plugin, args.get("account"), configured)
                    )
                    try:
                        view = catalog.scoped(grants)
                    except Exception as exc:
                        return private_failure(request, exc)
                    if not view.has_operation(operation_id_value):
                        return hidden(request)
                    plugin_caller = PluginCaller(
                        caller.server_id,
                        caller.agent_id,
                        caller.enrollment_id,
                        cast(str, args["account"]),
                    )

                    def enter() -> None:
                        bridge.call(token.enter())

                result = view.invoke_operation(
                    operation_id_value, args, enter=enter, caller=plugin_caller
                )
                return _native_response(
                    _operation_response_payload(
                        result, plugin=plugin, artifact_store=artifact_store
                    )
                )
            except Exception as exc:
                return _native_exception_response(exc, validation_status_code=422)

        try:
            return await work.run(invoke_and_prepare_response)
        except Exception as exc:
            return _native_exception_response(exc, validation_status_code=422)

    open_store = cast(ArtifactStore, artifact_store)

    def artifact_work(request: Request) -> HTTPWork | AdmittedWork:
        # A private request already owns a worker.
        return request.scope.get("arbiter.work", http_work)

    async def artifact_content(request: Request) -> object:
        artifact_id = request.path_params["artifact_id"]
        nonce = request.query_params.get("nonce", "")
        if not nonce:
            return _native_error_response(
                status_code=404,
                code="artifact_not_found",
                message="Artifact was not found.",
            )

        def content_response(artifact: Any, *, attachment: bool) -> Response:
            response = Response(status_code=200, media_type=artifact.content_type)
            if attachment and artifact.filename is not None:
                response.headers["Content-Disposition"] = (
                    _attachment_content_disposition(artifact.filename)
                )
            elif attachment:
                response.headers["Content-Disposition"] = "attachment"
            response.headers["Content-Length"] = str(artifact.size)
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Digest"] = f"sha-256={artifact.sha256}"
            response.headers["X-Arbiter-Artifact-SHA256"] = artifact.sha256
            return response

        def prepare_content() -> tuple[Response, Generator[bytes, None, None]]:
            artifact = open_store.open_once(artifact_id, nonce)

            def content_chunks() -> Generator[bytes, None, None]:
                with artifact.path.open("rb") as handle:
                    while chunk := handle.read(64 * 1024):
                        yield chunk

            return content_response(artifact, attachment=True), content_chunks()

        try:
            if request.method == "HEAD":
                return await artifact_work(request).run(
                    lambda _bridge: content_response(
                        open_store.inspect(artifact_id, nonce), attachment=False
                    )
                )
            return BlockingStreamingResponse(
                artifact_work(request),
                prepare_content,
                lambda exc: cast(Response, _native_exception_response(exc)),
            )
        except Exception as exc:
            return _native_exception_response(exc)

    # Without a store that is open, no path to a file exists at all.
    artifact_routes = (
        [
            Route(
                f"{ARTIFACT_ROUTE_PREFIX}/{{artifact_id}}",
                artifact_content,
                methods=["GET", "HEAD"],
            ),
        ]
        if isinstance(artifact_store, ArtifactStore)
        else []
    )

    application = Starlette(
        lifespan=lifespan,
        routes=[
            Route(HEALTH_ROUTE, health, methods=["GET"]),
            Route(
                f"{API_ROUTE_PREFIX}/enrollment/requests",
                register_enrollment,
                methods=["POST"],
            ),
            *(
                Route(API_ROUTE_PREFIX + path, public_lookup(lookup), methods=["GET"])
                for path, lookup in lookups.items()
            ),
            Route(
                f"{API_ROUTE_PREFIX}/operations/{{operation_id}}",
                invoke_operation,
                methods=["POST"],
            ),
            *artifact_routes,
        ],
    )
    # What a verified client reaches. Private test peers use it only.
    private = Starlette(
        routes=[
            *(
                Route(API_ROUTE_PREFIX + path, private_lookup(lookup), methods=["GET"])
                for path, lookup in lookups.items()
            ),
            Route(
                f"{API_ROUTE_PREFIX}/operations/{{operation_id}}",
                invoke_private_operation,
                methods=["POST"],
            ),
            *(artifact_routes if private_artifact_routes else ()),
        ],
        exception_handlers={404: hidden, 405: hidden},
    )
    private.router.redirect_slashes = False
    application.state.private_application = private
    application.state.http_work = http_work
    application.state.enrollment_requests = enrollment_requests
    application.state.pairing_responder = pairing_responder
    application.state.native_transport_limits = native_limits
    application.state.native_http_protocol = http_protocol_factory(
        pairing_responder, native_limits
    )
    application.state.native_websocket_protocol = protocol_factory(
        pairing_responder,
        native_limits,
        continue_pairing=continue_pairing,
        continue_control=continue_control,
    )
    return application


def build_server(
    cfg: HydraConfig,
    service_plugins: Sequence[ServicePlugin] | None = None,
    *,
    prepare_tls: bool = True,
    artifact_store: ArtifactStore | ClosedArtifactStore | None = None,
    private_artifact_routes: bool = False,
) -> NativeHTTPServer:
    """Build the server.

    The last two arguments are internal. No setting or command reaches them, and
    production passes neither until the cutover. A closed store closes files for
    the whole server, because all callers share one plugin runtime.
    """
    max_request_body_bytes = cfg.arbiter.limits.max_request_body_bytes
    if type(max_request_body_bytes) is not int or max_request_body_bytes < 1:
        raise ValueError(
            "arbiter.limits.max_request_body_bytes must be a positive integer"
        )
    max_blocking_workers = cfg.arbiter.limits.max_blocking_workers
    validate_worker_limit(max_blocking_workers)
    available_service_plugins = (
        discover_service_plugins(names=configured_service_names(cfg.arbiter.account))
        if service_plugins is None
        else service_plugins
    )
    active_service_plugins = _configured_service_plugins(
        cfg,
        available_service_plugins,
    )
    runtime_dependencies: dict[str, object] = {}
    if artifact_store is None:
        artifact_store = ArtifactStore(
            root=_plugin_data_root(_storage_config(cfg)),
            base_url=_artifact_base_url(cfg),
            max_artifact_bytes=cfg.arbiter.limits.max_artifact_bytes,
            max_artifact_storage_bytes=cfg.arbiter.limits.max_artifact_storage_bytes,
            max_artifact_count=cfg.arbiter.limits.max_artifact_count,
        )
    runtime_dependencies["artifact_store"] = artifact_store
    app = build_app(
        cfg,
        service_plugins=active_service_plugins,
        runtime_dependencies=runtime_dependencies,
    )
    catalog = OperationCatalog(
        active_service_plugins,
        ServicePluginContext(runtimes=app.runtime_registry),
        max_account_preview_limit=cfg.arbiter.discovery.max_account_preview_limit,
        max_operation_preview_limit=cfg.arbiter.discovery.max_operation_preview_limit,
    )
    native_app = _create_native_http_app(
        cfg=cfg,
        catalog=catalog,
        service_plugins=active_service_plugins,
        deployment_scope=cfg.arbiter.deployment_scope,
        artifact_store=artifact_store,
        private_artifact_routes=private_artifact_routes,
        max_request_body_bytes=max_request_body_bytes,
        max_blocking_workers=max_blocking_workers,
    )
    ssl_certfile, ssl_keyfile = _server_tls_files(
        cfg,
        generate_self_signed=prepare_tls,
    )

    return NativeHTTPServer(
        app=native_app,
        host=str(cfg.arbiter.server.bind.host),
        port=int(cfg.arbiter.server.bind.port),
        ssl_certfile=str(ssl_certfile),
        ssl_keyfile=str(ssl_keyfile),
        websocket_protocol=cast(Any, native_app).state.native_websocket_protocol,
        http_protocol=cast(Any, native_app).state.native_http_protocol,
        max_headers_bytes=cast(
            Any, native_app
        ).state.native_transport_limits.max_headers_bytes,
    )


class _ArtifactAccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn supplies client, method, target, HTTP version and status.
        # Sanitize the record before any handler or formatter can emit it;
        # the request scope retains its query for artifact authentication.
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            path, separator, _query = args[2].partition("?")
            # Routers decode percent escapes, while access logs may use raw_path.
            if separator and _ARTIFACT_ACCESS_PATH.search(unquote(path)):
                record.args = (*args[:2], path, *args[3:])
        return True


def _show_native_requests() -> None:
    """Write the line of each native request to the server log on stderr.

    It is no warning, and without a handler Python drops everything below one.
    """
    logger = logging.getLogger("arbiter_server.native_http")
    logger.setLevel(logging.INFO)
    if not logger.hasHandlers():
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        logger.addHandler(handler)


def _run_server(server: NativeHTTPServer, transport: TransportMode) -> None:
    if transport != "https":
        raise ValueError(f"unsupported Arbiter HTTPS transport: {transport}")
    import uvicorn

    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _ArtifactAccessLogFilter) for f in access_logger.filters):
        access_logger.addFilter(_ArtifactAccessLogFilter())
    _show_native_requests()
    uvicorn.run(
        cast(Any, server.app),
        host=server.host,
        port=server.port,
        ssl_certfile=server.ssl_certfile,
        ssl_keyfile=server.ssl_keyfile,
        log_config=None,
        ws=server.websocket_protocol or "none",
        http=server.http_protocol or "h11",
        h11_max_incomplete_event_size=server.max_headers_bytes,
    )


def _strip_arg_separator(args: Sequence[str]) -> list[str]:
    if args and args[0] == "--":
        return list(args[1:])
    return list(args)


def _strip_env_comment(value: str) -> str:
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


def _decode_double_quoted_env_value(value: str) -> str:
    replacements = {
        "\\n": "\n",
        "\\r": "\r",
        "\\t": "\t",
        '\\"': '"',
        "\\\\": "\\",
    }
    for escaped, replacement in replacements.items():
        value = value.replace(escaped, replacement)
    return value


def _parse_env_value(value: str) -> str:
    stripped = _strip_env_comment(value.strip()).strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] == "'":
        return stripped[1:-1]
    if len(stripped) >= 2 and stripped[0] == stripped[-1] == '"':
        return _decode_double_quoted_env_value(stripped[1:-1])
    return stripped


def _read_env_file_values(
    env_file: Path, *, missing_ok: bool = False
) -> dict[str, str]:
    env_file_path = env_file.expanduser()
    if not _display_path_exists(env_file_path, label="env file"):
        if missing_ok:
            return {}
        raise ValueError(f"env file not found: {_display_config_path(env_file_path)}")
    values: dict[str, str] = {}
    env_text = _read_display_path_text(env_file_path, label="env file")
    for line_number, raw_line in enumerate(env_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line.removeprefix("export ").lstrip()
        if "=" not in line:
            raise ValueError(
                f"invalid env file line {line_number} in "
                f"{_display_config_path(env_file_path)}: expected KEY=VALUE"
            )
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not ENV_NAME_PATTERN.fullmatch(key):
            raise ValueError(
                f"invalid env variable name on line {line_number} in "
                f"{_display_config_path(env_file_path)}: {key}"
            )
        values[key] = _strip_env_comment(raw_value.strip()).strip()
    return values


def _write_text_with_mode(path: Path, content: str, mode: int) -> None:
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
        path.write_text(content, encoding="utf-8")
        path.chmod(mode)
        return
    temporary_path = Path(temporary_name)
    try:
        os.fchmod(file_descriptor, mode)
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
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


def load_env_file(env_file: str | Path) -> None:
    env_file_path = Path(env_file).expanduser()
    for key, raw_value in _read_env_file_values(env_file_path).items():
        os.environ.setdefault(key, _parse_env_value(raw_value))


def _configured_env_file(
    *,
    config_dir: Path,
    config_name: str,
) -> Path | None:
    config_file = config_dir / f"{config_name}.yaml"
    if not _display_path_exists(config_file, label="config file"):
        return None
    root = _load_config_file(config_file)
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


def _configure_default_env_file(
    *,
    config_dir: Path,
    config_name: str,
) -> Path:
    config_file = config_dir / f"{config_name}.yaml"
    if not _display_path_exists(config_file, label="config file"):
        raise ValueError(f"main config not found: {_display_config_path(config_file)}")
    lines = _read_display_path_text(
        config_file,
        label="config file",
    ).splitlines(keepends=True)
    env_line = f"  env_file: {DEFAULT_ENV_FILE_NAME}\n"
    for index, line in enumerate(lines):
        if line.strip() == "arbiter:":
            lines[index + 1 : index + 1] = [env_line]
            _write_text_with_mode(config_file, "".join(lines), CONFIG_FILE_MODE)
            return (config_dir / DEFAULT_ENV_FILE_NAME).resolve(strict=False)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] = f"{lines[-1]}\n"
    if lines and lines[-1].strip():
        lines.append("\n")
    lines.extend(["arbiter:\n", env_line])
    _write_text_with_mode(config_file, "".join(lines), CONFIG_FILE_MODE)
    return (config_dir / DEFAULT_ENV_FILE_NAME).resolve(strict=False)


def compose_config(
    *,
    config_dir: str | Path,
    config_name: str,
    overrides: Sequence[str] = (),
    enforce_runtime_permissions: bool = False,
) -> DictConfig:
    config_dir_path = Path(config_dir).expanduser().resolve()
    env_file = _configured_env_file(
        config_dir=config_dir_path,
        config_name=config_name,
    )
    if enforce_runtime_permissions:
        ensure_runtime_config_permissions(
            config_dir=config_dir_path,
            env_file=env_file,
        )
    if env_file is not None:
        load_env_file(env_file)
    register_configs()
    with initialize_config_dir(
        config_dir=str(config_dir_path),
        job_name="arbiter-server",
    ):
        selected_service_names(
            config_name=config_name, overrides=_strip_arg_separator(overrides)
        )
        cfg = compose(
            config_name=config_name,
            overrides=list(_strip_arg_separator(overrides)),
        )
    set_config_dir(cfg, config_dir_path)
    return cfg


def _env_block_for_path(path: Sequence[str]) -> str:
    if (
        len(path) >= 3
        and path[0] == "arbiter"
        and path[1]
        in {
            "account",
            "policy",
        }
    ):
        return f"arbiter-{path[2]}"
    return MISC_ENV_BLOCK


def _env_reference_default_from_omegaconf(value: str, *, name: str) -> str | None:
    full_match = ENV_REFERENCE_FULL_VALUE_PATTERN.fullmatch(value)
    if full_match is None or full_match.group("name") != name:
        return None
    missing = object()
    previous = os.environ.pop(name, missing)
    try:
        resolved_container = cast(
            dict[str, object],
            OmegaConf.to_container(
                OmegaConf.create({"value": value}),
                resolve=True,
            ),
        )
        resolved = resolved_container["value"]
    except InterpolationResolutionError:
        return None
    finally:
        if previous is missing:
            os.environ.pop(name, None)
        else:
            os.environ[name] = cast(str, previous)
    return str(resolved)


def _collect_env_references_from_value(
    value: object,
    *,
    path: Sequence[str],
    references: dict[str, EnvReference],
) -> None:
    if isinstance(value, Mapping):
        for key, nested_value in value.items():
            _collect_env_references_from_value(
                nested_value,
                path=[*path, str(key)],
                references=references,
            )
        return
    if isinstance(value, list):
        for index, nested_value in enumerate(value):
            _collect_env_references_from_value(
                nested_value,
                path=[*path, str(index)],
                references=references,
            )
        return
    if not isinstance(value, str):
        return
    for match in ENV_REFERENCE_PATTERN.finditer(value):
        name = match.group("name")
        if not ENV_NAME_PATTERN.fullmatch(name):
            raise ValueError(f"invalid env variable reference: {name}")
        block = _env_block_for_path(path)
        default = _env_reference_default_from_omegaconf(value, name=name)
        existing = references.get(name)
        if existing is None:
            references[name] = EnvReference(name=name, block=block, default=default)
        elif existing.block == MISC_ENV_BLOCK and block != MISC_ENV_BLOCK:
            references[name] = EnvReference(name=name, block=block, default=default)
        elif existing.default is None and default is not None:
            references[name] = EnvReference(
                name=name,
                block=existing.block,
                default=default,
            )


def collect_env_references(cfg: DictConfig) -> dict[str, EnvReference]:
    container = OmegaConf.to_container(cfg, resolve=False)
    references: dict[str, EnvReference] = {}
    _collect_env_references_from_value(
        container,
        path=[],
        references=references,
    )
    return references


def _compose_config_for_env_command(
    *,
    config_dir: str,
    config_name: str,
    overrides: Sequence[str],
) -> tuple[Path, Path | None, DictConfig, dict[str, EnvReference]]:
    config_dir_path = Path(config_dir).expanduser().resolve()
    env_file = _configured_env_file(
        config_dir=config_dir_path,
        config_name=config_name,
    )
    register_configs()
    with initialize_config_dir(
        config_dir=str(config_dir_path),
        job_name="arbiter-server-env",
    ):
        selected_service_names(
            config_name=config_name, overrides=_strip_arg_separator(overrides)
        )
        cfg = compose(
            config_name=config_name,
            overrides=list(_strip_arg_separator(overrides)),
        )
    set_config_dir(cfg, config_dir_path)
    return config_dir_path, env_file, cfg, collect_env_references(cfg)


def _run_env_check(
    *,
    config_dir: str,
    config_name: str,
    overrides: Sequence[str],
) -> int:
    try:
        _config_dir_path, env_file, _cfg, references = _compose_config_for_env_command(
            config_dir=config_dir,
            config_name=config_name,
            overrides=overrides,
        )
        env_file_values: dict[str, str] = {}
        if env_file is not None:
            env_file_values = _read_env_file_values(env_file)
        satisfied = set(env_file_values) | set(os.environ)
        missing = [
            reference
            for reference in references.values()
            if reference.default is None and reference.name not in satisfied
        ]
    except ValueError as exc:
        print_cli_error(str(exc), area="env")
        return 1
    if missing:
        print_cli_error(
            "missing required environment variables:",
            area="env",
            details=[
                f"{reference.name} ({reference.block})"
                for reference in sorted(
                    missing, key=lambda item: (item.block, item.name)
                )
            ],
        )
        return 1
    required_reference_count = sum(
        1 for reference in references.values() if reference.default is None
    )
    print(f"env ok: {required_reference_count} variables satisfied")
    return 0


def _format_env_file_blocks(
    block_values: Mapping[str, Mapping[str, str]],
    *,
    commented_defaults: Mapping[str, Mapping[str, str]] | None = None,
) -> str:
    commented_defaults = commented_defaults or {}
    lines: list[str] = []
    block_names = sorted(
        {block_name for block_name, values in block_values.items() if values}
        | {block_name for block_name, values in commented_defaults.items() if values}
    )
    if MISC_ENV_BLOCK in block_names:
        block_names = [
            block_name for block_name in block_names if block_name != MISC_ENV_BLOCK
        ]
        block_names.append(MISC_ENV_BLOCK)
    for block_index, block_name in enumerate(block_names):
        if block_index:
            lines.append("")
        lines.append(f"# {block_name}")
        values = block_values.get(block_name, {})
        for name, value in values.items():
            lines.append(f"{name}={value}")
        for name, value in commented_defaults.get(block_name, {}).items():
            if name not in values:
                lines.append(f"# {name}={value}")
    return "\n".join(lines) + ("\n" if lines else "")


def _run_env_bootstrap(
    *,
    config_dir: str,
    config_name: str,
    overrides: Sequence[str],
) -> int:
    try:
        _config_dir_path, env_file, _cfg, references = _compose_config_for_env_command(
            config_dir=config_dir,
            config_name=config_name,
            overrides=overrides,
        )
        if env_file is None:
            env_file = _configure_default_env_file(
                config_dir=Path(config_dir).expanduser().resolve(),
                config_name=config_name,
            )
        existing_values = _read_env_file_values(env_file, missing_ok=True)
    except ValueError as exc:
        print_cli_error(str(exc), area="env")
        return 1

    block_values: dict[str, dict[str, str]] = {}
    for name, value in existing_values.items():
        reference = references.get(name)
        block = reference.block if reference is not None else MISC_ENV_BLOCK
        block_values.setdefault(block, {})[name] = value

    satisfied = set(existing_values) | set(os.environ)
    for reference in references.values():
        if reference.default is None and reference.name not in satisfied:
            block_values.setdefault(reference.block, {})[reference.name] = ""

    commented_defaults: dict[str, dict[str, str]] = {}
    for reference in references.values():
        if reference.default is not None and reference.name not in satisfied:
            commented_defaults.setdefault(reference.block, {})[
                reference.name
            ] = reference.default

    content = _format_env_file_blocks(
        block_values,
        commented_defaults=commented_defaults,
    )
    try:
        env_file_exists = _display_path_exists(env_file, label="env file")
        existing_env_text = (
            _read_display_path_text(env_file, label="env file")
            if env_file_exists
            else None
        )
    except ValueError as exc:
        print_cli_error(str(exc), area="env")
        return 1
    if env_file_exists and existing_env_text == content:
        env_file.chmod(ENV_FILE_MODE)
        print(f"env file already up to date: {_display_config_path(env_file)}")
        return 0
    env_file.parent.mkdir(parents=True, exist_ok=True)
    _write_text_with_mode(env_file, content, ENV_FILE_MODE)
    print(f"wrote {_display_config_path(env_file)}")
    return 0


def _run_serve(
    *,
    config_dir: str,
    config_name: str,
    overrides: Sequence[str],
    skip_runtime_permission_checks: bool = False,
) -> int:
    try:
        cfg = compose_config(
            config_dir=config_dir,
            config_name=config_name,
            overrides=overrides,
            enforce_runtime_permissions=not skip_runtime_permission_checks,
        )
        ensure_runnable_config(cfg)
        log_startup_summary(cfg)
        server = build_server(cfg)
        _run_server(server, cast(TransportMode, cfg.arbiter.server.transport))
    except KeyboardInterrupt:
        print("Arbiter server stopped.", file=sys.stderr)
        return 130
    except (CompactHydraException, ValueError) as exc:
        print_cli_error(str(exc), area="config")
        return 1
    return 0


def _scope_config_check(
    cfg: DictConfig, plugin: str | None, account: str | None, *, live: bool
) -> HydraConfig:
    """Keep selected nodes attached to their original interpolation context."""
    if plugin is None and account is None:
        return cfg
    if plugin is not None:
        if plugin.startswith("_") or not service_accounts_for(cfg, plugin):
            raise ValueError(f"Unknown configured plugin {plugin!r}")
        names = [plugin]
    else:
        names = configured_service_names(cfg.arbiter.account)
    if account is not None:
        names = [
            name for name in names if account in (service_accounts_for(cfg, name) or {})
        ]
        if not names:
            raise ValueError(
                f"Unknown configured account {account!r} for this selection"
            )
        if len(names) > 1:
            raise ValueError(f"Ambiguous account {account!r}. Specify --plugin.")
    selected = names[0]
    root = cfg.arbiter
    scoped = ArbiterConfig(
        server=root.server,
        storage=root.storage,
        limits=root.limits,
        discovery=root.discovery,
        deployment_scope=root.deployment_scope,
        etc=root.etc,
        env_file=root.env_file,
    )

    def include(service: str, name: str) -> None:
        node = root.account[service][name]
        scoped.account.setdefault(service, {})[name] = node
        policy = _account_policy_name(node)
        policies = root.policy.get(service, {})
        if policy is not None and policy in policies:
            scoped.policy.setdefault(service, {})[policy] = policies[policy]

    if account is None:
        scoped.account[selected] = root.account[selected]
        scoped.policy[selected] = root.policy.get(selected, {})
    else:
        include(selected, account)

    if live and selected == "smtp":
        for name, node in scoped.account["smtp"].items():
            policy = scoped.policy.get("smtp", {}).get(_account_policy_name(node))
            sent_copy = getattr(policy, "sent_copy", None)
            if (
                sent_copy is not None
                and sent_copy.enabled
                and sent_copy.on_failure == "fail"
                and name in root.account.get("imap", {})
            ):
                include("imap", name)
    return AppConfig(arbiter=scoped)


def _check_selector(values: list[str] | None, option: str) -> str | None:
    if values is None:
        return None
    if len(values) != 1 or not values[0].strip() or "," in values[0]:
        raise ValueError(f"Specify exactly one name for {option}")
    return values[0]


def _confirm_folders(account: str, folders: Sequence[str]) -> bool:
    print(f"Create these IMAP folders for account {account!r}?")
    for folder in folders:
        print(f"  {folder!r}")
    print("If your provider uses different names, cancel and correct the mappings.")
    try:
        return input("Type yes to create these folders [no]: ").strip() == "yes"
    except (EOFError, OSError, KeyboardInterrupt):
        return False


def _run_config_check(
    *,
    config_dir: str,
    config_name: str,
    overrides: Sequence[str],
    live: bool = False,
    plugins: list[str] | None = None,
    accounts: list[str] | None = None,
    fix: bool = False,
) -> int:
    color = _config_check_color_enabled(sys.stdout)
    unicode_tree = _config_check_unicode_tree_enabled(sys.stdout)
    progress = _ConfigCheckProgress(
        sys.stdout,
        color=color,
        mode=_config_check_progress_mode(sys.stdout, live=live),
    )
    try:
        plugin = _check_selector(plugins, "--plugin")
        account = _check_selector(accounts, "--account")
        if fix and (not live or plugin != "imap" or account is None):
            raise ValueError("--fix requires --live --plugin imap --account NAME")
        cfg = compose_config(
            config_dir=config_dir,
            config_name=config_name,
            overrides=overrides,
            enforce_runtime_permissions=True,
        )
        cfg = _scope_config_check(cfg, plugin, account, live=live)

        def check() -> bool:
            failed = False
            components: list[ConfigCheckComponentReport] = []
            for component in config_check_components(
                cfg,
                live=live,
                target_plugin=plugin,
                progress=progress.start,
            ):
                progress.finish()
                components.append(component)
                failed = failed or component.status == "fail"
            for line in _color_config_check_lines(
                _config_check_tree_lines(
                    components,
                    unicode_tree=unicode_tree,
                    width=_config_check_output_width(sys.stdout),
                ),
                color=color,
            ):
                print(line, flush=True)
            for component in components:
                for line in _color_config_check_lines(
                    component.issue_lines, color=color
                ):
                    print(line, flush=True)
            return not failed

        if not check():
            return 1
        if not fix:
            return 0
        assert account is not None
        runtime = build_app(cfg).runtime_registry.require_object("imap")
        repair = getattr(runtime, "repair_folders", None)
        if not callable(repair):
            raise ValueError("Installed IMAP plugin does not support --fix")
        try:
            outcomes = cast(
                dict[str, tuple[bool, str]] | None,
                repair(account, confirm=lambda names: _confirm_folders(account, names)),
            )
        except Exception:
            print_cli_error("Could not inspect IMAP folders for repair", area="config")
            return 1
        if outcomes is None:
            print("Cancelled. No folders created.")
            return 1
        if not outcomes:
            print("No missing folders eligible for creation.")
            return 0
        for name, (ok, detail) in outcomes.items():
            print(f"{account!r} {name!r}: {detail}")
        if not check() or not all(ok for ok, _ in outcomes.values()):
            return 1
    except (CompactHydraException, InterpolationResolutionError, ValueError) as exc:
        progress.finish()
        print_cli_error(str(exc), area="config")
        return 1
    finally:
        progress.finish()
    return 0


def _run_config_show(
    *,
    config_dir: str,
    config_name: str,
    overrides: Sequence[str],
    resolve: bool,
    package: str | None,
    value: bool,
) -> int:
    try:
        cfg = compose_config(
            config_dir=config_dir,
            config_name=config_name,
            overrides=overrides,
        )
        with config_for_display(cfg) as display:
            output: object = display
            if package is not None:
                missing = object()
                output = display_config_select(display, package, missing)
                if output is missing:
                    raise ValueError(f"config package not found: {package}")
            if value:
                if package is None:
                    raise ValueError("config show --value requires --package")
                if OmegaConf.is_config(output):
                    raise ValueError("config show --value requires a scalar package")
                print(output)
            elif OmegaConf.is_config(output):
                print(
                    display_config_yaml(
                        cast(DictConfig | ListConfig, output), resolve=resolve
                    ),
                    end="",
                )
            else:
                print(output)
    except (CompactHydraException, ValueError) as exc:
        print_cli_error(str(exc), area="config")
        return 1
    return 0


def _ensure_config_dir(config_dir: str | None) -> Path | None:
    return Path(DEFAULT_CONFIG_DIR if config_dir is None else config_dir).expanduser()


def _display_config_path(path: PurePath) -> str:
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


def _file_access_reason(exc: OSError) -> str:
    return exc.strerror or str(exc) or exc.__class__.__name__


def _display_path_access_error(
    path: Path,
    exc: OSError,
    *,
    label: str,
) -> ValueError:
    return ValueError(
        f"cannot read {label}: {_display_config_path(path)}: "
        f"{_file_access_reason(exc)}"
    )


def _display_path_exists(path: Path, *, label: str) -> bool:
    try:
        return path.exists()
    except OSError as exc:
        raise _display_path_access_error(path, exc, label=label) from exc


def _read_display_path_text(path: Path, *, label: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise _display_path_access_error(path, exc, label=label) from exc


def _load_config_file(path: Path) -> DictConfig:
    try:
        return cast(DictConfig, OmegaConf.load(path))
    except OSError as exc:
        raise _display_path_access_error(path, exc, label="config file") from exc


def _print_bootstrap_overwrite_error(path: Path) -> None:
    print_cli_error(
        "refusing to overwrite changed bootstrap file: "
        f"{_display_config_path(path)}",
        area="bootstrap",
        details=[
            "file differs from the generated bootstrap template",
            "rerun with --force to overwrite it",
        ],
    )


def _write_bootstrap_file(path: Path, content: str, *, force: bool) -> int:
    try:
        path_exists = _display_path_exists(path, label="bootstrap file")
        existing_content = (
            _read_display_path_text(path, label="bootstrap file")
            if path_exists
            else None
        )
    except ValueError as exc:
        print_cli_error(str(exc), area="bootstrap")
        return 1
    if path_exists and not force:
        if existing_content == content:
            print(f"unchanged {_display_config_path(path)}")
            return 0
        _print_bootstrap_overwrite_error(path)
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_text_with_mode(path, content, CONFIG_FILE_MODE)
    print(f"wrote {_display_config_path(path)}")
    return 0


def _write_bootstrap_files(
    files: Sequence[tuple[Path, str]],
    *,
    force: bool,
) -> int:
    for path, content in files:
        try:
            path_exists = _display_path_exists(path, label="bootstrap file")
            existing_content = (
                _read_display_path_text(path, label="bootstrap file")
                if path_exists
                else None
            )
        except ValueError as exc:
            print_cli_error(str(exc), area="bootstrap")
            return 1
        if path_exists and not force and existing_content != content:
            _print_bootstrap_overwrite_error(path)
            return 1
    for path, content in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path_exists = _display_path_exists(path, label="bootstrap file")
            existing_content = (
                _read_display_path_text(path, label="bootstrap file")
                if path_exists
                else None
            )
        except ValueError as exc:
            print_cli_error(str(exc), area="bootstrap")
            return 1
        if path_exists and not force and existing_content == content:
            print(f"unchanged {_display_config_path(path)}")
        else:
            _write_text_with_mode(path, content, CONFIG_FILE_MODE)
            print(f"wrote {_display_config_path(path)}")
    return 0


def _print_bootstrap_file_plan(
    files: Sequence[tuple[Path, str]],
    *,
    force: bool,
) -> None:
    print("dry mode; no files changed")
    for path, content in files:
        if not _display_path_exists(path, label="bootstrap file"):
            action = "would create"
        elif _read_display_path_text(path, label="bootstrap file") == content:
            action = "would leave unchanged"
        elif force:
            action = "would overwrite"
        else:
            action = "would refuse to overwrite changed"
        print(f"{action} {_display_config_path(path)}")


def _run_bootstrap_server(
    *,
    config_dir: str | None,
    config_name: str,
    force: bool,
) -> int:
    config_dir_path = _ensure_config_dir(config_dir)
    if config_dir_path is None:
        return 2
    if not BOOTSTRAP_NAME_PATTERN.fullmatch(config_name):
        print_cli_error(
            "config name must contain only letters, numbers, underscores, and "
            "dashes.",
            area="bootstrap",
        )
        return 2
    return _write_bootstrap_files(
        [
            (config_dir_path / f"{config_name}.yaml", MAIN_CONFIG_TEMPLATE),
            (config_dir_path / "plugins.yaml", PLUGINS_CONFIG_TEMPLATE),
        ],
        force=force,
    )


def _bootstrap_object_path(
    *,
    config_dir: Path,
    plugin: str,
    kind: BootstrapObjectKind,
    name: str,
) -> Path:
    return config_dir / "arbiter" / kind / plugin / f"{name}.yaml"


def _validate_bootstrap_object_args(plugin: str, name: str) -> bool:
    for label, value in (("plugin", plugin), ("name", name)):
        if not BOOTSTRAP_NAME_PATTERN.fullmatch(value):
            print_cli_error(
                f"{label} must contain only letters, numbers, underscores, and "
                "dashes.",
                area="bootstrap",
            )
            return False
    return True


def _load_plugin_example_yaml(
    plugin: str,
    kind: BootstrapObjectKind,
    name: str,
    *,
    variant: str | None = None,
) -> str | None:
    plugins = _service_plugin_map(discover_service_plugins(names=[plugin]))
    service_plugin = plugins.get(plugin)
    if service_plugin is None:
        print_cli_error(f"service plugin is not installed: {plugin}", area="bootstrap")
        return None

    bootstrap_config = cast(
        Callable[..., object | None],
        getattr(service_plugin, "bootstrap_config"),
    )
    try:
        node = bootstrap_config(kind=kind, name=name, variant=variant)
    except TypeError:
        if variant is not None:
            print_cli_error(
                f"service plugin does not support bootstrap variants: {plugin}",
                area="bootstrap",
            )
            return None
        node = service_plugin.bootstrap_config(kind=kind, name=name)
    except ValueError as exc:
        print_cli_error(str(exc), area="bootstrap")
        return None
    if node is None:
        print_cli_error(
            f"service plugin does not provide an {kind} bootstrap example: {plugin}",
            area="bootstrap",
        )
        return None
    if isinstance(node, str):
        return node
    return OmegaConf.to_yaml(node, resolve=False)


def _run_plugin_bootstrap_list_variants(
    *,
    plugin: str,
    kind: BootstrapObjectKind,
) -> int:
    plugins = _service_plugin_map(discover_service_plugins(names=[plugin]))
    service_plugin = plugins.get(plugin)
    if service_plugin is None:
        print_cli_error(f"service plugin is not installed: {plugin}", area="bootstrap")
        return 1
    bootstrap_variants = getattr(service_plugin, "bootstrap_variants", None)
    variants = (
        cast(Mapping[str, str], bootstrap_variants(kind=kind))
        if callable(bootstrap_variants)
        else {}
    )
    for name, description in sorted(variants.items()):
        print(f"{name}\t{description}")
    return 0


def _bootstrap_account_policy_name(account_name: str) -> str:
    return f"{account_name}_policy"


def _config_group_for_kind(kind: BootstrapObjectKind) -> str:
    return f"arbiter/{kind}"


def _config_group_item(plugin: str, name: str) -> str:
    return f"{plugin}/{name}"


def _config_file_path(config_dir: Path, config_name: str) -> Path:
    return config_dir / f"{config_name}.yaml"


def _plugins_config_file_path(config_dir: Path) -> Path:
    return config_dir / "plugins.yaml"


def _read_defaults_config_lines(config_file: Path, *, config_label: str) -> list[str]:
    if not _display_path_exists(config_file, label="config file"):
        raise ValueError(
            f"{config_label} not found: "
            f"{_display_config_path(config_file)}; run bootstrap --server first"
        )
    lines = _read_display_path_text(config_file, label="config file").splitlines(
        keepends=True
    )
    if "defaults:\n" not in lines:
        raise ValueError(
            f"{config_label} does not contain a defaults list: "
            f"{_display_config_path(config_file)}"
        )
    return lines


def _load_defaults_config_lines(
    config_file: Path,
    *,
    config_label: str,
) -> list[str] | None:
    try:
        return _read_defaults_config_lines(config_file, config_label=config_label)
    except ValueError as exc:
        print_cli_error(str(exc), area="config")
        return None


def _load_main_config_lines(config_file: Path) -> list[str] | None:
    return _load_defaults_config_lines(config_file, config_label="main config")


def _find_defaults_group(lines: Sequence[str], group: str) -> tuple[int, int] | None:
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


def _insert_defaults_group(lines: list[str], group: str, items: Sequence[str]) -> None:
    if "  - _self_\n" not in lines:
        raise ValueError("defaults list must contain _self_")
    self_index = lines.index("  - _self_\n")
    lines[self_index:self_index] = [
        f"  - {group}:\n",
        *[f"    - {item}\n" for item in items],
    ]


def _active_group_items(lines: Sequence[str], group: str) -> list[str]:
    group_span = _find_defaults_group(lines, group)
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


def _set_group_items(lines: list[str], group: str, items: Sequence[str]) -> bool:
    group_span = _find_defaults_group(lines, group)
    unique_items = list(dict.fromkeys(items))
    if group_span is None:
        if not unique_items:
            return False
        _insert_defaults_group(lines, group, unique_items)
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


def _add_group_item(lines: list[str], group: str, item: str) -> bool:
    items = _active_group_items(lines, group)
    if item in items:
        return False
    items.append(item)
    return _set_group_items(lines, group, items)


def _remove_group_item(lines: list[str], group: str, item: str) -> bool:
    items = _active_group_items(lines, group)
    if item not in items:
        return False
    return _set_group_items(
        lines, group, [existing for existing in items if existing != item]
    )


def _active_default_configs(
    lines: Sequence[str],
    *,
    plugin: str,
    kind: BootstrapObjectKind,
) -> list[str]:
    prefix = f"{plugin}/"
    return [
        item.removeprefix(prefix)
        for item in _active_group_items(lines, _config_group_for_kind(kind))
        if item.startswith(prefix)
    ]


def _read_account_policy(
    *,
    config_dir: Path,
    plugin: str,
    account_name: str,
) -> str | None:
    account_file = _bootstrap_object_path(
        config_dir=config_dir,
        plugin=plugin,
        kind="account",
        name=account_name,
    )
    try:
        account_exists = _display_path_exists(account_file, label="config file")
    except ValueError as exc:
        print_cli_error(str(exc), area="config")
        return None
    if not account_exists:
        print_cli_error(
            f"account config not found: {_display_config_path(account_file)}",
            area="config",
        )
        return None
    try:
        cfg = _load_config_file(account_file)
    except ValueError as exc:
        print_cli_error(str(exc), area="config")
        return None
    policy = OmegaConf.select(cfg, "policy")
    if not isinstance(policy, str) or not policy:
        print_cli_error(
            "account config must define a non-empty policy: "
            f"{_display_config_path(account_file)}",
            area="config",
        )
        return None
    return policy


def _ensure_config_object_file(
    *,
    config_dir: Path,
    plugin: str,
    kind: BootstrapObjectKind,
    name: str,
) -> bool:
    object_file = _bootstrap_object_path(
        config_dir=config_dir,
        plugin=plugin,
        kind=kind,
        name=name,
    )
    try:
        object_exists = _display_path_exists(object_file, label="config file")
    except ValueError as exc:
        print_cli_error(str(exc), area="config")
        return False
    if not object_exists:
        print_cli_error(
            f"{kind} config not found: {_display_config_path(object_file)}",
            area="config",
        )
        return False
    return True


def _config_object_exists(
    *,
    config_dir: Path,
    plugin: str,
    kind: BootstrapObjectKind,
    name: str,
) -> bool:
    return _display_path_exists(
        _bootstrap_object_path(
            config_dir=config_dir,
            plugin=plugin,
            kind=kind,
            name=name,
        ),
        label="config file",
    )


def _resolve_policy_config_name(
    *,
    config_dir: Path,
    plugin: str,
    account_name: str,
    policy_name: str,
) -> str | None:
    for candidate in (policy_name, account_name):
        try:
            config_exists = _config_object_exists(
                config_dir=config_dir,
                plugin=plugin,
                kind="policy",
                name=candidate,
            )
        except ValueError as exc:
            print_cli_error(str(exc), area="config")
            return None
        if config_exists:
            return candidate
    policy_path = config_dir / "arbiter" / "policy" / plugin / f"{policy_name}.yaml"
    account_policy_path = (
        config_dir / "arbiter" / "policy" / plugin / f"{account_name}.yaml"
    )
    print_cli_error(
        "policy config not found for account policy "
        f"{policy_name}: expected "
        f"{_display_config_path(policy_path)} or "
        f"{_display_config_path(account_policy_path)}",
        area="config",
    )
    return None


def _write_main_config_lines(config_file: Path, lines: Sequence[str]) -> None:
    _write_text_with_mode(config_file, "".join(lines), CONFIG_FILE_MODE)


def _load_plugins_config_lines(config_dir: Path) -> tuple[Path, list[str]] | None:
    plugins_config_file = _plugins_config_file_path(config_dir)
    lines = _load_defaults_config_lines(
        plugins_config_file,
        config_label="plugins config",
    )
    if lines is None:
        return None
    return plugins_config_file, lines


def _split_cli_name_list(
    value: str,
    *,
    label: str,
    area: str,
) -> list[str] | None:
    values = []
    seen_values = set()
    for item in value.split(","):
        name = item.strip()
        if not name or name in seen_values:
            continue
        values.append(name)
        seen_values.add(name)
    if not values:
        print_cli_error(f"{area} requires {label}", area=area)
        return None
    return values


def _run_config_activate_account(
    *,
    config_dir: str,
    config_name: str,
    plugins: Sequence[str],
    name: str,
) -> int:
    config_dir_path = Path(config_dir).expanduser()
    selections = []
    for plugin in plugins:
        if not _validate_bootstrap_object_args(plugin, name):
            return 2
        if not _ensure_config_object_file(
            config_dir=config_dir_path,
            plugin=plugin,
            kind="account",
            name=name,
        ):
            return 1
        policy_name = _read_account_policy(
            config_dir=config_dir_path,
            plugin=plugin,
            account_name=name,
        )
        if policy_name is None:
            return 1
        policy_config_name = _resolve_policy_config_name(
            config_dir=config_dir_path,
            plugin=plugin,
            account_name=name,
            policy_name=policy_name,
        )
        if policy_config_name is None:
            return 1
        selections.append((plugin, policy_config_name))
    plugins_config = _load_plugins_config_lines(config_dir_path)
    if plugins_config is None:
        return 1
    plugins_config_file, lines = plugins_config
    try:
        changed = False
        for plugin, policy_config_name in selections:
            changed = (
                _add_group_item(
                    lines,
                    _config_group_for_kind("account"),
                    _config_group_item(plugin, name),
                )
                or changed
            )
            changed = (
                _add_group_item(
                    lines,
                    _config_group_for_kind("policy"),
                    _config_group_item(plugin, policy_config_name),
                )
                or changed
            )
    except ValueError as exc:
        print_cli_error(str(exc), area="config")
        return 1
    if changed:
        _write_main_config_lines(plugins_config_file, lines)
        print(f"updated {_display_config_path(plugins_config_file)}")
    elif len(plugins) == 1:
        print(f"account already active: {plugins[0]}/{name}")
    else:
        accounts = ", ".join(f"{plugin}/{name}" for plugin in plugins)
        print(f"accounts already active: {accounts}")
    # Advisory loading follows the completed config edit. Keep failures local
    # to each explicit target and do not expose exception text or credentials.
    for plugin in plugins:
        guidance: object = None
        try:
            service_plugin = _service_plugin_map(
                discover_service_plugins(names=[plugin])
            ).get(plugin)
            if service_plugin is not None:
                guidance = getattr(service_plugin, "activation_guidance", None)
        except Exception:
            service_plugin = None
        if service_plugin is None:
            print(
                f"WARNING: {plugin}/{name}: activation guidance unavailable; "
                "review the selected policy manually.",
                file=sys.stderr,
            )
        elif isinstance(guidance, str) and guidance:
            print(f"WARNING: {plugin}/{name}: {guidance}", file=sys.stderr)
    return 0


def _run_config_deactivate_account(
    *,
    config_dir: str,
    config_name: str,
    plugins: Sequence[str],
    name: str,
) -> int:
    config_dir_path = Path(config_dir).expanduser()
    selections = []
    for plugin in plugins:
        if not _validate_bootstrap_object_args(plugin, name):
            return 2
        policy_name = _read_account_policy(
            config_dir=config_dir_path,
            plugin=plugin,
            account_name=name,
        )
        if policy_name is None:
            return 1
        policy_config_name = _resolve_policy_config_name(
            config_dir=config_dir_path,
            plugin=plugin,
            account_name=name,
            policy_name=policy_name,
        )
        if policy_config_name is None:
            return 1
        selections.append((plugin, policy_name, policy_config_name))
    plugins_config = _load_plugins_config_lines(config_dir_path)
    if plugins_config is None:
        return 1
    plugins_config_file, lines = plugins_config
    changed = False
    for plugin, policy_name, policy_config_name in selections:
        changed = (
            _remove_group_item(
                lines,
                _config_group_for_kind("account"),
                _config_group_item(plugin, name),
            )
            or changed
        )
        remaining_account_names = _active_default_configs(
            lines,
            plugin=plugin,
            kind="account",
        )
        policy_still_used = False
        for remaining_account_name in remaining_account_names:
            remaining_policy = _read_account_policy(
                config_dir=config_dir_path,
                plugin=plugin,
                account_name=remaining_account_name,
            )
            if remaining_policy is None:
                return 1
            if remaining_policy == policy_name:
                policy_still_used = True
                break
        if not policy_still_used:
            changed = (
                _remove_group_item(
                    lines,
                    _config_group_for_kind("policy"),
                    _config_group_item(plugin, policy_config_name),
                )
                or changed
            )
    if changed:
        _write_main_config_lines(plugins_config_file, lines)
        print(f"updated {_display_config_path(plugins_config_file)}")
    elif len(plugins) == 1:
        print(f"account already inactive: {plugins[0]}/{name}")
    else:
        accounts = ", ".join(f"{plugin}/{name}" for plugin in plugins)
        print(f"accounts already inactive: {accounts}")
    return 0


def _run_config_activation_summary(*, config_dir: str, config_name: str) -> int:
    config_dir_path = Path(config_dir).expanduser()
    plugins_config = _load_plugins_config_lines(config_dir_path)
    if plugins_config is None:
        return 1
    _plugins_config_file, lines = plugins_config

    installed_plugins = service_plugin_names()
    active_plugins_by_account: dict[str, list[str]] = {}
    configured_plugins_by_account: dict[str, list[str]] = {}
    for listing in list_accounts(
        config_dir_path,
        active_items=_active_group_items(lines, _config_group_for_kind("account")),
        installed_plugins=installed_plugins,
    ):
        if listing.active:
            active_plugins_by_account.setdefault(listing.name, []).append(
                listing.plugin
            )
        if listing.configured:
            configured_plugins_by_account.setdefault(listing.name, []).append(
                listing.plugin
            )

    command_prefix = _display_command_prefix(config_dir=config_dir_path)
    color = _config_check_color_enabled(sys.stdout)
    print("installed plugins:")
    for plugin in installed_plugins:
        print(f"  {plugin}")

    account_names = sorted(
        set(configured_plugins_by_account) | set(active_plugins_by_account)
    )
    if not account_names:
        print("create account configs:")
        plugins = ",".join(installed_plugins)
        if installed_plugins:
            plugin_option = _display_command_option(
                config_dir=config_dir_path,
                option="--plugin",
                value=installed_plugins[0],
            )
            account_option = _display_command_option(
                config_dir=config_dir_path,
                option="--account",
                value="my_account",
            )
            print(
                f"  single plugin: {command_prefix} bootstrap "
                f"{plugin_option} {account_option}"
            )
        if len(installed_plugins) > 1:
            plugins_option = _display_command_option(
                config_dir=config_dir_path,
                option="--plugins",
                value=plugins,
            )
            account_option = _display_command_option(
                config_dir=config_dir_path,
                option="--account",
                value="my_account",
            )
            print(
                f"  batch: {command_prefix} bootstrap "
                f"{plugins_option} {account_option}"
            )
            print(
                f"  preview: {command_prefix} bootstrap "
                f"{plugins_option} {account_option} --dry-mode"
            )
        print("  account name is optional; default is used when omitted")
        return 0

    print("accounts:")
    for account in account_names:
        active_plugins = sorted(
            dict.fromkeys(active_plugins_by_account.get(account, []))
        )
        configured_plugins = sorted(
            dict.fromkeys(configured_plugins_by_account.get(account, []))
        )
        inactive_plugins = [
            plugin for plugin in configured_plugins if plugin not in active_plugins
        ]
        print(
            _format_activation_account_row(
                account,
                installed_plugins=installed_plugins,
                active_plugins=active_plugins,
                color=color,
            )
        )
        if inactive_plugins:
            print("    activate:")
            for plugin in inactive_plugins:
                plugin_option = _display_command_option(
                    config_dir=config_dir_path,
                    option="--plugin",
                    value=plugin,
                )
                account_option = _display_command_option(
                    config_dir=config_dir_path,
                    option="--account",
                    value=account,
                )
                print(
                    f"      {command_prefix} config activate "
                    f"{plugin_option} {account_option}"
                )
    return 0


def _run_tui(*, config_dir: str) -> int:
    from .tui import tui_available

    if not tui_available():
        print_cli_error(
            "the text interface is not installed",
            area="tui",
            details=(
                'Python: pip install "arbiter-server[tui]"',
                "Reploy: reploy bundle add application/tui, then reploy build",
            ),
        )
        return 1
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print_cli_error("the text interface needs an interactive terminal", area="tui")
        return 1
    config_dir_path = Path(config_dir).expanduser()

    def load_accounts() -> list[AccountListing]:
        lines = _read_defaults_config_lines(
            _plugins_config_file_path(config_dir_path),
            config_label="plugins config",
        )
        return list_accounts(
            config_dir_path,
            active_items=_active_group_items(lines, _config_group_for_kind("account")),
            installed_plugins=service_plugin_names(),
        )

    try:
        load_accounts()
    except (OSError, ValueError) as exc:
        print_cli_error(str(exc), area="config")
        return 1
    from .tui.app import run_setup_app

    return run_setup_app(
        location=_display_config_path(config_dir_path), load_accounts=load_accounts
    )


def _run_config_account_activation(
    *,
    action: str,
    config_dir: str,
    config_name: str,
    option_plugin: str | None,
    option_account: str | None,
    enroll: bool = False,
    replace_credential: bool = False,
    token_stdin: bool = False,
    forward_verify: bool = False,
    unenroll: bool = False,
    overrides: Sequence[str] = (),
) -> int:
    administration = enroll or replace_credential or unenroll
    if (administration or token_stdin or forward_verify) and (
        action != "activate"
        or enroll + replace_credential + unenroll != 1
        or (unenroll and token_stdin)
        or (forward_verify and not replace_credential)
        or option_plugin is None
        or option_account is None
        or len(option_plugin.split(",")) != 1
        or "," in option_account
    ):
        print_cli_error(
            "credential administration requires one explicit plugin/account activation",
            area="config",
        )
        return 2
    if administration:
        assert option_plugin is not None and option_account is not None
        return _run_plugin_account_administration(
            config_dir=config_dir,
            config_name=config_name,
            plugin_name=option_plugin,
            account_name=option_account,
            action=(
                "replace"
                if replace_credential
                else "unenroll" if unenroll else "enroll"
            ),
            token_stdin=token_stdin,
            forward_verify=forward_verify,
            overrides=overrides,
        )
    if option_plugin is None and option_account is None:
        return _run_config_activation_summary(
            config_dir=config_dir,
            config_name=config_name,
        )
    if option_plugin is None or option_account is None:
        print_cli_error(
            f"config {action} requires --plugin/--plugins and " "--account/--accounts",
            area="config",
        )
        return 2
    plugins = _split_cli_name_list(option_plugin, label="plugin", area="config")
    if plugins is None:
        return 2
    if action == "activate":
        return _run_config_activate_account(
            config_dir=config_dir,
            config_name=config_name,
            plugins=plugins,
            name=option_account,
        )
    if action == "deactivate":
        return _run_config_deactivate_account(
            config_dir=config_dir,
            config_name=config_name,
            plugins=plugins,
            name=option_account,
        )
    raise AssertionError(f"unknown activation action: {action}")


def _open_operator_terminal():
    return open("CONOUT$" if os.name == "nt" else "/dev/tty", "w", encoding="utf-8")


def _read_account_secret(*, token_stdin: bool) -> str:
    if token_stdin:
        stream = getattr(sys.stdin, "buffer", sys.stdin)
        raw = stream.read(8195)
        value = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        if value.endswith("\r\n"):
            value = value[:-2]
        elif value.endswith("\n"):
            value = value[:-1]
    else:
        if not sys.stdin.isatty():
            raise ValueError("redirected credential input requires --token-stdin")
        import getpass
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            value = getpass.getpass("Provider token: ")
    if (
        not value
        or len(value.encode("utf-8")) > 8192
        or any(c in value for c in "\x00\r\n")
    ):
        raise ValueError("invalid credential input")
    return value


def _run_plugin_account_administration(
    *,
    config_dir: str,
    config_name: str,
    plugin_name: str,
    account_name: str,
    action: str,
    token_stdin: bool,
    forward_verify: bool = False,
    overrides: Sequence[str] = (),
) -> int:
    try:
        if not _validate_bootstrap_object_args(plugin_name, account_name):
            return 2
        plugins = _service_plugin_map(discover_service_plugins(names=[plugin_name]))
        service_plugin = plugins[plugin_name]
        if not callable(getattr(service_plugin, "administer_account", None)):
            print_cli_error(
                "selected plugin does not support account administration", area="config"
            )
            return 2
        with ExitStack() as stack:
            terminal: TextIO | None = None
            # Unenrollment changes only the private binding, not configuration.
            if action != "unenroll":
                status = _run_config_activate_account(
                    config_dir=config_dir,
                    config_name=config_name,
                    plugins=[plugin_name],
                    name=account_name,
                )
                if status:
                    return status
            try:
                # Use the server's own overrides. They can move the private data
                # directory, for example in a container deployment.
                cfg = compose_config(
                    config_dir=config_dir,
                    config_name=config_name,
                    overrides=overrides,
                    enforce_runtime_permissions=True,
                )
            except (CompactHydraException, ValueError) as error:
                # No credential has been read yet. Show the configuration problem.
                print_cli_error(str(error), area="config")
                return 1
            accounts = service_accounts_for(cfg, plugin_name) or {}
            policies = service_policies_for(cfg, plugin_name)

            def read_secret() -> str:
                nonlocal terminal
                # The plugin first checks for an already committed binding.
                # Prove terminal availability before provider I/O when the plugin
                # must show the operator a challenge or an instruction.
                if action == "enroll" or forward_verify:
                    try:
                        terminal = stack.enter_context(_open_operator_terminal())
                    except OSError:
                        raise OperationError(
                            "plugin_error",
                            "No operator terminal is available.",
                            plugin=plugin_name,
                            domain_code="no_operator_terminal",
                            transient="no",
                            replay="safe",
                        ) from None
                return _read_account_secret(token_stdin=token_stdin)

            def show_challenge(value: str) -> None:
                if terminal is None:
                    raise ValueError("no terminal for enrollment")
                terminal.write(value + "\n")
                terminal.flush()

            result = administer_service_account(
                service_plugin,
                action=action,
                account=account_name,
                resolved_accounts=accounts,
                resolved_policies=policies,
                runtime_context=_service_runtime_context(cfg, service_plugin),
                secret_input=read_secret,
                challenge_output=show_challenge,
                forward_verify_requested=forward_verify,
            )
            expected = "unbound" if action == "unenroll" else "ready"
            if not isinstance(result, Mapping) or result.get("status") != expected:
                raise ValueError("administration did not report readiness")
        print(f"account {expected}: {plugin_name}/{account_name}")
        return 0
    except (KeyboardInterrupt, EOFError):
        print_cli_error(
            "account administration cancelled; inspect readiness before retrying",
            area="config",
        )
        return 1
    except Exception as error:
        # Provider bodies, exception diagnostics and secrets never reach CLI output.
        # A plugin's domain code is a fixed public name, so it is safe to show.
        reason = error.domain_code if isinstance(error, OperationError) else None
        print_cli_error(
            "account administration failed"
            + (f" ({reason})" if reason else "")
            + "; configuration is preserved; inspect account readiness before retrying",
            area="config",
        )
        return 1


def _display_command_prefix(*, config_dir: Path) -> str:
    app_command_prefix = os.environ.get("REPLOY_APP_COMMAND_PREFIX", "").strip()
    if app_command_prefix:
        return app_command_prefix
    if config_dir == Path("/deployment/conf"):
        return "./appctl"
    return f"arbiter-server --config-dir {config_dir}"


def _display_command_option(*, config_dir: Path, option: str, value: str) -> str:
    app_command_prefix = os.environ.get("REPLOY_APP_COMMAND_PREFIX", "").strip()
    separator = (
        "=" if app_command_prefix or config_dir == Path("/deployment/conf") else " "
    )
    return f"{option}{separator}{value}"


def _display_activation_command_prefix(*, config_dir: Path) -> str:
    return f"{_display_command_prefix(config_dir=config_dir)} config activate"


def _print_bootstrap_activation_hint(
    *,
    config_dir: Path,
    config_name: str,
    plugins: Sequence[str],
    kind: BootstrapObjectKind,
    name: str,
) -> None:
    plugins_config_file = _plugins_config_file_path(config_dir)
    print("")
    if kind == "account":
        command_prefix = _display_command_prefix(config_dir=config_dir)
        activation_command_prefix = _display_activation_command_prefix(
            config_dir=config_dir
        )
        if len(plugins) == 1:
            print("Edit the generated account and policy files.")
            print("")
            print("Rebuild the env file after edits:")
            print(f"  {command_prefix} env bootstrap")
            print("")
            print("Review activation status:")
            print(f"  {activation_command_prefix}")
            print("")
            print("Activate the account when ready:")
        else:
            print("Edit the generated account and policy files.")
            print("")
            print("Rebuild the env file after edits:")
            print(f"  {command_prefix} env bootstrap")
            print("")
            print("Review activation status:")
            print(f"  {activation_command_prefix}")
            print("")
            print("Activate the accounts when ready:")
        plugin_flag = "--plugin" if len(plugins) == 1 else "--plugins"
        plugin_option = _display_command_option(
            config_dir=config_dir,
            option=plugin_flag,
            value=",".join(plugins),
        )
        account_option = _display_command_option(
            config_dir=config_dir,
            option="--account",
            value=name,
        )
        print(f"  {activation_command_prefix} " f"{plugin_option} {account_option}")
        print("")
        print("Then inspect the composed config with:")
        print(f"  {command_prefix} config show")
        return
    if len(plugins) == 1:
        print(
            "To activate the generated policy, add this to " f"{plugins_config_file}:"
        )
    else:
        print(
            "To activate the generated policies, add this to " f"{plugins_config_file}:"
        )
    print("defaults:")
    print(f"  - {_config_group_for_kind('policy')}:")
    for plugin in plugins:
        print(f"    - {_config_group_item(plugin, name)}")
    print("")
    print("Then inspect the composed config with:")
    print(f"  {_display_command_prefix(config_dir=config_dir)} config show")


def _run_plugin_bootstrap(
    *,
    plugin: str,
    kind: BootstrapObjectKind,
    name: str | None,
    config_dir: str | None,
    config_name: str,
    force: bool,
    variant: str | None = None,
    list_variants: bool = False,
    dry_mode: bool = False,
) -> int:
    plugins = _split_cli_name_list(plugin, label="plugin", area="bootstrap")
    if plugins is None:
        return 2
    if len(plugins) > 1 and list_variants:
        print_cli_error(
            "--list-variants accepts one plugin at a time",
            area="bootstrap",
        )
        return 2
    if list_variants:
        return _run_plugin_bootstrap_list_variants(plugin=plugins[0], kind=kind)
    if kind == "account" and name is None:
        name = "default"
    if name is None:
        print_cli_error(f"bootstrap --{kind} requires name", area="bootstrap")
        return 2
    config_dir_path = _ensure_config_dir(config_dir)
    if config_dir_path is None:
        return 2
    files = []
    for plugin_name in plugins:
        plugin_files = _plugin_bootstrap_files(
            plugin=plugin_name,
            kind=kind,
            name=name,
            config_dir=config_dir_path,
            variant=variant,
        )
        if plugin_files is None:
            return 1
        if not plugin_files:
            return 2
        files.extend(plugin_files)
    if dry_mode:
        try:
            _print_bootstrap_file_plan(files, force=force)
        except ValueError as exc:
            print_cli_error(str(exc), area="bootstrap")
            return 1
        return 0
    result = _write_bootstrap_files(files, force=force)
    if result == 0:
        _print_bootstrap_activation_hint(
            config_dir=config_dir_path,
            config_name=config_name,
            plugins=plugins,
            kind=kind,
            name=name,
        )
    return result


def _plugin_bootstrap_files(
    *,
    plugin: str,
    kind: BootstrapObjectKind,
    name: str,
    config_dir: Path,
    variant: str | None,
) -> list[tuple[Path, str]] | None:
    if not _validate_bootstrap_object_args(plugin, name):
        return []
    content = _load_plugin_example_yaml(plugin, kind, name, variant=variant)
    if content is None:
        return None
    files = [
        (
            _bootstrap_object_path(
                config_dir=config_dir,
                plugin=plugin,
                kind=kind,
                name=name,
            ),
            content,
        )
    ]
    if kind == "account":
        policy_name = _bootstrap_account_policy_name(name)
        policy_content = _load_plugin_example_yaml(
            plugin,
            "policy",
            policy_name,
            variant=variant,
        )
        if policy_content is None:
            return None
        files.append(
            (
                _bootstrap_object_path(
                    config_dir=config_dir,
                    plugin=plugin,
                    kind="policy",
                    name=policy_name,
                ),
                policy_content,
            )
        )
    return files


def _config_override(value: str) -> str:
    # Accounts are selected with options. Reject a positional account or plugin.
    if "=" not in value:
        raise argparse.ArgumentTypeError(f"unrecognized arguments: {value}")
    return value


def _add_override_arguments(parser: argparse.ArgumentParser, *, help_text: str) -> None:
    parser.add_argument(
        "overrides",
        nargs=argparse.REMAINDER,
        help=help_text,
    )


def _extract_global_config_args(args: Sequence[str]) -> list[str]:
    extracted: list[str] = []
    remaining: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            remaining.extend(args[index:])
            break
        if arg == "--unsafe-skip-runtime-permission-checks":
            extracted.append(arg)
            index += 1
            continue
        if arg in {"--config-dir", "--config-name"}:
            extracted.append(arg)
            if index + 1 < len(args):
                extracted.append(args[index + 1])
                index += 2
                continue
            index += 1
            continue
        if arg.startswith("--config-dir=") or arg.startswith("--config-name="):
            extracted.append(arg)
            index += 1
            continue
        remaining.append(arg)
        index += 1
    return [*extracted, *remaining]


BOTH_GRANTS = (
    "Email replies and drafts need the smtp account and the imap account of the "
    "same name."
)
GRANT_NOTICE = (
    "Grants do not restrict the existing API yet. It does not check enrollments."
)
DENIAL_NOTICE = (
    "The denial is permanent. This agent identity cannot enroll again at this "
    "server. The existing API does not check enrollments yet, so the denial does "
    "not restrict that API."
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="arbiter-server",
        description="Policy-controlled HTTP gateway for agent-accessible services.",
    )
    parser.add_argument(
        "--config-dir",
        default=DEFAULT_CONFIG_DIR,
        help=f"filesystem directory containing the root Hydra config (default: {DEFAULT_CONFIG_DIR})",
    )
    parser.add_argument(
        "--config-name",
        default=DEFAULT_SERVER_CONFIG_NAME,
        help="root config file name without .yaml",
    )
    parser.add_argument(
        "--unsafe-skip-runtime-permission-checks",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    authority = subcommands.add_parser(
        "authority",
        help="initialize or inspect authority through local OS authentication",
    )
    authority_commands = authority.add_subparsers(
        dest="authority_command", required=True
    )
    for action in ("init", "status"):
        command = authority_commands.add_parser(action)
        command.add_argument("--state-dir", type=Path, required=True)
        command.add_argument("--json", action="store_true")
        if action == "init":
            command.add_argument(
                "--recovery-file",
                type=Path,
                required=True,
                help="external operator-only recovery file in an existing private directory",
            )
            command.add_argument(
                "--reuse-recovery-file",
                action="store_true",
                help="reuse existing recovery keys and register this server's backup verifier",
            )

    issuer = authority_commands.add_parser(
        "owner-issuer", help="manage independently registered public owner issuers"
    )
    issuer_commands = issuer.add_subparsers(dest="owner_issuer_command", required=True)
    for action in ("register", "list", "export", "remove"):
        command = issuer_commands.add_parser(action)
        command.add_argument("--state-dir", type=Path, required=True)
        if action != "export":
            command.add_argument("--json", action="store_true")
        if action == "register":
            command.add_argument("--certificate-file", type=Path, required=True)
        elif action in {"export", "remove"}:
            command.add_argument("--issuer-sha256", required=True)
        else:
            command.add_argument(
                "--cursor", help="continue after this exact issuer fingerprint"
            )

    enrollment = subcommands.add_parser(
        "enrollment",
        help="open or approve enrollment through authenticated local control",
    )
    enrollment_commands = enrollment.add_subparsers(
        dest="enrollment_command", required=True
    )
    for action in ("open", "list", "approve", "reject"):
        command = enrollment_commands.add_parser(action)
        command.add_argument("--state-dir", type=Path, required=True)
        command.add_argument("--json", action="store_true")
        if action == "list":
            command.add_argument(
                "--enrolled",
                action="store_true",
                help="list the enrolled clients of the running server and their grants "
                "instead of pending requests",
            )
        if action in {"approve", "reject"}:
            command.add_argument(
                "--selector",
                required=True,
                help="public selector from enrollment list; use --selector=VALUE",
            )
        if action == "approve":
            command.add_argument(
                "--grant",
                action="append",
                default=[],
                metavar="PLUGIN/ACCOUNT",
                help="grant this configured account; repeat for multiple accounts",
            )

    grant = enrollment_commands.add_parser(
        "grant",
        help="add or remove one account of an enrolled client",
        description="Add or remove one account of an enrolled client. "
        f"{BOTH_GRANTS} {GRANT_NOTICE}",
    ).add_subparsers(dest="grant_command", required=True)
    for action, text in (
        ("add", "Give one enrolled client one more configured account."),
        (
            "remove",
            "Take one account from one enrolled client, also if the account "
            "is no longer configured.",
        ),
    ):
        command = grant.add_parser(
            action, help=text, description=f"{text} {BOTH_GRANTS} {GRANT_NOTICE}"
        )
        command.add_argument("--state-dir", type=Path, required=True)
        command.add_argument("--json", action="store_true")
        command.add_argument(
            "--enrollment-id",
            required=True,
            help="exact enrollment ID from enrollment list --enrolled",
        )
        command.add_argument("--grant", required=True, metavar="PLUGIN/ACCOUNT")

    deny = enrollment_commands.add_parser(
        "deny",
        help="permanently deny one enrolled client",
        description=f"Permanently deny one enrolled client. {DENIAL_NOTICE}",
    )
    deny.add_argument("--state-dir", type=Path, required=True)
    deny.add_argument("--json", action="store_true")
    deny.add_argument(
        "--enrollment-id",
        required=True,
        help="exact enrollment ID from enrollment list --enrolled",
    )

    serve = subcommands.add_parser("serve", help="run the Arbiter HTTP server")
    _add_override_arguments(
        serve,
        help_text="Hydra-style config overrides applied before serving",
    )

    config = subcommands.add_parser("config", help="inspect and validate config")
    config_subcommands = config.add_subparsers(dest="config_command", required=True)
    check = config_subcommands.add_parser(
        "check",
        allow_abbrev=False,
        help="validate config and service runtime construction without serving",
    )
    check.add_argument(
        "--live",
        action="store_true",
        help="also run live account readiness checks using configured credentials",
    )
    check.add_argument(
        "--plugin",
        action="append",
        metavar="PLUGIN",
        help="check one configured plugin",
    )
    check.add_argument(
        "--account",
        action="append",
        metavar="NAME",
        help="check one account (must be unambiguous)",
    )
    check.add_argument(
        "--fix",
        action="store_true",
        help="preview and confirm missing folder creation for one live IMAP account",
    )
    _add_override_arguments(
        check,
        help_text="Hydra-style config overrides applied before validation",
    )
    show = config_subcommands.add_parser(
        "show",
        help="print the composed Arbiter config",
    )
    show.add_argument(
        "--resolve",
        action="store_true",
        help="resolve OmegaConf interpolations before printing",
    )
    show.add_argument(
        "--package",
        help="print only a specific config package path",
    )
    show.add_argument(
        "--value",
        action="store_true",
        help="print the selected scalar package value without YAML",
    )
    _add_override_arguments(
        show,
        help_text="Hydra-style config overrides applied before printing",
    )
    for activation_action in ("activate", "deactivate"):
        action_description = (
            "Show account activation status when no target is provided. "
            f"With a target, {activation_action} an account for one or more "
            "comma-separated plugins by updating plugins.yaml."
        )
        activation = config_subcommands.add_parser(
            activation_action,
            usage=f"%(prog)s [--plugin PLUGIN --account NAME]",
            help=f"{activation_action} an account in plugins.yaml",
            description=action_description,
            epilog=(
                "Examples:\n"
                f"  arbiter-server config {activation_action}\n"
                f"  arbiter-server config {activation_action} --plugin imap --account my_account\n"
                f"  arbiter-server config {activation_action} --plugins imap,smtp --account my_account"
            ),
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        activation_plugin_group = activation.add_mutually_exclusive_group()
        activation_plugin_group.add_argument(
            "--plugin",
            "--plugins",
            dest="option_plugin",
            metavar="PLUGIN",
            help="plugin name or comma-separated plugin names",
        )
        activation_account_group = activation.add_mutually_exclusive_group()
        activation_account_group.add_argument(
            "--account",
            "--accounts",
            dest="option_account",
            metavar="NAME",
            help="account name to activate or deactivate for selected plugins",
        )
        administration_group = activation.add_mutually_exclusive_group()
        administration_group.add_argument(
            "--enroll",
            action="store_true",
            help="prove and enroll one account using the plugin's local operator hook",
        )
        administration_group.add_argument(
            "--replace-credential",
            action="store_true",
            help="verify a replacement credential for one enrolled account",
        )
        administration_group.add_argument(
            "--unenroll",
            action="store_true",
            help="remove one account's stored credential and keep its history",
        )
        activation.add_argument(
            "--forward-verify",
            action="store_true",
            help="with --replace-credential, verify an empty chat using one new message",
        )
        activation.add_argument(
            "--token-stdin",
            action="store_true",
            help="read the provider token from bounded standard input",
        )
        if activation_action == "activate":
            activation.add_argument(
                "overrides",
                nargs="*",
                type=_config_override,
                metavar="KEY=VALUE",
                help="server config overrides used by account administration",
            )

    bootstrap = subcommands.add_parser(
        "bootstrap",
        help="create config templates",
        description=(
            "Create Arbiter config templates. Prefer the option form for "
            "plugin account bootstrap."
        ),
        epilog=(
            "Examples:\n"
            "  arbiter-server bootstrap --server\n"
            "  arbiter-server bootstrap --plugin imap --account my_account\n"
            "  arbiter-server bootstrap --plugins imap,smtp --account my_account\n"
            "  arbiter-server bootstrap --plugin smtp --policy readonly\n"
            "  arbiter-server bootstrap --plugin imap --policy --list-variants\n"
            "  arbiter-server bootstrap --plugins imap,smtp --account my_account --dry-mode\n"
            "\n"
            "If --account/--accounts is omitted, the account name defaults to "
            "default."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    bootstrap_plugin_group = bootstrap.add_mutually_exclusive_group()
    bootstrap_plugin_group.add_argument(
        "--plugin",
        "--plugins",
        dest="option_plugin",
        metavar="PLUGIN",
        help="plugin name or comma-separated plugin names",
    )
    bootstrap_plugin_group.add_argument(
        "--server",
        action="store_true",
        help="create the main Arbiter config",
    )
    bootstrap_kind_group = bootstrap.add_mutually_exclusive_group()
    bootstrap_kind_group.add_argument(
        "--account",
        "--accounts",
        dest="option_account",
        metavar="NAME",
        help="account name to create for selected plugins (default: default)",
    )
    bootstrap_kind_group.add_argument(
        "--policy",
        "--policies",
        dest="option_policy",
        metavar="NAME",
        nargs="?",
        const="",
        help="policy name to create for selected plugins",
    )
    bootstrap.add_argument(
        "--variant",
        help="bootstrap template variant when the plugin provides variants",
    )
    bootstrap.add_argument(
        "--list-variants",
        action="store_true",
        help="list bootstrap variants for this plugin and kind",
    )
    bootstrap.add_argument(
        "--force",
        action="store_true",
        help="overwrite an existing config object file",
    )
    bootstrap.add_argument(
        "--dry-mode",
        action="store_true",
        help="show which bootstrap files would be written without changing files",
    )
    env = subcommands.add_parser("env", help="inspect and bootstrap env files")
    env_subcommands = env.add_subparsers(dest="env_command", required=True)
    env_check = env_subcommands.add_parser(
        "check",
        help="check that all config env references are satisfied",
    )
    _add_override_arguments(
        env_check,
        help_text="Hydra-style config overrides applied before checking env",
    )
    env_bootstrap = env_subcommands.add_parser(
        "bootstrap",
        help="rebuild the configured env file with missing variables",
    )
    _add_override_arguments(
        env_bootstrap,
        help_text="Hydra-style config overrides applied before bootstrapping env",
    )

    subcommands.add_parser(
        "tui",
        help="view configured accounts in a text interface",
        description=(
            "View configured accounts in a text interface. This version does not "
            'change any file. It needs the optional "tui" extra.'
        ),
    )

    version_command = subcommands.add_parser(
        "version",
        help="print Arbiter server and plugin versions",
    )
    version_command.add_argument(
        "--json",
        action="store_true",
        help="print version information as JSON",
    )

    plugins = subcommands.add_parser("plugins", help="inspect service plugins")
    plugin_subcommands = plugins.add_subparsers(dest="plugins_command", required=True)
    plugins_list = plugin_subcommands.add_parser(
        "list",
        help="list installed service plugins",
    )
    plugins_list.add_argument(
        "--json",
        action="store_true",
        help="print plugin names as JSON",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _extract_global_config_args(list(sys.argv[1:] if argv is None else argv))
    parser = _build_parser()

    if args == ["-h"] or args == ["--help"]:
        parser.print_help()
        return 0

    namespace = parser.parse_args(args)
    if namespace.command == "enrollment" and namespace.enrollment_command in {
        "deny",
        "grant",
    }:
        from .live_authority import change_cli

        denial = namespace.enrollment_command == "deny"
        arguments: dict[str, object] = {"enrollment_id": namespace.enrollment_id}
        if not denial:
            arguments["grant"] = namespace.grant
        return change_cli(
            namespace.state_dir,
            "deny" if denial else f"grant-{namespace.grant_command}",
            arguments,
            notice=DENIAL_NOTICE if denial else GRANT_NOTICE,
            as_json=namespace.json,
        )
    if namespace.command == "enrollment":
        from .enrollment_admin import enrollment_cli

        return enrollment_cli(
            namespace.enrollment_command,
            namespace.state_dir,
            selector=getattr(namespace, "selector", None),
            grants=getattr(namespace, "grant", None),
            enrolled=getattr(namespace, "enrolled", False),
            as_json=namespace.json,
        )
    if namespace.command == "authority":
        if namespace.authority_command == "owner-issuer":
            from .issuer_admin import issuer_cli

            return issuer_cli(
                namespace.owner_issuer_command,
                namespace.state_dir,
                certificate_file=getattr(namespace, "certificate_file", None),
                issuer_sha256=getattr(namespace, "issuer_sha256", None),
                cursor=getattr(namespace, "cursor", None),
                as_json=getattr(namespace, "json", False),
            )
        from .authority import authority_cli

        return authority_cli(
            namespace.authority_command,
            namespace.state_dir,
            as_json=namespace.json,
            recovery_file=getattr(namespace, "recovery_file", None),
            reuse_recovery_file=getattr(namespace, "reuse_recovery_file", False),
        )
    if namespace.command == "serve":
        return _run_serve(
            config_dir=namespace.config_dir,
            config_name=namespace.config_name,
            overrides=namespace.overrides,
            skip_runtime_permission_checks=(
                namespace.unsafe_skip_runtime_permission_checks
            ),
        )
    if namespace.command == "config" and namespace.config_command == "check":
        return _run_config_check(
            config_dir=namespace.config_dir,
            config_name=namespace.config_name,
            overrides=namespace.overrides,
            live=namespace.live,
            plugins=namespace.plugin,
            accounts=namespace.account,
            fix=namespace.fix,
        )
    if namespace.command == "config" and namespace.config_command == "show":
        return _run_config_show(
            config_dir=namespace.config_dir,
            config_name=namespace.config_name,
            overrides=namespace.overrides,
            resolve=namespace.resolve,
            package=namespace.package,
            value=namespace.value,
        )
    if namespace.command == "config" and namespace.config_command in {
        "activate",
        "deactivate",
    }:
        return _run_config_account_activation(
            action=namespace.config_command,
            config_dir=namespace.config_dir,
            config_name=namespace.config_name,
            option_plugin=namespace.option_plugin,
            option_account=namespace.option_account,
            enroll=namespace.enroll,
            replace_credential=namespace.replace_credential,
            token_stdin=namespace.token_stdin,
            forward_verify=namespace.forward_verify,
            unenroll=namespace.unenroll,
            overrides=getattr(namespace, "overrides", ()),
        )
    if namespace.command == "env" and namespace.env_command == "check":
        return _run_env_check(
            config_dir=namespace.config_dir,
            config_name=namespace.config_name,
            overrides=namespace.overrides,
        )
    if namespace.command == "env" and namespace.env_command == "bootstrap":
        return _run_env_bootstrap(
            config_dir=namespace.config_dir,
            config_name=namespace.config_name,
            overrides=namespace.overrides,
        )
    if namespace.command == "tui":
        return _run_tui(config_dir=namespace.config_dir)
    if namespace.command == "version":
        _print_runtime_version_info(as_json=namespace.json)
        return 0
    if namespace.command == "plugins" and namespace.plugins_command == "list":
        if namespace.json:
            _print_runtime_version_info(as_json=True)
        else:
            for name in service_plugin_names():
                print(name)
        return 0
    if namespace.command == "bootstrap" and namespace.server:
        if namespace.option_plugin is not None:
            print_cli_error(
                "--server cannot be combined with --plugin/--plugins",
                area="bootstrap",
            )
            return 2
        if namespace.option_account is not None or namespace.option_policy is not None:
            print_cli_error(
                "--server cannot be combined with --account/--accounts or --policy/--policies",
                area="bootstrap",
            )
            return 2
        if (
            namespace.variant is not None
            or namespace.list_variants
            or namespace.dry_mode
        ):
            print_cli_error(
                "--server cannot be combined with plugin bootstrap options",
                area="bootstrap",
            )
            return 2
        return _run_bootstrap_server(
            config_dir=namespace.config_dir,
            config_name=namespace.config_name,
            force=namespace.force,
        )
    if namespace.command == "bootstrap" and namespace.option_plugin is not None:
        kind: BootstrapObjectKind = "account"
        name = namespace.option_account
        if namespace.option_policy is not None:
            kind = "policy"
            name = namespace.option_policy or None
        return _run_plugin_bootstrap(
            plugin=namespace.option_plugin,
            kind=kind,
            name=name,
            config_dir=namespace.config_dir,
            config_name=namespace.config_name,
            force=namespace.force,
            variant=namespace.variant,
            list_variants=namespace.list_variants,
            dry_mode=namespace.dry_mode,
        )
    if namespace.command == "bootstrap" and (
        namespace.option_account is not None
        or namespace.option_policy is not None
        or namespace.variant is not None
        or namespace.list_variants
        or namespace.dry_mode
    ):
        print_cli_error(
            "bootstrap options require --plugin/--plugins",
            area="bootstrap",
        )
        return 2

    parser.error("unknown command")

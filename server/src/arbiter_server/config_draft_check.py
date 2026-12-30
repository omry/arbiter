"""Check a config draft in its own process.

The server keeps an environment variable that is already set, so a process
that loaded an old secret would keep testing the old one. A new process always
sees the new values, and its memory is gone when the check ends.

The request arrives on standard input. The result leaves on standard output.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, redirect_stdout
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from typing import Any, cast

from omegaconf import DictConfig, ListConfig, OmegaConf
from omegaconf.errors import OmegaConfBaseException

from .config import set_config_dir
from .config_draft import (
    MIN_HIDDEN_LENGTH,
    Account,
    ConfigDraft,
    LiveResult,
    Problem,
    env_names,
    find_secrets,
)
from .config_fields import installed_config_fields
from .config_files import (
    BootstrapObjectKind,
    configured_env_file,
    env_text_values,
    parse_env_value,
    read_env_file_values,
)
from .file_protection import ensure_runtime_config_permissions
from .main import (
    ConfigCheckComponentReport,
    collect_env_references,
    compose_config_files,
    config_check_components,
    scope_config_check,
)
from .services import ConfigCheckIssue
from .yaml_edit import yaml_leaves


class _Redactor:
    """Hide secrets in messages."""

    def __init__(self) -> None:
        self._texts: set[str] = set()

    def add(self, values: Iterable[object]) -> None:
        for value in map(str, values):
            self._texts |= {
                text
                for text in (value, repr(value)[1:-1])
                if len(text) >= MIN_HIDDEN_LENGTH
            }

    def __call__(self, message: object) -> str:
        text = str(message)
        for hidden in sorted(self._texts, key=len, reverse=True):
            text = text.replace(hidden, "<hidden>")
        return text


def run_check(request: Mapping[str, Any]) -> dict[str, object]:
    config_dir = Path(request["config_dir"])
    env_file = None if request["env_file"] is None else Path(request["env_file"])
    new_env: dict[str, str] = {}
    saved_env: dict[str, str] = {}
    if env_file is not None:
        new_env = _parsed(env_text_values(request["env_text"] or "", env_file=env_file))
    # The draft can change the env file setting, so read the saved one from disk.
    saved_env_file = configured_env_file(
        config_dir=config_dir, config_name=request["config_name"]
    )
    if saved_env_file is not None:
        saved_env = _parsed(read_env_file_values(saved_env_file, missing_ok=True))
    accounts = _accounts(request["edited_accounts"])
    policies = _accounts(request["edited_policies"])

    with TemporaryDirectory(prefix="arbiter-check-") as directory:
        candidate, original = Path(directory) / "new", Path(directory) / "saved"
        _copy_yaml(config_dir, candidate)
        _copy_yaml(config_dir, original)
        for relative, text in request["files"].items():
            path = candidate / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        redact = _Redactor()
        with _environment(new_env):
            redact.add(_secret_values(candidate))
            check = _Check(request, candidate, config_dir, env_file, redact)
            check.run(accounts, policies)
            live: list[LiveResult] = []
            if request["live"] and check.cfg is not None:
                targets = _accounts(request["live_accounts"]) or _affected_accounts(
                    check.cfg, accounts, policies, request["edited_env"]
                )
                live = [_live_test(check.cfg, target, redact) for target in targets]

        saved = None
        if check.problems:
            with _environment(saved_env):
                redact.add(_secret_values(original))
                saved = _Check(request, original, config_dir, saved_env_file, redact)
                saved.run(accounts, policies)
    return {
        "problems": [asdict(item) for item in check.problems],
        "warnings": [asdict(item) for item in check.warnings],
        "saved_problems": [asdict(item) for item in saved.problems] if saved else [],
        "missing_env": check.missing_env,
        "live": [asdict(item) for item in live],
    }


class _Check:
    """The static check of one version of the config files."""

    def __init__(
        self,
        request: Mapping[str, Any],
        source_dir: Path,
        config_dir: Path,
        env_file: Path | None,
        redact: _Redactor,
    ) -> None:
        self._config_name = str(request["config_name"])
        self._edited_env = list(request["edited_env"])
        self._overrides = list(request["overrides"])
        self._live_accounts = _accounts(request["live_accounts"])
        self._source_dir = source_dir
        self._config_dir = config_dir
        self._env_file = env_file
        self._redact = redact
        self.cfg: DictConfig | None = None
        self.problems: list[Problem] = []
        self.warnings: list[Problem] = []
        self.missing_env: list[str] = []

    def run(self, accounts: Sequence[Account], policies: Sequence[Account]) -> None:
        try:
            ensure_runtime_config_permissions(
                config_dir=self._config_dir, env_file=self._env_file
            )
        except (OSError, ValueError) as exc:
            # Continue. Otherwise, an old permission problem would hide a new error.
            self.problems.append(Problem(self._redact(exc)))
        try:
            cfg = self._compose()
            if self._activate_edited(cfg, accounts, policies):
                cfg = self._compose()
            references = collect_env_references(cfg)
        except Exception as exc:
            self.problems.append(self._composition_problem(exc))
            return
        self.cfg = cfg
        self._redact.add(_resolved_secrets(cfg, self._config_dir))
        self.missing_env = sorted(
            name
            for name, reference in references.items()
            if reference.default is None and not os.environ.get(name)
        )
        for component in config_check_components(cfg):
            self._add_component(component)
        self._check_values(cfg)

    def _compose(self) -> DictConfig:
        return compose_config_files(
            source_dir=self._source_dir,
            config_dir=self._config_dir,
            config_name=self._config_name,
            overrides=self._overrides,
        )

    def _activate_edited(
        self,
        cfg: DictConfig,
        accounts: Sequence[Account],
        policies: Sequence[Account],
    ) -> bool:
        """Activate edited objects in this copy, so that they are checked too."""
        draft = ConfigDraft(self._source_dir, self._config_name)
        changed = False
        for plugin, name in [
            *accounts,
            *self._live_accounts,
            *draft.accounts_with_env(self._edited_env),
        ]:
            if name not in cfg.arbiter.account.get(plugin, {}) and draft.exists(
                draft.account_file(plugin, name)
            ):
                changed |= draft.activate([plugin], name)
        for plugin, name in policies:
            if name not in cfg.arbiter.policy.get(plugin, {}) and draft.exists(
                draft.policy_file(plugin, name)
            ):
                changed |= draft.activate_policy(plugin, name)
            # A plugin checks its policies only if it has an account.
            for account in draft.accounts_with_policy(plugin, name):
                if account not in cfg.arbiter.account.get(plugin, {}):
                    changed |= draft.activate([plugin], account)
        draft.write_unchecked()
        return changed

    def _composition_problem(self, exc: BaseException) -> Problem:
        cause: BaseException | None = exc
        while cause is not None:
            key = getattr(cause, "full_key", None)
            if isinstance(cause, OmegaConfBaseException) and key:
                return _setting_problem(str(key), self._redact(cause.msg or cause))
            cause = cause.__cause__ or cause.__context__
        text = self._redact(exc)
        # Name the real file, not its temporary copy.
        for source in {str(self._source_dir), self._source_dir.as_posix()}:
            text = text.replace(source, str(self._config_dir))
        return Problem(text)

    def _add_component(self, component: ConfigCheckComponentReport) -> None:
        plugin = None if component.name == "server" else component.name

        def problem(issue: ConfigCheckIssue) -> Problem:
            return Problem(
                message=self._redact(issue.message),
                plugin=plugin,
                account=issue.account,
                policy=issue.policy,
                setting=issue.setting,
            )

        self.problems.extend(problem(issue) for issue in component.errors)
        self.warnings.extend(problem(issue) for issue in component.warnings)
        self.problems.extend(
            Problem(
                self._redact(result.message or "invalid account"),
                plugin,
                result.account,
                result.policy,
            )
            for result in component.account_results
            if result.status == "fail"
        )

    def _check_values(self, cfg: DictConfig) -> None:
        """Read every setting once, because the server reads some only when used."""
        for kind in ("account", "policy"):
            for plugin, objects in cfg.arbiter[kind].items():
                if str(plugin).startswith("_") or not isinstance(objects, DictConfig):
                    continue
                for key, exc in _unreadable(objects):
                    if not self._is_missing_env(exc):
                        prefix = f"arbiter.{kind}.{plugin}."
                        message = getattr(exc, "msg", None) or exc
                        self.problems.append(
                            _setting_problem(prefix + key, self._redact(message))
                        )

    def _is_missing_env(self, exc: BaseException) -> bool:
        # The setting can use the variable through another setting, so its own
        # text does not always name it. The check reports these separately.
        return any(
            f"Environment variable '{name}' not found" in str(exc)
            for name in self.missing_env
        )


def _unreadable(
    node: DictConfig | ListConfig, prefix: str = ""
) -> Iterator[tuple[str, BaseException]]:
    keys: list[Any] = list(
        node.keys() if isinstance(node, DictConfig) else range(len(node))
    )
    for key in keys:
        path = f"{prefix}{key}"
        if isinstance(node, DictConfig) and OmegaConf.is_missing(node, key):
            continue  # The plugin decides whether this value can stay open.
        try:
            value = node[key]
        except (OmegaConfBaseException, ValueError) as exc:
            yield path, exc
            continue
        if isinstance(value, DictConfig | ListConfig) and not value._is_none():
            yield from _unreadable(value, f"{path}.")


def _setting_problem(full_key: str, message: str) -> Problem:
    message = message.strip().splitlines()[0]
    parts = full_key.split(".", 4)
    if len(parts) == 5 and parts[0] == "arbiter" and parts[1] in {"account", "policy"}:
        kind, plugin, name, setting = parts[1:]
        return Problem(
            message=message,
            plugin=plugin,
            account=name if kind == "account" else None,
            policy=name if kind == "policy" else None,
            setting=setting,
        )
    return Problem(message, setting=full_key)


def _affected_accounts(
    cfg: DictConfig,
    accounts: Sequence[Account],
    policies: Sequence[Account],
    env_names: Sequence[str],
) -> list[Account]:
    """Find the accounts whose own files, policy or env variables changed."""
    affected: list[Account] = []
    for plugin, objects in cfg.arbiter.account.items():
        if str(plugin).startswith("_"):
            continue
        for name, node in objects.items():
            try:
                policy = str(node.get("policy"))
            except OmegaConfBaseException:
                policy = ""  # The static check already reports this setting.
            policy_node = cfg.arbiter.policy.get(plugin, {}).get(policy)
            used = set(collect_env_references(DictConfig({"account": node})))
            if policy_node is not None:
                used |= set(collect_env_references(DictConfig({"policy": policy_node})))
            if (
                (plugin, name) in accounts
                or (plugin, policy) in policies
                or (plugin, name) in policies
                or used & set(env_names)
            ):
                affected.append((str(plugin), str(name)))
    return affected


def _live_test(cfg: DictConfig, target: Account, redact: _Redactor) -> LiveResult:
    result = _run_live_test(cfg, target, redact)
    missing = re.search(r"Environment variable '(\w+)' not found", result.message)
    if missing is None:
        return result
    return replace(result, message=f"{missing[1]} is not set")


def _run_live_test(cfg: DictConfig, target: Account, redact: _Redactor) -> LiveResult:
    plugin, account = target
    try:
        scoped = scope_config_check(cfg, plugin, account, live=True)
        components = list(
            config_check_components(scoped, live=True, target_plugin=plugin)
        )
    except Exception as exc:
        return LiveResult(plugin, account, "fail", redact(exc))
    for component in components:
        if component.errors:
            return LiveResult(
                plugin, account, "fail", redact(component.errors[0].message)
            )
    for component in components:
        for result in component.account_results:
            if component.name == plugin and result.account == account:
                return LiveResult(
                    plugin, account, result.status, redact(result.message)
                )
    return LiveResult(plugin, account, "warn", "this plugin has no live test")


def _secret_values(config_dir: Path) -> list[str]:
    """Collect literal secrets, and variables that can be secret."""
    texts = [
        (path, path.read_text(encoding="utf-8")) for path in config_dir.rglob("*.yaml")
    ]
    shown, literals = find_secrets(config_dir, texts)
    used = {name for _path, text in texts for name in env_names(text)}
    return literals + [os.environ[name] for name in used - shown if name in os.environ]


def _resolved_secrets(cfg: DictConfig, config_dir: Path) -> Iterator[object]:
    """Read secrets that come from elsewhere. A secret file always holds one."""
    # Without the config types, a secret in a field for a number is readable too.
    plain = OmegaConf.create({"arbiter": OmegaConf.to_container(cfg.arbiter)})
    set_config_dir(plain, config_dir)
    for kind in ("account", "policy"):
        for plugin, objects in plain.arbiter[kind].items():
            if str(plugin).startswith("_") or not isinstance(objects, DictConfig):
                continue
            try:
                root = installed_config_fields(str(plugin))[
                    cast(BootstrapObjectKind, kind)
                ]
            except ValueError:
                continue  # The check reports a plugin that is not available.
            for name, node in objects.items():
                values = OmegaConf.to_container(node, resolve=False)
                for keys, value in yaml_leaves(values):
                    item = root.find(keys)
                    if not (item and item.secret) and "${secret_file:" not in value:
                        continue
                    current: Any = node
                    try:
                        for key in keys:
                            is_list = isinstance(current, ListConfig)
                            current = current[int(key) if is_list else key]
                    except (OmegaConfBaseException, ValueError):
                        continue  # The check reports a value that it cannot read.
                    yield current


def _accounts(items: Sequence[Sequence[str]]) -> list[Account]:
    return [(str(plugin), str(name)) for plugin, name in items]


def _parsed(values: Mapping[str, str]) -> dict[str, str]:
    return {name: parse_env_value(value) for name, value in values.items()}


@contextmanager
def _environment(values: Mapping[str, str]) -> Iterator[None]:
    """Add the env file values, as the server does when it starts."""
    before = dict(os.environ)
    for name, value in values.items():
        os.environ.setdefault(name, value)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(before)


def _copy_yaml(source: Path, target: Path, parents: tuple[str, ...] = ()) -> None:
    real = os.path.realpath(source)
    if real in parents:
        return  # A link to a directory that contains it.
    for entry in os.scandir(source):
        path, copy = Path(entry.path), target / entry.name
        if entry.is_dir():
            _copy_yaml(path, copy, (*parents, real))
        elif entry.name.endswith(".yaml") and path.exists():
            # Hydra reports a broken link if it needs the file.
            target.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(path.read_bytes())


def main() -> int:
    output = sys.stdout
    # A plugin can print. Only the result may reach standard output.
    with redirect_stdout(sys.stderr):
        result = run_check(json.loads(sys.stdin.buffer.read()))
    output.write(json.dumps(result))
    output.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

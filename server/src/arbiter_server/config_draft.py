"""Prepare a change to the Arbiter config, check it, and save it.

A draft holds the new text of each changed file in memory. Nothing on disk
changes until ``save``. Secrets go only to the env file. A draft never returns
their values, and never puts them into a preview, a check result or an error.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
import difflib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from threading import Event
from time import monotonic
from typing import Literal, cast

from omegaconf import DictConfig, OmegaConf
from omegaconf.errors import OmegaConfBaseException

from .config_fields import ConfigField, installed_config_fields
from .config_files import (
    CONFIG_FILE_MODE,
    ENV_FILE_MODE,
    ENV_REFERENCE_PATTERN,
    BootstrapObjectKind,
    active_default_configs,
    add_env_file_setting,
    add_group_item,
    bootstrap_object_path,
    config_file_path,
    config_group_for_kind,
    config_group_item,
    configured_env_file,
    defaults_lines,
    display_config_path,
    display_path_access_error,
    encode_text,
    env_text_values,
    file_access_reason,
    parse_env_value,
    plugins_config_file_path,
    remove_group_item,
    set_env_text_value,
    unset_env_text_value,
    write_bytes_with_mode,
    write_text_with_mode,
)
from .yaml_edit import (
    YamlValue,
    parse_yaml,
    set_yaml_value,
    unset_yaml_value,
    yaml_leaves,
)

STATIC_CHECK_TIMEOUT_SECONDS = 60.0
LIVE_TEST_TIMEOUT_SECONDS = 300.0
# A shorter value is not a useful secret, and hiding it would garble messages.
MIN_HIDDEN_LENGTH = 4
Account = tuple[str, str]
_ENV_ONLY = re.compile(r"\$\{oc\.env:(?P<name>[^,{}\s]+)\}")
_ENV_SETTING = re.compile(r"\$\{oc\.env:(?P<name>[^,{}\s]+)(?:,(?P<default>[^{}]*))?\}")
_PACKAGE = re.compile(r"^#\s*@package\s+(\S+)", re.MULTILINE)
_REFERENCE_ONLY = re.compile(r"\$\{[^,{}]+\}")


@dataclass(frozen=True)
class FileChange:
    path: Path
    # Removed and added lines, starting with "-" or "+".
    lines: tuple[str, ...] = ()
    # Changed variables in the env file that can be secret. It has no values.
    env_names: tuple[str, ...] = ()
    # The change cannot be shown, because it is not clear which part is secret.
    hidden: bool = False


@dataclass(frozen=True)
class FieldValue:
    # The value in the config file, or in the env file if ``env_name`` is set.
    value: object
    env_name: str | None = None
    # The default in the reference: ${oc.env:NAME,default}
    env_default: str | None = None


@dataclass(frozen=True)
class Problem:
    message: str
    plugin: str | None = None
    account: str | None = None
    policy: str | None = None
    # The setting inside the account or policy, such as "port".
    setting: str | None = None


@dataclass(frozen=True)
class LiveResult:
    plugin: str
    account: str
    status: Literal["pass", "warn", "fail"]
    message: str


@dataclass(frozen=True)
class DraftCheck:
    problems: tuple[Problem, ...] = ()
    warnings: tuple[Problem, ...] = ()
    # Problems that the saved config has without this change.
    saved_problems: tuple[Problem, ...] = ()
    missing_env: tuple[str, ...] = ()
    live: tuple[LiveResult, ...] = ()

    @property
    def new_problems(self) -> tuple[Problem, ...]:
        return tuple(item for item in self.problems if item not in self.saved_problems)

    @property
    def can_save(self) -> bool:
        return not self.new_problems

    @property
    def can_save_anyway(self) -> bool:
        """The saved config is also broken, so this change can be one of several fixes.

        One error can hide the next one. A new error is then not proof that
        this change made the config worse. The operator must decide.
        """
        return bool(self.saved_problems)


class DraftRejected(ValueError):
    def __init__(self, check: DraftCheck) -> None:
        super().__init__("the change does not pass the config check")
        self.check = check


class DraftConflict(ValueError):
    def __init__(self, paths: Sequence[Path]) -> None:
        names = ", ".join(display_config_path(path) for path in paths)
        super().__init__(f"changed on disk since it was opened: {names}")
        self.paths = tuple(paths)


@dataclass
class _File:
    saved: bytes | None = field(repr=False)
    text: str | None = field(repr=False)


class ConfigDraft:
    def __init__(
        self,
        config_dir: str | Path,
        config_name: str,
        *,
        overrides: Sequence[str] = (),
    ) -> None:
        self.config_dir = Path(config_dir).expanduser()
        self.config_name = config_name
        # The overrides that the server starts with. Only the check uses them.
        self.overrides = tuple(overrides)
        self._files: dict[Path, _File] = {}
        # Every env file that this draft opened. All of them can hold secrets.
        self._env_files: set[Path] = set()

    # Files

    def account_file(self, plugin: str, name: str) -> Path:
        return self._object_file("account", plugin, name)

    def policy_file(self, plugin: str, name: str) -> Path:
        return self._object_file("policy", plugin, name)

    def _object_file(self, kind: BootstrapObjectKind, plugin: str, name: str) -> Path:
        return bootstrap_object_path(
            config_dir=self.config_dir, plugin=plugin, kind=kind, name=name
        )

    def exists(self, path: Path) -> bool:
        return self._file(path).text is not None

    def text(self, path: Path) -> str:
        """Return the text of a YAML file with the changes in this draft."""
        if path in self._env_files:
            raise ValueError("the env file can hold secrets and is never displayed")
        return self._text(path)

    def _text(self, path: Path) -> str:
        text = self._file(path).text
        if text is None:
            raise ValueError(f"config file not found: {display_config_path(path)}")
        return text

    def set_text(self, path: Path, text: str) -> None:
        self._file(path).text = text

    def set_value(self, path: Path, keys: Sequence[str], value: YamlValue) -> None:
        self.set_text(path, set_yaml_value(self.text(path), keys, value))

    def unset_value(self, path: Path, keys: Sequence[str]) -> None:
        self.set_text(path, unset_yaml_value(self.text(path), keys))

    def _file(self, path: Path) -> _File:
        if path not in self._files:
            saved = _read_bytes(path)
            self._files[path] = _File(saved, _decode(path, saved))
        return self._files[path]

    # Secrets

    def env_is_set(self, name: str) -> bool:
        return bool(self._env_values().get(name) or os.environ.get(name))

    def env_overridden(self, name: str) -> bool:
        """Report whether this process has another value for the variable.

        A variable outside the env file takes precedence over the env file. If
        the server also has it, a change to the env file has no effect.
        """
        return name in os.environ and os.environ[name] != self._env_values().get(name)

    def set_env(self, name: str, value: str) -> None:
        env_file = self._open_env_file()
        if env_file is None:
            main_file = config_file_path(self.config_dir, self.config_name)
            self.set_text(main_file, add_env_file_setting(self.text(main_file)))
            env_file = self._open_env_file()
            assert env_file is not None
        content = self._file(env_file)
        content.text = set_env_text_value(
            content.text or "", name, value, env_file=env_file
        )

    def secret_state(self, path: Path, keys: Sequence[str]) -> str:
        """Return "set", "not set", or "in the config file" for a literal value."""
        name = self.secret_key(path, keys)
        if name is not None:
            return "set" if self.env_is_set(name) else "not set"
        value = get_value(parse_yaml(self.text(path)), keys)
        if value in (None, ""):
            return "not set"
        return "set" if is_reference(value) else "in the config file"

    def secret_key(self, path: Path, keys: Sequence[str]) -> str | None:
        """Return the name under which a secret is stored, if it has one."""
        value = get_value(parse_yaml(self.text(path)), keys)
        reference = _ENV_ONLY.fullmatch(value) if isinstance(value, str) else None
        return None if reference is None else reference["name"]

    def set_secret(self, path: Path, keys: Sequence[str], value: str) -> str:
        """Store a secret in the env file and return the name of its variable.

        The variable that the setting already uses stays. Other settings that
        use the same variable get the new value too.
        """
        name = self.secret_key(path, keys)
        if name is None:
            name = self._new_env_name(path, keys)
            self.set_value(path, keys, f"${{oc.env:{name}}}")
        self.set_env(name, value)
        return name

    def _new_env_name(self, path: Path, keys: Sequence[str]) -> str:
        """Use the same names as the generated files, such as SMTP_BOT_ACCOUNT_HOST."""
        _arbiter, kind, plugin, _file = path.relative_to(self.config_dir).parts
        parts = [plugin, path.stem]
        if not path.stem.lower().endswith(kind):
            parts.append(kind)
        base = re.sub(r"[^A-Z0-9]", "_", "_".join([*parts, *keys]).upper())
        used = {name for _path, text in self._yaml_texts() for name in env_names(text)}
        name, number = base, 2
        # A variable of this process would take precedence over the env file.
        while name in used or name in os.environ:
            name, number = f"{base}_{number}", number + 1
        return name

    def _yaml_texts(self) -> list[tuple[Path, str]]:
        paths = {*self.config_dir.rglob("*.yaml"), *self._files} - self._env_files
        return [(path, self.text(path)) for path in paths if self.exists(path)]

    def _open_env_file(self) -> Path | None:
        text = self._text(config_file_path(self.config_dir, self.config_name))
        parse_yaml(text)
        env_file = configured_env_file(
            config_dir=self.config_dir.resolve(),
            config_name=self.config_name,
            text=text,
        )
        if any(
            path in self._env_files and path != env_file for path in self._changed()
        ):
            raise ValueError(
                "save the changed secrets before you change arbiter.env_file"
            )
        if env_file is not None:
            self._env_files.add(env_file)
        return env_file

    def _env_values(self) -> dict[str, str]:
        env_file = self._open_env_file()
        if env_file is None:
            return {}
        return _env_values(env_file, self._file(env_file).text)

    def unset_env(self, name: str) -> None:
        env_file = self._open_env_file()
        if env_file is not None and self.exists(env_file):
            content = self._file(env_file)
            content.text = unset_env_text_value(
                content.text or "", name, env_file=env_file
            )

    # Fields of a form

    def field_value(
        self, path: Path, keys: Sequence[str], shown_env: Collection[str]
    ) -> FieldValue:
        """Read one field. ``shown_env`` comes from ``shown_env_names``."""
        value = get_value(parse_yaml(self.text(path)), keys)
        match = _ENV_SETTING.fullmatch(value) if isinstance(value, str) else None
        if match is None or match["name"] not in shown_env:
            return FieldValue(value)
        name = match["name"]
        return FieldValue(self._env_values().get(name), name, match["default"])

    def set_field(
        self,
        path: Path,
        keys: Sequence[str],
        value: YamlValue,
        shown_env: Collection[str],
    ) -> None:
        """Change one field, in the env file if the field uses a variable."""
        name = self.field_value(path, keys, shown_env).env_name
        if name is None or not isinstance(value, str | int | float | None):
            self.set_value(path, keys, value)
        elif value is None:
            self.unset_env(name)
        else:
            text = str(value).lower() if isinstance(value, bool) else str(value)
            self.set_env(name, text)

    def shown_env_names(self) -> set[str]:
        """List the variables whose values a form can show."""
        return find_secrets(self.config_dir, self._yaml_texts())[0]

    def add_account(self, files: Sequence[tuple[Path, str]]) -> None:
        """Add the generated files of a new account. Keep an existing policy."""
        account, *others = files
        if self.exists(account[0]):
            raise ValueError(f"the account already exists: {account[0].stem}")
        self.set_text(*account)
        for path, text in others:
            if not self.exists(path):
                self.set_text(path, text)

    def set_policy(self, plugin: str, account: str, policy: str) -> None:
        """Change the policy of an account, and the active policy if needed."""
        active = account in active_default_configs(
            self._plugins_lines(), plugin=plugin, kind="account"
        )
        if active:
            self.deactivate([plugin], account)
        self.set_value(self.account_file(plugin, account), ["policy"], policy)
        if active:
            self.activate([plugin], account)

    # Active accounts

    def activate(self, plugins: Sequence[str], name: str) -> bool:
        """Select the account and its policy. Return whether anything changed."""
        selections = [(plugin, *self._policy(plugin, name)) for plugin in plugins]
        lines = self._plugins_lines()
        changed = False
        for plugin, _policy_name, policy_config in selections:
            for kind, item in (("account", name), ("policy", policy_config)):
                changed |= add_group_item(
                    lines,
                    config_group_for_kind(cast(BootstrapObjectKind, kind)),
                    config_group_item(plugin, item),
                )
        if changed:
            self.set_text(plugins_config_file_path(self.config_dir), "".join(lines))
        return changed

    def activate_policy(self, plugin: str, name: str) -> bool:
        """Select a policy without an account."""
        lines = self._plugins_lines()
        changed = add_group_item(
            lines, config_group_for_kind("policy"), config_group_item(plugin, name)
        )
        if changed:
            self.set_text(plugins_config_file_path(self.config_dir), "".join(lines))
        return changed

    def deactivate(self, plugins: Sequence[str], name: str) -> bool:
        """Remove the account, and its policy if no active account uses it."""
        selections = [(plugin, *self._policy(plugin, name)) for plugin in plugins]
        lines = self._plugins_lines()
        changed = False
        for plugin, policy_name, policy_config in selections:
            changed |= remove_group_item(
                lines,
                config_group_for_kind("account"),
                config_group_item(plugin, name),
            )
            remaining = active_default_configs(lines, plugin=plugin, kind="account")
            if all(
                self._account_policy(plugin, account) != policy_name
                for account in remaining
            ):
                changed |= remove_group_item(
                    lines,
                    config_group_for_kind("policy"),
                    config_group_item(plugin, policy_config),
                )
        if changed:
            self.set_text(plugins_config_file_path(self.config_dir), "".join(lines))
        return changed

    def _plugins_lines(self) -> list[str]:
        path = plugins_config_file_path(self.config_dir)
        label = "plugins config"
        if not self.exists(path):
            raise ValueError(
                f"{label} not found: {display_config_path(path)}; "
                "run bootstrap --server first"
            )
        return defaults_lines(self.text(path), config_file=path, config_label=label)

    def _account_policy(self, plugin: str, name: str) -> str:
        path = self.account_file(plugin, name)
        if not self.exists(path):
            raise ValueError(f"account config not found: {display_config_path(path)}")
        text = self.text(path)
        parse_yaml(text)
        try:
            policy = OmegaConf.select(
                cast(DictConfig, OmegaConf.create(text)), "policy"
            )
        except OmegaConfBaseException as exc:
            reason = str(exc).splitlines()[0]
            raise ValueError(
                f"cannot read the policy in {display_config_path(path)}: {reason}"
            ) from exc
        if not isinstance(policy, str) or not policy:
            raise ValueError(
                "account config must define a non-empty policy: "
                f"{display_config_path(path)}"
            )
        return policy

    def _policy(self, plugin: str, name: str) -> tuple[str, str]:
        """Return the policy name and the name of its file, without the suffix."""
        policy = self._account_policy(plugin, name)
        candidates = [self.policy_file(plugin, item) for item in (policy, name)]
        for candidate in candidates:
            if self.exists(candidate):
                return policy, candidate.stem
        raise ValueError(
            f"policy config not found for account policy {policy}: expected "
            f"{display_config_path(candidates[0])} or "
            f"{display_config_path(candidates[1])}"
        )

    def policy_names(self, plugin: str, account: str) -> list[str]:
        """List the policies that this account can use.

        A policy file can give its policy another name. An account finds such a
        file only if the file has the name of the account.
        """
        result: set[str] = set()
        paths = self.policy_file(plugin, "*").parent.glob("*.yaml")
        for path in {*paths, *self._files}:
            if path.parent != self.policy_file(plugin, "*").parent:
                continue
            package = _PACKAGE.search(self.text(path)) if self.exists(path) else None
            prefix = f"arbiter.policy.{plugin}."
            name = path.stem
            if package is not None and package[1].startswith(prefix):
                name = package[1].removeprefix(prefix)
            # An account looks for the policy name first, then for its own name.
            candidates = [self.policy_file(plugin, item) for item in (name, account)]
            if path == next(filter(self.exists, candidates), None):
                result.add(name)
        return sorted(result)

    def policy_file_name(self, plugin: str, account: str) -> str:
        """Return the name of the policy file of an account, without the suffix."""
        return self._policy(plugin, account)[1]

    def accounts_with_policy(self, plugin: str, policy_file: str) -> list[str]:
        """List the accounts, active or not, that use this policy file."""
        names = {
            path.stem for path in self.account_file(plugin, "*").parent.glob("*.yaml")
        }
        result: list[str] = []
        for name in sorted(names):
            try:
                if self._policy(plugin, name)[1] == policy_file:
                    result.append(name)
            except ValueError:
                continue  # Another file is broken. This list does not report it.
        return result

    def accounts_with_env(self, names: Collection[str]) -> list[Account]:
        """List the accounts, active or not, that use one of these variables."""
        result: list[Account] = []
        for path in sorted(self.config_dir.glob("arbiter/account/*/*.yaml")):
            plugin, name = path.parent.name, path.stem
            files = [path]
            try:
                files.append(self.policy_file(plugin, self._policy(plugin, name)[1]))
            except ValueError:
                pass  # The account file alone can still use the variable.
            try:
                values = [str(parse_yaml(self.text(item))) for item in files]
            except ValueError:
                continue  # Another file is broken. This list does not report it.
            if not env_names("\n".join(values)).isdisjoint(names):
                result.append((plugin, name))
        return result

    # Review and save

    def _changed(self) -> list[Path]:
        return [
            path
            for path, content in self._files.items()
            if content.text != _decode(path, content.saved)
        ]

    def changes(self) -> tuple[FileChange, ...]:
        result: list[FileChange] = []
        for path in self._changed():
            content = self._files[path]
            before = _decode(path, content.saved)
            if path in self._env_files:
                old, new = _env_values(path, before), _env_values(path, content.text)
                names = self._changed_env_names(path)
                shown = self.shown_env_names()
                result.append(
                    FileChange(
                        path,
                        lines=tuple(
                            f"{sign}{name}={values[name]}"
                            for name in names
                            if name in shown
                            for sign, values in (("-", old), ("+", new))
                            if name in values
                        ),
                        env_names=tuple(name for name in names if name not in shown),
                    )
                )
                continue
            try:
                old_text, new_text = self._without_secrets(
                    path, before or "", content.text or ""
                )
            except ValueError:
                result.append(FileChange(path, hidden=True))
                continue
            diff = difflib.unified_diff(
                old_text.splitlines(),
                new_text.splitlines(),
                n=0,
                lineterm="",
            )
            lines = tuple(line for line in list(diff)[2:] if not line.startswith("@@"))
            result.append(FileChange(path, lines=lines))
        return tuple(result)

    def _changed_env_names(self, env_file: Path) -> list[str]:
        content = self._file(env_file)
        old = _env_values(env_file, _decode(env_file, content.saved))
        new = _env_values(env_file, content.text)
        return sorted(name for name in old | new if old.get(name) != new.get(name))

    def _without_secrets(self, path: Path, before: str, after: str) -> list[str]:
        """Hide secrets that are written directly in the file."""
        root = file_fields(self.config_dir, path)
        if root is None:
            return [before, after]
        result = [before, after]
        found: list[dict[tuple[str, ...], str]] = []
        for text in result:
            literals: dict[tuple[str, ...], str] = {}
            for keys, value in yaml_leaves(parse_yaml(text)):
                item = root.find(keys)
                if item and item.secret and value and not is_reference(value):
                    literals[keys] = value
            found.append(literals)
        for index, literals in enumerate(found):
            for keys, value in literals.items():
                changed = index == 1 and found[0].get(keys) != value
                label = "<hidden, changed>" if changed else "<hidden>"
                result[index] = set_yaml_value(result[index], keys, label)
        # The same text can also be in a comment or in another setting.
        for value in {value for literals in found for value in literals.values()}:
            if len(value) >= MIN_HIDDEN_LENGTH:
                result = [text.replace(value, "<hidden>") for text in result]
        return result

    def check(
        self,
        *,
        live: bool = False,
        accounts: Sequence[Account] = (),
        timeout: float | None = None,
        cancel: Event | None = None,
    ) -> DraftCheck:
        """Check the config with the changes in this draft.

        The static check needs no network. ``live`` also logs in to
        ``accounts``, or to the accounts that this draft changes. A separate
        process does the work, so that it always uses the new secrets.
        """
        try:
            env_file = self._open_env_file()
        except ValueError as exc:
            return _failed_check(str(exc))
        root = self.config_dir.resolve()
        files: dict[str, str] = {}
        edited: dict[str, list[Account]] = {"account": [], "policy": []}
        for path in self._changed():
            text = self._files[path].text
            if path == env_file or text is None:
                continue
            relative = path.relative_to(self.config_dir)
            files[relative.as_posix()] = text
            match relative.parts:
                case ("arbiter", ("account" | "policy") as kind, plugin, name):
                    edited[kind].append((plugin, Path(name).stem))
        env_names = [] if env_file is None else self._changed_env_names(env_file)
        request: dict[str, object] = {
            "config_dir": str(root),
            "config_name": self.config_name,
            "files": files,
            "env_file": None if env_file is None else str(env_file),
            "env_text": None if env_file is None else self._file(env_file).text,
            "edited_accounts": edited["account"],
            "edited_policies": edited["policy"],
            "edited_env": env_names,
            "overrides": list(self.overrides),
            "live": live,
            "live_accounts": list(accounts),
        }
        if timeout is None:
            timeout = (
                LIVE_TEST_TIMEOUT_SECONDS if live else STATIC_CHECK_TIMEOUT_SECONDS
            )
        return _run_check(request, timeout=timeout, cancel=cancel)

    def save(self, *, anyway: bool = False) -> DraftCheck:
        """Check the draft and write it. Write nothing if the check fails.

        ``anyway`` accepts new problems only if the saved config also has some.
        """
        links = [path for path in self._changed() if path.is_symlink()]
        if links:
            names = ", ".join(display_config_path(path) for path in links)
            raise ValueError(f"cannot replace a symbolic link: {names}")
        check = self.check()
        if not check.can_save and not (anyway and check.can_save_anyway):
            raise DraftRejected(check)
        self.write_unchecked()
        return check

    def write_unchecked(self) -> tuple[Path, ...]:
        """Write the changed files, or none of them. The caller owns validation."""
        plugins_file = plugins_config_file_path(self.config_dir)
        # A file is written before the file that starts to use it.
        changed = sorted(
            self._changed(),
            key=lambda path: (path not in self._env_files, path == plugins_file),
        )
        conflicts = [
            path for path in changed if _read_bytes(path) != self._files[path].saved
        ]
        if conflicts:
            raise DraftConflict(conflicts)
        written: list[Path] = []
        modes: dict[Path, int] = {}
        path = plugins_file
        completed: set[Path] = set()
        try:
            for path in changed:
                # Look again. An editor cannot share a lock with this process, so
                # a change in the short time before the write is still possible.
                if _read_bytes(path) != self._files[path].saved:
                    raise DraftConflict([path])
                if self._files[path].saved is not None:
                    modes[path] = stat.S_IMODE(path.stat().st_mode)
                written.append(path)
                self._write(path, cast(str, self._files[path].text))
                completed.add(path)
        except BaseException as exc:
            # Also restore after an interrupt between two files.
            reason = file_access_reason(exc) if isinstance(exc, OSError) else "stopped"
            message = f"cannot write {display_config_path(path)}: {reason}"
            not_restored: list[Path] = []
            for path in reversed(written):
                try:
                    restored = self._restore(
                        path, modes.get(path), partial=path not in completed
                    )
                except (OSError, ValueError):
                    restored = False
                if not restored:
                    not_restored.append(path)
                    message += f"; cannot restore {display_config_path(path)}"
            if isinstance(exc, DraftConflict) and not_restored:
                raise DraftConflict([*exc.paths, *not_restored]) from None
            if not isinstance(exc, OSError):
                raise
            raise ValueError(message) from exc
        for path in changed:
            self._files[path].saved = _read_bytes(path)
        return tuple(changed)

    def _write(self, path: Path, text: str) -> None:
        mode = ENV_FILE_MODE if path in self._env_files else CONFIG_FILE_MODE
        write_text_with_mode(path, text, mode)

    def _restore(self, path: Path, mode: int | None, *, partial: bool) -> bool:
        """Undo a write. Return False if the file has an edit from someone else."""
        saved, current = self._files[path].saved, _read_bytes(path)
        if current != saved:
            # A write that failed halfway leaves the start of the new text.
            written = encode_text(cast(str, self._files[path].text))
            if current is None:
                return False
            if current != written and not (partial and written.startswith(current)):
                return False
            if saved is None:
                path.unlink()
            else:
                write_bytes_with_mode(
                    path, saved, CONFIG_FILE_MODE if mode is None else mode
                )
        elif mode is not None:
            path.chmod(mode)
        return True


def file_fields(config_dir: Path, path: Path) -> ConfigField | None:
    """Describe an account or policy file. Fail if its plugin is not available."""
    match path.relative_to(config_dir).parts:
        case ("arbiter", ("account" | "policy") as kind, plugin, _name):
            fields = installed_config_fields(plugin)
            return fields[cast(BootstrapObjectKind, kind)]
    return None


def find_secrets(
    config_dir: Path, texts: Iterable[tuple[Path, str]]
) -> tuple[set[str], list[str]]:
    """Return the env variables that can be shown, and secrets in the files.

    A variable can be shown only if every use of it is a setting that the
    plugin describes and does not mark as secret.
    """
    public: set[str] = set()
    private: set[str] = set()
    literals: list[str] = []
    for path, text in texts:
        try:
            root = file_fields(config_dir, path)
            values = parse_yaml(text)
        except Exception:
            # The check reports a broken file or plugin itself.
            private |= env_names(text)
            continue
        for keys, value in yaml_leaves(values):
            item = root.find(keys) if root is not None else None
            if item is not None and item.help and not item.secret:
                public |= env_names(value)
                continue
            private |= env_names(value)
            if item is not None and item.secret and not is_reference(value):
                literals.append(value)
                # A reference can have a literal default: ${oc.env:NAME,default}
                literals.extend(re.findall(r",([^{}]*)\}", value))
    return public - private, literals


def env_names(text: str) -> set[str]:
    return {match["name"] for match in ENV_REFERENCE_PATTERN.finditer(text)}


def get_value(values: object, keys: Sequence[str]) -> object:
    for key in keys:
        values = values.get(key) if isinstance(values, dict) else None
    return values


def is_reference(value: object) -> bool:
    """Return whether the text is only a reference, without a literal default."""
    return isinstance(value, str) and _REFERENCE_ONLY.fullmatch(value) is not None


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise display_path_access_error(path, exc, label="config file") from exc


def _decode(path: Path, content: bytes | None) -> str | None:
    if content is None:
        return None
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"not a UTF-8 file: {display_config_path(path)}") from None
    return text.replace("\r\n", "\n")


def _env_values(path: Path, text: str | None) -> dict[str, str]:
    values = env_text_values(text or "", env_file=path)
    return {name: parse_env_value(value) for name, value in values.items()}


def _run_check(
    request: dict[str, object], *, timeout: float, cancel: Event | None
) -> DraftCheck:
    # The request holds secrets. Send it through a pipe, never as an argument
    # or a temporary file. Do not report the output of a failed process.
    try:
        process = subprocess.Popen(
            [sys.executable, "-P", "-m", "arbiter_server.config_draft_check"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        return _failed_check(f"cannot start the check: {file_access_reason(exc)}")
    deadline = monotonic() + timeout
    data: bytes | None = json.dumps(request).encode()
    with process:
        try:
            while True:
                try:
                    output, _ = process.communicate(data, timeout=min(timeout, 0.1))
                    break
                except subprocess.TimeoutExpired:
                    data = None  # A repeated call continues with the same input.
                    if cancel is not None and cancel.is_set():
                        return _failed_check("the check was cancelled")
                    if monotonic() >= deadline:
                        return _failed_check(
                            f"the check did not finish in {timeout:g} seconds"
                        )
        finally:
            if process.poll() is None:
                process.kill()
    try:
        result = json.loads(output)
        return DraftCheck(
            problems=tuple(Problem(**item) for item in result["problems"]),
            warnings=tuple(Problem(**item) for item in result["warnings"]),
            saved_problems=tuple(Problem(**item) for item in result["saved_problems"]),
            missing_env=tuple(result["missing_env"]),
            live=tuple(LiveResult(**item) for item in result["live"]),
        )
    except (ValueError, KeyError, TypeError):
        return _failed_check(
            f"the check stopped unexpectedly (exit code {process.returncode})"
        )


def _failed_check(message: str) -> DraftCheck:
    return DraftCheck(problems=(Problem(message),))

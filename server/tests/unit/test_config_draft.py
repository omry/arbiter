from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import socket
import stat
from threading import Event

import pytest

from arbiter_server import config_draft
from arbiter_server.config_draft import (
    ConfigDraft,
    DraftCheck,
    DraftConflict,
    DraftRejected,
)
from arbiter_server.config_fields import _schema_field
from arbiter_server.config_files import (
    env_text_values,
    parse_env_value,
    set_env_text_value,
)
from arbiter_server.main import main


@dataclass
class _Entry:
    key: str = field(default="", metadata={"secret": True})


@dataclass
class _Account:
    entries: dict[str, _Entry] = field(default_factory=dict)
    keys: list[str] = field(default_factory=list, metadata={"secret": True})


SECRET = "correct horse battery"
ENV = """# mail
export SMTP_BOT_ACCOUNT_USERNAME=bot # login
SMTP_BOT_ACCOUNT_HOST=smtp.example.com
UNRELATED='keep me'
"""


@pytest.fixture
def config_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    private_windows_test_parent: None,
) -> Path:
    for name in list(os.environ):
        if name.startswith(("SMTP_", "IMAP_", "REPLOY_", "UNRELATED")):
            monkeypatch.delenv(name)
    root = tmp_path.resolve() / "conf"
    common = ["--config-dir", str(root)]
    assert main([*common, "bootstrap", "--server"]) == 0
    assert main([*common, "bootstrap", "--plugin", "smtp", "--account", "bot"]) == 0
    env_file = tmp_path / ".arbiter.env"
    env_file.write_text(ENV, encoding="utf-8")
    env_file.chmod(0o600)
    return root


def _draft(config_dir: Path) -> ConfigDraft:
    return ConfigDraft(config_dir, "arbiter-server")


def _activate(config_dir: Path) -> None:
    draft = _draft(config_dir)
    draft.activate(["smtp"], "bot")
    draft.write_unchecked()


def _contents(config_dir: Path) -> dict[Path, bytes]:
    return {
        path: path.read_bytes()
        for path in config_dir.parent.rglob("*")
        if path.is_file()
    }


def test_save_writes_every_file_of_one_change(config_dir: Path) -> None:
    draft = _draft(config_dir)
    account = draft.account_file("smtp", "bot")
    before = account.read_text(encoding="utf-8")
    saved = _contents(config_dir)
    draft.set_value(account, ["port"], 465)
    draft.set_env("SMTP_BOT_ACCOUNT_PASSWORD", SECRET)
    assert draft.activate(["smtp"], "bot")
    assert _contents(config_dir) == saved

    changes = {change.path.name: change for change in draft.changes()}
    assert changes["bot.yaml"].lines == (
        "-port: ${oc.env:SMTP_BOT_ACCOUNT_PORT,587}",
        "+port: 465",
    )
    assert changes[".arbiter.env"].env_names == ("SMTP_BOT_ACCOUNT_PASSWORD",)
    assert SECRET not in repr(changes)

    result = draft.save()
    assert result.can_save and not result.problems and not result.missing_env
    assert account.read_text(encoding="utf-8") == before.replace(
        "port: ${oc.env:SMTP_BOT_ACCOUNT_PORT,587}", "port: 465"
    )
    env_file = config_dir.parent / ".arbiter.env"
    assert env_file.read_text(encoding="utf-8") == (
        f"{ENV}SMTP_BOT_ACCOUNT_PASSWORD={SECRET}\n"
    )
    if os.name == "posix":
        assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert "smtp/bot_policy" in (config_dir / "plugins.yaml").read_text("utf-8")
    assert draft.changes() == ()


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("from_env", [True, False])
def test_save_rejects_an_invalid_setting(
    config_dir: Path, active: bool, from_env: bool
) -> None:
    if active:
        _activate(config_dir)
    saved = _contents(config_dir)
    draft = _draft(config_dir)
    account = draft.account_file("smtp", "bot")
    if from_env:
        # The server reads this value only when it connects.
        draft.set_env("SMTP_BOT_ACCOUNT_PORT", "abc")
        draft.set_value(account, ["from_name"], "Bot")
    else:
        draft.set_value(account, ["port"], "abc")
    with pytest.raises(DraftRejected) as error:
        draft.save(anyway=True)
    (problem,) = error.value.check.new_problems
    assert (problem.plugin, problem.account, problem.setting) == ("smtp", "bot", "port")
    assert "Integer" in problem.message
    assert _contents(config_dir) == saved


@pytest.mark.skipif(os.name != "posix", reason="uses POSIX file modes")
def test_unsafe_permissions_do_not_hide_a_new_error(config_dir: Path) -> None:
    _activate(config_dir)
    main_file = config_dir / "arbiter-server.yaml"
    main_file.chmod(0o644)
    draft = _draft(config_dir)
    account = draft.account_file("smtp", "bot")
    draft.set_value(account, ["port"], "abc")
    with pytest.raises(DraftRejected) as error:
        draft.save()
    assert "unsafe config file permissions" in error.value.check.problems[0].message
    assert [item.setting for item in error.value.check.new_problems] == ["port"]
    draft.set_value(account, ["port"], 465)
    assert draft.save().can_save


def test_missing_secret_is_reported_and_does_not_stop_a_save(config_dir: Path) -> None:
    _activate(config_dir)
    draft = _draft(config_dir)
    assert not draft.env_is_set("SMTP_BOT_ACCOUNT_PASSWORD")
    draft.set_value(draft.account_file("smtp", "bot"), ["port"], 465)
    assert draft.save().missing_env == ("SMTP_BOT_ACCOUNT_PASSWORD",)


def test_missing_variable_used_through_another_setting(config_dir: Path) -> None:
    common = ["--config-dir", str(config_dir)]
    assert main([*common, "bootstrap", "--plugin", "imap", "--account", "bot"]) == 0
    draft = _draft(config_dir)
    account = draft.account_file("imap", "bot")
    # The generated description shows the username, which is not set yet.
    assert "(${.username})" in draft.text(account)
    draft.set_value(account, ["folders", "INBOX.Sent", "description"], "Sent")
    draft.activate(["imap"], "bot")
    check = draft.check()
    assert check.problems == ()
    assert "IMAP_BOT_ACCOUNT_USERNAME" in check.missing_env

    draft.set_value(account, ["folders", "INBOX.Sent", "kind"], "${oc.env:IMAP_KIND}")
    draft.set_env("IMAP_KIND", "no")
    settings = [problem.setting for problem in draft.check().new_problems]
    assert "folders.INBOX.Sent.kind" in settings


def test_one_of_two_existing_errors_can_be_fixed(config_dir: Path) -> None:
    _activate(config_dir)
    account = _draft(config_dir).account_file("smtp", "bot")
    text = account.read_text(encoding="utf-8")
    broken = _draft(config_dir)
    broken.set_value(account, ["port"], "abc")
    broken.set_value(account, ["timeout_seconds"], "soon")
    broken.write_unchecked()

    draft = _draft(config_dir)
    draft.set_value(account, ["port"], 465)
    check = draft.check()
    # Composition stops at the first error, so this one looks new.
    assert [item.setting for item in check.new_problems] == ["timeout_seconds"]
    assert not check.can_save and check.can_save_anyway
    with pytest.raises(DraftRejected):
        draft.save()
    draft.save(anyway=True)
    assert "port: 465" in account.read_text(encoding="utf-8")
    assert text != account.read_text(encoding="utf-8")


def test_existing_problem_does_not_stop_another_change(config_dir: Path) -> None:
    _activate(config_dir)
    broken = _draft(config_dir)
    broken.set_env("SMTP_BOT_ACCOUNT_PORT", "abc")
    broken.write_unchecked()
    draft = _draft(config_dir)
    draft.set_value(draft.account_file("smtp", "bot"), ["from_name"], "Bot")
    check = draft.save()
    assert check.problems and not check.new_problems


def test_policy_of_an_inactive_account_is_checked(config_dir: Path) -> None:
    draft = _draft(config_dir)
    policy = draft.policy_file("smtp", "bot_policy")
    draft.set_value(policy, ["idempotency", "expiration_days"], 0)
    with pytest.raises(DraftRejected) as error:
        draft.save()
    (problem,) = error.value.check.problems
    assert (problem.plugin, problem.policy) == ("smtp", "bot_policy")
    draft.account_file("smtp", "bot").unlink()
    alone = _draft(config_dir)
    alone.set_value(policy, ["idempotency", "expiration_days"], "never")
    (problem,) = alone.check().new_problems
    assert problem.setting == "idempotency.expiration_days"


def test_save_does_not_overwrite_a_file_that_changed_on_disk(config_dir: Path) -> None:
    draft = _draft(config_dir)
    account = draft.account_file("smtp", "bot")
    draft.set_value(account, ["port"], 465)
    draft.set_env("SMTP_BOT_ACCOUNT_PASSWORD", SECRET)
    account.write_text(account.read_text("utf-8") + "# mine\n", encoding="utf-8")
    saved = _contents(config_dir)
    with pytest.raises(DraftConflict, match="changed on disk"):
        draft.save()
    assert _contents(config_dir) == saved


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (OSError(28, "No space left on device"), ValueError),
        (KeyboardInterrupt(), KeyboardInterrupt),
    ],
)
def test_failed_write_restores_the_files_already_written(
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: BaseException,
    expected: type[BaseException],
) -> None:
    draft = _draft(config_dir)
    policy = draft.policy_file("smtp", "bot_policy")
    policy.write_bytes(policy.read_bytes().replace(os.linesep.encode(), b"\r\n"))
    policy.chmod(0o600)
    mode = stat.S_IMODE(policy.stat().st_mode)
    draft.set_env("SMTP_BOT_ACCOUNT_PASSWORD", SECRET)
    draft.activate(["smtp"], "bot")
    draft.set_value(policy, ["limits", "max_messages_per_minute"], 5)
    new_file = draft.policy_file("smtp", "new")
    draft.set_text(new_file, draft.text(draft.policy_file("smtp", "bot_policy")))
    saved = _contents(config_dir)
    write = config_draft.write_text_with_mode

    def fail(path: Path, content: str, mode: int) -> None:
        if path.name == "plugins.yaml":
            raise failure
        write(path, content, mode)

    monkeypatch.setattr(config_draft, "write_text_with_mode", fail)
    with pytest.raises(expected) as error:
        draft.write_unchecked()
    if isinstance(failure, OSError):
        assert "No space left" in str(error.value)
        assert "cannot restore" not in str(error.value)
    assert _contents(config_dir) == saved
    assert stat.S_IMODE(policy.stat().st_mode) == mode


def test_change_on_disk_during_a_save_is_kept(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft = _draft(config_dir)
    draft.set_env("SMTP_BOT_ACCOUNT_PASSWORD", SECRET)
    draft.activate(["smtp"], "bot")
    env_file, plugins = config_dir.parent / ".arbiter.env", config_dir / "plugins.yaml"
    write = config_draft.write_text_with_mode

    def edit_another(path: Path, content: str, mode: int) -> None:
        write(path, content, mode)
        plugins.write_text("# mine\n", encoding="utf-8")

    monkeypatch.setattr(config_draft, "write_text_with_mode", edit_another)
    with pytest.raises(DraftConflict):
        draft.write_unchecked()
    assert plugins.read_text(encoding="utf-8") == "# mine\n"
    assert env_file.read_text(encoding="utf-8") == ENV


def test_check_follows_directory_links(config_dir: Path) -> None:
    _activate(config_dir)
    smtp = config_dir / "arbiter" / "account" / "smtp"
    target = config_dir / "shared"
    smtp.rename(target)
    try:
        smtp.symlink_to(target, target_is_directory=True)
        (target / "loop").symlink_to(config_dir, target_is_directory=True)
    except OSError:
        pytest.skip("symbolic links are not available")
    draft = _draft(config_dir)
    draft.set_value(
        draft.policy_file("smtp", "bot_policy"), ["idempotency", "expiration_days"], 3
    )
    assert draft.check().problems == ()


@pytest.mark.parametrize("edit", ["MINE=1\n", "# m"])
@pytest.mark.parametrize("conflict", [False, True])
def test_rollback_keeps_an_edit_made_after_the_write(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, conflict: bool, edit: str
) -> None:
    draft = _draft(config_dir)
    draft.set_env("SMTP_BOT_ACCOUNT_PASSWORD", SECRET)
    draft.activate(["smtp"], "bot")
    env_file, plugins = config_dir.parent / ".arbiter.env", config_dir / "plugins.yaml"
    write = config_draft.write_text_with_mode

    def edit_then_fail(path: Path, content: str, mode: int) -> None:
        if path.name == "plugins.yaml":
            env_file.write_text(edit, encoding="utf-8")
            raise OSError(28, "No space left on device")
        write(path, content, mode)
        if conflict:
            env_file.write_text(edit, encoding="utf-8")
            plugins.write_text("# mine\n", encoding="utf-8")

    monkeypatch.setattr(config_draft, "write_text_with_mode", edit_then_fail)
    with pytest.raises(ValueError) as error:
        draft.write_unchecked()
    if conflict:
        assert isinstance(error.value, DraftConflict)
        assert error.value.paths == (plugins, env_file)
    else:
        assert "cannot restore" in str(error.value)
        assert ".arbiter.env" in str(error.value)
    assert env_file.read_text(encoding="utf-8") == edit


@pytest.mark.parametrize("partial", [b"", b"# m"])
def test_rollback_repairs_a_write_in_place(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, partial: bytes
) -> None:
    draft = _draft(config_dir)
    draft.set_env("SMTP_BOT_ACCOUNT_PASSWORD", SECRET)
    env_file = config_dir.parent / ".arbiter.env"
    saved, mode = env_file.read_bytes(), stat.S_IMODE(env_file.stat().st_mode)

    def fail(path: Path, content: str, new_mode: int) -> None:
        path.chmod(0o640)
        if partial:
            path.write_bytes(partial)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(config_draft, "write_text_with_mode", fail)
    with pytest.raises(ValueError, match="No space left on device$"):
        draft.write_unchecked()
    assert env_file.read_bytes() == saved
    assert stat.S_IMODE(env_file.stat().st_mode) == mode


def test_account_with_an_unresolved_policy_still_lists_its_variables(
    config_dir: Path,
) -> None:
    draft = _draft(config_dir)
    account = draft.account_file("smtp", "bot")
    draft.set_value(account, ["policy"], "${oc.env:SMTP_TEST_POLICY}")
    assert draft.accounts_with_env(["SMTP_BOT_ACCOUNT_PORT"]) == [("smtp", "bot")]
    assert draft.accounts_with_env(["OTHER"]) == []


def test_deactivate_keeps_a_policy_that_another_account_names_by_reference(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft = _draft(config_dir)
    other = draft.account_file("smtp", "other")
    draft.set_text(other, draft.text(draft.account_file("smtp", "bot")))
    draft.set_value(other, ["policy"], "${oc.env:SMTP_TEST_POLICY}")
    with pytest.raises(ValueError, match="cannot read the policy in .*other.yaml"):
        draft.activate(["smtp"], "other")
    monkeypatch.setenv("SMTP_TEST_POLICY", "bot_policy")
    draft.activate(["smtp"], "bot")
    draft.activate(["smtp"], "other")
    draft.deactivate(["smtp"], "bot")
    plugins = draft.text(config_dir / "plugins.yaml")
    assert "smtp/other" in plugins and "smtp/bot_policy" in plugins
    draft.deactivate(["smtp"], "other")
    assert "bot_policy" not in draft.text(config_dir / "plugins.yaml")


def test_changed_secret_is_checked_in_an_inactive_account(config_dir: Path) -> None:
    draft = _draft(config_dir)
    draft.set_env("SMTP_BOT_ACCOUNT_PORT", "abc")
    (problem,) = draft.check().new_problems
    assert (problem.account, problem.setting) == ("bot", "port")


def test_selected_policy_is_checked_with_its_inactive_account(config_dir: Path) -> None:
    common = ["--config-dir", str(config_dir)]
    assert main([*common, "bootstrap", "--plugin", "imap", "--account", "bot"]) == 0
    setup = _draft(config_dir)
    setup.activate(["imap"], "bot")
    setup.activate_policy("smtp", "bot_policy")
    setup.write_unchecked()
    draft = _draft(config_dir)
    policy = draft.policy_file("smtp", "bot_policy")
    draft.set_value(policy, ["idempotency", "expiration_days"], 0)
    assert [item.policy for item in draft.check().new_problems] == ["bot_policy"]


def test_changed_env_file_setting(config_dir: Path) -> None:
    _activate(config_dir)
    main_file = config_dir / "arbiter-server.yaml"
    other = config_dir.parent / "other.env"
    other.write_text("SMTP_BOT_ACCOUNT_PORT=abc\n", encoding="utf-8")
    other.chmod(0o600)
    draft = _draft(config_dir)
    draft.set_value(main_file, ["arbiter", "env_file"], "../other.env")
    # The saved config uses the old file, so this problem is new.
    assert [item.setting for item in draft.check().new_problems] == ["port"]
    draft.set_env("SMTP_BOT_ACCOUNT_PORT", "587")
    assert [change.path.name for change in draft.changes()] == [
        "arbiter-server.yaml",
        "other.env",
    ]
    draft.set_value(main_file, ["arbiter", "env_file"], "../third.env")
    (problem,) = draft.check().problems
    assert "save the changed secrets before" in problem.message
    with pytest.raises(DraftRejected):
        draft.save()


def test_save_refuses_a_symbolic_link(config_dir: Path) -> None:
    draft = _draft(config_dir)
    account = draft.account_file("smtp", "bot")
    target = config_dir.parent / "shared.yaml"
    account.rename(target)
    try:
        account.symlink_to(target)
    except OSError:
        pytest.skip("symbolic links are not available")
    draft.set_value(account, ["port"], 465)
    with pytest.raises(ValueError, match="symbolic link"):
        draft.save()
    assert account.is_symlink()


def test_check_uses_new_secrets_and_never_returns_them(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _activate(config_dir)
    draft = _draft(config_dir)
    account = draft.account_file("smtp", "bot")
    draft.set_env("SMTP_BOT_ACCOUNT_PASSWORD", SECRET)
    # A form shows a port, so the message can repeat a wrong one.
    draft.set_env("SMTP_BOT_ACCOUNT_PORT", "wrong port")
    assert "'wrong port'" in draft.check().problems[0].message
    # An unknown setting also uses this variable, so its value can be a secret.
    draft.set_env("SHARED", SECRET)
    draft.set_value(account, ["port"], "${oc.env:SHARED}")
    draft.set_text(draft.policy_file("smtp", "x"), "unknown: ${oc.env:SHARED}\n")
    check = draft.check()
    assert check.problems and SECRET not in repr(check)
    assert SECRET not in repr(draft._files)
    with pytest.raises(ValueError, match="never displayed"):
        draft.text(config_dir.parent / ".arbiter.env")

    # A variable outside the env file wins, as it does in the server.
    draft = _draft(config_dir)
    draft.set_env("SMTP_BOT_ACCOUNT_PORT", "wrong port")
    assert not draft.env_overridden("SMTP_BOT_ACCOUNT_PORT")
    assert draft.check().problems
    monkeypatch.setenv("SMTP_BOT_ACCOUNT_PORT", "587")
    assert draft.env_overridden("SMTP_BOT_ACCOUNT_PORT")
    assert not draft.check().problems


def test_secret_is_hidden_when_a_setting_shows_it(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _activate(config_dir)
    draft = _draft(config_dir)
    account = draft.account_file("smtp", "bot")
    draft.set_env("SMTP_BOT_ACCOUNT_PASSWORD", SECRET)
    draft.set_value(account, ["port"], "${oc.env:SMTP_BOT_ACCOUNT_PASSWORD}")
    (problem,) = draft.check().problems
    assert problem.setting == "port" and "'<hidden>'" in problem.message
    # A password from the environment of this process, or from a secret file.
    monkeypatch.setenv("SMTP_BOT_ACCOUNT_PASSWORD", "process password")
    (problem,) = draft.check().problems
    assert "'<hidden>'" in problem.message
    secret_file = config_dir / "secret.txt"
    secret_file.write_text("file password\n", encoding="utf-8")
    secret_reference = "${secret_file:${arbiter.config_dir:}/secret.txt}"
    draft.set_value(account, ["password"], secret_reference)
    draft.set_value(account, ["port"], "${.password}")
    (problem,) = draft.check().problems
    assert problem.setting == "port" and "'<hidden>'" in problem.message
    # Only the port uses the secret file.
    draft.set_value(account, ["password"], "")
    draft.set_value(account, ["port"], secret_reference)
    (problem,) = draft.check().problems
    assert problem.setting == "port" and "'<hidden>'" in problem.message
    # The same applies to a password that is written in the config file.
    draft.set_value(account, ["password"], "another password")
    draft.set_value(account, ["port"], "${.password}")
    (problem,) = draft.check().problems
    assert problem.setting == "port" and "'<hidden>'" in problem.message


def test_set_secret_uses_the_variable_of_the_account(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft = _draft(config_dir)
    account = draft.account_file("smtp", "bot")
    before = draft.text(account)
    keys = ["password"]
    assert draft.secret_state(account, keys) == "not set"
    name = draft.set_secret(account, keys, SECRET)
    assert name == "SMTP_BOT_ACCOUNT_PASSWORD"
    assert draft.secret_state(account, keys) == "set"
    assert draft.text(account) == before

    draft.set_value(account, keys, "old password")
    assert draft.secret_state(account, keys) == "in the config file"
    assert draft.set_secret(account, keys, SECRET) == name
    assert draft.text(account) == before

    draft.set_value(account, keys, "${oc.env:SHARED}")
    assert draft.set_secret(account, keys, SECRET) == "SHARED"
    draft.set_value(account, keys, "${secret_file:/run/secret}")
    assert draft.secret_state(account, keys) == "set"

    # Another setting already uses the usual name.
    draft.set_value(account, ["guidance"], f"${{oc.env:{name}}}")
    assert draft.set_secret(account, keys, SECRET) == f"{name}_2"
    monkeypatch.setenv(f"{name}_3", "process value")
    draft.set_value(account, ["guidance"], f"${{oc.env:{name}}} ${{oc.env:{name}_2}}")
    draft.set_value(account, keys, "literal")
    assert draft.set_secret(account, keys, SECRET) == f"{name}_4"
    policy = draft.policy_file("smtp", "bot_policy")
    name = draft.set_secret(policy, ["keys", "a.b", "token"], SECRET)
    assert name == "SMTP_BOT_POLICY_KEYS_A_B_TOKEN"


def test_policy_names_are_the_names_that_an_account_can_use(config_dir: Path) -> None:
    draft = _draft(config_dir)
    text = draft.text(draft.policy_file("smtp", "bot_policy"))
    draft.set_text(draft.policy_file("smtp", "new"), "limits: {}\n")
    # A file with the name of the account can give its policy another name.
    draft.set_text(draft.policy_file("smtp", "bot"), text.replace("bot_policy", "x"))
    assert draft.policy_names("smtp", "bot") == ["bot_policy", "new", "x"]
    assert draft.policy_names("smtp", "other") == ["bot_policy", "new"]
    # The account would find this file for "x", but it holds another policy.
    draft.set_text(draft.policy_file("smtp", "x"), text.replace("bot_policy", "y"))
    assert draft.policy_names("smtp", "bot") == ["bot_policy", "new"]


def test_preview_hides_a_password_in_the_config_file(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft = _draft(config_dir)
    account = draft.account_file("smtp", "bot")
    draft.set_value(account, ["password"], "first password")
    draft.write_unchecked()
    draft.set_value(account, ["password"], "second password")
    draft.set_value(account, ["from_name"], "not first password")
    (change,) = draft.changes()
    assert change.lines == (
        "-password: <hidden>",
        "+password: <hidden, changed>",
        "-from_name: Arbiter",
        "+from_name: not <hidden>",
    )
    assert "first password" not in repr(change)
    assert "second password" not in repr(change)
    draft.set_text(account, "password: [\n")
    (change,) = draft.changes()
    assert change.hidden and not change.lines

    fields = {"account": _schema_field(_Account)}
    monkeypatch.setattr(config_draft, "installed_config_fields", lambda _name: fields)
    nested = _draft(config_dir)
    path = nested.account_file("sample", "x")
    nested.set_text(path, "entries:\n  a.b:\n    key: abcdef\n")
    (change,) = nested.changes()
    assert "+    key: <hidden, changed>" in change.lines
    nested.set_text(path, "keys: [abcdef]\n")
    (change,) = nested.changes()
    assert change.hidden and "abcdef" not in repr(change)
    monkeypatch.undo()

    unknown = _draft(config_dir)
    unknown.set_text(unknown.account_file("missing", "x"), "token: abcdef\n")
    (change,) = unknown.changes()
    assert change.hidden and "abcdef" not in repr(change)


def test_live_test_uses_the_draft_and_only_the_changed_account(
    config_dir: Path,
) -> None:
    common = ["--config-dir", str(config_dir)]
    assert main([*common, "bootstrap", "--plugin", "smtp", "--account", "other"]) == 0
    _activate(config_dir)
    other = _draft(config_dir)
    other.activate(["smtp"], "other")
    other.write_unchecked()
    saved = _contents(config_dir)

    draft = _draft(config_dir)
    assert draft.check(live=True).live == ()
    draft.set_env("SMTP_BOT_ACCOUNT_PASSWORD", SECRET)
    # The plugin reports this setting before it opens a connection.
    draft.set_env("SMTP_BOT_ACCOUNT_USERNAME", "")
    (result,) = draft.check(live=True).live
    assert (result.plugin, result.account, result.status) == ("smtp", "bot", "fail")
    assert SECRET not in result.message
    named = _draft(config_dir).check(live=True, accounts=[("smtp", "other")])
    assert [item.account for item in named.live] == ["other"]
    assert named.live[0].message == "SMTP_OTHER_ACCOUNT_USERNAME is not set"
    assert _contents(config_dir) == saved


def test_live_test_logs_in_with_the_new_password(config_dir: Path) -> None:
    controller = pytest.importorskip("aiosmtpd.controller")
    smtp = pytest.importorskip("aiosmtpd.smtp")
    tried: list[bytes] = []

    def authenticate(_server, _session, _envelope, _mechanism, data):
        tried.append(data.password)
        return smtp.AuthResult(success=data.password == SECRET.encode(), handled=False)

    server = controller.Controller(
        object(),
        hostname="127.0.0.1",
        port=0,
        authenticator=authenticate,
        auth_require_tls=False,
        # Finding the host name can be slow on macOS.
        server_hostname="localhost",
        ready_timeout=30,
    )
    # aiosmtpd does not report the port that it opens, so choose one first.
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        server.port = reserved.getsockname()[1]
    server.start()
    try:
        _activate(config_dir)
        draft = _draft(config_dir)
        account = draft.account_file("smtp", "bot")
        draft.set_value(account, ["host"], "127.0.0.1")
        draft.set_value(account, ["port"], server.port)
        draft.set_value(account, ["tls"], "none")
        draft.set_env("SMTP_BOT_ACCOUNT_PASSWORD", "wrong-password")
        draft.set_value(
            draft.policy_file("smtp", "bot_policy"), ["sent_copy", "enabled"], False
        )
        draft.save()
        saved = _contents(config_dir)

        draft.set_env("SMTP_BOT_ACCOUNT_PASSWORD", SECRET)
        (result,) = draft.check(live=True).live
        assert (result.status, tried) == ("pass", [SECRET.encode()]), result
        (result,) = _draft(config_dir).check(live=True, accounts=[("smtp", "bot")]).live
        assert result.status == "fail" and "wrong-password" not in result.message
        assert tried[-1] == b"wrong-password"
        assert _contents(config_dir) == saved
    finally:
        server.stop()


def test_directory_references_use_the_real_directory(config_dir: Path) -> None:
    _activate(config_dir)
    draft = _draft(config_dir)
    main_file = config_dir / "arbiter-server.yaml"
    draft.set_value(main_file, ["arbiter", "env_file"], "${arbiter.root:}/.arbiter.env")
    (config_dir / "name.txt").write_text("Bot\n", encoding="utf-8")
    draft.set_value(
        draft.account_file("smtp", "bot"),
        ["from_name"],
        "${secret_file:${arbiter.config_dir:}/name.txt}",
    )
    assert draft.check().problems == ()


@pytest.mark.parametrize("value", ["null", '""'])
def test_set_env_replaces_an_empty_env_file_setting(
    config_dir: Path, value: str
) -> None:
    main_file = config_dir / "arbiter-server.yaml"
    text = main_file.read_text(encoding="utf-8")
    line = "  env_file: ../.arbiter.env\n"
    main_file.write_text(text.replace(line, f"  env_file: {value}\n"), "utf-8")
    draft = _draft(config_dir)
    draft.set_env("NEW", "1")
    assert draft.text(main_file) == text


def test_set_env_adds_the_env_file_setting(config_dir: Path) -> None:
    main_file = config_dir / "arbiter-server.yaml"
    text = main_file.read_text(encoding="utf-8")
    line = "  env_file: ../.arbiter.env\n"
    main_file.write_text(text.replace(line, ""), encoding="utf-8")
    draft = _draft(config_dir)
    draft.set_env("NEW", "1")
    assert line in draft.text(main_file)
    assert [change.path.name for change in draft.changes()] == [
        "arbiter-server.yaml",
        ".arbiter.env",
    ]


def test_form_field_that_uses_a_variable(config_dir: Path) -> None:
    draft = _draft(config_dir)
    account = draft.account_file("smtp", "bot")
    before = draft.text(account)
    shown = draft.shown_env_names()
    assert "SMTP_BOT_ACCOUNT_PORT" in shown
    assert "SMTP_BOT_ACCOUNT_PASSWORD" not in shown
    field = draft.field_value(account, ["port"], shown)
    assert (field.value, field.env_default) == (None, "587")
    draft.set_field(account, ["port"], 465, shown)
    assert draft.field_value(account, ["port"], shown).value == "465"
    (change,) = draft.changes()
    assert change.lines == ("+SMTP_BOT_ACCOUNT_PORT=465",)
    draft.set_field(account, ["port"], None, shown)
    assert draft.changes() == () and draft.text(account) == before
    password = draft.field_value(account, ["password"], shown)
    assert password.env_name is None
    assert password.value == "${oc.env:SMTP_BOT_ACCOUNT_PASSWORD}"


def test_changed_policy_of_an_active_account_is_activated(config_dir: Path) -> None:
    _activate(config_dir)
    draft = _draft(config_dir)
    policy = draft.text(draft.policy_file("smtp", "bot_policy"))
    draft.set_text(
        draft.policy_file("smtp", "strict"), policy.replace("bot_policy", "strict")
    )
    draft.set_policy("smtp", "bot", "strict")
    plugins = draft.text(config_dir / "plugins.yaml")
    assert "smtp/strict" in plugins and "smtp/bot_policy" not in plugins
    assert draft.check().problems == ()


def test_cancelled_check_stops(config_dir: Path) -> None:
    cancel = Event()
    cancel.set()
    check = _draft(config_dir).check(cancel=cancel)
    assert "cancelled" in check.problems[0].message


@pytest.mark.parametrize("failure", ["timeout", "crash"])
def test_failed_check_process_blocks_the_save(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    draft = _draft(config_dir)
    draft.set_env("NEW", SECRET)
    if failure == "timeout":
        check: DraftCheck = draft.check(timeout=0.001)
    else:
        monkeypatch.setattr(config_draft.sys, "executable", "/bin/false")
        if not Path("/bin/false").exists():
            pytest.skip("needs /bin/false")
        check = draft.check()
    assert not check.can_save and not check.can_save_anyway


@pytest.mark.parametrize(
    "value",
    [
        "",
        "simple",
        "two words",
        " padded ",
        "a # b",
        "#start",
        "it's",
        'say "hi"',
        "'quoted'",
        'it\'s a "mix" # of \\n both\\',
        "C:\\new\\table",
        "line\nnext\ttab",
        "ünï=code",
    ],
)
def test_env_value_round_trip_keeps_other_lines(value: str) -> None:
    path = Path("env")
    text = "# top\nexport A=old # note\nB='x'\n\nA=older\n"
    result = set_env_text_value(text, "A", value, env_file=path)
    values = env_text_values(result, env_file=path)
    assert parse_env_value(values["A"]) == value
    assert result.startswith("# top\nB='x'\n\nA=")
    assert "old" not in result
    single = set_env_text_value("export A=old # note\n", "A", value, env_file=path)
    assert single.startswith("export A=") and single.endswith(" # note\n")


def test_env_value_that_cannot_be_stored_is_refused_without_showing_it() -> None:
    with pytest.raises(ValueError) as error:
        set_env_text_value("", "A", "hunter2\x0b", env_file=Path("env"))
    assert "hunter2" not in str(error.value)

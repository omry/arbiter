from __future__ import annotations

import os
from pathlib import Path
import socket
import stat

import pytest

from arbiter_server import config_draft
from arbiter_server.config_draft import (
    ConfigDraft,
    DraftCheck,
    DraftConflict,
    DraftRejected,
)
from arbiter_server.config_files import (
    env_text_values,
    parse_env_value,
    set_env_text_value,
)
from arbiter_server.main import main

SECRET = "correct horse battery"
ENV = """# mail
export SMTP_BOT_ACCOUNT_USERNAME=bot # login
SMTP_BOT_ACCOUNT_HOST=smtp.example.com
UNRELATED='keep me'
"""


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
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


def test_failed_write_restores_the_files_already_written(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft = _draft(config_dir)
    draft.set_env("SMTP_BOT_ACCOUNT_PASSWORD", SECRET)
    draft.activate(["smtp"], "bot")
    new_file = draft.policy_file("smtp", "new")
    draft.set_text(new_file, draft.text(draft.policy_file("smtp", "bot_policy")))
    saved = _contents(config_dir)
    write = config_draft.write_text_with_mode

    def fail(path: Path, content: str, mode: int) -> None:
        if path.name == "plugins.yaml":
            raise OSError(28, "No space left on device")
        write(path, content, mode)

    monkeypatch.setattr(config_draft, "write_text_with_mode", fail)
    with pytest.raises(ValueError, match="No space left"):
        draft.write_unchecked()
    assert _contents(config_dir) == saved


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
    draft.set_env("SMTP_BOT_ACCOUNT_PORT", SECRET)
    check = draft.check()
    assert "<hidden>" in check.problems[0].message
    assert SECRET not in repr(check) and SECRET not in repr(draft._files)
    with pytest.raises(ValueError, match="never displayed"):
        draft.text(config_dir.parent / ".arbiter.env")

    # A variable outside the env file wins, as it does in the server.
    assert not draft.env_overridden("SMTP_BOT_ACCOUNT_PORT")
    monkeypatch.setenv("SMTP_BOT_ACCOUNT_PORT", "587")
    assert draft.env_overridden("SMTP_BOT_ACCOUNT_PORT")
    assert not draft.check().problems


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

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import DataTable, Static

from arbiter_server import main
from arbiter_server.account_listing import AccountListing, list_accounts
from arbiter_server.config_draft import ConfigDraft
from arbiter_server.tui import app as tui_app
from arbiter_server.tui.app import NO_ACCOUNTS, SetupApp


def _write(root: Path, relative: str, content: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _config(root: Path, *active: str) -> Path:
    accounts = "".join(f"    - {item}\n" for item in active)
    group = f"  - arbiter/account:\n{accounts}" if active else ""
    _write(root, "plugins.yaml", f"defaults:\n{group}  - _self_\n")
    return root


def _list(root: Path, *active: str) -> dict[str, AccountListing]:
    return {
        f"{listing.plugin}/{listing.name}": listing
        for listing in list_accounts(
            root, active_items=active, installed_plugins=["imap", "smtp"]
        )
    }


def test_list_accounts_reports_state_policy_and_problems(tmp_path: Path) -> None:
    _write(tmp_path, "arbiter/account/smtp/bot.yaml", "policy: bot_policy\n")
    _write(tmp_path, "arbiter/policy/smtp/bot_policy.yaml", "limits: {}\n")
    # Activation also accepts a policy file named after the account.
    _write(tmp_path, "arbiter/account/smtp/named.yaml", "policy: other\n")
    _write(tmp_path, "arbiter/policy/smtp/named.yaml", "limits: {}\n")
    _write(tmp_path, "arbiter/account/smtp/lost.yaml", "policy: missing\n")
    _write(tmp_path, "arbiter/account/smtp/none.yaml", "host: example.com\n")
    _write(tmp_path, "arbiter/account/smtp/ref.yaml", "policy: ${oc.env:NOT_SET}\n")
    _write(tmp_path, "arbiter/account/smtp/list.yaml", "- policy\n")

    accounts = _list(tmp_path, "smtp/bot", "imap/gone", "other/bot")

    assert {name: (a.active, a.policy, a.problem) for name, a in accounts.items()} == {
        "imap/gone": (True, None, "account file not found"),
        "other/bot": (True, None, "plugin is not installed"),
        "smtp/bot": (True, "bot_policy", None),
        "smtp/list": (False, None, "no policy set"),
        "smtp/lost": (False, "missing", "policy file not found"),
        "smtp/named": (False, "other", None),
        "smtp/none": (False, None, "no policy set"),
        "smtp/ref": (False, "${oc.env:NOT_SET}", None),
    }


def test_one_broken_account_does_not_hide_the_others(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _config(tmp_path)
    _write(tmp_path, "arbiter/account/smtp/good.yaml", "policy: good\n")
    _write(tmp_path, "arbiter/policy/smtp/good.yaml", "limits: {}\n")
    _write(tmp_path, "arbiter/account/smtp/tag.yaml", "policy: !!int secret\n")
    _write(tmp_path, "arbiter/account/smtp/denied.yaml", "policy: denied\n")
    exists = Path.exists

    def denied_exists(path: Path, **kwargs: bool) -> bool:
        # Python 3.11 raises here when the policy directory is not readable.
        if path.name == "denied.yaml" and "policy" in path.parts:
            raise PermissionError("denied")
        return exists(path, **kwargs)

    monkeypatch.setattr(Path, "exists", denied_exists)

    assert {name: a.problem for name, a in _list(tmp_path).items()} == {
        "smtp/denied": "cannot read policy file",
        "smtp/good": None,
        "smtp/tag": "account file is not valid YAML",
    }
    # The same listing drives the command line summary.
    assert main.main(["--config-dir", str(tmp_path), "config", "activate"]) == 0
    summary = capsys.readouterr().out
    assert all(name in summary for name in ("denied", "good", "tag"))


def test_list_accounts_does_not_repeat_a_broken_file(tmp_path: Path) -> None:
    _write(tmp_path, "arbiter/account/smtp/bad.yaml", "password: [hunter2\n")
    (tmp_path / "arbiter/account/smtp/bytes.yaml").write_bytes(b"password: \xff\xfe")

    accounts = _list(tmp_path)

    assert accounts["smtp/bad"].problem == "account file is not valid YAML"
    assert accounts["smtp/bytes"].problem == "cannot read account file"
    assert "hunter2" not in repr(accounts)


def _rows(app: SetupApp) -> list[list[str]]:
    table = app.query_one(DataTable)
    return [
        [str(cell) for cell in table.get_row_at(index)]
        for index in range(table.row_count)
    ]


def _app(root: Path, load_accounts: Any, location: str = "conf") -> SetupApp:
    return SetupApp(
        location=location,
        load_accounts=load_accounts,
        open_draft=lambda: ConfigDraft(root, "arbiter-server"),
        new_account_files=lambda _plugin, _name: [],
        plugins=["imap", "smtp"],
    )


def test_app_shows_accounts_refreshes_and_quits(tmp_path: Path) -> None:
    accounts = [
        AccountListing("imap", "personal", True, True, "personal"),
        AccountListing(
            "smtp", "bot", True, False, "[red]x[/]", "policy file not found"
        ),
    ]

    async def run() -> None:
        app = _app(tmp_path, lambda: accounts, "/srv/[conf]")
        async with app.run_test() as pilot:
            assert str(app.query_one("#location", Static).render()) == "/srv/[conf]"
            assert _rows(app) == [
                ["imap/personal", "on", "personal", "", ""],
                ["smtp/bot", "off", "[red]x[/]", "", "policy file not found"],
            ]
            await pilot.press("down")
            accounts.append(AccountListing("smtp", "new", True, True, "new"))
            await pilot.press("r")
            assert len(_rows(app)) == 3
            assert app.query_one(DataTable).cursor_row == 1
            accounts.clear()
            await pilot.press("r")
            assert _rows(app) == []
            assert str(app.query_one("#message", Static).render()) == NO_ACCOUNTS
            await pilot.press("q")
        assert app.return_code == 0

    asyncio.run(run())


def test_app_reports_a_failed_refresh_and_recovers(tmp_path: Path) -> None:
    failure: list[Exception] = []

    def load() -> list[AccountListing]:
        if failure:
            raise failure[0]
        return [
            AccountListing("smtp", "bot", True, True, "bot"),
            AccountListing("smtp", "other", True, True, "other"),
        ]

    async def run() -> None:
        app = _app(tmp_path, load)
        async with app.run_test() as pilot:
            message = app.query_one("#message", Static)
            await pilot.press("down")
            failure.append(ValueError("plugins config not found"))
            await pilot.press("r")
            assert len(_rows(app)) == 2
            assert "plugins config not found" in str(message.render())
            assert "last successful read" in str(message.render())
            failure.clear()
            await pilot.press("r")
            assert len(_rows(app)) == 2
            assert app.query_one(DataTable).cursor_row == 1
            assert str(message.render()) == ""

    asyncio.run(run())


def _terminal(monkeypatch: pytest.MonkeyPatch, interactive: bool = True) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: interactive, raising=False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: interactive, raising=False)


def test_server_does_not_import_the_optional_interface() -> None:
    code = (
        "import sys, arbiter_server.main; "
        "sys.exit(bool({'textual', 'rich'} & set(sys.modules)))"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


def test_tui_command_loads_the_selected_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, "smtp/bot")
    _write(tmp_path, "arbiter/account/smtp/bot.yaml", "policy: bot\n")
    _write(tmp_path, "arbiter/policy/smtp/bot.yaml", "limits: {}\n")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    calls = []

    def run(*, location, load_accounts, open_draft, new_account_files, plugins):
        draft = open_draft()
        calls.append((location, load_accounts()))
        assert (draft.config_dir, draft.config_name) == (tmp_path, "arbiter-server")
        assert draft.overrides == ("arbiter.deployment_scope=staging",)
        assert "smtp" in plugins
        names = [path.name for path, _text in new_account_files("smtp", "new")]
        assert names == ["new.yaml", "new_policy.yaml"]
        return 0

    _terminal(monkeypatch)
    monkeypatch.setattr("arbiter_server.tui.app.run_setup_app", run)

    command = ["--config-dir", str(tmp_path), "tui"]
    assert main.main([*command, "arbiter.deployment_scope=staging"]) == 0
    assert calls == [
        (str(tmp_path), [AccountListing("smtp", "bot", True, True, "bot")])
    ]
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_tui_command_explains_what_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = ["--config-dir", str(tmp_path), "tui"]
    _terminal(monkeypatch)
    assert main.main(command) == 1
    assert "run bootstrap --server first" in capsys.readouterr().err

    _config(tmp_path)
    _terminal(monkeypatch, interactive=False)
    assert main.main(command) == 1
    assert "needs an interactive terminal" in capsys.readouterr().err

    monkeypatch.setattr("arbiter_server.tui.find_spec", lambda name: None)
    assert main.main(command) == 1
    assert 'pip install "arbiter-server[tui]"' in capsys.readouterr().err

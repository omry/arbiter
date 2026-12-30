from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
import os
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from textual.pilot import Pilot
from textual.widgets import Button, Checkbox, DataTable, Input, Select, Static, TextArea

from arbiter_server import main
from arbiter_server.config_draft import ConfigDraft, DraftCheck, LiveResult
from arbiter_server.config_fields import _schema_field
from arbiter_server.tui import app as tui_app
from arbiter_server.tui.app import SetupApp
from arbiter_server.tui.forms import ButtonRow, FieldRow, FormScreen

SECRET = "correct horse battery"


@pytest.fixture
def config_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    private_windows_test_parent: None,
) -> Path:
    for name in list(os.environ):
        if name.startswith(("SMTP_", "IMAP_", "REPLOY_")):
            monkeypatch.delenv(name)
    root = tmp_path.resolve() / "conf"
    common = ["--config-dir", str(root)]
    assert main.main([*common, "bootstrap", "--server"]) == 0
    for plugin in ("imap", "smtp"):
        command = ["bootstrap", "--plugin", plugin, "--account", "bot"]
        assert main.main([*common, *command]) == 0
    command = ["config", "activate", "--plugins", "imap,smtp", "--account", "bot"]
    assert main.main([*common, *command]) == 0
    env_file = tmp_path / ".arbiter.env"
    env_file.write_text("SMTP_BOT_ACCOUNT_PORT=25\n", encoding="utf-8")
    env_file.chmod(0o600)
    return root


class Driver:
    def __init__(self, app: SetupApp, pilot: Pilot[None]) -> None:
        self.app = app
        self.pilot = pilot

    async def until(self, condition: Callable[[], bool]) -> None:
        for _ in range(600):
            await self.pilot.pause(0.02)
            if condition():
                return
        raise AssertionError(f"timed out on {self.app.screen}")

    async def screen(self, name: str) -> None:
        await self.until(lambda: type(self.app.screen).__name__ == name)
        if name == "FormScreen":
            await self.until(lambda: self.app.focused is not None)

    async def press(self, *keys: str, then: str | None = None) -> None:
        await self.pilot.press(*keys)
        if then is not None:
            await self.screen(then)

    def row(self, *keys: str) -> FieldRow | ButtonRow:
        for row in self.app.screen.query("FieldRow, ButtonRow"):
            assert isinstance(row, FieldRow | ButtonRow)
            if row.keys == keys:
                return row
        raise AssertionError(f"no row for {keys}")

    def text(self, selector: str) -> str:
        return str(self.app.screen.query_one(selector, Static).render())

    async def click(self, *keys: str, then: str) -> None:
        self.row(*keys).query_one(Button).focus()
        await self.press("enter", then=then)

    async def save(self) -> None:
        await self.press("ctrl+s", then="AccountsScreen")
        await self.until(lambda: "restart Arbiter" in self.text("#message"))

    async def checked(self) -> None:
        await self.until(lambda: "running" not in self.text("#static-check"))


def _run(
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    steps: Callable[[Driver], Awaitable[None]],
) -> None:
    options: dict[str, Any] = {}
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    monkeypatch.setattr(
        tui_app, "run_setup_app", lambda **values: options.update(values)
    )
    main.main(["--config-dir", str(config_dir), "tui"])

    async def run() -> None:
        app = SetupApp(**options)
        async with app.run_test(size=(120, 40)) as pilot:
            driver = Driver(app, pilot)
            await driver.until(lambda: bool(app.screen.query(DataTable)))
            await steps(driver)

    asyncio.run(run())


def _files(root: Path) -> dict[Path, str]:
    return {
        path: path.read_text(encoding="utf-8")
        for path in root.parent.rglob("*")
        if path.is_file()
    }


def test_edit_an_account_and_set_its_password(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _files(config_dir)

    async def steps(ui: Driver) -> None:
        table = ui.app.screen.query_one(DataTable)
        assert [str(cell) for cell in table.get_row_at(1)][3] == "not set"
        await ui.press("down", "enter", then="FormScreen")
        port = ui.row("port").query_one(Input)
        assert port.value == "25"
        # The help comes from the config type of the plugin.
        assert "587 with starttls" in str(ui.row("port").query_one(".help").render())
        port.value = "abc"
        await ui.press("ctrl+s")
        assert isinstance(ui.app.screen, FormScreen)
        assert "whole number" in str(ui.row("port").query_one(".help").render())
        port.value = "587"
        ui.row("verify_peer").query_one(Checkbox).value = False
        ui.row("tls").query_one(Select).value = "implicit"
        ui.row("aliases").query_one(Input).value = "a@example.com, b@example.com"

        for name in ("host", "password"):
            note = f"Secret key: SMTP_BOT_ACCOUNT_{name.upper()}."
            assert note in ui.row(name).help_text
        assert "Secret key" not in ui.row("description").help_text
        await ui.click("password", then="AskScreen")
        ui.app.screen.query_one(Input).value = SECRET
        await ui.press("enter", then="FormScreen")
        await ui.until(
            lambda: str(ui.row("password").query_one(".state").render()) == "set"
        )
        await ui.press("ctrl+s", then="ReviewScreen")
        await ui.checked()
        changes = ui.text("#changes")
        for line in (
            "SMTP_BOT_ACCOUNT_PASSWORD: new value",
            "- SMTP_BOT_ACCOUNT_PORT=25",
            "+ SMTP_BOT_ACCOUNT_PORT=587",
            "+ tls: implicit",
            "+ verify_peer: false",
            "+ aliases: [a@example.com, b@example.com]",
        ):
            assert line in changes
        assert SECRET not in changes
        assert "passed" in ui.text("#static-check")
        assert _files(config_dir) == before
        await ui.save()
        assert [str(cell) for cell in table.get_row_at(1)][3] == "set"

    _run(config_dir, monkeypatch, steps)
    after = _files(config_dir)
    account = config_dir / "arbiter/account/smtp/bot.yaml"
    assert after[account] == before[account].replace(
        "tls: starttls\nverify_peer: true", "tls: implicit\nverify_peer: false"
    ).replace("aliases: []", "aliases: [a@example.com, b@example.com]")
    assert after[config_dir.parent / ".arbiter.env"] == (
        f"SMTP_BOT_ACCOUNT_PORT=587\nSMTP_BOT_ACCOUNT_PASSWORD={SECRET}\n"
    )
    assert {path for path in after if after[path] != before[path]} == {
        account,
        config_dir.parent / ".arbiter.env",
    }


def test_opening_and_leaving_forms_changes_nothing(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _files(config_dir)

    async def steps(ui: Driver) -> None:
        for key in ("enter", "p"):
            for _ in range(2):
                await ui.press(key, then="FormScreen")
                await ui.press("ctrl+s")
                await ui.until(lambda: ui.text("#message") == "Nothing changed.")
                await ui.press("escape", then="AccountsScreen")
                await ui.press("down")
            await ui.press("up", "up")
        await ui.press("enter", then="FormScreen")
        ui.row("description").query_one(Input).value = "changed"
        await ui.press("escape", then="ConfirmScreen")
        await ui.press("n", then="FormScreen")
        # The same question protects a value that is not valid.
        ui.row("description").query_one(Input).value = ""
        ui.row("timeout_seconds").query_one(Input).value = "soon"
        await ui.press("escape", then="ConfirmScreen")
        await ui.press("n", then="FormScreen")
        ui.row("description").query_one(Input).value = "changed"
        assert ui.row("description").query_one(Input).value == "changed"
        await ui.press("escape", then="ConfirmScreen")
        await ui.press("y", then="AccountsScreen")

    _run(config_dir, monkeypatch, steps)
    assert _files(config_dir) == before


def test_open_form_is_built_once(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builds: list[int] = []
    build = FormScreen._rebuild

    async def rebuild(self: FormScreen) -> None:
        builds.append(1)
        await build(self)

    monkeypatch.setattr(FormScreen, "_rebuild", rebuild)

    async def steps(ui: Driver) -> None:
        await ui.press("enter", then="FormScreen")
        row = ui.row("description")
        row.query_one(Input).value = "typed early"
        for _ in range(10):
            await ui.pilot.pause(0.02)
        assert ui.row("description") is row
        assert builds == [1]
        # Going back from the review keeps the form as it is.
        await ui.press("ctrl+s", then="ReviewScreen")
        await ui.press("escape", then="FormScreen")
        assert ui.row("description") is row

    _run(config_dir, monkeypatch, steps)


def test_value_changed_back_after_a_review_is_restored(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def steps(ui: Driver) -> None:
        await ui.press("down", "enter", then="FormScreen")
        for value in ("465", "25"):
            ui.row("port").query_one(Input).value = value
            await ui.press("ctrl+s")
            if value == "465":
                await ui.screen("ReviewScreen")
                await ui.press("escape", then="FormScreen")
        await ui.until(lambda: ui.text("#message") == "Nothing changed.")

    _run(config_dir, monkeypatch, steps)


def test_review_stays_open_during_a_save(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = Event(), Event()
    save = ConfigDraft.save

    def slow_save(draft: ConfigDraft, *, anyway: bool = False) -> DraftCheck:
        started.set()
        assert release.wait(10)
        return save(draft, anyway=anyway)

    monkeypatch.setattr(ConfigDraft, "save", slow_save)

    async def steps(ui: Driver) -> None:
        await ui.press("enter", then="FormScreen")
        ui.row("description").query_one(Input).value = "changed"
        await ui.press("ctrl+s", then="ReviewScreen")
        await ui.checked()
        await ui.press("ctrl+s")
        await ui.until(started.is_set)
        await ui.press("escape")
        assert type(ui.app.screen).__name__ == "ReviewScreen"
        release.set()
        await ui.screen("AccountsScreen")
        await ui.until(lambda: "restart Arbiter" in ui.text("#message"))

    _run(config_dir, monkeypatch, steps)


@dataclass
class _Key:
    token: str = field(default="", metadata={"secret": True})
    size: int = 1


@dataclass
class _Policy:
    keys: dict[str, _Key] = field(default_factory=dict)
    all: dict[str, str] = field(default_factory=dict, metadata={"secret": True})


def test_secrets_in_named_entries_are_hidden_and_can_be_set(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema = {"account": _schema_field(_Policy), "policy": _schema_field(_Policy)}
    for module in ("config_draft", "tui.app"):
        monkeypatch.setattr(
            f"arbiter_server.{module}.installed_config_fields", lambda _name: schema
        )
    policy = config_dir / "arbiter/policy/imap/bot_policy.yaml"
    policy.write_text(
        f"keys:\n  main:\n    token: {SECRET}\n    size: 2\n  empty:\n    token:\nall:\n  x: {SECRET}\n",
        encoding="utf-8",
    )

    async def steps(ui: Driver) -> None:
        await ui.press("p", then="FormScreen")
        state = ui.row("all").query_one(".state", Static)
        assert str(state.render()) == "in the config file"
        await ui.click("keys", then="MapScreen")
        table = ui.app.screen.query_one(DataTable)
        assert str(table.get_row_at(0)[1]) == "token: set, size: 2"
        assert str(table.get_row_at(1)[1]) == "token: not set"
        await ui.press("enter", then="FormScreen")
        await ui.click("keys", "main", "token", then="AskScreen")
        ui.app.screen.query_one(Input).value = "new token"
        await ui.press("enter", then="FormScreen")
        await ui.until(lambda: "IMAP_BOT_POLICY_KEYS_MAIN_TOKEN" in ui.text("#message"))

    _run(config_dir, monkeypatch, steps)


def test_named_entries_have_their_own_form(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = config_dir / "arbiter/policy/imap/bot_policy.yaml"
    before = policy.read_text(encoding="utf-8")

    async def steps(ui: Driver) -> None:
        await ui.press("p", then="FormScreen")
        await ui.click("folders", then="MapScreen")
        await ui.press("a", then="AskScreen")
        ui.app.screen.query_one(Input).value = "INBOX.Work"
        await ui.press("enter", then="FormScreen")
        row = ui.row("folders", "INBOX.Work", "system_flags", "SEEN")
        row.query_one(Select).value = "read_write"
        await ui.press("escape", then="MapScreen")
        names = [
            str(item) for item in ui.app.screen.query_one(DataTable).get_column_at(0)
        ]
        assert names == ["Sent", "Drafts", "INBOX.Work"]
        await ui.press("up", "up", "d", then="ConfirmScreen")
        await ui.press("y", then="MapScreen")
        await ui.press("escape", then="FormScreen")
        await ui.press("ctrl+s", then="ReviewScreen")
        await ui.checked()
        await ui.save()

    _run(config_dir, monkeypatch, steps)
    sent = (
        "  Sent:\n    folder_append: allow\n    system_flags:\n      SEEN: read_write\n"
    )
    assert sent in before
    assert policy.read_text(encoding="utf-8") == before.replace(sent, "") + (
        "  INBOX.Work:\n    system_flags:\n      SEEN: read_write\n"
    )


def test_edit_as_text(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    policy = config_dir / "arbiter/policy/imap/bot_policy.yaml"

    async def steps(ui: Driver) -> None:
        await ui.press("p", then="FormScreen")
        await ui.press("ctrl+e", then="TextScreen")
        area = ui.app.screen.query_one(TextArea)
        text = area.text
        area.text = "rules: ["
        await ui.press("ctrl+s")
        assert "not valid YAML" in ui.text("#message")
        area.text = text.replace("  move: false", "  move:\n    allowed: true")
        await ui.press("ctrl+s", then="FormScreen")
        await ui.until(
            lambda: "allowed: true"
            in str(ui.row("operation_defaults", "move").query_one(".state").render())
        )
        await ui.press("ctrl+s", then="ReviewScreen")
        await ui.checked()
        assert "+     allowed: true" in ui.text("#changes")

    _run(config_dir, monkeypatch, steps)
    assert "move: false" in policy.read_text(encoding="utf-8")


def test_add_an_account_and_turn_it_on(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def steps(ui: Driver) -> None:
        await ui.press("a", then="AddAccountScreen")
        ui.app.screen.query_one(Select).value = "smtp"
        ui.app.screen.query_one(Input).value = "bot"
        ui.app.screen.query_one("#ok", Button).press()
        await ui.screen("AccountsScreen")
        assert "already exists" in ui.text("#message")
        await ui.press("a", then="AddAccountScreen")
        ui.app.screen.query_one(Select).value = "smtp"
        ui.app.screen.query_one(Input).value = "work"
        ui.app.screen.query_one("#ok", Button).press()
        await ui.screen("FormScreen")
        assert not (config_dir / "arbiter/account/smtp/work.yaml").exists()
        await ui.press("ctrl+s", then="ReviewScreen")
        await ui.checked()
        assert "SMTP_WORK_ACCOUNT_PASSWORD" in ui.text("#static-check")
        await ui.save()
        await ui.press("down", "down", "o", then="ReviewScreen")
        await ui.checked()
        # The plugin's own guidance is part of the review.
        warnings = [str(item.render()) for item in ui.app.screen.query(".warning")]
        assert any("recipient" in text for text in warnings)
        await ui.save()
        table = ui.app.screen.query_one(DataTable)
        assert [str(cell) for cell in table.get_row_at(2)][:2] == ["smtp/work", "on"]

    _run(config_dir, monkeypatch, steps)
    plugins = (config_dir / "plugins.yaml").read_text(encoding="utf-8")
    assert "smtp/work\n" in plugins and "smtp/work_policy\n" in plugins


def test_failed_check_and_conflict_stop_a_save(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = config_dir / "arbiter/policy/smtp/bot_policy.yaml"

    async def steps(ui: Driver) -> None:
        await ui.press("down", "p", then="FormScreen")
        ui.row("idempotency", "expiration_days").query_one(Input).value = "0"
        await ui.press("ctrl+s", then="ReviewScreen")
        await ui.checked()
        assert "must be positive" in ui.text("#static-check")
        await ui.press("ctrl+s", "a", "t")
        assert type(ui.app.screen).__name__ == "ReviewScreen"
        await ui.press("escape", then="FormScreen")
        ui.row("idempotency", "expiration_days").query_one(Input).value = "3"
        await ui.press("ctrl+s", then="ReviewScreen")
        await ui.checked()
        policy.write_text(policy.read_text("utf-8") + "# mine\n", encoding="utf-8")
        await ui.press("ctrl+s")
        await ui.until(lambda: "changed on disk" in ui.text("#save-message"))

    _run(config_dir, monkeypatch, steps)
    assert policy.read_text(encoding="utf-8").endswith("# mine\n")
    assert "expiration_days: 7" in policy.read_text(encoding="utf-8")


def test_live_test_runs_before_a_save_and_stops_when_closed(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[bool, tuple[Any, ...]]] = []
    cancelled: list[bool] = []

    def check(
        _draft: ConfigDraft,
        *,
        live: bool = False,
        accounts: Sequence[tuple[str, str]] = (),
        cancel: Event | None = None,
    ) -> DraftCheck:
        calls.append((live, tuple(accounts)))
        if accounts:
            assert cancel is not None
            cancelled.append(cancel.wait(10))
        result = LiveResult("imap", "bot", "fail", "[login] refused")
        return DraftCheck(live=(result,) if live else ())

    monkeypatch.setattr(ConfigDraft, "check", check)

    async def steps(ui: Driver) -> None:
        await ui.press("enter", then="FormScreen")
        ui.row("description").query_one(Input).value = "changed"
        await ui.press("ctrl+s", then="ReviewScreen")
        await ui.checked()
        await ui.press("t")
        await ui.until(lambda: "[login] refused" in ui.text("#live-test"))
        # The mail server can be down, so a failed live test does not stop a save.
        await ui.save()
        await ui.press("t", then="LiveTestScreen")
        await ui.press("escape", then="AccountsScreen")
        await ui.until(lambda: bool(cancelled))

    _run(config_dir, monkeypatch, steps)
    assert cancelled == [True]
    assert calls == [
        (False, ()),
        (True, ()),
        (False, ()),
        (True, (("imap", "bot"),)),
    ]


def test_arrow_keys_move_through_a_form_and_a_dialog(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def steps(ui: Driver) -> None:
        def current() -> tuple[str, ...]:
            (row,) = ui.app.screen.query(".current")
            assert isinstance(row, FieldRow | ButtonRow)
            assert row.has_focus_within
            return row.keys

        await ui.press("down", "enter", then="FormScreen")
        rows = [
            row.keys
            for row in ui.app.screen.query("FieldRow, ButtonRow")
            if isinstance(row, FieldRow | ButtonRow)
            and row.query("Input, Select, Checkbox, Button")
        ]
        seen = [current()]
        for _ in rows[1:]:
            await ui.press("down")
            seen.append(current())
        assert seen == rows
        await ui.press("down")
        assert current() == rows[-1]
        for _ in rows:
            await ui.press("up")
        assert current() == rows[0]
        await ui.press("pagedown")
        assert current() != rows[0]
        await ui.press("pageup")
        assert current() == rows[0]

        # An open list uses the arrow keys itself, and Enter opens it.
        await ui.press("enter")
        select = ui.row("policy").query_one(Select)
        assert select.expanded
        await ui.press("down", "escape")
        assert not select.expanded
        assert current() == ("policy",)
        # Enter in an input goes to the next field.
        await ui.press("down", "enter")
        assert current() == rows[2]

        await ui.press("escape", then="AccountsScreen")
        await ui.press("a", then="AddAccountScreen")
        await ui.press("down", "x", "down")
        assert ui.app.focused is ui.app.screen.query_one("#ok")
        await ui.press("right")
        assert ui.app.focused is ui.app.screen.query_one("#cancel")
        await ui.press("up")
        assert ui.app.screen.query_one(Input).has_focus
        await ui.press("down", "right", "enter", then="AccountsScreen")

    _run(config_dir, monkeypatch, steps)


def test_current_field_stays_visible_after_a_resize(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def steps(ui: Driver) -> None:
        await ui.press("enter", then="FormScreen")
        await ui.press(*["down"] * 9)
        for size in ((60, 14), (120, 40), (45, 12)):
            await ui.pilot.resize_terminal(*size)
            focused = ui.app.focused
            assert focused is not None
            form = ui.app.screen.query_one("#form")
            await ui.until(lambda: form.region.contains_region(focused.region))

    _run(config_dir, monkeypatch, steps)


@pytest.mark.parametrize("key", ["ctrl+c", "ctrl+q"])
def test_quit_needs_a_second_press_on_every_screen(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    before = _files(config_dir)

    async def steps(ui: Driver) -> None:
        def notes() -> list[str]:
            return [note.message for note in ui.app._notifications]

        await ui.press("enter", then="FormScreen")
        await ui.press(key)
        assert notes() == ["Press Ctrl+C again to quit."]
        ui.app._quit_until = 0.0  # The first press is forgotten after a while.
        ui.row("description").query_one(Input).value = "changed"
        await ui.press("escape", then="ConfirmScreen")
        await ui.press(key)
        assert notes() == ["Press Ctrl+C again to quit and lose your changes."]
        assert ui.app.is_running
        await ui.press(key)
        await ui.until(lambda: not ui.app.is_running)

    _run(config_dir, monkeypatch, steps)
    assert _files(config_dir) == before


def test_ctrl_c_copies_selected_text(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def steps(ui: Driver) -> None:
        await ui.press("enter", then="FormScreen")
        description = ui.row("description").query_one(Input)
        description.focus()
        description.select_all()
        await ui.press("ctrl+c")
        assert ui.app.clipboard == description.value
        assert ui.app.is_running

    _run(config_dir, monkeypatch, steps)


def test_leaving_the_text_editor_asks_before_it_drops_changes(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def steps(ui: Driver) -> None:
        await ui.press("enter", then="FormScreen")
        await ui.press("ctrl+e", then="TextScreen")
        await ui.press("escape", then="FormScreen")
        await ui.press("ctrl+e", then="TextScreen")
        ui.app.screen.query_one(TextArea).insert("# note\n")
        await ui.press("escape", then="ConfirmScreen")
        # "No" is selected first, so Enter keeps the text.
        await ui.press("enter", then="TextScreen")
        assert "# note" in ui.app.screen.query_one(TextArea).text
        await ui.press("escape", then="ConfirmScreen")
        await ui.press("right")
        assert ui.app.focused is ui.app.screen.query_one("#yes")
        await ui.press("enter", then="FormScreen")

    _run(config_dir, monkeypatch, steps)


def test_a_default_value_can_be_edited_and_is_not_written_by_itself(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def steps(ui: Driver) -> None:
        await ui.press("enter", then="FormScreen")
        undo = ui.row("quarantine_undo_seconds").query_one(Input)
        assert undo.value == "120" and undo.has_class("default")
        await ui.press("ctrl+s")
        await ui.until(lambda: ui.text("#message") == "Nothing changed.")
        undo.focus()
        await ui.press("5")
        assert undo.value == "1205" and not undo.has_class("default")
        await ui.press("ctrl+s", then="ReviewScreen")
        await ui.checked()
        assert "quarantine_undo_seconds: 1205" in ui.text("#changes")
        assert "993" not in ui.text("#changes")
        await ui.press("escape", then="FormScreen")
        # An empty field means the default again.
        undo.value = ""
        await ui.press("ctrl+s")
        await ui.until(lambda: ui.text("#message") == "Nothing changed.")

    _run(config_dir, monkeypatch, steps)


def test_an_empty_password_box_keeps_the_stored_password(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = config_dir.parent / ".arbiter.env"
    with env_file.open("a", encoding="utf-8") as stream:
        stream.write(f'SMTP_BOT_ACCOUNT_PASSWORD="{SECRET}"\n')
    before = _files(config_dir)

    async def steps(ui: Driver) -> None:
        await ui.press("down", "enter", then="FormScreen")
        await ui.click("password", then="AskScreen")
        assert "stays if you leave this empty" in ui.text(".hint")
        await ui.press("enter", then="FormScreen")
        await ui.press("ctrl+s")
        await ui.until(lambda: ui.text("#message") == "Nothing changed.")

    _run(config_dir, monkeypatch, steps)
    assert _files(config_dir) == before

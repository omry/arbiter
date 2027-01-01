from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
import signal
import sys
from time import monotonic

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.screen import Screen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Select,
    Static,
    TextArea,
)

from ..account_listing import AccountListing
from ..config_draft import ConfigDraft
from ..config_fields import installed_config_fields
from ..plugins import discover_service_plugins
from .forms import EntryTable, FormScreen, TextScreen
from .navigation import DialogScreen
from .review import RESTART_NOTE, LiveTestScreen, ReviewScreen
from .terminal import clean_terminal

NO_ACCOUNTS = "No accounts yet. Press A to add one."
# Return the generated files of a new account: first the account, then its policy.
NewAccountFiles = Callable[[str, str], Sequence[tuple[Path, str]]]
QUIT_SECONDS = 2.0


class AddAccountScreen(DialogScreen[tuple[str, str] | None]):
    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel", key_display="Esc")]

    def __init__(self, plugins: Sequence[str]) -> None:
        super().__init__()
        self._plugins = plugins

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Add an account", classes="title")
            yield Select(
                [(plugin, plugin) for plugin in self._plugins],
                value=self._plugins[0],
                allow_blank=False,
                compact=True,
            )
            yield Input(
                placeholder="Name, such as personal",
                restrict=r"[A-Za-z0-9_-]*",
                compact=True,
            )
            yield Static("The account stays off until you turn it on.", classes="hint")
            with Horizontal(classes="buttons"):
                yield Button(Content("[ Add ]"), id="ok", compact=True)
                yield Button(Content("[ Cancel ]"), id="cancel", compact=True)

    @on(Input.Submitted)
    @on(Button.Pressed, "#ok")
    def accept(self) -> None:
        name = self.query_one(Input).value
        if name:
            self.dismiss((str(self.query_one(Select).value), name))

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.dismiss(None)


class AccountsScreen(Screen[None]):
    BINDINGS = [
        Binding("p", "policy", "Policy", key_display="P"),
        Binding("a", "add", "Add", key_display="A"),
        Binding("o", "switch", "On/off", key_display="O"),
        Binding("t", "live_test", "Test", key_display="T"),
        Binding("r", "refresh", "Refresh", key_display="R"),
        Binding("q", "app.quit", "Quit", key_display="Q"),
        # This also works here. The footer shows only the shorter key.
        Binding("ctrl+c,ctrl+q", "app.confirm_quit", show=False, priority=True),
    ]

    def __init__(
        self,
        *,
        location: str,
        load_accounts: Callable[[], Sequence[AccountListing]],
        open_draft: Callable[[], ConfigDraft],
        new_account_files: NewAccountFiles,
        plugins: Sequence[str],
    ) -> None:
        super().__init__()
        self._location = location
        self._load_accounts = load_accounts
        self._open_draft = open_draft
        self._new_account_files = new_account_files
        self._plugins = plugins
        self._accounts: list[AccountListing] = []

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(self._location, id="location", classes="location", markup=False)
        yield EntryTable(id="accounts", cursor_type="row", zebra_stripes=True)
        yield Static("", id="message", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("Account", "Active", "Policy", "Secrets", "Problem")
        table.focus()
        self.action_refresh()

    def _message(self, text: str) -> None:
        self.query_one("#message", Static).update(text)

    def action_refresh(self) -> None:
        table = self.query_one(DataTable)
        try:
            accounts = list(self._load_accounts())
        except (OSError, ValueError) as error:
            # Keep the rows and the cursor, but do not present them as current.
            self._message(
                f"Cannot read the configuration: {error}\n"
                "The list shows the last successful read."
            )
            return
        row = table.cursor_row
        table.clear()
        self._accounts = accounts
        draft = self._open_draft()
        for account in accounts:
            secrets = _secrets(draft, account)
            # Text keeps config values from being read as markup.
            table.add_row(
                Text(f"{account.plugin}/{account.name}"),
                Text("on" if account.active else "off"),
                Text(account.policy or ""),
                Text(secrets, style="" if secrets in {"", "set"} else "bold yellow"),
                Text(account.problem or "", style="bold red"),
            )
        table.move_cursor(row=row)
        self._message("" if accounts else NO_ACCOUNTS)

    def _selected(self) -> AccountListing | None:
        if not self._accounts:
            return None
        row = self.query_one(DataTable).cursor_row
        account = self._accounts[row]
        if account.plugin not in self._plugins or not account.configured:
            self._message(f"{account.plugin}/{account.name}: {account.problem}.")
            return None
        return account

    def _saved(self, saved: bool | None) -> None:
        if saved:
            self.action_refresh()
            self._message(f"Saved. {RESTART_NOTE}")

    @on(DataTable.RowSelected)
    def edit_account(self) -> None:
        account = self._selected()
        if account is not None:
            self._edit(self._open_draft(), account.plugin, account.name)

    def _edit(self, draft: ConfigDraft, plugin: str, name: str, note: str = "") -> None:
        self._push_form(
            lambda: FormScreen(
                draft,
                draft.account_file(plugin, name),
                installed_config_fields(plugin)["account"],
                title=f"{plugin}/{name}",
                note=note,
                account=(plugin, name),
            )
        )

    def _push_form(self, create: Callable[[], FormScreen]) -> None:
        try:
            self.app.push_screen(create(), self._saved)
        except (OSError, ValueError) as error:
            self._message(f"Cannot open it: {error}")

    def action_policy(self) -> None:
        account = self._selected()
        if account is None:
            return
        draft = self._open_draft()
        plugin, account_name = account.plugin, account.name

        def create() -> FormScreen:
            name = draft.policy_file_name(plugin, account_name)
            users = draft.accounts_with_policy(plugin, name)
            return FormScreen(
                draft,
                draft.policy_file(plugin, name),
                installed_config_fields(plugin)["policy"],
                title=f"{plugin} policy {name}",
                note=f"Used by: {', '.join(users)}" if len(users) > 1 else "",
            )

        self._push_form(create)

    def action_add(self) -> None:
        def add(choice: tuple[str, str] | None) -> None:
            if choice is None:
                return
            draft = self._open_draft()
            try:
                draft.add_account(self._new_account_files(*choice))
            except (OSError, ValueError) as error:
                self._message(f"Cannot add it: {error}")
                return
            self._edit(draft, *choice, note="New account. It is not saved yet.")

        if self._plugins:
            self.app.push_screen(AddAccountScreen(self._plugins), add)
        else:
            self._message("No plugins are installed.")

    def action_switch(self) -> None:
        account = self._selected()
        if account is None:
            return
        draft = self._open_draft()
        change = draft.deactivate if account.active else draft.activate
        try:
            change([account.plugin], account.name)
        except (OSError, ValueError) as error:
            self._message(f"Cannot change it: {error}")
            return
        note = "" if account.active else _activation_guidance(account.plugin)
        self.app.push_screen(ReviewScreen(draft, note), self._saved)

    def action_live_test(self) -> None:
        account = self._selected()
        if account is not None:
            self.app.push_screen(
                LiveTestScreen(self._open_draft(), (account.plugin, account.name))
            )


class SetupApp(App[None]):
    """Edit accounts and policies. Nothing changes on disk before a review."""

    TITLE = "Arbiter setup"
    # The palette can write files, such as screenshots.
    ENABLE_COMMAND_PALETTE = False
    # The theme uses the colors of the terminal. The current line swaps the text
    # color with the background, because "black" is not dark in every theme.
    CSS = """
    .location { padding: 0 1; text-style: bold; }
    Header, HeaderTitle { background: ansi_default; color: ansi_cyan; }
    HeaderIcon { display: none; }
    DataTable { height: 1fr; }
    DataTable > .datatable--header { background: ansi_default; text-style: bold; }
    DataTable > .datatable--cursor, DataTable:focus > .datatable--cursor {
        background: ansi_default; color: ansi_cyan; text-style: bold reverse;
    }
    #form, TextArea { height: 1fr; }
    #message { padding: 0 1; height: auto; color: $text-warning; }
    .row { height: auto; min-height: 1; padding: 0 1; }
    .row .label { width: 25; margin-right: 1; }
    .row Input, .row Select, .row Checkbox, .row .control { width: 1fr; height: auto; }
    .row Input.default { text-style: dim; }
    .row .state { width: 1fr; height: 1; }
    .row Button { width: auto; min-width: 8; }
    .row .help { width: 1fr; padding: 0 0 0 2; text-style: dim; }
    .row .help.error { color: $text-error; text-style: bold; }
    .row.current .label { background: ansi_default; color: ansi_cyan; text-style: bold reverse; }
    .row.current .help { text-style: none; }
    .row.current .help.error { text-style: bold; }
    #field-help { display: none; padding: 0 1; }
    .-narrow #field-help { display: block; height: 2; }
    .-narrow .row .help { display: none; }
    .-narrow .row .help.error { display: block; }
    .-narrow .row .label { width: 23; }
    .-narrow .row Input, .-narrow .row Select, .-narrow .row Checkbox,
    .-narrow .row .control { width: 2fr; }
    .warning { color: $text-warning; }
    .section { padding: 1 1 0 1; }
    ModalScreen { align: center middle; }
    .dialog {
        width: 64; max-width: 100%; height: auto; max-height: 90%;
        border: round ansi_cyan; padding: 1 2;
    }
    .dialog.wide { width: 100; }
    .dialog > * { margin-bottom: 1; }
    .title { text-style: bold; }
    .hint { text-style: dim; }
    .buttons { height: 1; }
    .buttons Button { margin-right: 2; }
    Button, Button:hover { background: ansi_default; color: ansi_default; text-style: none; }
    Button:focus,
    OptionList > .option-list--option-highlighted {
        background: ansi_default; color: ansi_cyan; text-style: bold reverse;
    }
    Checkbox, Checkbox:focus { border: none !important; background-tint: 0%; }
    Checkbox > .toggle--button, Checkbox.-on > .toggle--button,
    Checkbox:focus > .toggle--label {
        background: ansi_default !important; color: ansi_default; text-style: none;
    }
    FooterKey .footer-key--key { color: ansi_cyan; }
    Toast { border: round ansi_yellow; background: ansi_default; padding: 0 1; }
    """
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (100, "-wide")]
    BINDINGS = [
        Binding(
            "ctrl+c,ctrl+q",
            "confirm_quit",
            "Quit",
            key_display="Ctrl+C twice",
            priority=True,
        )
    ]

    def __init__(
        self,
        *,
        location: str,
        load_accounts: Callable[[], Sequence[AccountListing]],
        open_draft: Callable[[], ConfigDraft],
        new_account_files: NewAccountFiles,
        plugins: Sequence[str],
    ) -> None:
        super().__init__()
        self._accounts_screen = AccountsScreen(
            location=location,
            load_accounts=load_accounts,
            open_draft=open_draft,
            new_account_files=new_account_files,
            plugins=plugins,
        )
        self.theme = "ansi-dark"
        self._quit_until = 0.0

    def get_default_screen(self) -> Screen[None]:
        return self._accounts_screen

    def on_mount(self) -> None:
        if sys.platform == "win32" or self.is_headless:
            return
        # Without this, a stopped process leaves its screen in the terminal.
        loop = asyncio.get_running_loop()
        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            loop.add_signal_handler(number, partial(self.exit, None, 128 + number))

    def action_confirm_quit(self) -> None:
        now = monotonic()
        if now < self._quit_until:
            self.exit()
            return
        self._quit_until = now + QUIT_SECONDS
        focused = self.screen.focused
        copied = ""
        if isinstance(focused, Input | TextArea) and focused.selected_text:
            self.copy_to_clipboard(focused.selected_text)
            copied = "Copied. "
        unsaved = any(
            isinstance(screen, FormScreen | TextScreen) and screen.unsaved()
            for screen in self.screen_stack
        )
        self.clear_notifications()
        self.notify(
            f"{copied}Press Ctrl+C again to quit"
            + (" and lose your changes." if unsaved else "."),
            severity="warning" if unsaved else "information",
            timeout=QUIT_SECONDS,
            markup=False,
        )


def _activation_guidance(plugin: str) -> str:
    try:
        (service_plugin,) = discover_service_plugins(names=[plugin])
    except (ValueError, RuntimeError):
        return ""  # The static check reports a broken plugin.
    guidance = getattr(service_plugin, "activation_guidance", None)
    return guidance if isinstance(guidance, str) else ""


def _secrets(draft: ConfigDraft, account: AccountListing) -> str:
    """Summarize the secrets of an account. Show a missing one first."""
    if not account.configured:
        return ""
    try:
        fields = installed_config_fields(account.plugin)["account"].fields
        states = {
            draft.secret_state(
                draft.account_file(account.plugin, account.name), [item.name]
            )
            for item in fields
            if item.secret
        }
    except (OSError, ValueError):
        return ""  # The problem column explains a broken account.
    return next(
        (
            state
            for state in ("not set", "in the config file", "set")
            if state in states
        ),
        "",
    )


def run_setup_app(
    *,
    location: str,
    load_accounts: Callable[[], Sequence[AccountListing]],
    open_draft: Callable[[], ConfigDraft],
    new_account_files: NewAccountFiles,
    plugins: Sequence[str],
) -> int:
    app = SetupApp(
        location=location,
        load_accounts=load_accounts,
        open_draft=open_draft,
        new_account_files=new_account_files,
        plugins=plugins,
    )
    with clean_terminal():
        app.run()
    return app.return_code or 0

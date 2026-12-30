from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, DataTable, Footer, Header, Input, Select, Static

from ..account_listing import AccountListing
from ..config_draft import ConfigDraft
from ..config_fields import installed_config_fields
from ..plugins import discover_service_plugins
from .forms import EntryTable, FormScreen
from .review import RESTART_NOTE, LiveTestScreen, ReviewScreen

NO_ACCOUNTS = "No accounts yet. Press A to add one."
# Return the generated files of a new account: first the account, then its policy.
NewAccountFiles = Callable[[str, str], Sequence[tuple[Path, str]]]


class AddAccountScreen(ModalScreen[tuple[str, str] | None]):
    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel", key_display="ESC")]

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
            )
            yield Input(
                placeholder="Name, such as personal", restrict=r"[A-Za-z0-9_-]*"
            )
            yield Static("The account stays off until you turn it on.", classes="hint")
            with Horizontal(classes="buttons"):
                yield Button("Add", variant="primary", id="ok")
                yield Button("Cancel", id="cancel")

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
    CSS = """
    .location { padding: 0 1; color: $text-muted; }
    DataTable { height: 1fr; }
    #form, TextArea { height: 1fr; }
    #message { padding: 0 1; height: auto; color: $text-warning; }
    .row { height: auto; min-height: 1; padding: 0 1; }
    .row .label { width: 26; }
    .row Input, .row Select, .row Checkbox, .row .control { width: 38; height: auto; }
    .row .state { width: 1fr; height: 1; }
    .row Button { width: auto; min-width: 8; }
    .row .help { width: 1fr; padding: 0 0 0 2; color: $text-muted; }
    .row .help.error { color: $text-error; text-style: bold; }
    #field-help { display: none; padding: 0 1; color: $text-muted; }
    .-narrow #field-help { display: block; height: 2; }
    .-narrow .row .help { display: none; }
    .-narrow .row .help.error { display: block; }
    .-narrow .row .label { width: 24; }
    .-narrow .row Input, .-narrow .row Select, .-narrow .row Checkbox,
    .-narrow .row .control { width: 2fr; }
    .warning { color: $text-warning; }
    .section { padding: 1 1 0 1; }
    ModalScreen { align: center middle; }
    .dialog {
        width: 64; max-width: 100%; height: auto; max-height: 90%;
        border: round $primary; background: $surface; padding: 1 2;
    }
    .dialog.wide { width: 100; }
    .dialog > * { margin-bottom: 1; }
    .title { text-style: bold; }
    .hint { color: $text-muted; }
    .buttons { height: 3; }
    .buttons Button { margin-right: 2; }
    """
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (100, "-wide")]
    BINDINGS = [Binding("ctrl+q", "quit", "Quit", show=False, priority=True)]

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

    def get_default_screen(self) -> Screen[None]:
        return self._accounts_screen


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
    app.run()
    return app.return_code or 0

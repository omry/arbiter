from __future__ import annotations

from collections.abc import Callable, Sequence

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import DataTable, Footer, Header, Static

from ..account_listing import AccountListing

NO_ACCOUNTS = (
    "No accounts yet. Create one with: "
    "arbiter-server bootstrap --plugin PLUGIN --account NAME"
)


class SetupApp(App[None]):
    """View configured accounts. This version does not change any file."""

    TITLE = "Arbiter setup"
    # The palette can write files, such as screenshots.
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    #location { padding: 0 1; color: $text-muted; }
    #accounts { height: 1fr; }
    #message { padding: 0 1; height: auto; }
    """
    BINDINGS = [
        Binding("r", "refresh", "Refresh", key_display="R"),
        Binding("q,ctrl+q", "quit", "Quit", key_display="Q"),
    ]

    def __init__(
        self, *, location: str, load_accounts: Callable[[], Sequence[AccountListing]]
    ) -> None:
        super().__init__()
        self._location = location
        self._load_accounts = load_accounts

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(self._location, id="location", markup=False)
        yield DataTable(id="accounts", cursor_type="row", zebra_stripes=True)
        yield Static("", id="message", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("Account", "Active", "Policy", "Problem")
        table.focus()
        self.action_refresh()

    def action_refresh(self) -> None:
        table = self.query_one(DataTable)
        message = self.query_one("#message", Static)
        try:
            accounts = self._load_accounts()
        except (OSError, ValueError) as error:
            # Keep the rows and the cursor, but do not present them as current.
            message.update(
                f"Cannot read the configuration: {error}\n"
                "The list shows the last successful read."
            )
            return
        row = table.cursor_row
        table.clear()
        for account in accounts:
            # Text keeps config values from being read as markup.
            table.add_row(
                Text(f"{account.plugin}/{account.name}"),
                Text("on" if account.active else "off"),
                Text(account.policy or ""),
                Text(account.problem or "", style="bold red"),
            )
        table.move_cursor(row=row)
        message.update("" if accounts else NO_ACCOUNTS)


def run_setup_app(
    *, location: str, load_accounts: Callable[[], Sequence[AccountListing]]
) -> int:
    app = SetupApp(location=location, load_accounts=load_accounts)
    app.run()
    return app.return_code or 0

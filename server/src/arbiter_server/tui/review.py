"""Show what a draft changes, check it, and save it."""

from __future__ import annotations

from collections.abc import Sequence
from threading import Event

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Footer, Static

from ..config_draft import (
    Account,
    ConfigDraft,
    DraftCheck,
    DraftRejected,
    LiveResult,
    Problem,
)
from ..config_files import display_config_path

RESTART_NOTE = "This takes effect after you restart Arbiter."


class CheckScreen(ModalScreen[bool]):
    """Run a check in the background. Leaving the screen stops it."""

    def __init__(self, draft: ConfigDraft) -> None:
        super().__init__()
        self._draft = draft
        self._cancel = Event()
        self._busy = False

    def on_unmount(self) -> None:
        self._cancel.set()

    def _start_check(self, *, live: bool, accounts: Sequence[Account] = ()) -> None:
        if self._busy:
            return
        self._busy = True

        def work() -> None:
            try:
                result = self._draft.check(
                    live=live, accounts=accounts, cancel=self._cancel
                )
            except (OSError, ValueError) as error:
                result = DraftCheck(problems=(Problem(str(error)),))
            if not self._cancel.is_set():
                self.app.call_from_thread(self._finish, result)

        self.run_worker(work, thread=True)

    def _finish(self, result: DraftCheck) -> None:
        self._busy = False
        self.show_result(result)

    def show_result(self, result: DraftCheck) -> None:
        raise NotImplementedError


class ReviewScreen(CheckScreen):
    BINDINGS = [
        Binding("t", "live_test", "Run live test", key_display="T"),
        Binding("ctrl+s", "save", "Save", key_display="Ctrl+S", priority=True),
        Binding("a", "save_anyway", "Save anyway", key_display="A"),
        Binding("escape", "back", "Back", key_display="Esc"),
    ]

    def __init__(self, draft: ConfigDraft, note: str = "") -> None:
        super().__init__(draft)
        self._note = note
        self._saving = False
        self._check: DraftCheck | None = None

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dialog wide"):
            yield Static("Review changes", classes="title")
            yield Static(_changes_text(self._draft), id="changes")
            yield Static("Static check: running...", id="static-check")
            yield Static("", id="live-test")
            yield Static("", id="save-message", markup=False)
            if self._note:
                yield Static(self._note, classes="warning", markup=False)
            yield Static(RESTART_NOTE)
        yield Footer()

    def on_mount(self) -> None:
        self._start_check(live=False)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        check = self._check
        if action not in {"save", "save_anyway", "live_test"}:
            return True
        if check is None or self._busy:
            return False
        if action == "save_anyway":
            return not check.can_save and check.can_save_anyway
        return check.can_save

    def show_result(self, result: DraftCheck) -> None:
        self._check = result
        self.query_one("#static-check", Static).update(_static_text(result))
        live = self.query_one("#live-test", Static)
        if result.live:
            live.update(_live_text(result.live))
        elif self._live_requested:
            live.update("Live test: this change does not affect an account.")
        elif result.can_save:
            live.update(
                "Live test: not run. Press T to log in with the new settings. "
                "It sends no messages."
            )
        self.refresh_bindings()

    _live_requested = False

    def action_live_test(self) -> None:
        self._live_requested = True
        self.query_one("#live-test", Static).update("Live test: running...")
        self._start_check(live=True)
        self.refresh_bindings()

    def action_back(self) -> None:
        # The form can change the draft, so it must wait until the save ends.
        if not self._saving:
            self.dismiss(False)

    def action_save(self) -> None:
        self._save(anyway=False)

    def action_save_anyway(self) -> None:
        self._save(anyway=True)

    def _save(self, *, anyway: bool) -> None:
        self._busy = self._saving = True
        self.refresh_bindings()
        self.query_one("#save-message", Static).update("Saving...")

        def work() -> None:
            try:
                self._draft.save(anyway=anyway)
            except DraftRejected as error:
                self.app.call_from_thread(self._save_failed, str(error), error.check)
            except (OSError, ValueError) as error:
                self.app.call_from_thread(self._save_failed, str(error), None)
            else:
                self.app.call_from_thread(self.dismiss, True)

        self.run_worker(work, thread=True)

    def _save_failed(self, message: str, check: DraftCheck | None) -> None:
        self._busy = self._saving = False
        self.query_one("#save-message", Static).update(f"Not saved: {message}.")
        if check is not None:
            self.show_result(check)
        self.refresh_bindings()


class LiveTestScreen(CheckScreen):
    """Test one account with the saved settings."""

    BINDINGS = [Binding("escape,enter", "dismiss(False)", "Close", key_display="Esc")]

    def __init__(self, draft: ConfigDraft, account: Account) -> None:
        super().__init__(draft)
        self._account = account

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dialog wide"):
            yield Static(
                f"Live test: {'/'.join(self._account)}", classes="title", markup=False
            )
            yield Static("Running...", id="live-test")
            yield Static("It logs in and sends no messages.", classes="hint")
        yield Footer()

    def on_mount(self) -> None:
        self._start_check(live=True, accounts=[self._account])

    def show_result(self, result: DraftCheck) -> None:
        text = _live_text(result.live) if result.live else _static_text(result)
        self.query_one("#live-test", Static).update(text)


def _changes_text(draft: ConfigDraft) -> Text:
    text = Text()
    for change in draft.changes():
        text.append(f"{display_config_path(change.path)}\n", "bold")
        if change.hidden:
            text.append("  Changed. The preview cannot tell what is secret.\n")
        for name in change.env_names:
            text.append(f"  {name}: new value\n", "green")
        for line in change.lines:
            style = "red" if line.startswith("-") else "green"
            text.append(f"  {line[:1]} {line[1:]}\n", style)
    return text


def _static_text(result: DraftCheck) -> Text:
    text = Text("Static check: ")
    new = result.new_problems
    if not result.problems:
        text.append("passed", "green")
    elif not new:
        text.append("no new problems", "yellow")
        text.append(". The saved configuration already had these:")
    else:
        text.append("failed", "bold red")
        if result.can_save_anyway:
            text.append(". The saved configuration also has problems.")
    for problem in new or result.problems:
        text.append(f"\n  {_problem_text(problem)}", "red" if new else "yellow")
    for warning in result.warnings:
        text.append(f"\n  {_problem_text(warning)}", "yellow")
    if result.missing_env:
        names = ", ".join(result.missing_env)
        text.append(f"\n  Secrets without a value: {names}", "yellow")
    return text


def _problem_text(problem: Problem) -> str:
    name = problem.account or problem.policy
    place = f"{problem.plugin}/{name}" if problem.plugin and name else problem.plugin
    parts = [place, problem.setting, problem.message]
    return ": ".join(part for part in parts if part)


def _live_text(results: Sequence[LiveResult]) -> Text:
    text = Text("Live test:")
    styles = {"pass": "green", "warn": "yellow", "fail": "bold red"}
    for result in results:
        text.append(f"\n  {result.plugin}/{result.account}: ")
        text.append(result.message, styles[result.status])
    return text

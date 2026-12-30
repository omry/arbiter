"""Forms that edit an account or a policy.

The forms know nothing about a specific plugin. They show the config fields
that ``config_fields`` describes, and change only a draft.
"""

from __future__ import annotations

from asyncio import Lock
from collections.abc import Iterator, Sequence
from pathlib import Path

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.content import Content
from textual.events import DescendantFocus
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ActiveBinding, Screen
from textual.widget import Widget
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Header,
    Input,
    Select,
    Static,
    TextArea,
)

from ..config_draft import ConfigDraft, get_value
from ..config_fields import ConfigField
from ..config_files import display_config_path
from ..yaml_edit import YamlValue, parse_yaml
from .navigation import MOVE_BINDINGS, DialogScreen, menu_is_open
from .review import ReviewScreen

Keys = tuple[str, ...]
_NO_CHANGE = object()
_ACRONYMS = {"tls", "url", "id"}


class AskScreen(DialogScreen[str | None]):
    """Ask for one line of text, such as a name or a new secret."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel", key_display="Esc")]

    def __init__(self, title: str, hint: str, *, secret: bool = False) -> None:
        super().__init__()
        self._heading = title
        self._hint = hint
        self._secret = secret

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self._heading, classes="title", markup=False)
            yield Input(password=self._secret, compact=True)
            yield Static(self._hint, classes="hint", markup=False)
            with Horizontal(classes="buttons"):
                yield Button(Content("[ OK ]"), id="ok", compact=True)
                yield Button(Content("[ Cancel ]"), id="cancel", compact=True)

    @on(Input.Submitted)
    @on(Button.Pressed, "#ok")
    def accept(self) -> None:
        self.dismiss(self.query_one(Input).value or None)

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.dismiss(None)


class ConfirmScreen(DialogScreen[bool]):
    BINDINGS = [
        Binding("y", "dismiss(True)", "Yes", key_display="Y"),
        Binding("n,escape", "dismiss(False)", "No", key_display="N"),
    ]

    def __init__(self, question: str) -> None:
        super().__init__()
        self._question = question

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self._question, classes="title", markup=False)
            with Horizontal(classes="buttons"):
                yield Button(Content("[ No (N) ]"), id="no", compact=True)
                yield Button(Content("[ Yes (Y) ]"), id="yes", compact=True)

    @on(Button.Pressed)
    def answer(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")


class TextScreen(Screen[str | None]):
    """Edit the whole file as text. It works without another program."""

    BINDINGS = [
        Binding(
            "ctrl+s", "accept", "Use this text", key_display="Ctrl+S", priority=True
        ),
        Binding("escape", "cancel", "Cancel", key_display="Esc", priority=True),
    ]

    def __init__(self, title: str, text: str) -> None:
        super().__init__()
        self._heading = title
        self._text = text

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(self._heading, classes="location", markup=False)
        yield TextArea(self._text, show_line_numbers=True, tab_behavior="indent")
        yield Static("", id="message", markup=False)
        yield Footer()

    def action_accept(self) -> None:
        text = self.query_one(TextArea).text
        try:
            parse_yaml(text)
        except ValueError as error:
            self.query_one("#message", Static).update(f"Not changed: {error}.")
            return
        self.dismiss(text)

    def unsaved(self) -> bool:
        return self.query_one(TextArea).text != self._text

    def action_cancel(self) -> None:
        def discard(confirmed: bool | None) -> None:
            if confirmed:
                self.dismiss(None)

        if self.unsaved():
            self.app.push_screen(ConfirmScreen("Discard your changes?"), discard)
        else:
            self.dismiss(None)


class Flag(Checkbox):
    """Show ``[x]`` or ``[ ]``, so that the value does not depend on a color."""

    BUTTON_LEFT = "["
    BUTTON_RIGHT = "]"

    def render(self) -> Content:
        self.BUTTON_INNER = "x" if self.value else " "
        return super().render()


class FieldRow(Horizontal):
    """One field: its label, an input for its kind, and its help or error."""

    def __init__(
        self,
        item: ConfigField,
        keys: Keys,
        *,
        label: str,
        draft: ConfigDraft,
        path: Path,
        shown_env: set[str],
        choices: Sequence[str] = (),
    ) -> None:
        super().__init__(classes="row")
        self.item = item
        self.keys = keys
        self._label = label
        self._help = item.help
        field = draft.field_value(path, keys, shown_env)
        self._value = field.value
        self._default = item.default if field.env_default is None else field.env_default
        self._choices = tuple(choices or item.choices)
        self._from_env = field.env_name is not None
        if field.env_name is not None:
            self._help += _secret_key_note(field.env_name)
            if draft.env_overridden(field.env_name) and draft.env_is_set(
                field.env_name
            ):
                self._help += " A variable of this session has another value."
            if field.env_default is None:
                self._default = None  # The server needs a value for the reference.
        # A widget has its own value only after it starts, so remember this one.
        self._initial: object = None
        self._input = self._create_input()

    def _create_input(self) -> Widget:
        item, value = self.item, self._value
        shown = self._default if value is None else value
        if item.kind == "boolean" and str(shown).lower() in {"true", "false"}:
            self._initial = str(shown).lower() == "true"
            return Flag("", value=self._initial, compact=True)
        if self._choices and (shown in self._choices or shown is None):
            self._initial = Select.NULL if shown is None else str(shown)
            return Select(
                [(choice, choice) for choice in self._choices],
                value=self._initial,
                allow_blank=item.optional or shown is None,
                prompt="not set",
                compact=True,
            )
        if self._is_list():
            text = ", ".join(str(part) for part in _as_list(value))
        else:
            text = "" if value is None else str(value)
        default = self._default
        if isinstance(default, list | tuple):
            default = ", ".join(str(part) for part in default)
        self._default_text = "" if default is None else str(default)
        # Show a default as normal text, so that the operator can edit it. It is
        # not written unless it changes.
        self._initial = text or self._default_text
        return Input(
            self._initial,
            placeholder=(
                f"{self._default_text} (default)" if self._default_text else "not set"
            ),
            select_on_focus=False,
            compact=True,
            classes="" if text else "default",
        )

    @on(Input.Changed)
    def mark_default(self, event: Input.Changed) -> None:
        event.input.set_class(
            self._value is None and event.value == self._default_text, "default"
        )

    def _is_list(self) -> bool:
        return self.item.kind == "list" and not self._from_env

    def compose(self) -> ComposeResult:
        yield Static(self._label, classes="label", markup=False)
        yield self._input
        yield Static(self._help, classes="help", markup=False)

    def _current(self) -> object:
        if isinstance(self._input, Checkbox | Select | Input):
            return self._input.value
        raise AssertionError("unknown input")

    @property
    def help_text(self) -> str:
        return self._help

    @property
    def changed(self) -> bool:
        return self._current() != self._initial

    def applied(self) -> None:
        """Remember the value that is now in the draft."""
        self._initial = self._current()

    def show_error(self, message: str = "") -> None:
        help_text = self.query_one(".help", Static)
        help_text.update(message or self._help)
        help_text.set_class(bool(message), "error")

    def changed_value(self) -> object:
        """Return the new value, or ``_NO_CHANGE``. Fail if it is not valid."""
        if not self.changed:
            return _NO_CHANGE
        current = self._current()
        if current is Select.NULL:
            return None
        if not isinstance(current, str) or isinstance(self._input, Select):
            return current
        text = current.strip()
        if self._is_list():
            return [part.strip() for part in text.split(",") if part.strip()]
        if text.startswith("${") or self.item.kind in {"text", "choice", "list"}:
            return None if not text and self.item.optional else text
        if not text:
            return None
        if self.item.kind == "boolean":
            if text.lower() not in {"true", "false"}:
                raise ValueError("Enter true or false.")
            return text.lower() == "true"
        number = int if self.item.kind == "integer" else float
        try:
            return number(text)
        except ValueError:
            kind = "a whole number" if number is int else "a number"
            raise ValueError(f"Enter {kind}.") from None


def _as_list(value: object) -> Sequence[object]:
    return (
        value if isinstance(value, list | tuple) else () if value is None else [value]
    )


def _fits_form(item: ConfigField, value: object) -> bool:
    """Return whether the form can show this value without losing a part of it."""
    if isinstance(value, dict):
        return False
    if isinstance(value, list):
        return item.kind == "list" and not any(
            "," in str(part) or isinstance(part, dict | list) for part in value
        )
    return True


class FormScreen(Screen[bool]):
    """Edit one account, one policy, or one named entry inside them."""

    BINDINGS = [
        *MOVE_BINDINGS,
        Binding("pageup", "move_page(-1)", show=False, priority=True),
        Binding("pagedown", "move_page(1)", show=False, priority=True),
        Binding("ctrl+s", "save", "Save", key_display="Ctrl+S", priority=True),
        Binding(
            "ctrl+e", "edit_text", "Edit as text", key_display="Ctrl+E", priority=True
        ),
        Binding("escape", "back", "Back", key_display="Esc"),
    ]

    def __init__(
        self,
        draft: ConfigDraft,
        path: Path,
        root: ConfigField,
        *,
        title: str,
        note: str = "",
        prefix: Keys = (),
        account: tuple[str, str] | None = None,
    ) -> None:
        super().__init__()
        self._draft = draft
        self._path = path
        self._root = root
        self._heading = title
        self._note = note
        self._prefix = prefix
        self._account = account
        self._rebuilding = Lock()
        self._nested_form_opened = False
        self._focus_index = 0

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(self._heading, classes="location", markup=False)
        yield VerticalScroll(id="form")
        yield Static("", id="field-help", markup=False)
        yield Static(self._note, id="message", markup=False)
        yield Footer()

    async def on_mount(self) -> None:
        await self._rebuild()

    async def on_screen_resume(self) -> None:
        # This event also follows the first build. A second build at that time
        # would discard what the operator already typed.
        if self._nested_form_opened:
            self._nested_form_opened = False
            await self._rebuild()

    async def _rebuild(self) -> None:
        # Two events can ask for this at the same time.
        async with self._rebuilding:
            form = self.query_one("#form", VerticalScroll)
            inputs = self._inputs()
            if self.focused is not None and self.focused in inputs:
                self._focus_index = inputs.index(self.focused)
            await form.remove_children()
            try:
                self._shown_env = self._draft.shown_env_names()
                self._values = parse_yaml(self._draft.text(self._path))
                rows = list(self._rows(self._root, self._prefix))
            except ValueError as error:
                self._message(f"Cannot show this file as a form: {error}.")
                return
            await form.mount_all(rows)
            inputs = self._inputs()
            if inputs:
                inputs[min(self._focus_index, len(inputs) - 1)].focus()

    def _inputs(self) -> list[Widget]:
        # The open list of a Select is a widget of its own, but not a field.
        rows = self.query("FieldRow, ButtonRow")
        return [
            widget
            for row in rows
            for widget in row.query("Input, Select, Checkbox, Button")
        ]

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in {"move", "move_page"} and menu_is_open(self.focused):
            return False
        return super().check_action(action, parameters)

    def action_move(self, step: int) -> None:
        inputs = self._inputs()
        if not inputs:
            return
        focused = self.focused
        if focused is None or focused not in inputs:
            inputs[0].focus()
            return
        target = inputs.index(focused) + step
        form = self.query_one("#form", VerticalScroll)
        # There can be a heading or help text before the first field or after the
        # last one.
        if target <= 0:
            form.scroll_home(animate=False)
        elif target >= len(inputs) - 1:
            form.scroll_end(animate=False)
        inputs[max(0, min(target, len(inputs) - 1))].focus()

    def action_move_page(self, direction: int) -> None:
        form = self.query_one("#form", VerticalScroll)
        self.action_move(direction * max(1, form.size.height // 2))

    @on(Input.Submitted)
    def next_field(self) -> None:
        self.action_move(1)

    def on_resize(self) -> None:
        self.call_after_refresh(self._show_focused)

    def _show_focused(self) -> None:
        if self.focused is not None:
            self.focused.scroll_visible(animate=False)

    def unsaved(self) -> bool:
        return any(row.changed for row in self.query(FieldRow)) or bool(
            self._draft.changes()
        )

    def _rows(self, item: ConfigField, keys: Keys) -> Iterator[Widget]:
        # An entry of a map can be one value instead of a group of fields.
        children = item.fields if item.kind == "section" else (item,)
        # A field after a section would look like a part of that section.
        children = sorted(children, key=lambda child: child.kind == "section")
        for child in children:
            child_keys = (*keys, child.name) if item.kind == "section" else keys
            label = _label(child_keys[-1]) if child_keys else child.name
            value = get_value(self._values, child_keys)
            if child.secret:
                yield self._secret_row(child, child_keys, label)
            elif child.kind == "section":
                indent = "  " * (len(child_keys) - len(self._prefix) - 1)
                yield Static(
                    Text.assemble(
                        (f"{indent}{label}", "bold"), (f"  {child.help}", "dim")
                    ),
                    classes="section",
                )
                yield from self._rows(child, child_keys)
            elif child.kind == "map":
                count = len(value) if isinstance(value, dict) else 0
                text = "1 entry" if count == 1 else f"{count} entries"
                yield ButtonRow(child, child_keys, label, text, "Open")
            elif child.kind == "other" or not _fits_form(child, value):
                yield ButtonRow(child, child_keys, label, _summary(value), None)
            else:
                yield FieldRow(
                    child,
                    child_keys,
                    label=label,
                    draft=self._draft,
                    path=self._path,
                    shown_env=self._shown_env,
                    choices=self._policies(child_keys),
                )

    def _policies(self, keys: Keys) -> list[str]:
        if self._account is None or keys != ("policy",):
            return []
        names = set(self._draft.policy_names(*self._account))
        policy = get_value(self._values, keys)
        return sorted(names | {policy}) if isinstance(policy, str) else sorted(names)

    def _secret_row(self, item: ConfigField, keys: Keys, label: str) -> ButtonRow:
        state = self._draft.secret_state(self._path, keys)
        simple = item.kind in {"text", "integer", "number", "choice", "boolean"}
        name = self._draft.secret_key(self._path, keys)
        note = "" if name is None else _secret_key_note(name)
        return ButtonRow(item, keys, label, state, "Set" if simple else None, note)

    def _message(self, text: str) -> None:
        self.query_one("#message", Static).update(text)

    @property
    def active_bindings(self) -> dict[str, ActiveBinding]:
        # An input has its own use for some of these keys, which would change the
        # order in the footer from field to field.
        active = super().active_bindings
        order = ("up", "ctrl+s", "ctrl+e", "escape", "ctrl+c")
        return {key: active[key] for key in order if key in active} | active

    @on(DescendantFocus)
    def show_help(self, event: DescendantFocus) -> None:
        for row in self.query(".current"):
            row.remove_class("current")
        # A narrow terminal has no space for the help next to each field.
        for row in event.widget.ancestors:
            if isinstance(row, FieldRow | ButtonRow):
                row.add_class("current")
                self.query_one("#field-help", Static).update(row.help_text)

    def _apply(self) -> bool:
        """Copy the inputs into the draft. Return whether all of them are valid."""
        first_wrong: FieldRow | None = None
        for row in self.query(FieldRow):
            row.show_error()
            try:
                value = row.changed_value()
                if value is _NO_CHANGE:
                    continue
                self._set(row, value)
                row.applied()
            except ValueError as error:
                row.show_error(str(error))
                first_wrong = first_wrong or row
        if first_wrong is not None:
            first_wrong.query("Input, Select, Checkbox").first().focus()
            self._message("Correct the marked fields first.")
            return False
        self._message(self._note)
        return True

    def _set(self, row: FieldRow, value: object) -> None:
        if self._account is not None and row.keys == ("policy",):
            if not isinstance(value, str) or not value:
                raise ValueError("Choose a policy.")
            self._draft.set_policy(*self._account, value)
            return
        path, keys, shown = self._path, row.keys, self._shown_env
        in_env = self._draft.field_value(path, keys, shown).env_name is not None
        if value is None and not in_env and not row.item.optional:
            self._draft.unset_value(path, keys)  # Use the default.
        else:
            new: YamlValue = value  # type: ignore[assignment]
            self._draft.set_field(path, keys, new, shown)

    @on(Button.Pressed)
    async def open_row(self, event: Button.Pressed) -> None:
        row = next(
            (item for item in event.button.ancestors if isinstance(item, ButtonRow)),
            None,
        )
        if row is None or not self._apply():
            return
        if row.item.secret:
            self._ask_secret(row)
        elif row.item.kind == "map":
            self._nested_form_opened = True
            self.app.push_screen(
                MapScreen(
                    self._draft,
                    self._path,
                    row.item,
                    row.keys,
                    title=f"{self._heading} / {_label(row.keys[-1])}",
                )
            )

    def _ask_secret(self, row: ButtonRow) -> None:
        async def store(value: str | None) -> None:
            if value is None:
                return
            try:
                name = self._draft.set_secret(self._path, row.keys, value)
            except ValueError as error:
                self._message(f"Not changed: {error}.")
                return
            await self._rebuild()
            self._message(f"New value for {name}. It is saved when you save the form.")

        self.app.push_screen(
            AskScreen(
                f"{_label(row.keys[-1])} for {self._heading}",
                "It is stored as a secret and is never shown again."
                + (
                    " The current value stays if you leave this empty."
                    if self._draft.secret_state(self._path, row.keys) != "not set"
                    else ""
                ),
                secret=True,
            ),
            store,
        )

    def action_edit_text(self) -> None:
        if not self._apply():
            return

        async def replace(text: str | None) -> None:
            if text is not None:
                self._draft.set_text(self._path, text)
                await self._rebuild()

        self.app.push_screen(
            TextScreen(display_config_path(self._path), self._draft.text(self._path)),
            replace,
        )

    def action_save(self) -> None:
        if not self._apply():
            return
        if self._prefix:
            self.dismiss(False)  # The first form reviews and saves everything.
            return
        if not self._draft.changes():
            self._message("Nothing changed.")
            return

        def saved(result: bool | None) -> None:
            if result:
                self.dismiss(True)

        self.app.push_screen(ReviewScreen(self._draft), saved)

    def action_back(self) -> None:
        if self._prefix:
            if self._apply():
                self.dismiss(False)
            return
        # An invalid value is not in the draft, but the operator typed it.
        if self._apply() and not self._draft.changes():
            self.dismiss(False)
            return

        def discard(confirmed: bool | None) -> None:
            if confirmed:
                self.dismiss(False)

        self.app.push_screen(ConfirmScreen("Discard your changes?"), discard)


class ButtonRow(Horizontal):
    """A field that opens another screen, or that only a text editor can change."""

    def __init__(
        self,
        item: ConfigField,
        keys: Keys,
        label: str,
        state: str,
        button: str | None,
        note: str = "",
    ) -> None:
        super().__init__(classes="row")
        self.item = item
        self.keys = keys
        self._label = label
        self._state = state
        self._button = button
        if button is None:
            note += " Press Ctrl+E to edit it as text."
        self._help = f"{item.help}{note}"

    @property
    def help_text(self) -> str:
        return self._help

    def compose(self) -> ComposeResult:
        yield Static(self._label, classes="label", markup=False)
        with Horizontal(classes="control"):
            missing = self.item.secret and self._state != "set"
            yield Static(
                self._state,
                classes="state warning" if missing else "state",
                markup=False,
            )
            if self._button is not None:
                yield Button(Content(f"[ {self._button} ]"), compact=True)
        yield Static(self._help, classes="help", markup=False)


class MapScreen(Screen[None]):
    """List named entries, such as mail folders."""

    BINDINGS = [
        Binding("a", "add", "Add", key_display="A"),
        Binding("d", "delete", "Delete", key_display="D"),
        Binding("escape", "dismiss", "Back", key_display="Esc"),
    ]

    def __init__(
        self,
        draft: ConfigDraft,
        path: Path,
        item: ConfigField,
        keys: Keys,
        *,
        title: str,
    ) -> None:
        super().__init__()
        self._draft = draft
        self._path = path
        self._item = item
        entry = item.find(["*"])  # An entry of a secret map is secret too.
        assert entry is not None
        self._entry = entry
        self._keys = keys
        self._heading = title
        self._names: list[str] = []

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(self._heading, classes="location", markup=False)
        yield EntryTable(cursor_type="row", zebra_stripes=True)
        yield Static(self._item.help, classes="location", markup=False)
        yield Static("", id="message", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("Name", "Settings")

    def on_screen_resume(self) -> None:
        table = self.query_one(DataTable)
        row = table.cursor_row
        entries = get_value(parse_yaml(self._draft.text(self._path)), self._keys)
        table.clear()
        entries = entries if isinstance(entries, dict) else {}
        self._names = [str(name) for name in entries]
        for name, value in entries.items():
            table.add_row(Text(str(name)), Text(_summary(value, self._entry)))
        table.move_cursor(row=row)
        table.focus()

    @on(DataTable.RowSelected)
    def open_entry(self, event: DataTable.RowSelected) -> None:
        self._open(self._names[event.cursor_row])

    def _open(self, name: str) -> None:
        self.app.push_screen(
            FormScreen(
                self._draft,
                self._path,
                self._entry,
                title=f"{self._heading} / {name}",
                prefix=(*self._keys, name),
            )
        )

    def _change(self, name: str, value: YamlValue, *, remove: bool = False) -> bool:
        keys = (*self._keys, name)
        try:
            if remove:
                self._draft.unset_value(self._path, keys)
            else:
                self._draft.set_value(self._path, keys, value)
        except ValueError as error:
            self.query_one("#message", Static).update(
                f"Not changed: {error}. Go back and press Ctrl+E to edit it as text."
            )
            return False
        return True

    def action_add(self) -> None:
        def add(name: str | None) -> None:
            if not name:
                return
            if name in self._names:
                self._open(name)
                return
            entry = self._entry
            value: YamlValue = {}
            if entry.kind != "section":
                value = entry.choices[0] if entry.choices else ""
            if self._change(name, value):
                self._open(name)

        self.app.push_screen(AskScreen("Name of the new entry", self._item.help), add)

    def action_delete(self) -> None:
        row = self.query_one(DataTable).cursor_row
        if not self._names:
            return
        name = self._names[row]

        def delete(confirmed: bool | None) -> None:
            if confirmed and self._change(name, None, remove=True):
                self.on_screen_resume()

        self.app.push_screen(ConfirmScreen(f"Delete {name}?"), delete)


class EntryTable(DataTable[Text]):
    BINDINGS = [Binding("enter", "select_cursor", "Edit", key_display="Enter")]


def _secret_key_note(name: str) -> str:
    # Do not say where secrets are stored. The env file is only one possible place.
    return f" Secret key: {name}."


def _label(name: str) -> str:
    if not name.islower():
        return name
    if name in _ACRONYMS:
        return name.upper()
    text = name.replace("_", " ")
    return text[:1].upper() + text[1:]


def _summary(value: object, field: ConfigField | None = None) -> str:
    if value is None:
        return "not set"
    if field is not None and field.secret:
        return "set"
    if isinstance(value, dict):
        parts: list[str] = []
        for key, item in value.items():
            nested = field.find([str(key)]) if field is not None else None
            hidden = nested is not None and nested.secret and item not in (None, "")
            parts.append(f"{key}: {'set' if hidden else _short(item)}")
        return ", ".join(parts)
    if isinstance(value, list):
        return "1 item" if len(value) == 1 else f"{len(value)} items"
    return _short(value)


def _short(value: object) -> str:
    if value in (None, ""):
        return "not set"
    if isinstance(value, dict | list):
        return "..."
    text = str(value).lower() if isinstance(value, bool) else str(value)
    return text if len(text) <= 40 else f"{text[:37]}..."

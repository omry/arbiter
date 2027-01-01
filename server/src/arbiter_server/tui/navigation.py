"""Arrow keys that move between the parts of a screen."""

from __future__ import annotations

from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import ModalScreen, ScreenResultType
from textual.widget import Widget
from textual.widgets import Select

MOVE_BINDINGS = [
    # A priority key also works where an input or a list has its own use for it.
    Binding("up", "move(-1)", "Move", key_display="↑↓", priority=True),
    Binding("down", "move(1)", show=False, priority=True),
]


def menu_is_open(focused: Widget | None) -> bool:
    """Return whether a list of choices is open. It needs the arrow keys itself."""
    return focused is not None and any(
        isinstance(widget, Select) and widget.expanded
        for widget in focused.ancestors_with_self
    )


class DialogScreen(ModalScreen[ScreenResultType]):
    """Move with the arrow keys. Buttons are next to each other, so they are one line."""

    BINDINGS = [
        *MOVE_BINDINGS,
        Binding("left", "move_button(-1)", show=False),
        Binding("right", "move_button(1)", show=False),
    ]

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "move" and menu_is_open(self.focused):
            return False
        return super().check_action(action, parameters)

    def _lines(self) -> list[list[Widget]]:
        lines: list[list[Widget]] = []
        parent: object = None
        for widget in self.focus_chain:
            if isinstance(widget.parent, Select):
                continue  # The list of choices is a part of its field.
            if isinstance(widget.parent, Horizontal) and widget.parent is parent:
                lines[-1].append(widget)
            else:
                lines.append([widget])
            parent = widget.parent
        return lines

    def action_move(self, step: int) -> None:
        lines = self._lines()
        current = next(
            (index for index, line in enumerate(lines) if self.focused in line), 0
        )
        target = current + step
        if 0 <= target < len(lines):
            lines[target][0].focus()

    def action_move_button(self, step: int) -> None:
        focused = self.focused
        for line in self._lines():
            if focused is not None and focused in line:
                target = line.index(focused) + step
                if 0 <= target < len(line):
                    line[target].focus()

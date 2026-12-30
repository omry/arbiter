"""Optional text interface. Import ``app`` only when the ``tui`` extra is installed."""

from __future__ import annotations

from importlib.util import find_spec


def tui_available() -> bool:
    return find_spec("textual") is not None

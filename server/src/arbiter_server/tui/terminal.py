"""Leave the terminal clean when the interface ends."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import os
import re
from select import select
import sys
from time import monotonic

# Mouse, focus, paste and size reports. A terminal that still sends them after
# the interface ends types them into the shell.
_STOP_REPORTS = "".join(
    f"\x1b[?{mode}l" for mode in (1000, 1002, 1003, 1004, 1006, 1015, 1016, 2004, 2048)
)
# Every terminal answers this request. Reports that were on their way arrive first.
_REQUEST = "\x1b[c"
_ANSWER = re.compile(rb"\x1b\[\?[\d;]*c")
_ANSWER_SECONDS = 1.0


@contextmanager
def clean_terminal() -> Iterator[None]:
    """Discard late reports from the terminal, and restore its settings."""
    if sys.platform == "win32":
        yield
        return
    import termios

    stream, output = sys.__stdin__, sys.__stderr__
    if stream is None or output is None or not (stream.isatty() and output.isatty()):
        yield
        return
    terminal = stream.fileno()
    saved = termios.tcgetattr(terminal)
    # Textual restores the settings that it finds. Without echo, a report that
    # arrives between that moment and the end of this function stays invisible.
    quiet = termios.tcgetattr(terminal)
    quiet[3] &= ~(termios.ECHO | termios.ICANON)
    termios.tcsetattr(terminal, termios.TCSANOW, quiet)
    try:
        yield
    finally:
        try:
            output.write(_STOP_REPORTS + _REQUEST)
            output.flush()
            _read_answer(terminal)
            termios.tcsetattr(terminal, termios.TCSAFLUSH, saved)
        except (OSError, termios.error):
            pass  # The terminal is gone, for example because its window closed.


def _read_answer(terminal: int) -> None:
    received = b""
    end = monotonic() + _ANSWER_SECONDS
    while not _ANSWER.search(received):
        remaining = end - monotonic()
        if remaining <= 0 or not select([terminal], [], [], remaining)[0]:
            return
        data = os.read(terminal, 4096)
        if not data:
            return
        received += data

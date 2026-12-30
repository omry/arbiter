"""Run the interface in a real terminal device and look at what it leaves there."""

from __future__ import annotations

import os
from pathlib import Path
import re
from select import select
import signal
import subprocess
import sys
from time import monotonic

import pytest

if sys.platform == "win32":
    pytest.skip("needs a POSIX terminal", allow_module_level=True)

import fcntl
import pty
import struct
import termios

from arbiter_server import main

MOUSE_REPORT = b"\x1b[<35;10;10M"
MODE = re.compile(rb"\x1b\[\?(\d+)([hl])")


class Terminal:
    """A terminal that reports the mouse and its size, as Ghostty does."""

    def __init__(self, command: list[str]) -> None:
        self.master, self.device = pty.openpty()
        fcntl.ioctl(self.device, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        self.settings = self.current_settings()
        self.output = b""
        self.answered: set[bytes] = set()
        self.process = subprocess.Popen(
            command,
            stdin=self.device,
            stdout=self.device,
            stderr=self.device,
            env={**os.environ, "TERM": "xterm-256color"},
            start_new_session=True,
        )

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        os.close(self.master)
        os.close(self.device)

    def current_settings(self) -> list[object]:
        settings = termios.tcgetattr(self.device)
        # macOS sets this flag by itself when a program changes the settings.
        settings[3] &= ~getattr(termios, "PENDIN", 0)
        return settings

    def modes(self) -> set[bytes]:
        """Return the modes that are on."""
        on: set[bytes] = set()
        for mode, state in MODE.findall(self.output):
            (on.add if state == b"h" else on.discard)(mode)
        return on

    def _answer(self, request: bytes, answer: bytes) -> None:
        if request in self.output and request not in self.answered:
            self.answered.add(request)
            os.write(self.master, answer)

    def step(self) -> None:
        if select([self.master], [], [], 0.02)[0]:
            self.output += os.read(self.master, 65536)
        self._answer(b"\x1b[?2048$p", b"\x1b[?2048;2$y")
        # Mouse reports were on their way when the interface stopped them.
        self._answer(b"\x1b[c", MOUSE_REPORT * 3 + b"\r\x1b[?62;22c")

    def until_shown(self, text: bytes) -> None:
        end = monotonic() + 30
        while text not in self.output:
            assert monotonic() < end, self.output[-2000:]
            assert self.process.poll() is None, self.output[-2000:]
            self.step()

    def until_ended(self) -> int:
        end = monotonic() + 15
        while self.process.poll() is None:
            assert monotonic() < end, self.output[-2000:]
            self.step()
        while select([self.master], [], [], 0.1)[0]:
            self.step()
        return self.process.returncode


@pytest.mark.parametrize("how", ["keys", "SIGTERM", "SIGHUP", "SIGINT"])
def test_terminal_is_clean_after_the_interface_ends(tmp_path: Path, how: str) -> None:
    config = tmp_path / "conf"
    assert main.main(["--config-dir", str(config), "bootstrap", "--server"]) == 0
    terminal = Terminal(
        [sys.executable, "-m", "arbiter_server", "--config-dir", str(config), "tui"]
    )
    try:
        terminal.until_shown(b"No accounts yet")
        terminal.until_shown(b"\x1b[?1016h")
        assert {b"1003", b"1049", b"2048"} <= terminal.modes()
        if how == "keys":
            os.write(terminal.master, b"\x03")
            terminal.until_shown(b"again to quit")
            os.write(terminal.master, b"\x03")
            expected = 0
        else:
            number = getattr(signal, how)
            terminal.process.send_signal(number)
            expected = 128 + number
        assert terminal.until_ended() == expected
        # Only line wrap and the cursor are normally on.
        assert terminal.modes() == {b"7", b"25"}
        assert terminal.current_settings() == terminal.settings
        # The shell would read these as typed text.
        assert MOUSE_REPORT[1:] not in terminal.output
        assert not select([terminal.device], [], [], 0)[0]
    finally:
        terminal.close()

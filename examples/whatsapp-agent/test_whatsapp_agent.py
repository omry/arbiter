"""Run the script, and the functions from its documentation, with fake commands."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
from typing import Any

import pytest

if sys.platform == "win32":
    pytest.skip("the script needs a POSIX system", allow_module_level=True)

SCRIPT = Path(__file__).with_name("whatsapp-agent.sh")
PAGE = Path(__file__).parents[2] / "website/docs/plugins/whatsapp/integration.md"

ARBITER = r"""
import json, pathlib, sys, time
root = pathlib.Path(__file__).parent.parent
def log(name, value):
    with (root / "calls").open("a") as stream:
        stream.write(json.dumps([name, value]) + "\n")
command = sys.argv[1:]
if command[:2] == ["artifact", "save"]:
    url, path = command[2:]
    log("save", path)
    assert url == "https://arbiter.test/file?nonce=1"
    with open(path, "xb") as stream:
        stream.write(b"picture")
    sys.exit()
assert command[:2] == ["op", "run"] and command[3] == "--args", command
name, arguments = command[2].removeprefix("whatsapp:"), json.loads(command[4])
log(name, arguments)
result = {}
if name == "receive_updates":
    pages = root / "pages"
    if (root / "new-account").exists():
        if "offset" not in arguments:
            sys.exit("validation_error")
        (root / "new-account").unlink()
    elif pages.exists():
        result = json.loads(pages.read_text())
        pages.unlink()
    else:
        (root / "done").touch()
        time.sleep(60)
elif name == "download_media":
    if arguments["media_id"] == "lost":
        sys.exit("media_unavailable")
    result = {"artifact": {"url": "https://arbiter.test/file?nonce=1"}}
print(json.dumps({"result": result}))
"""

T3 = r"""
import os, sys
assert sys.argv[1:] == ["thread", "send", "--wait", "<thread id>", "-"], sys.argv
print("T3 got " + sys.stdin.read().strip())
sys.exit(int(os.environ.get("T3_STATUS", "0")))
"""

CODEX = r"""
import sys
arguments = sys.argv[1:]
assert arguments[:3] == ["exec", "--sandbox", "read-only"]
answer = arguments[arguments.index("-o") + 1]
chat = arguments[-2] if "resume" in arguments else None
open(answer, "w").write(f"Codex chat {chat} got {sys.stdin.read().strip()}")
print('{"type": "thread.started", "thread_id": "chat-1"}' if chat is None else "progress")
"""


def _message(kind: str, content: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {
        "id": f"id-{kind}",
        "from": "user:1",
        "timestamp": str(int(time.time()) + 60),
        "type": kind,
        kind: content,
        **more,
    }


class Agent:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.environment: dict[str, str] = {}
        self.errors = ""
        (root / "bin").mkdir()
        (root / "tmp").mkdir()
        (root / "work").mkdir()
        for name, source in (("arbiter", ARBITER), ("t3", T3), ("codex", CODEX)):
            path = root / "bin" / name
            path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
            path.chmod(0o700)

    def run(self, *messages: dict[str, Any], handle: str = "") -> list[dict[str, Any]]:
        """Pass the messages to the script. Return what it sent."""
        value = {"messages": list(messages)}
        page = {"updates": [{"entry": [{"changes": [{"value": value}]}]}]}
        (self.root / "pages").write_text(json.dumps(page), encoding="utf-8")
        (self.root / "done").unlink(missing_ok=True)
        (self.root / "calls").unlink(missing_ok=True)
        source = SCRIPT.read_text(encoding="utf-8")
        if handle:
            source, count = re.subn(
                r"^handle\(\) \{\n.*?^\}\n",
                lambda _match: handle,
                source,
                flags=re.MULTILINE | re.DOTALL,
            )
            assert count == 1
        script = self.root / "script.sh"
        script.write_text(source, encoding="utf-8")
        process = subprocess.Popen(
            ["bash", str(script)],
            cwd=self.root / "work",
            env={
                **os.environ,
                **self.environment,
                "PATH": f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                "TMPDIR": str(self.root / "tmp"),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        try:
            end = time.monotonic() + 30
            while not (self.root / "done").exists():
                assert process.poll() is None and time.monotonic() < end
                time.sleep(0.02)
        finally:
            os.killpg(process.pid, signal.SIGTERM)
            self.errors = process.communicate(timeout=10)[0]
        return [value for name, value in self.calls() if name == "send_message"]

    def calls(self) -> list[tuple[str, Any]]:
        lines = (self.root / "calls").read_text(encoding="utf-8").splitlines()
        return [(name, value) for name, value in map(json.loads, lines)]


@pytest.fixture
def agent(tmp_path: Path) -> Agent:
    for command in ("bash", "jq", "pkill"):
        if shutil.which(command) is None:
            assert not os.environ.get("CI"), f"{command} is not available"
            pytest.skip(f"{command} is not available")
    return Agent(tmp_path)


def _texts(sent: list[dict[str, Any]]) -> list[str]:
    """Return the texts without the invisible characters that the script adds."""
    return [message["message"]["text"]["body"].rstrip("\u2800") for message in sent]


def _documented(title: str) -> str:
    match = re.search(
        rf'^```bash title="{title}"\n(.*?)^```$',
        PAGE.read_text(encoding="utf-8"),
        flags=re.MULTILINE | re.DOTALL,
    )
    assert match is not None
    return match[1]


SHOW = 'handle() {\n  echo "$1"\n}\n'
IMAGE = {"id": "media-1", "mime_type": "image/jpeg", "sha256": "x", "caption": "Look"}


def test_the_example_answers_every_message_except_reactions(agent: Agent) -> None:
    sent = agent.run(
        _message("text", {"body": 'It\'s "here" $HOME `id`\n2'}),
        _message("image", IMAGE),
        _message("reaction", {"message_id": "id-1", "emoji": "👍"}),
        {"id": "id-x", "from": "user:1", "type": "unsupported", "unsupported": {}},
    )
    assert sent[0] == {
        "account": "bot",
        "participant_id": "user:1",
        "reply_to_message_id": "id-text",
        "message": {
            "type": "text",
            "text": {
                "body": 'You wrote: It\'s "here" $HOME `id`\n2' + "\u2800" * 27,
            },
        },
    }
    assert _texts(sent[1:]) == [
        "You sent a file of type image, with 7 bytes.",
        "I cannot read this message.",
    ]
    assert "reply_to_message_id" not in sent[2]
    typing = [value["message_id"] for name, value in agent.calls() if name == "typing"]
    assert typing[:2] == ["id-text", "id-image"]


def test_the_message_format(agent: Agent) -> None:
    name = "../../evil name.PDF"
    document = {"id": "media-2", "mime_type": "application/pdf", "filename": name}
    sent = agent.run(
        _message("image", IMAGE, context={"id": "id-0", "from": "user:2"}),
        _message("document", document),
        _message("audio", {"id": "lost", "mime_type": "audio/ogg", "voice": True}),
        _message("video", {"withheld": True}),
        _message("reaction", {"message_id": "id-1", "emoji": "👍"}),
        handle=SHOW,
    )
    image, pdf, audio, video, reaction = [json.loads(text) for text in _texts(sent)]
    path = image["file"].pop("path")
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", image.pop("timestamp"))
    assert image == {
        "id": "id-image",
        "from": "user:1",
        "type": "image",
        "text": "Look",
        "reply_to": "id-0",
        "file": {"mime_type": "image/jpeg", "media_id": "media-1"},
    }
    folder = Path(path).parent
    assert folder.parent == agent.root / "tmp" and Path(path).name == "file.jpeg"
    # The sender's name is only data. It does not decide where the file goes.
    assert pdf["file"]["path"] == str(folder / "file.PDF")
    assert pdf["file"]["name"] == name
    assert audio["file"] == {
        "mime_type": "audio/ogg",
        "voice": True,
        "media_id": "lost",
    }
    assert "file" not in video
    assert (reaction["text"], reaction["reply_to"]) == ("👍", "id-1")
    assert not folder.exists()


def test_files_of_the_operator_stay(agent: Agent) -> None:
    keep = agent.root / "work/files/keep"
    keep.parent.mkdir()
    keep.touch()
    agent.run(_message("image", IMAGE))
    assert keep.exists()


def test_failures_and_long_answers(agent: Agent) -> None:
    text = _message("text", {"body": "hi"})
    assert _texts(agent.run(text, handle="handle() {\n  return 1\n}\n")) == [
        "Something went wrong with this message."
    ]
    assert agent.run(text, handle="handle() {\n  :\n}\n") == []
    # This is more than one argument of a command can hold on Linux.
    long = "handle() {\n  printf 'é%.0s' $(seq 150000)\n}\n"
    assert _texts(agent.run(text, handle=long)) == ["é" * 4096]
    agent.environment["LC_ALL"] = "C"
    assert _texts(agent.run(text, handle=long)) == ["é" * 4096]


def test_answers_end_with_invisible_characters(agent: Agent) -> None:
    def body(length: int) -> str:
        handle = f"handle() {{\n  printf 'א%.0s' $(seq {length})\n}}\n"
        (sent,) = agent.run(_message("text", {"body": "hi"}), handle=handle)
        return sent["message"]["text"]["body"]

    assert body(470) == "א" * 470 + "\u2800" * 114
    # The answer itself is more important than the invisible characters.
    assert body(4090) == "א" * 4090 + "\u2800" * 6
    assert body(4096) == "א" * 4096


def test_a_new_account_skips_older_messages(agent: Agent) -> None:
    (agent.root / "new-account").touch()
    old = _message("text", {"body": "old"}, timestamp="1000")
    assert _texts(agent.run(old, _message("text", {"body": "new"}))) == [
        "You wrote: new"
    ]


def test_documented_t3_code_function(agent: Agent) -> None:
    handle = _documented("handle for T3 Code")
    text = _message("text", {"body": "hi"})
    (answer,) = _texts(agent.run(text, handle=handle))
    assert answer.startswith("T3 got New WhatsApp message.") and '"text":"hi"' in answer
    agent.environment["T3_STATUS"] = "2"
    assert _texts(agent.run(text, handle=handle)) == [
        "I need your answer or approval in T3 Code."
    ]
    agent.environment["T3_STATUS"] = "1"
    assert _texts(agent.run(text, handle=handle)) == [
        "Something went wrong with this message."
    ]


def test_documented_codex_function_continues_one_chat(agent: Agent) -> None:
    handle = _documented("handle for Codex")
    text = _message("text", {"body": "hi"})
    first, second = _texts(agent.run(text, text, handle=handle))
    assert first.startswith("Codex chat None got New WhatsApp message.")
    assert second.startswith("Codex chat chat-1 got New WhatsApp message.")

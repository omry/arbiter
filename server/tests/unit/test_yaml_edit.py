from __future__ import annotations

import pytest

from arbiter_server.yaml_edit import (
    YamlEditError,
    YamlValue,
    parse_yaml,
    set_yaml_value,
    unset_yaml_value,
)

ACCOUNT = """# @package arbiter.account.smtp.bot
defaults:
  - schema@_here_
  - _self_

# SMTP   endpoint.
host:   ${oc.env:SMTP_HOST}
port: 587   # submission
from_name: 'Bot'
guidance:
aliases: []
limits:
    max_messages: 30
    # keep this comment

patterns:
  - "*.example.com"
  - example.org
tls: starttls
"""


@pytest.mark.parametrize(
    ("keys", "value", "old", "new"),
    [
        (["port"], 465, "port: 587   #", "port: 465   #"),
        (["from_name"], "Ann: ops", "'Bot'", '"Ann: ops"'),
        (["from_name"], "yes", "'Bot'", '"yes"'),
        (["from_name"], "line\nnext", "'Bot'", '"line\\nnext"'),
        (["host"], "${oc.env:H,x}", "${oc.env:SMTP_HOST}", "${oc.env:H,x}"),
        (["guidance"], "Be brief", "guidance:\n", "guidance: Be brief\n"),
        (["aliases"], ["a@b.c", "x, y"], "[]", '[a@b.c, "x, y"]'),
        (["limits", "max_messages"], None, "messages: 30", "messages: null"),
        (["folders", "a.b"], {}, "starttls\n", "starttls\nfolders:\n  a.b: {}\n"),
        (
            ["patterns"],
            ["one.example", "two.example"],
            '- "*.example.com"\n  - example.org',
            "- one.example\n  - two.example",
        ),
        (
            ["patterns"],
            [],
            'patterns:\n  - "*.example.com"\n  - example.org\n',
            "patterns: []\n",
        ),
        (
            ["limits", "max_recipients"],
            10,
            "    max_messages: 30\n",
            "    max_messages: 30\n    max_recipients: 10\n",
        ),
        (
            ["sent_copy", "folder"],
            "Sent",
            "tls: starttls\n",
            "tls: starttls\nsent_copy:\n  folder: Sent\n",
        ),
        (["verify_peer"], False, "starttls\n", "starttls\nverify_peer: false\n"),
        (
            ["guidance", "text"],
            "x",
            "guidance:\n",
            "guidance:\n  text: x\n",
        ),
    ],
)
def test_set_changes_only_the_requested_text(
    keys: list[str], value: YamlValue, old: str, new: str
) -> None:
    assert ACCOUNT.count(old) == 1
    assert set_yaml_value(ACCOUNT, keys, value) == ACCOUNT.replace(old, new)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "a:\n  b: 1\n"),
        ("# note", "# note\na:\n  b: 1\n"),
        ("c: 2", "c: 2\na:\n  b: 1\n"),
        ("a: {}\nc: 2\n", "a:\n  b: 1\nc: 2\n"),
        ("a: null\nc: 2\n", "a:\n  b: 1\nc: 2\n"),
        ("a: {b: 3, c: 2} # x\n", "a: {b: 1, c: 2} # x\n"),
        ("a:\n  c: |\n    text\nd: 1\n", "a:\n  c: |\n    text\n  b: 1\nd: 1\n"),
    ],
)
def test_set_handles_other_layouts(text: str, expected: str) -> None:
    assert set_yaml_value(text, ["a", "b"], 1) == expected


@pytest.mark.parametrize(
    ("text", "keys", "value"),
    [
        ("a: &x 1\nb: *x\n", ["b"], 2),
        ("a: &x 1\nb: *x\n", ["a"], 2),
        ("a: {c: 2}\n", ["a", "b"], 1),
        ("a: 1\n", ["a", "b"], 1),
        ("a: {b: 1}\n", ["a"], 1),
        ("a:\n  - 1 # why\n  - 2\n", ["a"], [3]),
        ("a: [\n", ["a"], 1),
        ("- a\n", ["a"], 1),
    ],
)
def test_set_refuses_a_layout_that_it_cannot_edit_exactly(
    text: str, keys: list[str], value: YamlValue
) -> None:
    with pytest.raises(YamlEditError):
        set_yaml_value(text, keys, value)


@pytest.mark.parametrize(
    ("keys", "removed"),
    [
        (["port"], "port: 587   # submission\n"),
        (["patterns"], 'patterns:\n  - "*.example.com"\n  - example.org\n'),
        (["limits", "max_messages"], "limits:\n    max_messages: 30\n"),
        (["missing"], ""),
        (["limits", "missing"], ""),
    ],
)
def test_unset_removes_only_the_requested_text(keys: list[str], removed: str) -> None:
    assert unset_yaml_value(ACCOUNT, keys) == ACCOUNT.replace(removed, "", 1)


def test_invalid_yaml_error_does_not_show_the_file() -> None:
    with pytest.raises(YamlEditError) as error:
        parse_yaml("password: hunter2: [\n")
    assert "hunter2" not in str(error.value)

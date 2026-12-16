from __future__ import annotations

import imaplib
from unittest.mock import Mock

import pytest

from arbiter_imap.annotations import (
    AnnotationSupport,
    OriginError,
    Origins,
    annotation_support,
)

ORIGIN = Origins("archive")
WRITABLE = AnnotationSupport("writable", 1024)


def test_metadata_is_not_message_annotation_support() -> None:
    server = Mock(capabilities=("METADATA",))
    assert annotation_support(server).access == "unsupported"
    server.response.assert_not_called()


def test_origins_verify_each_uid_and_parse_literals() -> None:
    server = Mock(spec=imaplib.IMAP4)
    value = rb'"R\u00e9sum\u00e9"'
    rows = [
        (
            b"1 (ANNOTATION (/vendor/arbiter/archive-origin (value.priv {%d}"
            % len(value),
            value,
        ),
        b")) UID 52)",
        b"2 (UID 51 ANNOTATION (/vendor/arbiter/archive-origin (value.priv NIL)))",
    ]
    server.uid.side_effect = [("OK", []), ("OK", rows), ("OK", []), ("OK", rows)]
    assert ORIGIN.write(server, WRITABLE, ["51", "52"], "Résumé") == {"52"}
    assert ORIGIN.write(server, WRITABLE, ["51", "52"], None) == {"51"}
    assert server.uid.call_args_list[0].args == (
        "STORE",
        "51,52",
        "ANNOTATION",
        r'(/vendor/arbiter/archive-origin (value.priv "\"R\\u00e9sum\\u00e9\""))',
    )
    assert server.uid.call_args_list[2].args[-1].endswith("(value.priv NIL))")


@pytest.mark.parametrize(
    "access", [AnnotationSupport("read-only"), AnnotationSupport("writable", 3)]
)
def test_no_store_when_origin_cannot_be_written(access) -> None:
    server = Mock()
    with pytest.raises(OriginError):
        ORIGIN.write(server, access, ["1"], "Work")
    server.uid.assert_not_called()


@pytest.mark.parametrize(
    "row",
    [
        None,
        b"1 (UID 2 ANNOTATION (/vendor/arbiter/archive-origin (value.priv NIL)))",
        b"1 (UID 1 ANNOTATION (/vendor/arbiter/trash-origin (value.priv NIL)))",
        b"1 (UID 1 ANNOTATION (/vendor/arbiter/archive-origin (value.shared NIL)))",
        b"1 (UID 1 ANNOTATION (/vendor/arbiter/archive-origin (value.priv NIL value.priv NIL)))",
        b'1 (UID 1 ANNOTATION (/vendor/arbiter/archive-origin (value.priv "invalid")))',
    ],
)
def test_unverified_is_not_absent(row) -> None:
    server = Mock()
    server.uid.return_value = "OK", [row]
    with pytest.raises(OriginError):
        ORIGIN.read(server, ["1"])


@pytest.mark.parametrize("command", ["FETCH", "STORE"])
def test_rejected_annotation_is_unverified(command) -> None:
    server = Mock()
    server.uid.return_value = "NO", [b"private upstream message"]
    with pytest.raises(OriginError):
        if command == "FETCH":
            ORIGIN.read(server, ["1"])
        else:
            ORIGIN.write(server, WRITABLE, ["1"], "Work")
    assert server.uid.call_count == 1

"""Private, per-message restore origins (RFC 5257)."""

from __future__ import annotations

from dataclasses import dataclass
import imaplib
import json
import re
from typing import Literal

from .fetch import fetch_attributes_by_uid
from .transport import metadata_literal_guard
from .wire import quote_imap_string


@dataclass(frozen=True)
class AnnotationSupport:
    access: Literal["unsupported", "unverified", "read-only", "writable"]
    limit: int = 0

    def describe(self) -> str:
        if self.access == "writable":
            return (
                f"Private message annotations advertised writable ({self.limit} bytes). "
                "Persistence requires a verified write."
            )
        return f"Private message annotations: {self.access}."


def annotation_support(server: imaplib.IMAP4) -> AnnotationSupport:
    """Consume ANNOTATIONS once after SELECT or EXAMINE, never infer it from METADATA."""
    if "ANNOTATE-EXPERIMENT-1" not in server.capabilities:
        return AnnotationSupport("unsupported")
    _, codes = server.response("ANNOTATIONS")
    if len(codes) != 1 or not isinstance(codes[0], bytes):
        return AnnotationSupport("unverified")
    code = codes[0].upper()
    if code == b"NONE" or re.fullmatch(rb"(READ-ONLY|[1-9][0-9]{0,9}) NOPRIVATE", code):
        return AnnotationSupport("unsupported")
    if code == b"READ-ONLY":
        return AnnotationSupport("read-only")
    if re.fullmatch(rb"[1-9][0-9]{0,9}", code) and int(code) <= 4294967295:
        return AnnotationSupport("writable", int(code))
    return AnnotationSupport("unverified")


class OriginError(ValueError):
    """Missing evidence must never be interpreted as an absent origin."""


def _decode(value: bytes) -> str:
    # A JSON string keeps arbitrary Unicode mailbox names in an ASCII IMAP
    # quoted string. Never pass a raw annotation through as a command argument.
    try:
        name = json.loads(value.decode("ascii"))
        if not isinstance(name, str) or not name:
            raise OriginError
        name.encode("utf-8")  # reject unpaired surrogates
    except (ValueError, RecursionError):
        raise OriginError from None
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise OriginError
    return name


@dataclass(frozen=True)
class Origins:
    kind: Literal["archive", "trash"]

    @property
    def entry(self) -> str:
        return f"/vendor/arbiter/{self.kind}-origin"

    def read(self, server: imaplib.IMAP4, uids: list[str]) -> dict[str, str | None]:
        with metadata_literal_guard(server):
            status, data = server.uid(
                "FETCH", ",".join(uids), f"(UID ANNOTATION ({self.entry} value.priv))"
            )
        if status != "OK":
            raise OriginError
        try:
            rows = fetch_attributes_by_uid(data, uids, required_attribute=b"ANNOTATION")
        except ValueError:
            raise OriginError from None
        origins: dict[str, str | None] = {}
        for uid, row in rows.items():
            # Only an explicit NIL for this exact entry confirms absence.
            pair = row[b"ANNOTATION"]
            if (
                not isinstance(pair, list)
                or len(pair) != 2
                or pair[0] != self.entry.encode()
            ):
                raise OriginError
            attr = pair[1]
            if not isinstance(attr, list) or len(attr) != 2 or attr[0] != b"value.priv":
                raise OriginError
            value = attr[1]
            if isinstance(value, list):
                raise OriginError
            origins[uid] = None if value is None else _decode(value)
        return origins

    def write(
        self,
        server: imaplib.IMAP4,
        support: AnnotationSupport,
        uids: list[str],
        folder: str | None,
    ) -> set[str]:
        """Return only UIDs whose new value (or removal) was read back."""
        if support.access != "writable":
            raise OriginError
        value = "NIL"
        if folder is not None:
            encoded = json.dumps(folder, ensure_ascii=True)
            if len(encoded) > support.limit or _decode(encoded.encode()) != folder:
                raise OriginError
            value = quote_imap_string(encoded, argument="origin")
        status, _ = server.uid(
            "STORE",
            ",".join(uids),
            "ANNOTATION",
            f"({self.entry} (value.priv {value}))",
        )
        if status != "OK":
            raise OriginError
        return {uid for uid, name in self.read(server, uids).items() if name == folder}

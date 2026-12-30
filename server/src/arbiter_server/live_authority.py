"""Live enrollment state in the authority database: contact, revision and grants."""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from . import authority as a
from .credentials import Identity, Role, parse_certificate, verify_certificate
from .enrollment_receipt import MAX_RESULT, result_fields
from .generations import ACTIVE, _control, _database
from .prepared import PREPARED_TAG

INACTIVITY = 180 * 86400
PAGE_ROWS = 32
_PREVIOUS = [
    "enrollment_id",
    "prepared",
    "denied",
    "inactive_after",
    "selector",
    "revision",
]


def create_tables(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE enrollments (enrollment_id TEXT PRIMARY KEY, "
        "prepared BLOB NOT NULL "
        f"CHECK(typeof(prepared)='blob' AND length(prepared)<={MAX_RESULT}), "
        "denied INTEGER NOT NULL CHECK(denied IN (0,1)), "
        "inactive_after INTEGER NOT NULL CHECK(typeof(inactive_after)='integer'), "
        "selector TEXT NOT NULL UNIQUE, revision TEXT NOT NULL, "
        "server_id TEXT NOT NULL, access_sha256 TEXT NOT NULL "
        "CHECK(length(access_sha256)=64 AND access_sha256 NOT GLOB '*[^0-9a-f]*'), "
        "last_contact INTEGER NOT NULL "
        "CHECK(typeof(last_contact)='integer' AND last_contact>=0), "
        "live_revision INTEGER NOT NULL "
        "CHECK(typeof(live_revision)='integer' AND live_revision>0))"
    )
    db.execute(
        "CREATE TABLE enrollment_grants (enrollment_id TEXT NOT NULL "
        "REFERENCES enrollments(enrollment_id), plugin TEXT NOT NULL, "
        "account TEXT NOT NULL, PRIMARY KEY(enrollment_id, plugin, account))"
    )


def _approved_grants(raw: bytes) -> list[tuple[str, str]]:
    try:
        grants = json.loads(raw)
    except RecursionError as exc:
        raise ValueError("invalid approved grants") from exc
    if not isinstance(grants, list) or not all(
        isinstance(pair, list)
        and len(pair) == 2
        and all(isinstance(name, str) and "/" not in name for name in pair)
        for pair in grants
    ):
        raise ValueError("invalid approved grants")
    return [(plugin, account) for plugin, account in grants]


def insert(
    db: sqlite3.Connection,
    raw: bytes,
    selector: str,
    revision: str,
    last_contact: int,
    *,
    denied: int = 0,
) -> tuple[list[str], list[bytes]]:
    """Add one enrollment. Its live fields come only from the prepared result.

    The caller has verified the access certificate in that result.
    """
    ids, fields = result_fields(raw)
    offset = len(PREPARED_TAG) + 144
    if (raw[offset : offset + 22], raw[offset + 54 : offset + 86]) != (
        selector.encode(),
        revision.encode(),
    ):
        raise ValueError("enrollment differs from its prepared result")
    db.execute(
        "INSERT INTO enrollments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
        (
            ids[3],
            raw,
            denied,
            last_contact + INACTIVITY,
            selector,
            revision,
            ids[0],
            hashlib.sha256(fields[4]).hexdigest(),
            last_contact,
        ),
    )
    db.executemany(
        "INSERT INTO enrollment_grants VALUES (?, ?, ?)",
        [(ids[3], *grant) for grant in _approved_grants(fields[8])],
    )
    return ids, fields


def _migrate(db: sqlite3.Connection, record: a.AuthorityRecord) -> None:
    columns = [row[1] for row in db.execute("PRAGMA table_info(enrollments)")]
    if columns:
        if columns != _PREVIOUS:
            raise ValueError("unexpected enrollment columns")
        db.execute("ALTER TABLE enrollments RENAME TO previous_enrollments")
    create_tables(db)
    count = 0
    if columns:
        issuer = db.execute(
            "SELECT certificate_der FROM credentials WHERE role=?",
            (Role.SERVER_AUTHORITY.value,),
        ).fetchone()[0]
        for enrollment, raw, denied, inactive_after, selector, revision in db.execute(
            "SELECT enrollment_id, substr(prepared,1,?), denied, inactive_after, "
            "selector, revision FROM previous_enrollments",
            (MAX_RESULT + 1,),
        ):
            if (type(raw), type(inactive_after), type(selector), type(revision)) != (
                bytes,
                int,
                str,
                str,
            ):
                raise ValueError("invalid enrollment row")
            ids, fields = insert(
                db,
                raw,
                selector,
                revision,
                inactive_after - INACTIVITY,
                denied=denied,
            )
            binding = db.execute(
                "SELECT enrollment_id FROM agent_enrollments WHERE agent_id=?",
                (ids[2],),
            ).fetchone()
            # The client may have been away until its certificate expired. So check
            # the certificate at its own start and not at the current time.
            verify_certificate(
                fields[4],
                Identity(Role.ACCESS, ids[2], record.server_id, enrollment),
                issuer_der=issuer,
                issuer_id=record.server_id,
                now=parse_certificate(fields[4]).not_valid_before_utc,
            )
            if (ids[0], ids[3], fields[0], binding) != (
                record.server_id,
                enrollment,
                issuer,
                (enrollment,),
            ):
                raise ValueError("enrollment identity mismatch")
            count += 1
        db.execute("DROP TABLE previous_enrollments")
    if db.execute("SELECT COUNT(*) FROM agent_enrollments").fetchone() != (count,):
        raise ValueError("agent binding without an enrollment")


def upgrade(path: Path, record: a.AuthorityRecord) -> None:
    """Step 4 to 5, after the 3 to 4 step and under the same instance owner."""
    with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as db:
        if db.execute("PRAGMA user_version").fetchone() != (4,):
            return
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        try:
            _migrate(db, record)
            db.execute(f"PRAGMA user_version={a.SCHEMA_VERSION}")
            db.commit()
        except BaseException as exc:
            db.rollback()
            if isinstance(exc, (sqlite3.Error, ValueError)):
                raise a.AuthorityError(
                    f"authority upgrade failed; preserve state: {exc}"
                ) from exc
            raise


def list_enrolled(root: Path, arguments: dict[str, object]) -> dict[str, object]:
    """One page by enrollment ID. The cursor names the enrollment to resume and
    the last grant already sent for it, or two empty strings for none."""
    from .local_control import MAX_MESSAGE

    cursor = arguments.get("cursor", ["", "", ""])
    if (
        set(arguments) - {"cursor"}
        or not isinstance(cursor, list)
        or len(cursor) != 3
        or not all(isinstance(value, str) for value in cursor)
    ):
        raise a.AuthorityError("invalid enrolled list arguments")
    active = _control(root / ACTIVE)
    if active is None:
        raise a.AuthorityError("initialize server authority before listing enrollments")
    room = MAX_MESSAGE - 1024
    page: list[dict[str, object]] = []

    def reply(resume: list[str] | None) -> dict[str, object]:
        return {"initialized": True, "enrollments": page, "next_cursor": resume}

    with a._reader(_database(root, active["active"])) as db:
        db.execute("BEGIN")
        rows = db.execute(
            "SELECT enrollment_id, agent_id, selector, denied, "
            "strftime('%Y-%m-%dT%H:%M:%SZ', inactive_after, 'unixepoch'), "
            "strftime('%Y-%m-%dT%H:%M:%SZ', last_contact, 'unixepoch'), prepared "
            "FROM enrollments LEFT JOIN agent_enrollments USING (enrollment_id) "
            "WHERE enrollment_id>=? ORDER BY enrollment_id LIMIT ?",
            (cursor[0], PAGE_ROWS + 1),
        )
        for enrollment, agent, selector, denied, cutoff, contact, raw in rows:
            certificate = parse_certificate(result_fields(raw)[1][4])
            grants: list[str] = []
            row = {
                "enrollment_id": enrollment,
                "agent_id": agent,
                "selector": selector,
                "denied": bool(denied),
                "inactive_after": cutoff,
                "last_contact": contact,
                "access_certificate_expires": certificate.not_valid_after_utc.strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "grants": grants,
            }
            room -= len(json.dumps(row))
            if page and (room < 0 or len(page) == PAGE_ROWS):
                return reply([enrollment, "", ""])
            page.append(row)
            sent = cursor[1:] if enrollment == cursor[0] else ["", ""]
            for plugin, account in db.execute(
                "SELECT plugin, account FROM enrollment_grants WHERE enrollment_id=? "
                "AND (plugin, account)>(?, ?) ORDER BY plugin, account",
                (enrollment, *sent),
            ):
                # The last grant of a page appears again in its cursor.
                size = len(json.dumps([plugin, account]))
                if room < 2 * size and (grants or len(page) > 1):
                    return reply([enrollment, *sent])
                room -= size
                grants.append(f"{plugin}/{account}")
                sent = [plugin, account]
    return reply(None)

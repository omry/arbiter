"""Live enrollment state in the authority database, and who may change or use it."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from . import authority as a
from .cli_errors import print_cli_error
from .credentials import Role, parse_certificate, verify_access_certificate
from .enrollment_receipt import MAX_RESULT, result_fields
from .generations import ACTIVE, _control, _database
from .prepared import PREPARED_TAG

if TYPE_CHECKING:
    from .pairing_carrier import PairingProtocol

INACTIVITY = 180 * 86400
PAGE_ROWS = 32
# The complete time of a denial: its wait for running work and its commit.
DENIAL_SECONDS = 5.0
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
            client = verify_access_certificate(
                fields[4],
                record.server_id,
                issuer,
                now=parse_certificate(fields[4]).not_valid_before_utc,
            )
            if (ids[0], ids[3], fields[0], binding) != (
                record.server_id,
                enrollment,
                issuer,
                (enrollment,),
            ) or (client.agent_id, client.enrollment_id) != (ids[2], enrollment):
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
            try:
                end = parse_certificate(result_fields(raw)[1][4]).not_valid_after_utc
                expires = end.strftime("%Y-%m-%dT%H:%M:%SZ")
            except (TypeError, ValueError):
                expires = None
            grants: list[str] = []
            row = {
                "enrollment_id": enrollment,
                "agent_id": agent,
                "selector": selector,
                "denied": bool(denied),
                "inactive_after": cutoff,
                "last_contact": contact,
                "access_certificate_expires": expires,
                "grants": grants,
            }
            if agent is None or expires is None:
                # Show it, so that the owner can still deny it by its ID.
                row["damaged"] = True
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


@contextmanager
def _reporting_busy(message: str) -> Iterator[None]:
    try:
        yield
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_BUSY:
            raise a.AuthorityBusy(message) from exc
        raise


class Token:
    """Permission to send to one enrollment, until its connection has ended."""

    def __init__(
        self, owner: Coordinator, enrollment: str, carrier: PairingProtocol
    ) -> None:
        self._owner, self._carrier = owner, carrier
        self.enrollment = enrollment
        self._revoked = False

    def check(self) -> None:
        """Call directly before a write, with no await in between."""
        if self._revoked or self._owner.barrier == self.enrollment:
            raise ValueError("Access is no longer permitted")

    def revoke(self) -> None:
        self._revoked = True
        self._carrier.abort()  # Drops what the transport has not sent yet.

    def end(self) -> None:
        self._owner.tokens.discard(self)


class Coordinator:
    """Order the writers of one running authority against live permissions.

    Any thread can reserve the one writer; it never waits. Tokens, the barrier
    and the epochs belong to the event loop. A worker only reads an epoch, before
    it reads the database.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._writing = self._denial_waits = False
        # For each enrollment, how often this process took access away from it.
        self._epochs: dict[str, int] = {}
        self.barrier: str | None = None
        self.tokens: set[Token] = set()

    def _reserve(self, *, denial: bool = False) -> bool:
        with self._lock:
            if self._writing or (self._denial_waits and not denial):
                return False
            self._writing = True
            return True

    @contextmanager
    def writer(self) -> Iterator[None]:
        """Reserve the authority database for one change, or fail at once."""
        if not self._reserve():
            raise a.AuthorityBusy("authority state is busy; try again later")
        try:
            with _reporting_busy("authority state is busy; try again later"):
                yield
        finally:
            self._writing = False

    @property
    def denial_waits(self) -> bool:
        return self._denial_waits

    @contextmanager
    def denial_place(self) -> Iterator[None]:
        """The one waiting place. While it is taken, no other work can start."""
        with self._lock:
            if self._denial_waits:
                raise a.AuthorityBusy("another denial is waiting; try again later")
            self._denial_waits = True
        try:
            yield
        finally:
            self._denial_waits = False

    def epoch(self, enrollment: str) -> int:
        return self._epochs.get(enrollment, 0)

    def reserve_denial(self) -> bool:
        return self._reserve(denial=True)

    async def deny(
        self, root: Path, enrollment: str, deadline: float
    ) -> dict[str, object]:
        """Run once, after ``reserve_denial``, and to its end."""
        self.barrier = enrollment
        try:
            result = await asyncio.to_thread(_deny, root, enrollment, deadline)
            self._epochs[enrollment] = self.epoch(enrollment) + 1
            for token in tuple(self.tokens):
                if token.enrollment == enrollment:
                    token.revoke()
            return result
        finally:
            self.barrier = None
            self._writing = False

    def admit(self, enrollment: str, epoch: int, carrier: PairingProtocol) -> None:
        """Turn a snapshot, read after ``epoch``, into permission to send."""
        if (
            carrier.closed
            or epoch != self.epoch(enrollment)
            or enrollment == self.barrier
        ):
            raise a.AuthorityBusy("enrollment changed; try again")
        carrier.token = Token(self, enrollment, carrier)
        self.tokens.add(carrier.token)


_coordinators: WeakValueDictionary[Path, Coordinator] = WeakValueDictionary()
_coordinators_lock = threading.Lock()


def coordinator(root: Path) -> Coordinator:
    """The one coordinator of this authority directory in this process."""
    root = root.expanduser().absolute()
    root = root.parent.resolve() / root.name
    with _coordinators_lock:
        found = _coordinators.get(root)
        if found is None:
            found = _coordinators[root] = Coordinator()
        return found


def _deny(root: Path, enrollment: str, deadline: float) -> dict[str, object]:
    unchanged = "authority state is busy; access was not changed"

    def wait(db: sqlite3.Connection) -> None:
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise a.AuthorityBusy(unchanged)
        db.execute(f"PRAGMA busy_timeout={remaining}")

    active = _control(root / ACTIVE)
    if a._running_record(root) is None or active is None:
        raise a.AuthorityError("initialize server authority before denying a client")
    path = _database(root, active["active"])
    # Closing the connection rolls back whatever did not commit.
    with (
        _reporting_busy(unchanged),
        closing(
            sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, isolation_level=None)
        ) as db,
    ):
        db.execute("PRAGMA synchronous=FULL")
        wait(db)
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT selector, agent_id FROM enrollments "
            "LEFT JOIN agent_enrollments USING (enrollment_id) WHERE enrollment_id=?",
            (enrollment,),
        ).fetchone()
        if row is None:
            raise a.AuthorityError(
                "no client has this enrollment ID; see enrollment list --enrolled"
            )
        changed = db.execute(
            "UPDATE enrollments SET denied=1, live_revision=live_revision+1 "
            "WHERE enrollment_id=? AND denied=0",
            (enrollment,),
        ).rowcount
        wait(db)
        db.commit()
    return {
        "initialized": True,
        "enrollment_id": enrollment,
        "selector": row[0],
        "agent_id": row[1],
        "denied": True,
        "changed": bool(changed),
    }


def deny_cli(state_dir: Path, enrollment: str, *, notice: str, as_json: bool) -> int:
    from .local_control import enrollment_request

    try:
        result = enrollment_request(state_dir, "deny", {"enrollment_id": enrollment})
    except (FileNotFoundError, ConnectionRefusedError):
        print_cli_error(
            "The server is not running, so access was not changed. Start it and "
            "try again.",
            area="enrollment",
        )
        return 1
    except TimeoutError:
        print_cli_error(
            "The server did not answer in time, so the result is unknown. Check it "
            "with enrollment list --enrolled. A repeated denial does no harm.",
            area="enrollment",
        )
        return 1
    except (OSError, ValueError) as exc:
        print_cli_error(str(exc), area="enrollment")
        return 1
    result["notice"] = notice
    print(json.dumps(result, sort_keys=True, indent=None if as_json else 2))
    return 0

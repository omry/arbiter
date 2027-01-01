"""Live enrollment state in the authority database, and who may change or use it."""

from __future__ import annotations

import asyncio
from collections.abc import Container, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from . import authority as a
from .cli_errors import print_cli_error
from .credentials import (
    AccessCandidate,
    Role,
    is_accepted,
    parse_certificate,
    verify_access_certificate,
)
from .enrollment_receipt import MAX_RESULT, result_fields
from .generations import ACTIVE, _control, _database
from .errors import OperationError, log_unexpected
from .prepared import PREPARED_TAG

if TYPE_CHECKING:
    from .pairing_carrier import PairingProtocol

_UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
INACTIVITY = 180 * 86400
PAGE_ROWS = 32
# Stored contact times of one enrollment are more than this far apart.
CONTACT_INTERVAL = 3600
# The complete time of a denial or a grant removal: its wait for running work and
# its commit.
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
        code = getattr(exc, "sqlite_errorcode", 0)
        # The second one meets a reader while another connection rolls back.
        if (
            code & 0xFF == sqlite3.SQLITE_BUSY
            or code == sqlite3.SQLITE_READONLY_ROLLBACK
        ):
            raise a.AuthorityBusy(message) from exc
        raise


Grant = tuple[str, str]


class Token:
    """Permission to send to one enrollment, until its connection has ended.

    ``available`` are the grants of its snapshot. The token depends on those that
    the request really uses, in ``grants``. It never gains a grant later.
    """

    def __init__(
        self,
        owner: Coordinator,
        enrollment: str,
        carrier: PairingProtocol,
        available: Iterable[Grant] = (),
    ) -> None:
        self._owner, self._carrier = owner, carrier
        self.enrollment = enrollment
        self.available = set(available)
        self.grants: set[Grant] = set()
        self.revoked = self.ended = self.waited = False
        # A worker of this request runs. It can end after the connection.
        self.working = False

    def check(self) -> None:
        """Call directly before a write, with no await in between."""
        if self.revoked:
            raise NotPermitted("Access is no longer permitted")
        # A carrier is closed a moment before its connection reports its end.
        if self.ended or self._carrier.closed:
            raise ValueError("The connection has ended")
        enrollment, grant = self._owner.barrier or (None, None)
        if enrollment == self.enrollment and (grant is None or grant in self.grants):
            self.waited = True  # For the log: the change can still roll back.
            raise a.AuthorityBusy("Access is being changed; try again later")

    def visible(self, configured: Container[Grant]) -> set[Grant]:
        """A stored grant means nothing while its account is not configured."""
        return {grant for grant in self.available if grant in configured}

    async def bind(
        self, plugin: str, account: object, configured: Container[Grant]
    ) -> set[Grant]:
        """Depend on all that one call can use, or nothing if it is not allowed.

        That is the exact account, and the account of the same name in every
        other plugin, because the call can reach its runtime.
        """
        used = {grant for grant in self.visible(configured) if grant[1] == account}
        if not any(name == plugin for name, _ in used):
            return set()
        self.grants |= used
        await self.enter()
        return used

    async def discover(
        self, configured: Container[Grant], plugin: str | None = None
    ) -> set[Grant]:
        """Depend on all that a reply can show, for one plugin or for all."""
        shown = self.visible(configured)
        if plugin is not None:
            names = {account for name, account in shown if name == plugin}
            shown = {grant for grant in shown if grant[1] in names}
        self.grants |= shown
        await self.enter()
        return shown

    async def enter(self) -> None:
        """The last check before a plugin. It orders the call against a removal."""
        try:
            self.check()
        except ValueError as exc:
            raise OperationError(
                "resource_exhausted", str(exc), transient="yes", replay="safe"
            ) from None

    def lose(self, grant: Grant | None) -> None:
        """Apply a committed denial, or the removal of one grant."""
        if grant is None or grant in self.grants:
            self.revoked = True
            self._carrier.abort()  # Drops what the transport has not sent yet.
        else:
            self.available.discard(grant)

    def end(self) -> None:
        """The connection has ended. Nothing may start or go out any more."""
        self.ended = True
        self._retire()

    def worker_ended(self) -> None:
        """Any thread can call this."""
        self.working = False
        self._retire()

    def _retire(self) -> None:
        # Each end sets its own field first, so the last one sees the other.
        with self._owner._lock:
            if self.ended and not self.working:
                self._owner.tokens.discard(self)


@dataclass(frozen=True)
class Caller:
    """Who sent a private request, as proved by the inner TLS and live state."""

    server_id: str
    agent_id: str
    enrollment_id: str
    certificate_sha256: str
    token: Token


class Coordinator:
    """Order the writers of one running authority against live permissions.

    Any thread can reserve the one writer; it never waits. Tokens, the barrier
    and the epochs belong to the event loop. A worker only reads an epoch, before
    it reads the database, and takes out its own token when it ends last.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._writing = self._denial_waits = False
        # For each enrollment, how often this process took access away from it.
        self._epochs: dict[str, int] = {}
        # The enrollment, and the grant if not all of its access is taken away.
        self.barrier: tuple[str, Grant | None] | None = None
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

    async def take_away(
        self, root: Path, enrollment: str, grant: Grant | None, deadline: float
    ) -> dict[str, object]:
        """Deny, or remove one grant. Run once, after ``reserve_denial``."""
        self.barrier = (enrollment, grant)
        try:
            result = await asyncio.to_thread(
                _take_away, root, enrollment, grant, deadline
            )
            if result["changed"]:
                self._epochs[enrollment] = self.epoch(enrollment) + 1
            with self._lock:  # A worker can take out its token.
                tokens = tuple(self.tokens)
            for token in tokens:
                if token.enrollment == enrollment:
                    token.lose(grant)
            return result
        finally:
            self.barrier = None
            self._writing = False

    def admit(
        self,
        enrollment: str,
        epoch: int,
        carrier: PairingProtocol,
        grants: Iterable[Grant] = (),
    ) -> Token:
        """Turn a snapshot, read after ``epoch``, into permission to send."""
        if (
            carrier.closed
            or epoch != self.epoch(enrollment)
            or self.barrier == (enrollment, None)
        ):
            raise a.AuthorityBusy("enrollment changed; try again")
        token = carrier.token = Token(self, enrollment, carrier, grants)
        with self._lock:
            self.tokens.add(token)
        return token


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


class NotPermitted(ValueError):
    """The certificate is valid, but its enrollment gives no access now."""


@dataclass(frozen=True)
class Permission:
    """One snapshot. Only a token of the coordinator makes it usable."""

    epoch: int
    grants: frozenset[Grant]
    contact: int
    contact_due: bool


def read_permission(
    root: Path, live: Coordinator, candidate: AccessCandidate
) -> Permission:
    """Check the client of a verified certificate against its live state.

    A worker calls this. Only the coordinator makes the result usable.
    """
    epoch = live.epoch(candidate.enrollment_id)
    with (
        _reporting_busy("authority state is busy; try again later"),
        a._reader(_active_database(root)) as db,
    ):
        db.execute("BEGIN")
        row = db.execute(
            "SELECT server_id, agent_id, denied, access_sha256, inactive_after, "
            "last_contact FROM enrollments JOIN agent_enrollments "
            "USING (enrollment_id) WHERE enrollment_id=?",
            (candidate.enrollment_id,),
        ).fetchone()
        grants = frozenset(
            db.execute(
                "SELECT plugin, account FROM enrollment_grants WHERE enrollment_id=?",
                (candidate.enrollment_id,),
            )
        )
    # Only now, because the read can wait. The cutoff may pass in that time.
    contact = int(time.time())
    if (
        row is None
        or row[:3] != (candidate.server_id, candidate.agent_id, 0)
        or not is_accepted(candidate, row[3])
        or row[4] <= contact
    ):
        raise NotPermitted("The enrollment gives no access")
    due = row[5] < contact - CONTACT_INTERVAL
    return Permission(epoch, grants, contact, due)


def refresh_contact(
    root: Path, live: Coordinator, enrollment: str, contact: int
) -> bool:
    """Store the time of a live check. Return whether the writer was free.

    The statement decides again, so simultaneous requests write once, and a late
    one never replaces a newer contact or renews an ended enrollment.
    """
    try:
        with live.writer(), closing(_writable(root, a.READ_TIMEOUT)) as db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE enrollments SET last_contact=?, inactive_after=? "
                "WHERE enrollment_id=? AND denied=0 AND inactive_after>? "
                "AND last_contact<?",
                (
                    contact,
                    contact + INACTIVITY,
                    enrollment,
                    int(time.time()),
                    contact - CONTACT_INTERVAL,
                ),
            )
            db.commit()
    except a.AuthorityBusy:
        return False
    except Exception as exc:  # The request does not depend on this.
        log_unexpected(logging.getLogger(__name__), exc)
    return True


def _active_database(root: Path) -> Path:
    active = _control(root / ACTIVE)
    if active is None:
        raise a.AuthorityError("initialize server authority first")
    return _database(root, active["active"])


def _writable(root: Path, timeout: float) -> sqlite3.Connection:
    return sqlite3.connect(
        _active_database(root).as_uri() + "?mode=rw",
        uri=True,
        timeout=timeout,
        isolation_level=None,
    )


def _change(
    db: sqlite3.Connection, enrollment: str, grant: Grant | None, *, add: bool = False
) -> dict[str, object]:
    """Change one enrollment in the open transaction. Repeating it is harmless."""
    row = db.execute(
        "SELECT selector, agent_id FROM enrollments "
        "LEFT JOIN agent_enrollments USING (enrollment_id) WHERE enrollment_id=?",
        (enrollment,),
    ).fetchone()
    if row is None:
        raise a.AuthorityError(
            "no client has this enrollment ID; see enrollment list --enrolled"
        )
    result: dict[str, object] = {
        "initialized": True,
        "enrollment_id": enrollment,
        "selector": row[0],
        "agent_id": row[1],
    }
    if grant is None:
        changed = db.execute(
            "UPDATE enrollments SET denied=1 WHERE enrollment_id=? AND denied=0",
            (enrollment,),
        ).rowcount
        result["denied"] = True
    else:
        changed = db.execute(
            (
                "INSERT OR IGNORE INTO enrollment_grants VALUES (?, ?, ?)"
                if add
                else "DELETE FROM enrollment_grants WHERE enrollment_id=? AND plugin=? "
                "AND account=?"
            ),
            (enrollment, *grant),
        ).rowcount
        result["grant"] = "/".join(grant)
        result["result"] = (
            ("added" if changed else "already granted")
            if add
            else ("removed" if changed else "no such grant found")
        )
    if changed:
        db.execute(
            "UPDATE enrollments SET live_revision=live_revision+1 "
            "WHERE enrollment_id=?",
            (enrollment,),
        )
    return {**result, "changed": bool(changed)}


def _take_away(
    root: Path, enrollment: str, grant: Grant | None, deadline: float
) -> dict[str, object]:
    unchanged = "authority state is busy; access was not changed"

    def remaining() -> int:
        left = int((deadline - time.monotonic()) * 1000)
        if left <= 0:
            raise a.AuthorityBusy(unchanged)
        return left

    a._running_record(root)
    # Closing the connection rolls back whatever did not commit.
    with _reporting_busy(unchanged), closing(_writable(root, 0)) as db:
        # First, because already the next statement reads the database.
        db.execute(f"PRAGMA busy_timeout={remaining()}")
        # Also sync the directory after the journal is gone. Otherwise a power
        # loss directly after the reported success could bring the access back.
        db.execute("PRAGMA synchronous=EXTRA")
        db.execute("BEGIN IMMEDIATE")
        result = _change(db, enrollment, grant)
        db.execute(f"PRAGMA busy_timeout={remaining()}")
        db.commit()
    return result


def parse_grant(value: object) -> Grant:
    """Read ``PLUGIN/ACCOUNT``, in the form that approval takes."""
    if not isinstance(value, str) or value.count("/") != 1:
        raise a.AuthorityError("give the grant as PLUGIN/ACCOUNT")
    plugin, account = value.split("/")
    if not plugin or not account:
        raise a.AuthorityError("give the grant as PLUGIN/ACCOUNT")
    return plugin, account


def check_enrollment_id(value: object) -> str:
    if not isinstance(value, str) or not _UUID.fullmatch(value):
        raise a.AuthorityError(
            "give the exact enrollment ID from enrollment list --enrolled"
        )
    return value


def add_grant(
    root: Path, arguments: dict[str, object], accounts: set[Grant]
) -> dict[str, object]:
    """Grant one configured account. Local control calls this in its worker."""
    if set(arguments) != {"enrollment_id", "grant"}:
        raise a.AuthorityError("invalid enrollment control request")
    enrollment = check_enrollment_id(arguments["enrollment_id"])
    grant = parse_grant(arguments["grant"])
    if grant not in accounts:
        raise a.AuthorityError("this account is not configured; no grant was changed")
    with (
        coordinator(root).writer(),
        closing(_writable(root, a.READ_TIMEOUT)) as db,
    ):
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        result = _change(db, enrollment, grant, add=True)
        db.commit()
    return result


def change_cli(
    state_dir: Path,
    command: str,
    arguments: dict[str, object],
    *,
    notice: str,
    as_json: bool,
) -> int:
    from .local_control import enrollment_request

    try:
        result = enrollment_request(state_dir, command, arguments)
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
            "with enrollment list --enrolled. Repeating the command does no harm.",
            area="enrollment",
        )
        return 1
    except (OSError, ValueError) as exc:
        print_cli_error(str(exc), area="enrollment")
        return 1
    result["notice"] = notice
    print(json.dumps(result, sort_keys=True, indent=None if as_json else 2))
    return 0

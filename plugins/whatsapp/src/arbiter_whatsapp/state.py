from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from time import monotonic, sleep
from uuid import uuid4

from arbiter_server.authority import _check_path, _open_private, _root
from arbiter_server.storage import PluginStorage

from .transport import failure


SCHEMA_VERSION = 2
DAY_SECONDS = 86400
# Bound one deletion so that it never holds the shared database for long.
DELETE_BATCH = 5000
MAX_DATABASE_BYTES = 256 * 1024 * 1024
# All accounts share this lock, but only for short local checks.
ROOT_LOCK = "root-binding"
ROOT_LOCK_WAIT = 5.0

_SCHEMA = {
    "store": "CREATE TABLE store (singleton INTEGER PRIMARY KEY CHECK(singleton=1), store_uuid TEXT NOT NULL)",
    "agents": "CREATE TABLE agents (provider_id TEXT PRIMARY KEY, normal_offset INTEGER, newest_timestamp INTEGER, history_cutoff INTEGER)",
    "sources": (
        "CREATE TABLE sources (provider_id TEXT, message_id TEXT, participant TEXT NOT NULL, timestamp INTEGER NOT NULL, message_type TEXT NOT NULL, PRIMARY KEY(provider_id,message_id), FOREIGN KEY(provider_id) REFERENCES agents(provider_id))"
    ),
    "sources_by_age": "CREATE INDEX sources_by_age ON sources (provider_id, timestamp)",
    "replies": (
        "CREATE TABLE replies (provider_id TEXT, message_id TEXT, participant TEXT NOT NULL, payload_sha256 TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('pending','accepted','refused','unknown')), result TEXT, PRIMARY KEY(provider_id,message_id), FOREIGN KEY(provider_id,message_id) REFERENCES sources(provider_id,message_id))"
    ),
}


def _validate_schema(db: sqlite3.Connection) -> None:
    objects = dict(
        db.execute(
            "SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall()
    )
    if set(objects) != set(_SCHEMA) or not all(
        isinstance(statement, str) for statement in objects.values()
    ):
        raise ValueError("invalid state tables")
    for name, statement in _SCHEMA.items():
        actual = "".join(objects[name].split()).lower()
        expected = "".join(statement.split()).lower()
        if actual != expected:
            raise ValueError("invalid state schema")


def _check_version(db: sqlite3.Connection) -> None:
    # An older store is intact but unsupported. Say so instead of hiding it.
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        raise failure("plugin_error", "recovery_required", replay="unsafe")


def check_private(path: Path, *, directory: bool = False) -> None:
    _check_path(path, directory=directory)
    if os.name != "nt" and path.lstat().st_mode & 0o777 != (
        0o700 if directory else 0o600
    ):
        raise ValueError("private state requires exact owner-only modes")


def reference_key(reference: str) -> str:
    return hashlib.sha256(reference.encode("utf-8")).hexdigest()


class StateStore:
    def __init__(self, storage: PluginStorage):
        self.path = storage.path().absolute()

    def reserve_reply(self, provider_id, message_id, participant, payload_sha256):
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            source = db.execute(
                "SELECT s.participant, s.timestamp < a.history_cutoff "
                "FROM sources s JOIN agents a USING(provider_id) "
                "WHERE provider_id=? AND message_id=?",
                (provider_id, message_id),
            ).fetchone()
            if source is None or source[0] != participant:
                raise failure("validation_error", "unknown_reply_source")
            previous = db.execute(
                "SELECT participant,payload_sha256,state,result FROM replies "
                "WHERE provider_id=? AND message_id=?",
                (provider_id, message_id),
            ).fetchone()
            if previous is None:
                if source[1]:
                    # Expired, but still waiting for deletion.
                    raise failure("validation_error", "unknown_reply_source")
                db.execute(
                    "INSERT INTO replies VALUES(?,?,?,?,?,NULL)",
                    (provider_id, message_id, participant, payload_sha256, "pending"),
                )
                db.commit()
                return None
            if previous[:2] != (participant, payload_sha256):
                raise failure("conflict", "reply_payload_conflict")
            state, result = previous[2:]
            if state == "pending":
                # The caller owns the send lock: no submitter can still be live.
                db.execute(
                    "UPDATE replies SET state='unknown' WHERE provider_id=? AND message_id=?",
                    (provider_id, message_id),
                )
                db.commit()
                state = "unknown"
            return state, json.loads(result) if result is not None else None

    def finish_reply(self, provider_id, message_id, state, result):
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            if state is None:
                db.execute(
                    "DELETE FROM replies WHERE provider_id=? AND message_id=? AND state='pending'",
                    (provider_id, message_id),
                )
            else:
                changed = db.execute(
                    "UPDATE replies SET state=?,result=? "
                    "WHERE provider_id=? AND message_id=? AND state='pending'",
                    (
                        state,
                        json.dumps(result, sort_keys=True),
                        provider_id,
                        message_id,
                    ),
                )
                if changed.rowcount != 1:
                    raise failure("plugin_error", "private_state_unavailable")
            db.commit()

    def poll_offset(self, provider_id: str, supplied: int | None, replay: bool) -> int:
        with self.database() as db:
            row = db.execute(
                "SELECT normal_offset FROM agents WHERE provider_id=?", (provider_id,)
            ).fetchone()
        if row is None:
            raise failure("plugin_error", "private_state_unavailable")
        saved = row[0]
        if saved is not None and (type(saved) is not int or not 0 <= saved < 2**63):
            raise failure("plugin_error", "private_state_unavailable")
        if replay or saved is None:
            if supplied is None:
                raise failure("validation_error", "cursor_required")
            return supplied
        if supplied is not None and supplied != saved:
            raise failure("conflict", "cursor_conflict")
        return saved

    @staticmethod
    def _apply_history(db, provider_id, history_days, candidate=None):
        """Advance the cutoff and delete one batch. Return the cutoff and count.

        No row at or above the stored cutoff is deleted, and commit_poll never
        inserts one below it. A deleted message therefore cannot return.
        """
        row = db.execute(
            "SELECT newest_timestamp, history_cutoff FROM agents WHERE provider_id=?",
            (provider_id,),
        ).fetchone()
        if row is None:
            raise failure("plugin_error", "private_state_unavailable")
        newest, cutoff = row
        observed = [value for value in (newest, candidate) if value is not None]
        if not observed:
            return cutoff, 0
        newest = max(observed)
        allowed = newest - history_days * DAY_SECONDS
        cutoff = allowed if cutoff is None else max(cutoff, allowed)
        db.execute(
            "UPDATE agents SET newest_timestamp=?, history_cutoff=? WHERE provider_id=?",
            (newest, cutoff, provider_id),
        )
        # A live submission may own a pending reply. Keep it until it is terminal.
        expired = [
            (provider_id, message_id)
            for (message_id,) in db.execute(
                "SELECT s.message_id FROM sources s "
                "LEFT JOIN replies r USING(provider_id, message_id) "
                "WHERE s.provider_id=? AND s.timestamp<? "
                "AND (r.state IS NULL OR r.state<>'pending') "
                "ORDER BY s.timestamp LIMIT ?",
                (provider_id, cutoff, DELETE_BATCH),
            )
        ]
        for table in ("replies", "sources"):
            db.executemany(
                f"DELETE FROM {table} WHERE provider_id=? AND message_id=?", expired
            )
        return cutoff, len(expired)

    def trim_history(self, provider_id: str, history_days: int) -> None:
        """Delete expired history in short transactions, without provider I/O."""
        deleted = DELETE_BATCH
        while deleted == DELETE_BATCH:
            with self.database() as db:
                db.execute("BEGIN IMMEDIATE")
                _, deleted = self._apply_history(db, provider_id, history_days)
                db.commit()

    def commit_poll(
        self,
        provider_id,
        expected_offset,
        next_offset,
        observed_sources,
        replay,
        history_days,
        now,
    ) -> set[str]:
        """Commit one page. Return IDs whose stored source was contradicted."""
        changed: set[str] = set()
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT normal_offset FROM agents WHERE provider_id=?", (provider_id,)
            ).fetchone()
            if row is None:
                raise failure("plugin_error", "private_state_unavailable")
            if not replay and row[0] is not None and row[0] != expected_offset:
                raise failure("conflict", "cursor_conflict")
            if not replay and row[0] is None and expected_offset == next_offset != 0:
                # An empty first page proves nothing about a nonzero offset.
                raise failure("validation_error", "cursor_unverified", transient="yes")
            # A wrong future timestamp must not expire messages inside the window.
            candidate = min(
                max((source[2] for source in observed_sources), default=now), now
            )
            cutoff, _ = self._apply_history(
                db, provider_id, history_days, candidate if observed_sources else None
            )
            for message_id, participant, timestamp, kind in observed_sources:
                previous = db.execute(
                    "SELECT participant,timestamp,message_type FROM sources "
                    "WHERE provider_id=? AND message_id=?",
                    (provider_id, message_id),
                ).fetchone()
                if previous is not None:
                    if previous != (participant, timestamp, kind):
                        # Keep what was first observed. The caller hides the change.
                        changed.add(message_id)
                    continue
                if cutoff is not None and timestamp < cutoff:
                    continue
                db.execute(
                    "INSERT INTO sources VALUES(?,?,?,?,?)",
                    (provider_id, message_id, participant, timestamp, kind),
                )
            if not replay:
                db.execute(
                    "UPDATE agents SET normal_offset=? WHERE provider_id=?",
                    (next_offset, provider_id),
                )
            db.commit()
        return changed

    def root(self, *, create: bool = False) -> Path:
        try:
            root = _root(self.path, create=create)
            if not root.exists():
                raise FileNotFoundError
            check_private(root, directory=True)
            return root
        except (OSError, ValueError):
            raise failure("plugin_error", "private_state_unavailable") from None

    def directory(self, name: str, *, create: bool = False) -> Path:
        try:
            path = _root(self.root(create=create) / name, create=create)
            if not path.exists():
                raise FileNotFoundError
            check_private(path, directory=True)
            return path
        except (OSError, ValueError):
            raise failure("plugin_error", "private_state_unavailable") from None

    @contextmanager
    def lock(self, name: str, *, create: bool = False):
        path = self.directory("locks", create=create) / name
        try:
            fd = _open_private(path)
            try:
                check_private(path)
            except BaseException:
                os.close(fd)
                raise
        except (OSError, ValueError):
            raise failure("plugin_error", "private_state_unavailable") from None
        with os.fdopen(fd, "r+b") as handle:
            if sys.platform == "win32":
                import msvcrt

                def acquire():
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

                def release():
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

            else:
                import fcntl

                def acquire():
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

                def release():
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

            # An account lock can span a provider request, so never wait for one.
            end = monotonic() + (ROOT_LOCK_WAIT if name == ROOT_LOCK else 0)
            while True:
                try:
                    acquire()
                    break
                except OSError:
                    if monotonic() >= end:
                        raise failure(
                            "conflict", "account_busy", transient="yes"
                        ) from None
                    sleep(0.01)
            try:
                yield
            finally:
                release()

    @contextmanager
    def database(self, *, initialize: bool = False):
        root = self.root(create=initialize)
        path = root / "state.sqlite"
        db = None
        try:
            unbound = initialize and not any(
                self.directory("bindings", create=True).iterdir()
            )
            if not path.exists():
                if not unbound:
                    raise ValueError("missing state with existing bindings")
                fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
                os.close(fd)
            check_private(path)
            before = path.lstat()
            for suffix in ("-journal", "-wal", "-shm"):
                sidecar = root / ("state.sqlite" + suffix)
                if sidecar.exists() or sidecar.is_symlink():
                    check_private(sidecar)
                    if suffix != "-journal":
                        raise ValueError("unexpected journal mode")
            db = sqlite3.connect(path, timeout=5, isolation_level=None)
            check_private(path)
            after = path.lstat()
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise ValueError("state replaced")
            db.execute("PRAGMA foreign_keys=ON")
            # A crash during creation leaves an empty store. Finish creating it.
            fresh = (
                unbound
                and db.execute("PRAGMA user_version").fetchone()[0] == 0
                and db.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0
            )
            if not fresh:
                _check_version(db)
                _validate_schema(db)
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA busy_timeout=5000")
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            db.execute(f"PRAGMA max_page_count={MAX_DATABASE_BYTES // page_size}")
            if fresh:
                db.execute("BEGIN IMMEDIATE")
                for statement in _SCHEMA.values():
                    db.execute(statement)
                db.execute("INSERT INTO store VALUES(1,?)", (str(uuid4()),))
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                db.commit()
            if fresh:
                _check_version(db)
                _validate_schema(db)
            rows = db.execute(
                "SELECT store_uuid FROM store WHERE singleton=1"
            ).fetchall()
            if len(rows) != 1 or not isinstance(rows[0][0], str) or not rows[0][0]:
                raise ValueError("invalid store identity")
            yield db
        except sqlite3.Error as error:
            if getattr(error, "sqlite_errorcode", None) == 13 or error.args == (
                "database or disk is full",
            ):
                raise failure("resource_exhausted", "storage_exhausted") from None
            if str(error) == "database is locked":
                raise failure(
                    "plugin_error", "private_state_busy", transient="yes"
                ) from None
            raise failure("plugin_error", "private_state_unavailable") from None
        except (OSError, ValueError):
            raise failure("plugin_error", "private_state_unavailable") from None
        finally:
            if db is not None:
                db.close()

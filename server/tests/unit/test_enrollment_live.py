"""Version 5 of the authority database: upgrade, live reads and the enrolled list."""

import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
import pytest

from arbiter_server import authority as a, enrollment_receipt, generations as g
from arbiter_server import live_authority as live, local_control, owner_issuers
from arbiter_server.credentials import Identity, Role, SigningCredential
from arbiter_server.credentials import issue_certificate
from arbiter_server.enrollment_activation import activate
from arbiter_server.main import main
from arbiter_server.pairing_identity import load_pairing_identity
from arbiter_server.prepared import prepare
from server.tests.unit.test_enrollment_receipt import request_for
from server.tests.unit.test_owner_issuers import downgrade, setup
from server.tests.unit.test_pairing_proofs import proof_setup
from server.tests.unit.test_prepared import portable_approval

pytestmark = pytest.mark.usefixtures("private_windows_test_parent")
YEAR = 365 * 86400


def enroll(root, grants=()):
    _, approval, keys, _, _, now = proof_setup()
    approval = replace(approval, grants=tuple(grants))
    raw = prepare(root, approval, int(now.timestamp()) + 300)
    activate(root, approval, raw, lambda: set(grants), lambda: None, now)
    return raw, keys, int(now.timestamp()), approval


def ids_of(raw):
    return enrollment_receipt.result_fields(raw)[0]


def query(path, sql, *values):
    with closing(sqlite3.connect(path)) as db, db:
        return db.execute(sql, values).fetchall()


def schema(path):
    return query(path, "SELECT type, name, sql FROM sqlite_master ORDER BY name")


@pytest.mark.parametrize("version", [3, 4])
def test_upgrade_takes_live_state_only_from_saved_results(tmp_path, version):
    root, record, path = setup(tmp_path)
    fresh = schema(path)
    grants = [
        (("imap", "no longer configured"), ("smtp", "personal")),
        (),
        (("imap", "personal"),),
    ]
    results = [enroll(root, pairs)[0] for pairs in grants]
    old, bare, denied = (ids_of(raw)[3] for raw in results)
    query(path, "UPDATE enrollments SET denied=1 WHERE enrollment_id=?", denied)
    query(
        path,
        "UPDATE enrollments SET inactive_after=inactive_after-? WHERE enrollment_id=?",
        YEAR,
        old,
    )
    downgrade(path, version)
    columns = "enrollment_id, prepared, denied, inactive_after, selector, revision"
    before = query(path, f"SELECT {columns} FROM enrollments ORDER BY 1")
    with pytest.raises(a.AuthorityError, match="schema version"):
        a._read_record(path)

    assert a.authority_status(root) == record
    assert query(path, "PRAGMA user_version") == [(5,)] and schema(path) == fresh
    assert query(path, f"SELECT {columns} FROM enrollments ORDER BY 1") == before
    for raw, pairs in zip(results, grants):
        ids, fields = enrollment_receipt.result_fields(raw)
        ((server, digest, contact, cutoff, revision),) = query(
            path,
            "SELECT server_id, access_sha256, last_contact, inactive_after, "
            "live_revision FROM enrollments WHERE enrollment_id=?",
            ids[3],
        )
        assert server == record.server_id == ids[0] and revision == 1
        assert digest == hashlib.sha256(fields[4]).hexdigest()
        assert contact == cutoff - 15_552_000
        assert (
            tuple(
                query(
                    path,
                    "SELECT plugin, account FROM enrollment_grants "
                    "WHERE enrollment_id=? ORDER BY 1, 2",
                    ids[3],
                )
            )
            == pairs
        )
    unchanged = path.read_bytes()
    assert a.authority_status(root) == record and path.read_bytes() == unchanged
    enroll(root)


def test_upgrade_accepts_a_client_with_an_earlier_portable_identity(tmp_path):
    _, root, _, approval, _, now, _, _ = portable_approval(tmp_path)
    raw = prepare(root, approval, int(now.timestamp()) + 300)
    activate(root, approval, raw, set, lambda: None, now)
    path = a._root(root, create=False)
    active = g._control(path / g.ACTIVE)
    assert active is not None
    database = g._database(path, active["active"])
    downgrade(database, 4)
    assert a.authority_status(root) is not None
    assert query(database, "SELECT prepared FROM enrollments") == [(raw,)]


def test_another_certificate_for_the_same_key_has_another_digest(tmp_path):
    root, record, path = setup(tmp_path)
    raw, keys, *_ = enroll(root)
    ids, fields = enrollment_receipt.result_fields(raw)
    ((issuer, private),) = query(
        path,
        "SELECT certificate_der, private_key_der FROM credentials WHERE role=?",
        Role.SERVER_AUTHORITY.value,
    )
    key = serialization.load_der_private_key(private, password=None)
    assert isinstance(key, ec.EllipticCurvePrivateKey)
    other = issue_certificate(
        Identity(Role.ACCESS, ids[2], ids[0], ids[3]),
        keys[0].public_key(),
        SigningCredential(
            Identity(Role.SERVER_AUTHORITY, record.server_id), issuer, key
        ),
        now=datetime.fromisoformat(record.created_at),
    )
    ((digest,),) = query(path, "SELECT access_sha256 FROM enrollments")
    assert digest == hashlib.sha256(fields[4]).hexdigest()
    assert digest != hashlib.sha256(other).hexdigest()


GRANTS = b'[["imap","personal"]]'
DAMAGE = {
    "text-cutoff": "UPDATE enrollments SET inactive_after='soon'",
    "fraction-cutoff": "UPDATE enrollments SET inactive_after=15552000.5",
    "early-cutoff": "UPDATE enrollments SET inactive_after=15551999",
    "selector": "UPDATE enrollments SET selector='A'",
    "revision": "UPDATE enrollments SET revision='A'",
    "enrollment": "UPDATE enrollments SET enrollment_id='A'",
    "blob-selector": "UPDATE enrollments SET selector=CAST(selector AS BLOB)",
    "text-result": "UPDATE enrollments SET prepared=CAST('A' AS TEXT)",
    "no-binding": "DELETE FROM agent_enrollments",
    "other-binding": "UPDATE agent_enrollments SET enrollment_id='A'",
    "extra-binding": "INSERT INTO agent_enrollments VALUES ('A', 'B')",
    "mixed-column": "ALTER TABLE enrollments ADD COLUMN server_id TEXT",
    "mixed-grants": "CREATE TABLE enrollment_grants (enrollment_id TEXT)",
    "lost-table": "DROP TABLE enrollments",
}


@pytest.mark.parametrize(
    "damage",
    [
        *DAMAGE,
        "renamed",
        "issuer",
        b'[["imap","personal"',
        b'{"imap":"personal" }',
        b'["imap","personal" ]',
        b'[["imap","personal",1',
        b'[["a","b"],["a","b"]]',
        b'[["imap",1234567890]]',
        b'[["imap","per/onal"]]',
        b"[" * len(GRANTS),
    ],
)
def test_upgrade_rejects_what_it_cannot_prove(tmp_path, damage):
    root, _, path = setup(tmp_path)
    raw, *_ = enroll(root, [("imap", "personal")])
    downgrade(path, 4)
    if isinstance(damage, bytes):
        assert raw.endswith(GRANTS)
        changed = raw[: -len(GRANTS)] + damage.ljust(len(GRANTS))
        query(path, "UPDATE enrollments SET prepared=?", changed)
    elif damage == "issuer":
        fields = enrollment_receipt.result_fields(raw)[1]
        query(
            path,
            "UPDATE enrollments SET prepared=?",
            raw.replace(fields[0], fields[0][:-1] + b"X", 1),
        )
    elif damage == "renamed":
        for name in ("enrollment", "other-binding"):
            query(path, DAMAGE[name])
    else:
        query(path, DAMAGE[damage])
    before = path.read_bytes()
    with pytest.raises(a.AuthorityError, match="upgrade failed; preserve state"):
        a.authority_status(root)
    assert path.read_bytes() == before


@pytest.mark.parametrize("damage", ["swapped", "other-server"])
def test_upgrade_rejects_a_certificate_of_another_enrollment(tmp_path, damage):
    root, _, path = setup(tmp_path)
    raw, *_ = enroll(root)
    source = root
    if damage == "other-server":
        (tmp_path / "other").mkdir()
        source = tmp_path / "other" / "authority"
        a.initialize_authority(source, recovery_file=tmp_path / "other.json")
    other, *_ = enroll(source)
    downgrade(path, 4)
    ours, theirs = (enrollment_receipt.result_fields(r)[1][4] for r in (raw, other))

    def field(value):
        return len(value).to_bytes(2, "big") + value

    query(
        path,
        "UPDATE enrollments SET prepared=? WHERE enrollment_id=?",
        raw.replace(field(ours), field(theirs), 1),
        ids_of(raw)[3],
    )
    before = path.read_bytes()
    with pytest.raises(a.AuthorityError, match="upgrade failed; preserve state"):
        a.authority_status(root)
    assert path.read_bytes() == before


def test_upgrade_does_not_need_a_current_certificate(tmp_path, monkeypatch):
    root, record, path = setup(tmp_path)
    raw, *_ = enroll(root)
    downgrade(path, 4)
    end = x509.load_der_x509_certificate(
        enrollment_receipt.result_fields(raw)[1][4]
    ).not_valid_after_utc

    class Later:
        @staticmethod
        def now(_zone):
            return end + timedelta(days=1)

    from arbiter_server import credentials

    monkeypatch.setattr(credentials, "datetime", Later)
    assert a.authority_status(root) == record
    assert query(path, "SELECT prepared FROM enrollments") == [(raw,)]


def test_version_3_stays_at_a_complete_version_4_if_the_second_step_fails(tmp_path):
    root, record, path = setup(tmp_path)
    raw, *_ = enroll(root, [("imap", "personal")])
    query(path, "UPDATE enrollments SET inactive_after=1")
    downgrade(path, 3)
    before = query(path, "SELECT * FROM enrollments")
    for _ in range(2):
        with pytest.raises(a.AuthorityError, match="upgrade failed; preserve state"):
            a.authority_status(root)
        assert query(path, "PRAGMA user_version") == [(4,)]
        assert query(path, "SELECT * FROM enrollments") == before
        assert query(path, "SELECT * FROM agent_enrollments") == [
            (ids_of(raw)[2], ids_of(raw)[3])
        ]
    query(path, "UPDATE enrollments SET inactive_after=15552000")
    assert a.authority_status(root) == record


@pytest.mark.parametrize("version", [0, 1, 2, 6, 999])
def test_every_other_version_is_refused(tmp_path, version):
    root, _, path = setup(tmp_path)
    enroll(root)
    query(path, f"PRAGMA user_version={version}")
    before = path.read_bytes()
    for operation in (
        lambda: a.authority_status(root),
        lambda: a._running_record(root),
    ):
        with pytest.raises(a.AuthorityError, match="schema version"):
            operation()
    assert path.read_bytes() == before


@pytest.mark.parametrize("version", [3, 4])
def test_old_layout_with_the_new_version_is_refused(tmp_path, version):
    root, _, path = setup(tmp_path)
    enroll(root)
    downgrade(path, version)
    query(path, "PRAGMA user_version=5")
    before = path.read_bytes()
    with pytest.raises(a.AuthorityError, match="invalid or incomplete"):
        a.authority_status(root)
    assert path.read_bytes() == before


@pytest.mark.parametrize("stop", ["in-3", "in-4", "between", "in-5"])
def test_real_crash_during_upgrade_continues_at_next_start(tmp_path, stop):
    """Exit without rollback, with changed pages already in the database file."""
    root, record, path = setup(tmp_path)
    results = {enroll(root, [("imap", "personal")])[0] for _ in range(3)}
    downgrade(path, 4 if stop == "in-4" else 3)
    script = """
import os,sqlite3,sys
from pathlib import Path
from arbiter_server import authority,live_authority,owner_issuers
stop,original=sys.argv[2],sqlite3.connect
class Crash(sqlite3.Connection):
    def commit(self):
        version=self.execute('PRAGMA user_version').fetchone()[0]
        if version=={'in-3':4,'in-4':5,'in-5':5}.get(stop): os._exit(61)
        super().commit()
def connect(*args,**kwargs):
    db=original(*args,factory=Crash,**kwargs); db.execute('PRAGMA cache_size=1'); return db
sqlite3.connect=connect
if stop=='between': live_authority.upgrade=lambda *_: os._exit(61)
authority.authority_status(Path(sys.argv[1]))
"""
    done = subprocess.run(
        [sys.executable, "-c", script, str(root), stop],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[2] / "src")},
    )
    assert done.returncode == 61, done.stderr
    journal = path.with_name(path.name + "-journal")
    assert journal.exists() == (stop != "between")
    if stop == "between":
        assert query(path, "PRAGMA user_version") == [(4,)]
    with a.running_instance(root) as current:
        assert current == record and not journal.exists()
        assert query(path, "PRAGMA user_version") == [(5,)]
        assert {row for (row,) in query(path, "SELECT prepared FROM enrollments")} == (
            results
        )
        assert query(path, "SELECT COUNT(*) FROM enrollment_grants") == [(3,)]


@pytest.fixture
def committing():
    """Hold the lock that a real commit takes, for a time or until released."""
    held = []

    def start(path, seconds=None):
        ready, release = threading.Event(), threading.Event()

        def run():
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.execute("BEGIN EXCLUSIVE")
                db.execute("PRAGMA user_version=5")
                ready.set()
                release.wait(seconds)
                db.execute("COMMIT")

        thread = threading.Thread(target=run)
        thread.start()
        assert ready.wait(10)
        held.append((release, thread))
        return release

    yield start
    for release, thread in held:
        release.set()
        thread.join(10)


def test_live_reads_wait_shortly_for_a_commit_then_report_busy(
    tmp_path, monkeypatch, committing
):
    _, root, _, portable, _, now, _, _ = portable_approval(tmp_path)
    root = a._root(root, create=False)
    active = g._control(root / g.ACTIVE)
    assert active is not None
    path = g._database(root, active["active"])
    raw, keys, *_, approval = enroll(root)
    exporter = os.urandom(32)
    reads = [
        lambda: a._running_record(root),
        lambda: load_pairing_identity(root),
        lambda: prepare(root, approval, int(time.time()) + 300),
        lambda: owner_issuers.control(root, "list", {}, running=True),
        lambda: owner_issuers.approve_portable(root, portable.request.advertisement),
        lambda: live.list_enrolled(root, {}),
        lambda: enrollment_receipt.retrieve(
            root, request_for(raw, exporter, keys[0]), exporter, now
        ),
    ]
    assert a.READ_TIMEOUT == 1.0
    monkeypatch.setattr(a, "READ_TIMEOUT", 30)  # A test machine can be slow.
    for read in reads:
        release = committing(path, 0.2)
        read()
        release.set()
    # The commit's journal stays in place, because no read recovers it.
    monkeypatch.setattr(a, "READ_TIMEOUT", 0.05)
    release = committing(path)
    before = path.with_name(path.name + "-journal").read_bytes()
    assert before
    for read in reads:
        with pytest.raises(a.AuthorityBusy, match="busy"):
            read()
    assert path.with_name(path.name + "-journal").read_bytes() == before


def test_local_commands_work_while_another_connection_commits(
    tmp_path, monkeypatch, capsys, committing
):
    monkeypatch.setattr(a, "READ_TIMEOUT", 8)  # Less than the exchange limit.
    root, record, path = setup(tmp_path)
    raw, *_ = enroll(root, [("imap", "personal")])
    state = ["--state-dir", str(root), "--json"]

    def opened(_command: str, _arguments: dict[str, object]) -> dict[str, object]:
        return {"initialized": True}

    async def exercise() -> dict[str, Any]:
        reply: dict[str, Any] = {}
        with a.running_instance(root):
            async with local_control.running(root, opened):
                for command in (
                    ["authority", "status"],
                    ["authority", "owner-issuer", "list"],
                    ["enrollment", "open"],
                    ["enrollment", "list", "--enrolled"],
                ):
                    committing(path, 0.2)
                    assert await asyncio.to_thread(main, command + state) == 0
                    reply = json.loads(capsys.readouterr().out)
                monkeypatch.setattr(a, "READ_TIMEOUT", 0.05)
                release = committing(path)
                assert await asyncio.to_thread(main, ["authority", "status"] + state)
                assert "busy" in capsys.readouterr().err
                release.set()
                return reply

    reply = asyncio.run(exercise())
    ids, fields = enrollment_receipt.result_fields(raw)
    ((contact, cutoff, selector),) = query(
        path, "SELECT last_contact, inactive_after, selector FROM enrollments"
    )

    def text(seconds):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))

    end = x509.load_der_x509_certificate(fields[4]).not_valid_after_utc
    assert reply == {
        "initialized": True,
        "enrollments": [
            {
                "enrollment_id": ids[3],
                "agent_id": ids[2],
                "selector": selector,
                "denied": False,
                "inactive_after": text(cutoff),
                "last_contact": text(contact),
                "access_certificate_expires": text(end.timestamp()),
                "grants": ["imap/personal"],
            }
        ],
    }


def test_enrolled_pages_split_by_rows_and_by_message_size(
    tmp_path, monkeypatch, capsys
):
    root, _, path = setup(tmp_path)
    expected = {}
    for index in range(70):
        raw, *_ = enroll(root)
        expected[ids_of(raw)[3]] = []
    order = sorted(expected)

    def pages():
        """Send every page through the real frame, as the command does."""
        sent = []

        def request(_root, command, arguments):
            assert command == "list-enrolled"
            arguments = json.loads(local_control._frame({"a": arguments})[4:])["a"]
            page = live.list_enrolled(root, arguments)
            local_control._frame({"ok": True, "result": page})
            sent.append(page)
            return json.loads(json.dumps(page))

        monkeypatch.setattr(
            "arbiter_server.enrollment_admin.enrollment_request", request
        )
        assert (
            main(["enrollment", "list", "--enrolled", "--json", "--state-dir", "x"])
            == 0
        )
        rows = json.loads(capsys.readouterr().out)["enrollments"]
        assert [row["enrollment_id"] for row in rows] == order
        assert {row["enrollment_id"]: row["grants"] for row in rows} == expected
        return [[row["enrollment_id"] for row in page["enrollments"]] for page in sent]

    assert pages() == [order[:32], order[32:64], order[64:]]

    def grant(enrollment, names):
        with closing(sqlite3.connect(path)) as db, db:
            db.executemany(
                "INSERT INTO enrollment_grants VALUES (?, 'imap', ?)",
                [(enrollment, name) for name in names],
            )
        expected[enrollment] = [f"imap/{name}" for name in sorted(names)]

    # The first of these fills its page almost, so that a later client without
    # grants ends it. The last one needs several messages: JSON writes each of
    # its letters as six characters.
    grant(order[3], [f"{index:03}" + "x" * 90 for index in range(590)])
    grant(order[33], [f"{index:03}" + "x" * 90 for index in range(500)])
    grant(order[34], [f"{index:03}" + "x" * 90 for index in range(500)])
    grant(order[40], [f"{index:04}" + "\u00e9" * 20 for index in range(1500)])
    sizes = pages()
    assert max(map(len, sizes)) <= 32 and len(sizes[0]) < 32
    assert sum(order[40] in page for page in sizes) > 2
    assert order[3] in sizes[0] and sizes[1][0] == order[len(sizes[0])]
    assert sum(order[34] in page for page in sizes) == 2


@pytest.mark.parametrize(
    "arguments",
    [
        {"other": 1},
        {"cursor": None},
        {"cursor": "A"},
        {"cursor": ["A"]},
        {"cursor": ["A", "B", 1]},
    ],
)
def test_enrolled_list_refuses_other_arguments(tmp_path, arguments):
    root, *_ = setup(tmp_path)
    with pytest.raises(a.AuthorityError, match="invalid enrolled list"):
        live.list_enrolled(root, arguments)
    assert live.list_enrolled(root, {})["enrollments"] == []

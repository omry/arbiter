"""Version 5 of the authority database: upgrade, live reads and the enrolled list."""

import asyncio
import base64
from contextlib import asynccontextmanager, closing, contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from OpenSSL import SSL
import pytest

from arbiter_server import authority as a, enrollment_receipt, generations as g
from arbiter_server import live_authority as live, local_control, owner_issuers
from arbiter_server import pairing_carrier
from arbiter_server import blocking, native_http, services
from arbiter_server.blocking import BlockingOperationPool
from arbiter_server.credentials import AccessCandidate
from arbiter_server.credentials import Identity, Role, SigningCredential
from arbiter_server.credentials import create_issuer, issue_certificate
from arbiter_server import enrollment_activation as live_activation
from arbiter_server.enrollment_activation import activate
from arbiter_server.errors import OperationError
from arbiter_server.http_work import HTTPWork
from arbiter_server.limits import NativeTransportLimitsConfig
from arbiter_server.main import main
from arbiter_server.pairing_identity import load_pairing_identity
from arbiter_server.prepared import prepare
from arbiter_server.services import OperationDescriptor
from server.tests.unit.test_control_carrier import setup as control_carrier
from server.tests.unit.test_control_tls import (
    _client_recv,
    _client_send,
    _real_tls_pair,
)
from server.tests.unit.test_enrollment_activation import mark_ready
from server.tests.unit.test_enrollment_receipt import request_for
from server.tests.unit.test_native_http_protocol import (
    FakePlugin,
    PrivateStream,
    _client,
)
from server.tests.unit.test_owner_issuers import downgrade, setup
from server.tests.unit.test_pairing_proofs import proof_setup
from server.tests.unit.test_prepared import portable_approval, session_fixture

pytestmark = pytest.mark.usefixtures("private_windows_test_parent")
YEAR = 365 * 86400


def enroll(root, grants=()):
    _, approval, keys, _, _, now = proof_setup()
    approval = replace(approval, grants=tuple(grants))
    raw = prepare(root, approval, int(now.timestamp()) + 300)
    activate(root, approval, raw, lambda: set(grants), lambda: None, now)
    return raw, keys, int(now.timestamp()), approval


def active_generation(root):
    active = g._control(root / g.ACTIVE)
    assert active is not None
    return active["active"]


def owner_certificate():
    issuer = create_issuer(Identity(Role.OWNER, str(uuid4())))
    return base64.b64encode(issuer.certificate_der).decode()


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
            raw.replace(fields[0], fields[0][:-1] + bytes([fields[0][-1] ^ 1]), 1),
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


async def deny(root, enrollment):
    return await asyncio.to_thread(
        local_control.enrollment_request, root, "deny", {"enrollment_id": enrollment}
    )


def opened(_command: str, _arguments: dict[str, object]) -> dict[str, object]:
    return {"initialized": True}


@asynccontextmanager
async def serving(root, control: local_control.EnrollmentDispatch = opened):
    with a.running_instance(root):
        async with local_control.running(root, control):
            yield live.coordinator(root)


def state(path, enrollment):
    (row,) = query(
        path,
        "SELECT denied, live_revision FROM enrollments WHERE enrollment_id=?",
        enrollment,
    )
    return row


async def until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.005)


def test_denial_changes_one_row_once_and_blocks_every_later_use(tmp_path):
    root, _, path = setup(tmp_path)
    raw, keys, _, approval = enroll(root)
    other = ids_of(enroll(root)[0])[3]
    ids = ids_of(raw)
    kept = "prepared, inactive_after, last_contact, revision, access_sha256"
    before = query(path, f"SELECT {kept} FROM enrollments ORDER BY enrollment_id")

    async def run():
        async with serving(root):
            for changed in (True, False):
                assert await deny(root, ids[3]) == {
                    "initialized": True,
                    "enrollment_id": ids[3],
                    "agent_id": ids[2],
                    "selector": approval.request.advertisement.selector,
                    "denied": True,
                    "changed": changed,
                }
                assert state(path, ids[3]) == (1, 2)
            for wrong in (other.upper(), "selector"):
                with pytest.raises(a.AuthorityError, match="exact enrollment ID"):
                    await deny(root, wrong)
            for wrong in (ids[2], str(uuid4())):
                with pytest.raises(a.AuthorityError, match="no client has this"):
                    await deny(root, wrong)

    asyncio.run(run())
    assert state(path, other) == (0, 1)
    assert before == query(
        path, f"SELECT {kept} FROM enrollments ORDER BY enrollment_id"
    )
    now = datetime.now(timezone.utc)
    with pytest.raises(ValueError):
        activate(root, approval, raw, set, lambda: None, now)
    exporter = os.urandom(32)
    with pytest.raises(ValueError):
        enrollment_receipt.retrieve(
            root, request_for(raw, exporter, keys[0]), exporter, now
        )


def test_denial_waits_for_running_work_and_goes_before_new_work(tmp_path):
    root, _, path = setup(tmp_path)
    enrollment = ids_of(enroll(root)[0])[3]
    encoded = owner_certificate()
    certificate: dict[str, object] = {"certificate_der": encoded}
    started, release = threading.Event(), threading.Event()

    def slow(_command: str, _arguments: dict[str, object]) -> dict[str, object]:
        started.set()
        assert release.wait(10)
        return {"initialized": True}

    async def run():
        async with serving(root, slow) as owner:
            running = asyncio.create_task(
                asyncio.to_thread(local_control.enrollment_request, root, "open", {})
            )
            with owner.writer():
                assert await asyncio.to_thread(started.wait, 10)
                denial = asyncio.create_task(deny(root, enrollment))
                await until(lambda: owner.denial_waits)
                for refused in (
                    lambda: local_control.request(root, "status", None, False),
                    lambda: local_control.enrollment_request(
                        root, "deny", {"enrollment_id": enrollment}
                    ),
                ):
                    with pytest.raises(a.AuthorityError, match="busy|waiting"):
                        await asyncio.to_thread(refused)
                assert not denial.done() and state(path, enrollment) == (0, 1)
            # Neither a new writer nor a local command can take the free place.
            with pytest.raises(a.AuthorityBusy), owner.writer():
                pass
            with pytest.raises(a.AuthorityBusy):
                owner_issuers.control(root, "register", certificate, running=True)
            release.set()
            await running
            assert (await denial)["changed"] is True
            with owner.writer():
                pass
            assert owner.barrier is None and not owner.denial_waits

    asyncio.run(run())
    assert state(path, enrollment) == (1, 2)


@pytest.mark.parametrize("held", ["writer", "command", "commit"])
def test_denial_that_runs_out_of_time_changes_nothing(tmp_path, monkeypatch, held):
    root, _, path = setup(tmp_path)
    enrollment = ids_of(enroll(root)[0])[3]
    started_command, release = threading.Event(), threading.Event()
    monkeypatch.setattr(
        local_control, "DENIAL_SECONDS", 3.0 if held == "writer" else 0.4
    )

    def slow(_command: str, _arguments: dict[str, object]) -> dict[str, object]:
        started_command.set()
        assert release.wait(10)
        return {"initialized": True}

    async def run():
        async with serving(root, slow) as owner:
            carrier = fake_carrier()
            owner.admit(enrollment, owner.epoch(enrollment), carrier)
            running = None
            reader = sqlite3.connect(path, isolation_level=None)
            try:
                with owner.writer() if held == "writer" else nullcontext():
                    if held == "command":
                        running = asyncio.create_task(
                            asyncio.to_thread(
                                local_control.enrollment_request, root, "open", {}
                            )
                        )
                        assert await asyncio.to_thread(started_command.wait, 10)
                    if held == "commit":
                        reader.execute("BEGIN")
                        reader.execute("SELECT * FROM enrollments").fetchall()
                    started = time.monotonic()
                    denial = asyncio.create_task(deny(root, enrollment))
                    if held == "writer":
                        # No local command runs, but none may start either.
                        await until(lambda: owner.denial_waits)
                        with pytest.raises(a.AuthorityError, match="busy"):
                            await asyncio.to_thread(
                                local_control.request, root, "status", None, False
                            )
                    with pytest.raises(a.AuthorityError, match="was not changed"):
                        await denial
                    assert time.monotonic() - started < 9
            finally:
                reader.close()
                release.set()
            if running is not None:
                await running
            assert state(path, enrollment) == (0, 1)
            assert owner.barrier is None and not owner.denial_waits
            carrier.token.check()
            assert not carrier.closed
            monkeypatch.setattr(local_control, "DENIAL_SECONDS", 5.0)
            assert (await deny(root, enrollment))["changed"] is True
            assert carrier.closed

    asyncio.run(run())


class FakeCarrier:
    closed = False
    token: Any = None

    def abort(self):
        self.closed = True


def test_one_deadline_covers_the_whole_denial(tmp_path, monkeypatch):
    root, _, path = setup(tmp_path)
    enrollment = ids_of(enroll(root)[0])[3]
    times = iter([1.0, 5.5])
    clock = SimpleNamespace(monotonic=lambda: next(times))
    monkeypatch.setattr(live, "time", clock)
    with pytest.raises(a.AuthorityBusy, match="access was not changed"):
        live._take_away(root, enrollment, None, 5.0)
    assert state(path, enrollment) == (0, 1)


def fake_carrier() -> Any:
    return FakeCarrier()


def test_only_a_snapshot_without_a_denial_in_between_permits_output(
    tmp_path, committing
):
    root, _, path = setup(tmp_path)
    denied, other = (ids_of(enroll(root)[0])[3] for _ in range(2))

    async def run():
        async with serving(root) as owner:
            first, unrelated, stale, late, other_late = (
                fake_carrier() for _ in range(5)
            )
            epoch = owner.epoch(denied)
            assert owner.epoch(other) == epoch
            owner.admit(denied, epoch, first)
            owner.admit(other, epoch, unrelated)
            release = committing(path)
            denial = asyncio.create_task(deny(root, denied))
            await until(lambda: owner.barrier == (denied, None))
            # The barrier already stops this client, before the commit.
            with pytest.raises(ValueError):
                first.token.check()
            with pytest.raises(ValueError):
                owner.admit(denied, epoch, late)
            unrelated.token.check()
            assert not first.closed
            release.set()
            await denial
            assert first.closed and not unrelated.closed
            with pytest.raises(ValueError):
                first.token.check()
            unrelated.token.check()
            with pytest.raises(a.AuthorityBusy):
                owner.admit(denied, epoch, stale)
            assert stale.token is None and late.token is None
            # A snapshot of another client from before the denial stays valid.
            owner.admit(other, epoch, other_late)
            other_late.token.check()
            for carrier in (first, unrelated, other_late):
                carrier.token.end()
            assert owner.tokens == set()

    asyncio.run(run())


def test_denial_commits_against_continuous_reads_and_writes(tmp_path):
    root, _, path = setup(tmp_path)
    clients = [enroll(root)[:2] for _ in range(6)]
    ids = [ids_of(raw)[3] for raw, _ in clients]
    kept = ids.pop()
    exporter = os.urandom(32)

    def receipt(index):
        raw, keys = clients[index]
        request = request_for(raw, exporter, keys[0])
        now = datetime.now(timezone.utc)
        try:
            assert enrollment_receipt.retrieve(root, request, exporter, now) == raw
        except a.AuthorityBusy:
            raise
        except ValueError:
            assert ids_of(raw)[3] in requested

    requested: set[str] = set()
    encoded = owner_certificate()
    certificate: dict[str, object] = {"certificate_der": encoded}
    fingerprint: dict[str, object] = {
        "issuer_sha256": hashlib.sha256(base64.b64decode(encoded)).hexdigest()
    }
    stop = threading.Event()
    failures = []

    def repeat(*operations):
        while not stop.is_set():
            for operation in operations:
                try:
                    operation()
                except a.AuthorityBusy:
                    pass
                except Exception as exc:
                    failures.append(exc)

    work: list[list[Any]] = [
        [lambda index=index: receipt(index) for index in range(6)],
        [lambda index=index: receipt(index) for index in range(6)],
        [lambda: live.list_enrolled(root, {})],
        [lambda: load_pairing_identity(root)],
        [lambda: load_pairing_identity(root)],
        [
            lambda: owner_issuers.control(root, "register", certificate, running=True),
            lambda: owner_issuers.control(root, "remove", fingerprint, running=True),
        ],
    ]
    threads = [threading.Thread(target=repeat, args=operations) for operations in work]

    async def run():
        async with serving(root):
            owner_issuers.control(root, "register", certificate, running=True)
            for thread in threads:
                thread.start()
            try:
                for enrollment in ids:
                    requested.add(enrollment)
                    assert (await deny(root, enrollment))["changed"] is True
                    assert state(path, kept) == (0, 1)
            finally:
                stop.set()
                for thread in threads:
                    await asyncio.to_thread(thread.join, 10)

    asyncio.run(run())
    assert failures == []
    assert query(path, "SELECT SUM(denied) FROM enrollments") == [(5,)]


def test_activation_reserves_the_writer_only_inside_its_running_step(
    tmp_path, monkeypatch
):
    """A step that waits behind four busy workers does not hold up a denial."""

    async def run():
        root, _, responder, lease, session, _, keys = await session_fixture(tmp_path)
        enrollment = ids_of(enroll(root)[0])[3]
        path = g._database(root, active_generation(root))
        raw = await responder.prepare(session, root)
        await mark_ready(responder, session, raw, keys)
        full, entered, finish = (threading.Event() for _ in range(3))
        leases = [responder.reserve() for _ in range(4)]
        original = live.insert

        def paused(*args, **kwargs):
            entered.set()
            assert finish.wait(10)
            return original(*args, **kwargs)

        monkeypatch.setattr(live_activation, "insert", paused)
        try:
            async with serving(root) as owner:
                blocked = [
                    asyncio.create_task(responder._pool.run(lambda: full.wait(10)))
                    for _ in leases
                ]
                await asyncio.sleep(0.05)
                activation = asyncio.create_task(
                    responder.activate(session, root, lambda: set())
                )
                await asyncio.sleep(0.05)
                assert not entered.is_set()
                assert (await deny(root, enrollment))["changed"] is True
                # The running step does hold it, and the next denial waits.
                full.set()
                await asyncio.gather(*blocked)
                assert await asyncio.to_thread(entered.wait, 10)
                other = asyncio.create_task(deny(root, enrollment))
                await until(lambda: owner.denial_waits)
                assert owner.barrier is None
                finish.set()
                await activation
                assert (await other)["changed"] is False
            assert query(path, "SELECT COUNT(*) FROM enrollments") == [(2,)]
        finally:
            full.set()
            finish.set()
            for item in leases:
                item.close()
            lease.close()
            responder.close()

    asyncio.run(run())


def test_damaged_enrollment_is_listed_and_can_be_denied(tmp_path):
    root, _, path = setup(tmp_path)
    ids = sorted(ids_of(enroll(root)[0])[3] for _ in range(3))
    query(path, "UPDATE enrollments SET prepared=x'00' WHERE enrollment_id=?", ids[0])
    query(path, "DELETE FROM agent_enrollments WHERE enrollment_id=?", ids[1])

    async def run():
        async with serving(root):
            for enrollment in ids[:2]:
                assert (await deny(root, enrollment))["changed"] is True
            return live.list_enrolled(root, {})["enrollments"]

    rows = cast(list[dict[str, Any]], asyncio.run(run()))
    assert [row["enrollment_id"] for row in rows] == ids
    assert [row.get("damaged", False) for row in rows] == [True, True, False]
    assert [row["denied"] for row in rows] == [True, True, False]


def test_denial_needs_a_running_server(tmp_path, monkeypatch, capsys):
    root, _, path = setup(tmp_path)
    enrollment = ids_of(enroll(root)[0])[3]
    arguments = ["--state-dir", str(root), "--enrollment-id", enrollment]
    assert main(["enrollment", "deny", *arguments]) == 1
    assert "server is not running" in capsys.readouterr().err
    assert state(path, enrollment) == (0, 1)

    def slow(*_args):
        raise TimeoutError("local control exchange timed out")

    monkeypatch.setattr(local_control, "enrollment_request", slow)
    assert main(["enrollment", "deny", *arguments]) == 1
    assert "result is unknown" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["enrollment", "deny", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "permanent" in text and "cannot enroll again" in text
    assert "does not restrict that API" in text


@pytest.mark.parametrize("moment", ["snapshot", "output", "sent", "rollback"])
def test_denial_stops_a_receipt_at_every_point(tmp_path, monkeypatch, moment):
    """The real TLS stream, with a stopped transport and a real denial."""
    root, _, path = setup(tmp_path)
    raw, keys, *_ = enroll(root)
    enrollment = ids_of(raw)[3]
    entered, finish = threading.Event(), threading.Event()
    original = enrollment_receipt.retrieve

    def retrieve(*args):
        result = original(*args)
        entered.set()
        assert finish.wait(10)
        return result

    async def run():
        async with serving(root) as owner:
            responder, carrier, stream, client = await _real_tls_pair(root, 1 << 20)
            exporter = client.export_keying_material(
                b"EXPORTER-Channel-Binding", 32, None
            )
            request = request_for(raw, exporter, keys[0])
            _client_send(client, len(request).to_bytes(4, "big") + request)
            monkeypatch.setattr(enrollment_receipt, "retrieve", retrieve)
            try:
                transport = cast(Any, carrier.transport)
                if moment in {"output", "rollback"}:
                    carrier.pause_writing()
                receipt = asyncio.create_task(enrollment_receipt.dispatch(stream, root))
                assert await asyncio.to_thread(entered.wait, 10)
                if moment == "snapshot":
                    await deny(root, enrollment)
                    finish.set()
                    with pytest.raises(a.AuthorityBusy):
                        await receipt
                    assert carrier.token is None and not transport.output
                    return
                finish.set()
                if moment == "sent":
                    await receipt
                    assert _client_recv(client, len(raw) + 4)[4:] == raw
                    # The transport may still hold it, so the token stays.
                    assert not carrier.closed and len(owner.tokens) == 1
                    await deny(root, enrollment)
                    assert carrier.closed and transport.closed
                else:
                    await until(lambda: carrier.token is not None)
                    if moment == "rollback":
                        monkeypatch.setattr(local_control, "DENIAL_SECONDS", 0.0)
                        with pytest.raises(a.AuthorityError, match="not changed"):
                            await deny(root, enrollment)
                        carrier.resume_writing()
                        await receipt
                        assert _client_recv(client, len(raw) + 4)[4:] == raw
                        return
                    await deny(root, enrollment)
                    assert carrier.closed and transport.closed
                    with pytest.raises(ValueError):
                        await receipt
                    assert not transport.output
            finally:
                finish.set()
                carrier.connection_lost(None)
                responder.close()
                assert owner.tokens == set()
                await until(lambda: not responder._leases)

    asyncio.run(run())
    assert state(path, enrollment) == ((0, 1) if moment == "rollback" else (1, 2))


def test_barrier_stops_the_write_itself(tmp_path):
    """Nothing can come between the last check and the transport."""

    async def run():
        async def waiting(_carrier):
            await asyncio.Event().wait()

        responder, carrier, transport, _ = control_carrier(waiting)
        owner = live.Coordinator()
        owner.admit("one", owner.epoch("one"), carrier)
        try:
            await carrier.send(b"before")
            sent = bytes(transport.output)
            assert sent
            owner.barrier = ("one", None)
            for event in (
                pairing_carrier.events.BytesMessage(data=b"after"),
                pairing_carrier.events.CloseConnection(code=1000),
            ):
                with pytest.raises(ValueError, match="being changed"):
                    carrier._write(event)
            assert bytes(transport.output) == sent
        finally:
            carrier.connection_lost(None)
            responder.close()
            await asyncio.sleep(0)

    asyncio.run(run())


@dataclass
class SendInput:
    account: str
    text: str


class SendPlugin(FakePlugin):
    """One operation with the account argument that real plugins use."""

    patience = 60  # Longer than a test waits for anything else.

    def __init__(self):
        self.calls: list[dict[str, Any]] = []
        self.runtimes: list[set[str]] = []
        self.entered, self.finish = threading.Event(), threading.Event()
        self.finish.set()

    def describe_operations(self, context):
        return (OperationDescriptor("send", "Send text.", SendInput),)

    def invoke_operation(self, operation, arguments, context):
        self.calls.append(dict(arguments))
        self.runtimes.append(set(context.runtimes.keys()))
        self.entered.set()
        assert self.finish.wait(self.patience)
        return {"sent": arguments["text"]}


class LiveStream(PrivateStream):
    """A verified stream in memory that keeps the rules of a real carrier."""

    def __init__(self, *parts, wait=None):
        super().__init__(*parts)
        self.wait, self.token, self.aborted = wait, cast(Any, None), False
        self.task: asyncio.Task[None] | None = None

    def abort(self):
        self.aborted = True
        assert self.task is not None
        self.task.cancel()

    async def read(self):
        if len(self.parts) == 1 and self.wait is not None:
            await self.wait.wait()
        data = await super().read()
        if isinstance(data, Exception):
            raise data
        return data

    def check(self):
        if self.token is not None:
            try:
                self.token.check()
            except ValueError:
                self.abort()  # As the real stream does.
                raise

    async def write(self, data):
        self.check()
        await super().write(data)

    async def close(self):
        self.check()
        await super().close()

    async def finished(self):
        assert self.task is not None
        await asyncio.wait({self.task})
        if not self.task.cancelled():
            self.task.exception()  # Seen: the tests look at the effects.

    @property
    def status(self):
        return int(self.sent.split(b" ", 2)[1]) if self.sent else None

    @property
    def reply(self):
        return bytes(self.sent.partition(b"\r\n\r\n")[2])


SEND = "/api/v1/operations/echo:send"


def private_post(path=SEND, **arguments):
    body = json.dumps({"args": arguments}).encode()
    head = f"POST {path} HTTP/1.1\r\nHost: a\r\nContent-Length: {len(body)}\r\n\r\n"
    return head.encode(), body


class PrivateServer:
    """The real application and coordinator behind streams in memory."""

    def __init__(self, tmp_path, monkeypatch, *, workers=4, plugin=None):
        root = tmp_path / "server" / "authority"
        a.initialize_authority(root, recovery_file=tmp_path / "operator.json")
        self.root = a._root(root, create=False)
        self.path = g._database(self.root, active_generation(self.root))
        self.plugin = plugin or SendPlugin()
        self.gates = [self.plugin.finish]  # Opened at the end, also on failure.
        self.app = cast(Any, _client(tmp_path, plugin=self.plugin)._app)
        self.owner = live.coordinator(self.root)
        self.work = HTTPWork(BlockingOperationPool(workers))
        self.serve = native_http.private_requests(
            self.root,
            self.app.state.private_application,
            self.work,
            NativeTransportLimitsConfig(),
            max_body=1 << 20,
        )

        async def accept(stream, _root):
            return stream

        monkeypatch.setattr(native_http.NativeTLS, "accept", accept)

    def client(self, *grants):
        raw, *_ = enroll(self.root, grants)
        ids, fields = enrollment_receipt.result_fields(raw)
        digest = hashlib.sha256(fields[4]).hexdigest()
        return AccessCandidate(ids[0], ids[2], ids[3], digest)

    def start(self, candidate, *parts, wait=None):
        stream = LiveStream(*parts, wait=wait)
        cast(Any, stream).candidate = candidate

        async def run():
            try:
                await self.serve(cast(Any, stream))
            finally:
                if stream.token is not None:
                    stream.token.end()

        stream.task = asyncio.create_task(run())
        return stream

    async def request(self, candidate, *parts):
        stream = self.start(candidate, *(parts or private_post(**OWN)))
        await stream.finished()
        return stream

    @asynccontextmanager
    async def running(self):
        async with self.app.router.lifespan_context(self.app):
            try:
                yield self
            finally:
                for gate in self.gates:
                    gate.set()
                self.work.close()
                await until(lambda: not self.work._pool._pending)

    def contact(self, candidate):
        ((*row,),) = query(
            self.path,
            "SELECT last_contact, inactive_after, live_revision FROM enrollments "
            "WHERE enrollment_id=?",
            candidate.enrollment_id,
        )
        return tuple(row)

    def age(self, candidate, seconds):
        query(
            self.path,
            "UPDATE enrollments SET last_contact=last_contact-?, "
            "inactive_after=inactive_after-? WHERE enrollment_id=?",
            seconds,
            seconds,
            candidate.enrollment_id,
        )


OWN = {"account": "primary", "text": "hello"}
PRIMARY = ("echo", "primary")


async def change_grant(server, action, candidate, grant="echo/primary"):
    return await asyncio.to_thread(
        local_control.enrollment_request,
        server.root,
        f"grant-{action}",
        {"enrollment_id": candidate.enrollment_id, "grant": grant},
    )


def outcomes(caplog):
    return [
        record.getMessage().rsplit(": ", 1)[1]
        for record in caplog.records
        if record.getMessage().startswith("native request")
    ]


REFUSALS = {
    "denied": "UPDATE enrollments SET denied=1",
    "cutoff": "UPDATE enrollments SET inactive_after=1",
    "other-key": f"UPDATE enrollments SET access_sha256='{'0' * 64}'",
    "other-server": "UPDATE enrollments SET server_id='other'",
    "other-agent": "UPDATE agent_enrollments SET agent_id='other'",
    "no-binding": "DELETE FROM agent_enrollments",
}


@pytest.mark.parametrize("full", [False, True], ids=["free-worker", "full-pool"])
@pytest.mark.parametrize("state_of", ["live", *REFUSALS])
def test_only_a_live_enrollment_gets_any_reply(
    tmp_path, monkeypatch, caplog, state_of, full
):
    caplog.set_level(logging.INFO)

    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client = server.client(PRIMARY)
            if state_of != "live":
                query(server.path, REFUSALS[state_of])
            before = server.path.read_bytes()
            slots = server.work._pool._slots
            while full and slots.acquire(blocking=False):
                pass
            stream = await server.request(client)
            if state_of == "live" and not full:
                assert stream.status == 200 and b"hello" in stream.reply
                assert server.plugin.calls == [OWN]
                assert server.plugin.runtimes == [{"echo"}]
            else:
                # Not even a reply that says why.
                assert not stream.sent and not server.plugin.calls
            assert server.path.read_bytes() == before
            assert server.owner.tokens == set()

    asyncio.run(run())
    expected = "busy" if full else "status 200" if state_of == "live" else ""
    assert outcomes(caplog) == [expected or "not permitted"]


def test_hidden_accounts_and_routes_have_one_reply(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)

    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client, bare = server.client(PRIMARY), server.client()
            replies = set()
            wrong: list[dict[str, Any]] = [
                {"account": "other", "text": "x"},
                {"account": "", "text": "x"},
                {"account": ["primary"], "text": "x"},
                {"text": "x"},
                {"account": "other", "wrong": 1},
            ]
            for arguments in wrong:
                stream = await server.request(client, *private_post(**arguments))
                assert stream.status == 404
                replies.add(stream.reply)
            # Without a grant for the plugin the body is not even read.
            for candidate, path in (
                (bare, SEND),
                (client, "/api/v1/operations/imap:search"),
                (client, "/api/v1/operations/echo"),
                (client, "/api/v1/operations/echo:send/"),
                (client, "/api/v1/enrollment/requests"),
                (client, "/api/v1/native/control"),
            ):
                stream = await server.request(candidate, *private_post(path, **OWN))
                assert stream.status == 404 and len(stream.parts) == 1, path
                replies.add(stream.reply)
            for path in (
                "/api/v1/plugins/imap",
                "/api/v1/operations/imap:search",
                "/api/v1/nothing",
                "/health",
            ):
                stream = await server.request(
                    client, f"GET {path} HTTP/1.1\r\nHost: a\r\n\r\n".encode()
                )
                assert stream.status == 404
                replies.add(stream.reply)
            assert len(replies) == 1 and not server.plugin.calls
            # An own account still gets the usual validation.
            stream = await server.request(client, *private_post(account="primary"))
            assert stream.status == 422 and b"text" in stream.reply

    asyncio.run(run())
    assert set(outcomes(caplog)) == {"status 404", "status 422"}


@pytest.mark.parametrize("change", ["grant", "deny", "other-grant", "failed"])
@pytest.mark.parametrize("moment", ["body", "entry", "plugin"])
def test_taking_access_away_stops_a_request_at_every_point(
    tmp_path, monkeypatch, caplog, moment, change
):
    caplog.set_level(logging.INFO)
    validated = threading.Event()
    original = services._validate_operation_arguments

    def validate(*args):
        assert validated.wait(10)
        return original(*args)

    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client = server.client(PRIMARY)
            other = server.client(PRIMARY)
            query(
                server.path,
                "INSERT INTO enrollment_grants VALUES (?, 'echo', 'second')",
                client.enrollment_id,
            )
            body = asyncio.Event()
            if moment != "body":
                body.set()
            if moment == "entry":
                monkeypatch.setattr(services, "_validate_operation_arguments", validate)
            else:
                validated.set()
            if moment == "plugin":
                server.plugin.finish.clear()
            stream = server.start(client, *private_post(**OWN), wait=body)
            bystander = server.start(other, *private_post(**OWN), wait=body)
            if moment == "body":
                await until(lambda: len(server.owner.tokens) == 2)
            elif moment == "entry":
                await until(
                    lambda: [len(t.grants) for t in server.owner.tokens] == [1, 1]
                )
            else:
                await until(lambda: len(server.plugin.calls) == 2)
            if change == "deny":
                await deny(server.root, client.enrollment_id)
            elif change == "failed":
                monkeypatch.setattr(local_control, "DENIAL_SECONDS", 0.0)
                with pytest.raises(a.AuthorityError, match="not changed"):
                    await change_grant(server, "remove", client)
            else:
                grant = "echo/primary" if change == "grant" else "echo/second"
                result = await change_grant(server, "remove", client, grant)
                assert result["result"] == "removed" and result["changed"] is True
            body.set()
            validated.set()
            if moment == "plugin" and change in {"grant", "deny"}:
                # The call runs on and keeps its worker. Its output is lost.
                await stream.finished()
                assert stream.aborted and stream.holds == 1
            server.plugin.finish.set()
            await stream.finished()
            await bystander.finished()
            await until(lambda: not stream.holds)
            assert bystander.status == 200
            calls = len(server.plugin.calls)
            if change in {"other-grant", "failed"}:
                assert stream.status == 200 and calls == 2 and not stream.aborted
            elif moment == "body" and change == "grant":
                # No account was chosen yet, so this is an unknown account.
                assert stream.status == 404 and calls == 1
            else:
                assert stream.aborted and not stream.sent
                assert calls == (2 if moment == "plugin" else 1)
            await until(lambda: server.owner.tokens == set())

    asyncio.run(run())
    refused = change in {"grant", "deny"}
    if refused and not (moment == "body" and change == "grant"):
        assert sorted(outcomes(caplog)) == ["access removed", "status 200"]


@pytest.mark.parametrize("change", ["grant", "deny"])
def test_one_change_stops_every_connection_of_a_client(
    tmp_path, monkeypatch, caplog, change
):
    """Two connections wait for a body, two before the plugin and two in it."""
    caplog.set_level(logging.INFO)
    validated, original = threading.Event(), services._validate_operation_arguments

    def validate(*args):
        if args[2]["text"] == "entry":
            assert validated.wait(60)
        return original(*args)

    monkeypatch.setattr(services, "_validate_operation_arguments", validate)

    async def run():
        async with PrivateServer(tmp_path, monkeypatch, workers=12).running() as server:
            server.gates.append(validated)
            client, other = server.client(PRIMARY), server.client(PRIMARY)
            server.plugin.finish.clear()
            body = asyncio.Event()
            server.gates.append(cast(Any, body))

            def start(candidate, text, wait=None):
                parts = private_post(account="primary", text=text)
                return [server.start(candidate, *parts, wait=wait) for _ in range(2)]

            reading, entering, running = [
                start(client, "body", body) + start(other, "body", body),
                start(client, "entry") + start(other, "entry"),
                start(client, "plugin") + start(other, "plugin"),
            ]
            await until(
                lambda: (
                    sorted(len(token.grants) for token in server.owner.tokens)
                    == [0] * 4 + [1] * 8
                    and len(server.plugin.calls) == 4
                )
            )
            if change == "deny":
                await deny(server.root, client.enrollment_id)
            else:
                await change_grant(server, "remove", client)
            # Before the command reports success, no connection is left to use.
            affected = entering[:2] + running[:2]
            if change == "deny":
                affected += reading[:2]
            assert all(stream.aborted for stream in affected)
            assert not any(s.aborted for s in reading[2:] + entering[2:] + running[2:])
            body.set()
            validated.set()
            # Only the calls of the other client still reach the plugin.
            await until(lambda: len(server.plugin.calls) == 8)
            assert [stream.holds for stream in running] == [1] * 4
            server.plugin.finish.set()
            for stream in reading + entering + running:
                await stream.finished()
            assert [s.status for s in reading[2:] + entering[2:] + running[2:]] == (
                [200] * 6
            )
            assert not any(stream.sent for stream in affected)
            if change == "grant":
                # They had not named an account yet, so it is now unknown.
                assert [stream.status for stream in reading[:2]] == [404] * 2
            await until(lambda: not any(s.holds for s in reading + entering + running))
            texts = [call["text"] for call in server.plugin.calls]
            assert sorted(texts) == ["body"] * 2 + ["entry"] * 2 + ["plugin"] * 4
            assert server.owner.tokens == set()

    asyncio.run(run())
    removed = 6 if change == "deny" else 4
    assert outcomes(caplog).count("access removed") == removed


@pytest.mark.parametrize(
    "change", ["grant", "deny", "other-grant", "failed", "disconnect"]
)
def test_eight_blocked_calls_keep_their_workers_until_they_end(
    tmp_path, monkeypatch, caplog, change
):
    caplog.set_level(logging.INFO)

    async def run():
        async with PrivateServer(tmp_path, monkeypatch, workers=8).running() as server:
            client, other = server.client(PRIMARY), server.client(PRIMARY)
            query(
                server.path,
                "INSERT INTO enrollment_grants VALUES (?, 'echo', 'second')",
                client.enrollment_id,
            )
            server.plugin.finish.clear()
            parts = private_post(**OWN)
            streams = [server.start(client, *parts) for _ in range(8)]
            await until(lambda: len(server.plugin.calls) == 8)
            # The change needs none of these workers.
            if change == "deny":
                await deny(server.root, client.enrollment_id)
            elif change == "disconnect":
                for stream in streams:
                    stream.abort()
            elif change == "failed":
                # The row is deleted, but a reader keeps the commit waiting.
                before, original = (
                    state(server.path, client.enrollment_id),
                    live._change,
                )
                deleted = []

                def change_row(*args, **options):
                    result = original(*args, **options)
                    deleted.append(result["changed"])
                    return result

                with (
                    monkeypatch.context() as patch,
                    closing(sqlite3.connect(server.path, isolation_level=None)) as db,
                ):
                    patch.setattr(live, "_change", change_row)
                    patch.setattr(local_control, "DENIAL_SECONDS", 3.0)
                    db.execute("BEGIN")
                    db.execute("SELECT * FROM enrollments").fetchall()
                    with pytest.raises(a.AuthorityError, match="not changed"):
                        await change_grant(server, "remove", client)
                assert deleted == [True] and server.owner.barrier is None
                assert state(server.path, client.enrollment_id) == before
                permission = live.read_permission(server.root, server.owner, client)
                assert PRIMARY in permission.grants
            else:
                grant = "echo/primary" if change == "grant" else "echo/second"
                await change_grant(server, "remove", client, grant)
            ended = change in {"grant", "deny", "disconnect"}
            assert [stream.aborted for stream in streams] == [ended] * 8
            if ended:
                for stream in streams:
                    await stream.finished()
            # Each call really runs on. Its token can do nothing any more, but it
            # stays, like the worker, until the call ends.
            tokens = [stream.token for stream in streams]
            assert server.owner.tokens == set(tokens) and len(tokens) == 8
            assert [token.ended for token in tokens] == [ended] * 8
            assert len(server.work._bridges) == 8
            # So nobody else gets its worker, and the
            # slot of its connection is not free either.
            for candidate in (client, other):
                assert not (await server.request(candidate)).sent
            assert len(server.work._pool._pending) == 8
            assert [stream.holds for stream in streams] == [1] * 8
            server.plugin.finish.set()
            for stream in streams:
                await stream.finished()
            await until(lambda: not any(stream.holds for stream in streams))
            assert [s.status for s in streams] == [None if ended else 200] * 8
            # Everything works again, and no call was repeated.
            await until(lambda: not server.work._pool._pending)
            await until(lambda: not server.work._bridges)
            assert len(server.plugin.calls) == 8 and server.owner.tokens == set()
            assert (await server.request(other)).status == 200
            expected = {"grant": 404, "deny": None}.get(change, 200)
            assert (await server.request(client)).status == expected

    asyncio.run(run())
    assert outcomes(caplog).count("busy") == 2
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize("change", ["grant", "deny"])
def test_connection_that_ends_before_the_change_never_reaches_the_plugin(
    tmp_path, monkeypatch, change
):
    """Its worker still runs, so the change still finds its token."""
    bound, go_on = threading.Event(), threading.Event()
    original = services._validate_operation_arguments

    def validate(*args):
        bound.set()
        assert go_on.wait(10)
        return original(*args)

    monkeypatch.setattr(services, "_validate_operation_arguments", validate)

    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client = server.client(PRIMARY)
            stream = server.start(client, *private_post(**OWN))
            assert await asyncio.to_thread(bound.wait, 10)
            stream.token.end()
            if change == "deny":
                await deny(server.root, client.enrollment_id)
            else:
                await change_grant(server, "remove", client)
            assert server.owner.barrier is None and stream.token.revoked
            go_on.set()
            await stream.finished()
            assert not server.plugin.calls and not stream.sent
            await until(lambda: server.owner.tokens == set())

    asyncio.run(run())


def test_closed_carrier_starts_no_call_before_its_connection_has_ended(
    tmp_path, monkeypatch, caplog
):
    """A carrier closes first. Its token learns of the end a moment later."""
    caplog.set_level(logging.INFO)
    enter = live.Token.enter

    async def entering(token):
        token._carrier.closed = True
        assert not token.ended
        await enter(token)

    monkeypatch.setattr(live.Token, "enter", entering)

    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            stream = server.start(server.client(PRIMARY), *private_post(**OWN))
            await stream.finished()
            assert not server.plugin.calls and not stream.sent

    asyncio.run(run())
    assert outcomes(caplog) == ["no reply"]


def test_request_that_meets_a_barrier_ends_as_busy(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)

    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client = server.client(PRIMARY)
            server.plugin.finish.clear()
            stream = server.start(client, *private_post(**OWN))
            assert await asyncio.to_thread(server.plugin.entered.wait, 10)
            server.owner.barrier = (client.enrollment_id, PRIMARY)
            server.plugin.finish.set()
            await stream.finished()
            assert not stream.sent and stream.aborted
            server.owner.barrier = None  # The change was rolled back.
            assert (await server.request(client)).status == 200

    asyncio.run(run())
    assert outcomes(caplog) == ["busy", "status 200"]


def test_barrier_of_a_grant_refuses_the_call_as_busy():
    async def run():
        owner, carrier = live.Coordinator(), fake_carrier()
        grants = [PRIMARY, ("echo", "second"), ("imap", "primary")]
        token = owner.admit("one", owner.epoch("one"), carrier, grants)
        # An account that is not configured is no account, also with a grant.
        assert not await token.bind("echo", "primary", [])
        assert not token.grants
        assert await token.bind("echo", "primary", grants)
        assert await token.bind("imap", "primary", grants)
        for barrier in (("two", None), ("one", ("echo", "second"))):
            owner.barrier = barrier
            token.check()
            await token.enter()
        for barrier in (("one", None), ("one", PRIMARY), ("one", ("imap", "primary"))):
            owner.barrier = barrier
            with pytest.raises(ValueError):
                token.check()
            with pytest.raises(OperationError) as refused:
                await token.enter()
            assert refused.value.transient == "yes"
        # A rollback gives everything back.
        owner.barrier = None
        token.check()
        # A token depends on every grant that it uses.
        token.lose(("echo", "second"))
        assert not carrier.closed and not await token.bind("echo", "second", grants)
        token.lose(("imap", "primary"))
        assert carrier.closed and token.revoked

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["database", "epoch"])
def test_busy_or_stale_admission_closes_without_a_reply(
    tmp_path, monkeypatch, caplog, committing, reason
):
    caplog.set_level(logging.INFO)

    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client, release = server.client(PRIMARY), threading.Event()
            if reason == "database":
                monkeypatch.setattr(a, "READ_TIMEOUT", 0.05)
                release = committing(server.path)
            else:
                original = native_http.read_permission

                def stale(root, owner, candidate):
                    permission = original(root, owner, candidate)
                    owner._epochs[candidate.enrollment_id] = 1
                    return permission

                monkeypatch.setattr(native_http, "read_permission", stale)
            stream = await server.request(client)
            assert not stream.sent and not server.plugin.calls
            release.set()

    asyncio.run(run())
    assert outcomes(caplog) == ["busy"]


CHUNKED = f"POST {SEND} HTTP/1.1\r\nHost: a\r\nTransfer-Encoding: chunked\r\n\r\n"


def test_client_that_breaks_the_rules_is_no_failure_of_the_server(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)

    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client = server.client(PRIMARY)
            for parts in (
                (b"nonsense\r\n\r\n",),
                (b"GET / HTTP/1.0\r\n\r\n",),
                (private_post(**OWN)[0], b"{}" * 99),
                (CHUNKED.encode(), b"zz\r\n"),
                (SSL.Error("bad record"),),
            ):
                assert not (await server.request(client, *parts)).sent

    asyncio.run(run())
    assert outcomes(caplog) == ["no reply"] * 5
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_contact_is_stored_once_an_hour_by_every_kind_of_request(tmp_path, monkeypatch):
    attempts = []
    original = live.refresh_contact

    def refresh(*args):
        attempts.append(args)
        return original(*args)

    monkeypatch.setattr(native_http, "refresh_contact", refresh)

    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client, bare = server.client(PRIMARY), server.client()
            discovery = b"GET /api/v1/plugins HTTP/1.1\r\nHost: a\r\n\r\n"
            for candidate, parts, status in (
                (client, private_post(**OWN), 200),
                (client, (discovery,), 200),
                (bare, private_post(**OWN), 404),
            ):
                server.age(candidate, 3500)
                recent = server.contact(candidate)
                attempts.clear()
                assert (await server.request(candidate, *parts)).status == status
                assert not attempts  # It does not even ask for the writer.
                assert server.contact(candidate) == recent
                server.age(candidate, 200)
                epoch = server.owner.epoch(candidate.enrollment_id)
                before = int(time.time())
                streams = [server.start(candidate, *parts) for _ in range(4)]
                for stream in streams:
                    await stream.finished()
                assert [s.status for s in streams] == [status] * 4
                contact, cutoff, revision = server.contact(candidate)
                assert before <= contact <= time.time() and revision == 1
                assert cutoff == contact + live.INACTIVITY
                assert server.owner.epoch(candidate.enrollment_id) == epoch

    asyncio.run(run())


@pytest.mark.parametrize("later", ["free", "busy", "newer", "denied", "cancelled"])
def test_contact_is_tried_once_more_after_the_request(tmp_path, monkeypatch, later):
    attempts = []
    original = live.refresh_contact

    def refresh(*args):
        attempts.append((args[3], original(*args)))
        return attempts[-1][1]

    monkeypatch.setattr(native_http, "refresh_contact", refresh)

    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client = server.client(PRIMARY)
            server.age(client, 7200)
            old = server.contact(client)
            server.plugin.finish.clear()
            with server.owner.writer():
                stream = server.start(client, *private_post(**OWN))
                assert await asyncio.to_thread(server.plugin.entered.wait, 10)
                ((contact, stored),) = attempts
                assert stored is False and server.contact(client) == old
                if later == "busy":
                    server.plugin.finish.set()
                    await stream.finished()
            if later == "newer":
                query(
                    server.path,
                    "UPDATE enrollments SET last_contact=?, inactive_after=?",
                    contact + 5,
                    contact + 5 + live.INACTIVITY,
                )
            if later == "denied":
                query(server.path, "UPDATE enrollments SET denied=1")
            if later == "cancelled":
                assert stream.task is not None
                stream.task.cancel()
                await stream.finished()
            changed = server.contact(client)
            server.plugin.finish.set()
            await stream.finished()
            await until(lambda: not stream.holds)
            assert stream.status == (None if later == "cancelled" else 200)
            # Both attempts have the time of the live check.
            assert attempts == [(contact, False), (contact, later != "busy")]
            if later in {"free", "cancelled"}:
                changed = (contact, contact + live.INACTIVITY, 1)
            assert server.contact(client) == changed

    asyncio.run(run())


def test_contact_never_renews_an_ended_enrollment(tmp_path):
    root, _, path = setup(tmp_path)
    enrollment = ids_of(enroll(root)[0])[3]
    owner, now = live.coordinator(root), int(time.time())
    query(path, "UPDATE enrollments SET last_contact=1, inactive_after=?", now - 1)
    before = path.read_bytes()
    assert live.refresh_contact(root, owner, enrollment, now) is True
    assert path.read_bytes() == before


def test_grant_commands(tmp_path, monkeypatch, capsys):
    def command(server, action, enrollment, grant="echo/primary"):
        code = main(
            ["enrollment", "grant", action, "--json", "--state-dir", str(server.root)]
            + ["--enrollment-id", enrollment, "--grant", grant]
        )
        output = capsys.readouterr()
        return (json.loads(output.out) if code == 0 else output.err), code

    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client = server.client()
            enrollment = client.enrollment_id

            async def step(*args):
                return (await asyncio.to_thread(command, server, *args))[0]

            def stored():
                return query(
                    server.path, "SELECT plugin, account FROM enrollment_grants"
                )

            for changed, text in ((True, "added"), (False, "already granted")):
                reply = await step("add", enrollment)
                assert (reply["changed"], reply["result"]) == (changed, text)
                assert "do not restrict the existing API" in reply["notice"]
                assert server.contact(client)[2] == 2 and stored() == [PRIMARY]
            assert (await server.request(client)).status == 200
            for changed, text in ((True, "removed"), (False, "no such grant found")):
                reply = await step("remove", enrollment)
                assert (reply["changed"], reply["result"]) == (changed, text)
                assert server.contact(client)[2] == 3 and stored() == []
            assert (await server.request(client)).status == 404
            # This account was granted once and then left the configuration.
            query(
                server.path,
                "INSERT INTO enrollment_grants VALUES (?, 'echo', 'gone')",
                enrollment,
            )
            assert "not configured" in await step("add", enrollment, "echo/gone")
            assert stored() == [("echo", "gone")]
            (row,) = cast(Any, live.list_enrolled(server.root, {})["enrollments"])
            assert row["grants"] == ["echo/gone"]
            calls = len(server.plugin.calls)
            gone = private_post(account="gone", text="x")
            for parts in (gone, private_post(**OWN)):
                stream = await server.request(client, *parts)
                # No usable account for this plugin, so no body either.
                assert stream.status == 404 and len(stream.parts) == 1
            assert len(server.plugin.calls) == calls
            assert (await step("remove", enrollment, "echo/gone"))["changed"] is True
            assert stored() == []
            for action in ("add", "remove"):
                unknown = await step(action, str(uuid4()))
                assert "no client has this enrollment ID" in unknown
                for wrong in ("echo", "echo/a/b"):
                    assert "PLUGIN/ACCOUNT" in await step(action, enrollment, wrong)
            # A grant is one more writer. It never works beside another.
            with server.owner.writer():
                assert "busy" in await step("add", enrollment)
            assert stored() == []
            await deny(server.root, enrollment)
            await step("add", enrollment)
            assert not (await server.request(client)).sent

    asyncio.run(run())
    for actions in ([], ["add"], ["remove"]):
        with pytest.raises(SystemExit):
            main(["enrollment", "grant", *actions, "--help"])
        assert "do not restrict the existing API" in " ".join(
            capsys.readouterr().out.split()
        )


def test_removal_and_denial_commit_against_continuous_requests(tmp_path, monkeypatch):
    # Every request stores its contact, so the writer is busy all the time.
    monkeypatch.setattr(live, "CONTACT_INTERVAL", -1)
    monkeypatch.setattr(a, "READ_TIMEOUT", 10)  # A test machine can be slow.

    async def run():
        async with PrivateServer(tmp_path, monkeypatch, workers=32).running() as server:
            client, other = server.client(PRIMARY), server.client(PRIMARY)
            phase = "granted"
            seen: set[tuple[str, Any]] = set()

            async def repeat(candidate):
                while phase != "stop":
                    before = phase
                    stream = await server.request(candidate)
                    if candidate is other:
                        assert stream.status == 200
                    elif before == phase:
                        seen.add((phase, stream.status))

            tasks = [asyncio.create_task(repeat(client)) for _ in range(4)]
            tasks += [asyncio.create_task(repeat(other)) for _ in range(2)]
            await until(lambda: ("granted", 200) in seen)
            # During a change, a request may already get no reply.
            phase = "changing"
            assert (await change_grant(server, "remove", client))["changed"] is True
            phase = "removed"
            await until(lambda: any(p == "removed" for p, _ in seen))
            phase = "changing"
            await deny(server.root, client.enrollment_id)
            phase = "denied"
            await until(lambda: any(p == "denied" for p, _ in seen))
            await asyncio.sleep(0.1)
            phase = "stop"
            await asyncio.gather(*tasks)
            assert {status for p, status in seen if p == "removed"} == {404}
            assert {status for p, status in seen if p == "denied"} == {None}

    asyncio.run(run())


@pytest.mark.parametrize("waited", [0, 1, 2])
def test_cutoff_that_passes_during_the_read_gives_no_access(
    tmp_path, monkeypatch, waited
):
    """The clock is read after the database, which can make a request wait."""
    root, _, path = setup(tmp_path)
    raw, *_ = enroll(root, [PRIMARY])
    ids, fields = enrollment_receipt.result_fields(raw)
    client = AccessCandidate(
        ids[0], ids[2], ids[3], hashlib.sha256(fields[4]).hexdigest()
    )
    ((cutoff,),) = query(path, "SELECT inactive_after FROM enrollments")
    now = cutoff - 1
    original = a._reader

    @contextmanager
    def slow(database):
        nonlocal now
        with original(database) as db:
            now += waited
            yield db

    monkeypatch.setattr(a, "_reader", slow)
    monkeypatch.setattr(live, "time", SimpleNamespace(time=lambda: now + 0.9))
    owner = live.coordinator(root)
    if waited == 0:
        assert live.read_permission(root, owner, client).contact == cutoff - 1
    else:
        with pytest.raises(live.NotPermitted):
            live.read_permission(root, owner, client)


def test_failed_contact_never_ends_the_request(tmp_path, monkeypatch, caplog):
    def broken(*_args):
        raise RuntimeError("private detail")

    monkeypatch.setattr(live, "_writable", broken)
    owner = live.Coordinator()
    assert live.refresh_contact(tmp_path, owner, "one", 1) is True
    assert "private detail" not in caplog.text
    with owner.writer():
        pass


def test_real_server_shows_the_native_log_line():
    """In a process of its own, because pytest installs log handlers."""
    script = """
import sys, types, uvicorn
from arbiter_server import main, native_http
def run(app, **options):
    assert options['log_config'] is None
    native_http.LOGGER.info('native request: enrollment %s: %s', 'ID', 'status 200')
    native_http.LOGGER.debug('hidden')
uvicorn.run = run
server = types.SimpleNamespace(app=None, host='', port=0, ssl_certfile='', ssl_keyfile='',
    websocket_protocol=None, http_protocol=None, max_headers_bytes=1)
for _ in range(2):
    main._run_server(server, 'https')
"""
    done = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[2] / "src")},
    )
    assert done.returncode == 0, done.stderr
    lines = done.stderr.splitlines()
    assert len(lines) == 2 and not done.stdout
    assert all(
        line.endswith("native request: enrollment ID: status 200") for line in lines
    )


def test_removal_makes_only_older_snapshots_of_its_client_stale(tmp_path, monkeypatch):
    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client, other = server.client(PRIMARY), server.client(PRIMARY)
            read = live.read_permission
            old = [read(server.root, server.owner, c) for c in (client, other)]
            # Nothing changes, so nothing gets stale.
            await change_grant(server, "remove", client, "echo/unknown")
            await change_grant(server, "add", client)
            carrier = fake_carrier()
            server.owner.admit(client.enrollment_id, old[0].epoch, carrier).end()
            await change_grant(server, "remove", client)
            with pytest.raises(a.AuthorityBusy):
                server.owner.admit(client.enrollment_id, old[0].epoch, carrier)
            server.owner.admit(other.enrollment_id, old[1].epoch, carrier).end()
            new = read(server.root, server.owner, client)
            assert new.grants == frozenset() and old[0].grants == {PRIMARY}
            server.owner.admit(client.enrollment_id, new.epoch, carrier).end()

    asyncio.run(run())


def test_removal_shares_the_waiting_place_with_denial(tmp_path, monkeypatch):
    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client = server.client(PRIMARY)
            with server.owner.writer():
                removal = asyncio.create_task(change_grant(server, "remove", client))
                await until(lambda: server.owner.denial_waits)
                with pytest.raises(a.AuthorityError, match="waiting"):
                    await deny(server.root, client.enrollment_id)
                with pytest.raises(a.AuthorityError, match="busy"):
                    await change_grant(server, "add", client)
            assert (await removal)["result"] == "removed"

    asyncio.run(run())


def reply_with(status=200, body=b"", more=False, **headers):
    async def app(_scope, _receive, send):
        pairs = [(k.replace("_", "-").encode(), v) for k, v in headers.items()]
        await send({"type": "http.response.start", "status": status, "headers": pairs})
        await send({"type": "http.response.body", "body": body, "more_body": more})

    return app


def then_fail(app=None):
    async def failing(scope, receive, send):
        if app is not None:
            await app(scope, receive, send)
        raise LookupError("private-text")

    return failing


def after_body(app):
    async def reading(scope, receive, send):
        while (await receive())["more_body"]:
            pass
        await app(scope, receive, send)

    return reading


async def silent(_scope, _receive, _send):
    """It returns, but it never replies."""


async def twice(scope, receive, send):
    await reply_with()(scope, receive, send)
    await reply_with(500)(scope, receive, send)


async def unsupported(_scope, _receive, send):
    await send({"type": "http.response.trailers"})


async def reads(_scope, receive, send):
    while (await receive())["type"] != "http.disconnect":
        pass
    # As a framework does when it did not expect this.
    await reply_with(500)(_scope, receive, send)


ENDED = "status 200, then connection ended"
# What happens, the outcome in the log, and whether the log also has an error.
OUTCOMES: dict[str, Any] = {
    "reply": (reply_with(), "status 200", False),
    "handled-failure": (reply_with(500), "status 500", False),
    "reported-failure": (then_fail(reply_with(500)), "status 500", True),
    "second-reply": (twice, "status 200", True),
    "failure": (then_fail(), "error", True),
    "failure-in-reply": (
        then_fail(reply_with(more=True)),
        "status 200, then error",
        True,
    ),
    "no-reply": (silent, "error", True),
    "half-a-reply": (reply_with(more=True), "status 200, then error", True),
    "wrong-message": (unsupported, "error", True),
    "large-header": (reply_with(x_large=b"x" * 100_000), "error", True),
    "wrong-length": (
        reply_with(body=b"ab", content_length=b"1"),
        "status 200, then error",
        True,
    ),
    "client-gone": (reads, "no reply", False),
    "client-gone-in-reply": (reply_with(body=b"x" * 50_000), ENDED, False),
    "cut-after-header": (reply_with(), ENDED, False),
    "tls-too-slow": (reply_with(body=b"x" * 50_000), ENDED, False),
    "deadline-passed": (after_body(reply_with(body=b"x")), ENDED, False),
    "no-thread": (reply_with(), "error", True),
    "damaged-state": (reply_with(), "error", True),
    "broken-database": (reply_with(), "error", True),
}


@pytest.mark.parametrize("case", OUTCOMES)
def test_outcome_names_who_ended_the_request(tmp_path, monkeypatch, caplog, case):
    caplog.set_level(logging.INFO)
    app, outcome, error = OUTCOMES[case]

    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client = server.client(PRIMARY)
            server.serve = native_http.private_requests(
                server.root,
                app,
                server.work,
                NativeTransportLimitsConfig(),
                max_body=1 << 20,
            )
            head, body = private_post(**OWN)
            parts = [head, body]
            if case == "client-gone":
                parts = [head, body[:3]]
            elif case == "damaged-state":
                (server.root / g.ACTIVE).write_bytes(b"{}")
            elif case == "broken-database":
                query(server.path, "ALTER TABLE enrollment_grants RENAME TO lost")
            stream = server.start(client, *parts)
            if case == "no-thread":

                def start(**_options):
                    raise RuntimeError("private-text")

                monkeypatch.setattr(
                    blocking, "threading", SimpleNamespace(Thread=start)
                )
            elif case == "deadline-passed":

                def set_deadline(_seconds):
                    if stream.sent:  # Its timer comes only a moment later.
                        raise ValueError

                monkeypatch.setattr(stream, "set_deadline", set_deadline)
            elif case == "cut-after-header":
                first = stream.write

                async def only_header(data):
                    await first(data)
                    raise ValueError  # In the wait that follows.

                monkeypatch.setattr(stream, "write", only_header)
            elif case in {"client-gone-in-reply", "tls-too-slow"}:
                original, writes = stream.write, []

                async def write(data):
                    writes.append(data)
                    if len(writes) == 3:  # The header and one piece are sent.
                        raise TimeoutError if case == "tls-too-slow" else ValueError
                    await original(data)

                monkeypatch.setattr(stream, "write", write)
            await stream.finished()
            await until(lambda: not stream.holds and not server.owner.tokens)
            assert stream.closed is (outcome in {"status 200", "status 500"})

    asyncio.run(run())
    assert outcomes(caplog) == [outcome]
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == error and "private-text" not in caplog.text


@pytest.mark.parametrize("moment", ["entry", "plaintext", "reply", "end"])
def test_log_says_how_far_a_reply_was_when_a_change_met_it(
    tmp_path, monkeypatch, caplog, moment
):
    """A change meets the request before the plugin, in the reply, or after it."""
    caplog.set_level(logging.INFO)

    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client = server.client(PRIMARY)
            stream = server.start(client, *private_post(**OWN))
            barrier = (client.enrollment_id, PRIMARY)
            enter, close, write = live.Token.enter, stream.close, stream.write

            async def entering(token):
                if len(server.owner.tokens) and token.grants:
                    server.owner.barrier = barrier
                try:
                    await enter(token)
                finally:
                    server.owner.barrier = None  # It was rolled back.

            async def writing(data):
                server.owner.barrier = barrier if stream.sent else None
                await write(data)

            send = native_http._PrivateRequest.send

            async def sending(private, message):
                if message["type"] == "http.response.body":
                    server.owner.barrier = barrier
                await send(private, message)

            async def encrypting(data):
                server.owner.barrier = None  # It is rolled back in this time.
                await write(data)

            async def closing_():
                server.owner.barrier = barrier
                await close()

            if moment == "entry":
                monkeypatch.setattr(live.Token, "enter", entering)
            elif moment == "plaintext":
                monkeypatch.setattr(native_http._PrivateRequest, "send", sending)
                monkeypatch.setattr(stream, "write", encrypting)
            elif moment == "reply":
                monkeypatch.setattr(stream, "write", writing)
            else:
                monkeypatch.setattr(stream, "close", closing_)
            await stream.finished()
            server.owner.barrier = None
            assert not server.plugin.calls if moment == "entry" else server.plugin.calls
            assert stream.aborted is (moment != "entry")
            assert stream.closed is (moment == "entry")
            return stream.status

    status = asyncio.run(run())
    # The complete reply was sent before its goodbye met the change.
    complete = moment in {"entry", "end"}
    after = "" if complete else ", then busy"
    assert outcomes(caplog) == [f"status {status}{after}"]


def test_native_log_line_has_only_the_enrollment_and_the_outcome(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)

    async def run():
        async with PrivateServer(tmp_path, monkeypatch).running() as server:
            client = server.client(PRIMARY)
            for account in ("primary", "hidden-account"):
                await server.request(
                    client, *private_post(account=account, text="private-text")
                )
            await deny(server.root, client.enrollment_id)
            await server.request(client)
            return client

    client = asyncio.run(run())
    lines = [r.getMessage() for r in caplog.records if r.name.endswith("native_http")]
    assert lines == [
        f"native request: enrollment {client.enrollment_id}: {outcome}"
        for outcome in ("status 200", "status 404", "not permitted")
    ]
    for private in ("private-text", "hidden-account", client.certificate_sha256):
        assert private not in caplog.text


def test_a_read_during_a_rollback_is_busy():
    for code, expected in (
        (sqlite3.SQLITE_BUSY_TIMEOUT, a.AuthorityBusy),
        (sqlite3.SQLITE_READONLY_ROLLBACK, a.AuthorityBusy),
        (sqlite3.SQLITE_READONLY, sqlite3.OperationalError),
    ):
        error = sqlite3.OperationalError("synthetic")
        error.sqlite_errorcode = code
        with pytest.raises(expected), live._reporting_busy("busy"):
            raise error

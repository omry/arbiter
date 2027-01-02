from __future__ import annotations

import atexit
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
from typing import Any, cast

import pytest

from arbiter_server.errors import OperationError


@pytest.fixture
def private_windows_test_parent(tmp_path: Path) -> None:
    make_private(tmp_path)


def make_private(tmp_path: Path) -> None:
    """Prepare a parent directory as an operator does. Only Windows needs it."""
    if os.name != "nt":
        return
    from arbiter_server.file_protection import ensure_runtime_config_permissions
    from arbiter_server.file_protection.windows import _windows_file_security

    security = _windows_file_security(tmp_path)
    owner_sid = security.owner_sid
    assert owner_sid is not None
    allowed = {owner_sid, "S-1-5-18", "S-1-5-32-544"}
    # Use real, inheritable ACLs. Python/pytest's special 0o700 Owner Rights ACE
    # is not an operator-prepared private parent under Arbiter's allowlist.
    subprocess.run(
        [
            "icacls",
            str(tmp_path),
            "/inheritance:r",
            "/grant:r",
            f"*{owner_sid}:(OI)(CI)F",
            "*S-1-5-18:(OI)(CI)F",
            "*S-1-5-32-544:(OI)(CI)F",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    for sid in sorted({ace.sid for ace in security.access_aces} - allowed):
        subprocess.run(
            ["icacls", str(tmp_path), "/remove:g", f"*{sid}"],
            check=True,
            capture_output=True,
            text=True,
        )
    ensure_runtime_config_permissions(config_dir=tmp_path, env_file=None)


@pytest.fixture
def tmp_path(tmp_path_factory):
    # Unix socket addresses include the full path; keep native tests portable.
    if os.name == "nt":
        yield tmp_path_factory.mktemp("test")
    else:
        directory = tempfile.TemporaryDirectory(prefix="arbiter-", dir="/tmp")
        atexit.register(directory.cleanup)
        yield Path(directory.name).resolve()


def enrolled_app(app: Any, root: Path, grants: Iterable[tuple[str, str]]) -> Any:
    """Call the private application of ``app`` as one enrolled client.

    The enrollment and its grants are real rows of a temporary authority at
    ``root``. Only the encrypted connection is left out. Health stays public.
    """
    from arbiter_server import authority, enrollment_receipt, live_authority
    from arbiter_server.credentials import AccessCandidate
    from server.tests.unit.test_enrollment_live import enroll

    recovery = root.parent.parent / "operator.json"
    if not recovery.exists():  # A test can build its server twice.
        make_private(recovery.parent)
        authority.initialize_authority(root, recovery_file=recovery)
    root = authority._root(root, create=False)
    raw, *_ = enroll(root, tuple(grants))
    ids, fields = enrollment_receipt.result_fields(raw)
    client = AccessCandidate(
        ids[0], ids[2], ids[3], hashlib.sha256(fields[4]).hexdigest()
    )
    live = live_authority.coordinator(root)
    refusals: list[OperationError] = []

    @asynccontextmanager
    async def admitted() -> AsyncIterator[Any]:
        entered = False
        try:
            async with app.state.http_work.admit() as work:
                entered = True
                yield work
        except OperationError as full:
            if not entered:
                refusals.append(full)
            raise

    async def call(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/v1/"):
            await app(scope, receive, send)
            return
        carrier = SimpleNamespace(closed=False, token=None, abort=lambda: None)
        async with admitted() as work:
            permission = await work.run(
                lambda _bridge: live_authority.read_permission(root, live, client)
            )
            token = live.admit(
                client.enrollment_id,
                permission.epoch,
                cast(Any, carrier),
                permission.grants,
            )
            try:
                caller = live_authority.Caller(
                    client.server_id,
                    client.agent_id,
                    client.enrollment_id,
                    client.certificate_sha256,
                    token,
                )
                await app.state.private_application(
                    {**scope, "arbiter.work": work, "arbiter.caller": caller},
                    receive,
                    send,
                )
            finally:
                token.end()

    call.state, call.router = app.state, app.router  # type: ignore[attr-defined]
    # A socket test sees only Uvicorn's 500, which any failure causes.
    call.refusals = refusals  # type: ignore[attr-defined]
    return call

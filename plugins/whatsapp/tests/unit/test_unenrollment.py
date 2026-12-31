from contextlib import contextmanager
import json
import subprocess
import sys
import threading
import time

import pytest

from arbiter_server.errors import OperationError
from arbiter_server.services import ServiceRuntimeContext
from arbiter_server.storage import PluginStorage
from arbiter_whatsapp import WhatsAppRuntime
from arbiter_whatsapp import state as state_module
from arbiter_whatsapp.state import reference_key
from arbiter_whatsapp.transport import ProviderResponse, failure
from plugins.whatsapp.tests.unit.test_enrollment import (
    administrator,
    operator_prepared_windows_parent,  # noqa: F401
    page,
)

FIRST = "whatsapp/first"


def no_output(value):
    pytest.fail(f"unexpected operator output: {value}")


def no_secret():
    pytest.fail("credential requested")


def enrolled(tmp_path):
    challenge = []
    admin, store, provider, clock = administrator(
        tmp_path, [ProviderResponse(204), lambda: page(text=challenge[-1])]
    )
    admin.run("enroll", FIRST, lambda: "old-token", challenge.append)
    provider.calls.clear()
    return admin, store, provider, clock


HOLDER = """
import sys
from pathlib import Path
from arbiter_server.storage import PluginStorage
from arbiter_whatsapp.state import StateStore
state = StateStore(PluginStorage(plugin_name="whatsapp", root=Path(sys.argv[1])))
with state.lock(sys.argv[2]):
    print("held", flush=True)
    sys.stdin.readline()
"""


@contextmanager
def lock_in_other_process(store, name):
    process = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(store.state.path.parent), name],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert process.stdin is not None and process.stdout is not None
    try:
        assert process.stdout.readline() == "held\n"
        yield process
    finally:
        process.stdin.close()
        assert process.wait(timeout=10) == 0
        process.stdout.close()


def binding_file(store, reference=FIRST):
    return store.state.path / "bindings" / (reference_key(reference) + ".json")


def observe_and_reply(store):
    store.state.commit_poll(
        "provider-1", 0, 5, [("m-1", "user:123", 1000, "text")], False, 30, 2000
    )
    store.state.reserve_reply("provider-1", "m-1", "user:123", "digest")
    store.state.finish_reply("provider-1", "m-1", "accepted", {"delivery": "accepted"})


def test_unenroll_removes_only_the_credential(tmp_path):
    admin, store, provider, _ = enrolled(tmp_path)
    observe_and_reply(store)
    stale = store.state.path / "bindings"
    stale = stale / f".pending-{reference_key(FIRST)}-{'a' * 32}.json"
    stale.write_bytes(binding_file(store).read_bytes())
    stale.chmod(0o600)
    result = admin.run("unenroll", FIRST, no_secret, no_output)
    assert result == {"status": "unbound", "action": "unenroll", "result": "changed"}
    assert not stale.exists() and not provider.calls
    record = json.loads(binding_file(store).read_bytes())
    assert record["state"] == "unbound" and record["token"] is None
    assert record["provider_id"] == "provider-1"
    for path in store.state.path.rglob("*"):
        assert path.is_dir() or b"old-token" not in path.read_bytes()
    with pytest.raises(OperationError) as error:
        store.bound(FIRST)
    assert error.value.domain_code == "account_not_enrolled"
    again = admin.run("unenroll", FIRST, no_secret, no_output)
    assert again["result"] == "unchanged"
    with pytest.raises(OperationError) as error:
        admin.run("replace", FIRST, no_secret, no_output)
    assert error.value.domain_code == "account_not_enrolled"


def test_reenrollment_keeps_history_and_requires_the_same_identity(tmp_path):
    admin, store, provider, _ = enrolled(tmp_path)
    observe_and_reply(store)
    admin.run("unenroll", FIRST, no_secret, no_output)
    before = binding_file(store).read_bytes()
    provider.responses = [page(provider="provider-2")]
    with pytest.raises(OperationError) as error:
        admin.run("enroll", FIRST, lambda: "other-token", no_output)
    assert error.value.domain_code == "replacement_identity_mismatch"
    assert binding_file(store).read_bytes() == before
    # The retained identity cannot move to another account either.
    provider.responses = [page()]
    with pytest.raises(OperationError) as error:
        admin.run("enroll", "whatsapp/second", lambda: "token", no_output)
    assert error.value.domain_code == "provider_already_bound"
    challenge = []
    provider.responses = [
        page(),
        ProviderResponse(204),
        lambda: page(2, text=challenge[-1]),
    ]
    admin.run("enroll", FIRST, lambda: "new-token", challenge.append)
    assert store.bound(FIRST).token == "new-token"
    assert store.state.poll_offset("provider-1", None, False) == 5
    assert store.state.reserve_reply("provider-1", "m-1", "user:123", "digest") == (
        "accepted",
        {"delivery": "accepted"},
    )


@pytest.mark.parametrize("fault", ["absent", "malformed", "unexpected", "old-version"])
def test_unenroll_without_a_valid_binding_needs_recovery(tmp_path, fault):
    admin, store, _, _ = enrolled(tmp_path)
    path = binding_file(store)
    if fault == "absent":
        path.unlink()
    elif fault == "malformed":
        path.write_bytes(b"{}")
    elif fault == "unexpected":
        (path.parent / "notes.txt").write_text("unexpected")
    else:
        record = json.loads(path.read_bytes())
        path.write_text(json.dumps({**record, "schema_version": 1}))
    before = {p.name: p.read_bytes() for p in path.parent.iterdir()}
    with pytest.raises(OperationError) as error:
        admin.run("unenroll", FIRST, no_secret, no_output)
    assert error.value.domain_code == "recovery_required"
    assert error.value.replay == "unsafe"
    assert {p.name: p.read_bytes() for p in path.parent.iterdir()} == before


@pytest.mark.parametrize(
    "action,held",
    [
        ("enroll", ".poll"),
        ("replace", ".poll"),
        ("unenroll", ".poll"),
        ("unenroll", ".send"),
    ],
)
def test_busy_account_is_unchanged_with_clear_guidance(tmp_path, action, held):
    admin, store, provider, _ = enrolled(tmp_path)
    before = binding_file(store).read_bytes()
    with lock_in_other_process(store, reference_key(FIRST) + held):
        with pytest.raises(OperationError) as error:
            admin.run(action, FIRST, no_secret, no_output)
    assert error.value.code == "conflict"
    assert error.value.domain_code == "account_busy"
    assert error.value.transient == "yes" and "Stop the server" in error.value.message
    assert binding_file(store).read_bytes() == before and not provider.calls


def test_uncertain_unenroll_never_restores_the_token(tmp_path, monkeypatch):
    from arbiter_whatsapp import credentials

    admin, store, _, _ = enrolled(tmp_path)
    original = credentials._publish

    def published_then_failed(pending, target):
        original(pending, target)
        raise OSError("synthetic flush failure")

    with monkeypatch.context() as patch:
        patch.setattr(credentials, "_publish", published_then_failed)
        with pytest.raises(OperationError) as error:
            admin.run("unenroll", FIRST, no_secret, no_output)
    assert error.value.domain_code == "recovery_required"
    assert b"old-token" not in binding_file(store).read_bytes()
    assert admin.run("unenroll", FIRST, no_secret, no_output)["result"] == "unchanged"


def test_replacement_needs_one_response_from_the_same_account(tmp_path):
    admin, store, provider, _ = enrolled(tmp_path)
    provider.responses = [page()]
    admin.run("replace", FIRST, lambda: "new-token", no_output)
    assert len(provider.calls) == 1
    assert store.bound(FIRST).token == "new-token"


def test_empty_replacement_scan_needs_an_explicit_forward_check(tmp_path):
    admin, store, provider, _ = enrolled(tmp_path)
    provider.responses = [ProviderResponse(204)]
    with pytest.raises(OperationError) as error:
        admin.run("replace", FIRST, lambda: "new-token", no_output)
    assert error.value.domain_code == "replacement_identity_unproved"
    assert len(provider.calls) == 1 and store.bound(FIRST).token == "old-token"


@pytest.mark.parametrize(
    "responses,expected",
    [
        ([ProviderResponse(204), page()], None),
        ([page(provider="provider-2")], "replacement_identity_mismatch"),
        ([ProviderResponse(204)] * 3, "replacement_verification_inconclusive"),
        ([ProviderResponse(200, b"{}"), page()], "invalid_response"),
        ([ProviderResponse(500), page()], "provider_unavailable"),
    ],
)
def test_forward_verification_is_bounded_and_read_only(tmp_path, responses, expected):
    admin, store, provider, clock = enrolled(tmp_path)
    output = []
    provider.responses = [ProviderResponse(204), *responses]
    started = clock.now()

    def run():
        return admin.run(
            "replace", FIRST, lambda: "new-token", output.append, forward_verify=True
        )

    if expected is None:
        assert run()["status"] == "ready"
        assert store.bound(FIRST).token == "new-token"
    else:
        with pytest.raises(OperationError) as error:
            run()
        assert error.value.domain_code == expected
        assert store.bound(FIRST).token == "old-token"
    assert output == ["Send any new message to your agent in WhatsApp now."]
    forward = [query for _, query in provider.calls[1:]]
    assert 1 <= len(forward) <= 3 and clock.now() - started <= 65
    assert all(q == {"offset": 0, "limit": 100, "timeout": 15} for q in forward)
    with store.state.database() as db:
        assert db.execute("SELECT normal_offset FROM agents").fetchone() == (None,)


def test_forward_verification_belongs_only_to_replacement(tmp_path):
    admin, _, provider, _ = enrolled(tmp_path)
    for action in ("enroll", "unenroll"):
        with pytest.raises(OperationError) as error:
            admin.run(action, FIRST, no_secret, no_output, forward_verify=True)
        assert error.value.domain_code == "unsupported_administration"
    assert not provider.calls


def test_administrative_scan_reduces_an_oversized_page(tmp_path):
    admin, store, provider, clock = enrolled(tmp_path)
    limits = []

    def request(method, path, credential, **kwargs):
        limits.append((clock.now(), kwargs["query"]["limit"]))
        if kwargs["query"]["limit"] > 1:
            raise failure("upstream_protocol_error", "response_too_large")
        return page()

    provider.request = request
    admin.run("replace", FIRST, lambda: "new-token", no_output)
    assert [limit for _, limit in limits] == [100, 25, 1]
    assert all(b - a >= 4.1 for (a, _), (b, _) in zip(limits, limits[1:]))
    assert store.bound(FIRST).token == "new-token"


def test_invalid_token_is_reported_as_a_credential_problem(tmp_path):
    admin, store, provider, _ = enrolled(tmp_path)
    rejected = ProviderResponse(400, b'{"error":{"code":100}}')
    provider.responses = [rejected]
    with pytest.raises(OperationError) as error:
        admin.run("replace", FIRST, lambda: "bad-token", no_output)
    assert error.value.domain_code == "credential_rejected"
    provider.responses = [rejected]
    runtime = WhatsAppRuntime(
        {"first": {"credential": FIRST}},
        {"default": {}},
        ServiceRuntimeContext(
            dependencies={
                "plugin_storage": PluginStorage(plugin_name="whatsapp", root=tmp_path),
                "whatsapp_client": provider,
            }
        ),
    )
    result = runtime.test_accounts()["first"]
    assert result["status"] == "failed" and "credential" in result["message"]


def test_another_account_using_the_root_only_delays_an_operation(tmp_path):
    _, store, _, _ = enrolled(tmp_path)
    with lock_in_other_process(store, "root-binding") as process:

        def release():
            assert process.stdin is not None
            process.stdin.write("\n")
            process.stdin.flush()

        timer = threading.Timer(0.3, release)
        timer.start()
        started = time.monotonic()
        with store.state.lock("root-binding"):
            waited = time.monotonic() - started
        timer.join()
    assert 0.1 < waited < state_module.ROOT_LOCK_WAIT


def test_root_lock_wait_is_bounded(tmp_path, monkeypatch):
    _, store, _, _ = enrolled(tmp_path)
    monkeypatch.setattr(state_module, "ROOT_LOCK_WAIT", 0.1)
    with lock_in_other_process(store, "root-binding"):
        with pytest.raises(OperationError) as error:
            with store.state.lock("root-binding"):
                pass
    assert error.value.domain_code == "account_busy"


def runtime_for(tmp_path, provider):
    return WhatsAppRuntime(
        {"first": {"credential": FIRST}},
        {"default": {}},
        ServiceRuntimeContext(
            dependencies={
                "plugin_storage": PluginStorage(plugin_name="whatsapp", root=tmp_path),
                "whatsapp_client": provider,
            }
        ),
    )


def test_never_enrolled_account_says_so(tmp_path):
    _, _, provider, _ = administrator(tmp_path, [])
    runtime = runtime_for(tmp_path, provider)
    with pytest.raises(OperationError) as error:
        runtime.authorize("receive_updates", "first")
    assert error.value.domain_code == "account_not_enrolled"
    assert "not enrolled" in runtime.test_accounts()["first"]["message"]
    assert not list(tmp_path.iterdir()) and not provider.calls


def test_enrollment_finishes_an_empty_store_after_a_crash(tmp_path):
    challenge = []
    admin, store, _, _ = administrator(
        tmp_path, [ProviderResponse(204), lambda: page(text=challenge[-1])]
    )
    store.state.root(create=True)
    empty = store.state.path / "state.sqlite"
    empty.touch(mode=0o600)
    empty.chmod(0o600)
    admin.run("enroll", FIRST, lambda: "token", challenge.append)
    assert store.bound(FIRST).token == "token"


def test_failed_first_enrollment_token_can_be_removed(tmp_path, monkeypatch):
    from arbiter_whatsapp import credentials

    challenge = []
    admin, store, _, _ = administrator(
        tmp_path, [ProviderResponse(204), lambda: page(text=challenge[-1])]
    )

    def fail(pending, target):
        raise OSError("synthetic")

    with monkeypatch.context() as patch:
        patch.setattr(credentials, "_publish", fail)
        with pytest.raises(OperationError):
            admin.run("enroll", FIRST, lambda: "stale-token", challenge.append)
    directory = store.state.path / "bindings"
    assert len(list(directory.iterdir())) == 1
    with pytest.raises(OperationError) as error:
        admin.run("unenroll", FIRST, no_secret, no_output)
    assert error.value.domain_code == "recovery_required"
    assert not list(directory.iterdir())


def test_invalid_token_during_enrollment_publishes_nothing(tmp_path):
    rejected = ProviderResponse(400, b'{"error":{"code":100}}')
    admin, store, _, _ = administrator(tmp_path, [rejected])
    with pytest.raises(OperationError) as error:
        admin.run("enroll", FIRST, lambda: "bad-token", no_output)
    assert error.value.domain_code == "credential_rejected"
    assert store.optional(FIRST) is None


def test_startup_check_does_not_fail_while_an_agent_receives_updates(tmp_path):
    _, store, provider, _ = enrolled(tmp_path)
    runtime = WhatsAppRuntime(
        {"first": {"credential": FIRST}},
        {"default": {}},
        ServiceRuntimeContext(
            dependencies={
                "plugin_storage": PluginStorage(plugin_name="whatsapp", root=tmp_path),
                "whatsapp_client": provider,
            }
        ),
    )
    calls = len(provider.calls)
    with lock_in_other_process(store, reference_key(FIRST) + ".poll"):
        result = runtime.test_accounts()["first"]
    assert result["status"] == "skipped" and "in use" in result["message"]
    assert len(provider.calls) == calls

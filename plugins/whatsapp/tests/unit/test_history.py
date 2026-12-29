import sqlite3
from types import SimpleNamespace

import pytest

from arbiter_server.errors import OperationError
from arbiter_server.services import (
    ConfigCheckError,
    OperationCatalog,
    RuntimeRegistry,
    ServicePluginContext,
    ServiceRuntimeContext,
)
from arbiter_server.storage import PluginStorage
from arbiter_whatsapp import WhatsAppRuntime, WhatsAppServicePlugin
from arbiter_whatsapp import state as state_module
from arbiter_whatsapp.config import validate_config
from arbiter_whatsapp.transport import ProviderResponse, WriteNotSubmitted, failure
from plugins.whatsapp.tests.unit.test_messages import invoke, success
from plugins.whatsapp.tests.unit.test_updates import (
    configured,  # noqa: F401
    envelope,
    message,
    poll,
    response,
)
from arbiter_whatsapp.updates import receive_updates

DAY = 86400
NOW = 1_800_000_000


def at(timestamp, *, id="inbound-1"):
    return {**message(id=id), "timestamp": str(timestamp)}


def page(cursor, *messages):
    return response(envelope(cursor, messages=list(messages)))


def restart(runtime, provider, *, now=NOW, **account):
    """Build a new serving process on the same private state."""
    storage = PluginStorage(plugin_name="whatsapp", root=runtime.state.path.parent)
    fresh = WhatsAppRuntime(
        {"first": {"credential": "whatsapp/first", **account}},
        {"default": {}},
        ServiceRuntimeContext(
            dependencies={
                "plugin_storage": storage,
                "whatsapp_client": provider,
                "whatsapp_now": lambda: now,
            }
        ),
    )
    catalog = OperationCatalog(
        [WhatsAppServicePlugin()],
        ServicePluginContext(RuntimeRegistry({"whatsapp": fresh})),
        max_account_preview_limit=8,
        max_operation_preview_limit=8,
    )
    return fresh, catalog


def rows(runtime):
    with runtime.state.database() as db:
        return SimpleNamespace(
            sources=[
                row[0]
                for row in db.execute("SELECT message_id FROM sources ORDER BY 1")
            ],
            replies=dict(db.execute("SELECT message_id, state FROM replies")),
            cutoff=db.execute("SELECT history_cutoff FROM agents").fetchone()[0],
        )


def assert_unanswerable(catalog, provider, message_id):
    calls = len(provider.calls)
    with pytest.raises(OperationError) as error:
        invoke(catalog, reply_to_message_id=message_id)
    assert error.value.domain_code == "unknown_reply_source"
    assert "history_days" in error.value.message
    assert len(provider.calls) == calls


@pytest.mark.parametrize("value", [True, "30", 1.5, 0, -1, 3651, None])
def test_invalid_history_days_fails_before_readiness(value):
    with pytest.raises(ConfigCheckError):
        validate_config(
            {"first": {"credential": "whatsapp/first", "history_days": value}},
            {"default": {}},
        )


def test_history_days_default_and_bounds():
    def configured_days(**account):
        accounts, _ = validate_config(
            {"first": {"credential": "whatsapp/first", **account}}, {"default": {}}
        )
        return accounts["first"].history_days

    assert configured_days() == 30
    assert configured_days(history_days=1) == 1
    assert configured_days(history_days=3650) == 3650


def test_expired_history_is_deleted_and_stays_readable(configured):  # noqa: F811
    runtime, provider, _ = configured
    runtime, catalog = restart(runtime, provider)
    old = at(NOW - 40 * DAY, id="old")
    provider.responses = [page(1, old), success()]
    poll(catalog, offset=0)
    assert invoke(catalog, reply_to_message_id="old")["delivery"] == "accepted"
    provider.responses = [page(2, at(NOW, id="new")), page(1, old)]
    poll(catalog)
    assert rows(runtime).sources == ["new"] and rows(runtime).replies == {}
    replayed = poll(catalog, offset=0, replay=True)["updates"][0]
    value = replayed["entry"][0]["changes"][0]["value"]
    assert value["messages"][0]["text"] == {"body": "Hello"}
    assert rows(runtime).sources == ["new"]
    # The deleted reply is refused. It is never submitted a second time.
    assert_unanswerable(catalog, provider, "old")


def test_empty_poll_deletes_after_the_window_is_shortened(configured):  # noqa: F811
    runtime, provider, _ = configured
    runtime, catalog = restart(runtime, provider)
    provider.responses = [page(1, at(NOW - 5 * DAY, id="older"), at(NOW, id="new"))]
    poll(catalog, offset=0)
    runtime, catalog = restart(runtime, provider, history_days=2)
    provider.responses = [ProviderResponse(204)]
    poll(catalog)
    assert rows(runtime).sources == ["new"]


def test_window_changes_never_readmit_a_deleted_message(configured):  # noqa: F811
    runtime, provider, _ = configured
    runtime, catalog = restart(runtime, provider)
    older = at(NOW - 5 * DAY, id="older")
    provider.responses = [page(1, older, at(NOW, id="new"))]
    poll(catalog, offset=0)
    runtime, catalog = restart(runtime, provider, history_days=2)
    provider.responses = [ProviderResponse(204)]
    poll(catalog)
    cutoff = rows(runtime).cutoff
    assert cutoff == NOW - 2 * DAY
    for now in (NOW, NOW - 900 * DAY, NOW + 900 * DAY):
        runtime, catalog = restart(runtime, provider, now=now, history_days=3650)
        provider.responses = [page(1, older)]
        poll(catalog, offset=0, replay=True)
        assert rows(runtime).sources == ["new"]
        assert rows(runtime).cutoff == cutoff
        assert_unanswerable(catalog, provider, "older")


def test_future_timestamp_expires_nothing_inside_the_window(configured):  # noqa: F811
    runtime, provider, _ = configured
    runtime, catalog = restart(runtime, provider, history_days=1)
    future = at(NOW + 5000 * DAY, id="future")
    recent = at(NOW - DAY + 60, id="recent")
    provider.responses = [page(1, recent, future)] + [page(1, future)] * 3
    poll(catalog, offset=0)
    for _ in range(3):
        poll(catalog, offset=0, replay=True)
    assert rows(runtime).sources == ["future", "recent"]
    assert rows(runtime).cutoff == NOW - DAY


@pytest.mark.parametrize(
    "bad", ["-1", "+1", "01", "1" * 40, str(NOW * 1000), "", "1.5", 123, None]
)
def test_invalid_timestamp_is_only_an_unsupported_message(  # noqa: F811
    configured, bad
):
    runtime, provider, _ = configured
    runtime, catalog = restart(runtime, provider)
    broken = {**message(id="broken"), "timestamp": bad}
    provider.responses = [page(4, broken, at(NOW, id="good")), page(5, at(NOW))]
    result = poll(catalog, offset=0)
    messages = result["updates"][0]["entry"][0]["changes"][0]["value"]["messages"]
    assert messages[0] == {
        "id": "broken",
        "from": "user:creator",
        "type": "unsupported",
        "unsupported": {"category": "projection_failed"},
    }
    assert rows(runtime).sources == ["good"]
    assert rows(runtime).cutoff == NOW - 30 * DAY
    assert_unanswerable(catalog, provider, "broken")
    # A later readable copy becomes an ordinary, answerable source.
    provider.responses = [page(5, at(NOW, id="broken"))]
    poll(catalog)
    assert rows(runtime).sources == ["broken", "good"]


def test_pending_reply_survives_expiry_and_records_its_result(  # noqa: F811
    configured, monkeypatch
):
    runtime, provider, _ = configured
    runtime, catalog = restart(runtime, provider)
    provider.responses = [page(1, at(NOW - 40 * DAY))]
    poll(catalog, offset=0)

    def submit(method, path, credential, **kwargs):
        # A concurrent poll expires this source while the send is in flight.
        with monkeypatch.context() as patch:
            patch.setattr(provider, "request", lambda *a, **k: page(2, at(NOW, id="n")))
            poll(catalog)
        assert rows(runtime).replies == {"inbound-1": "pending"}
        return success()

    with monkeypatch.context() as patch:
        patch.setattr(provider, "request", submit)
        assert invoke(catalog)["delivery"] == "accepted"
    assert rows(runtime).replies == {"inbound-1": "accepted"}
    assert invoke(catalog)["idempotency_replayed"] is True
    provider.responses = [ProviderResponse(204)]
    poll(catalog)
    assert rows(runtime).sources == ["n"]
    assert_unanswerable(catalog, provider, "inbound-1")


def test_released_reservation_on_expired_source_is_not_reused(  # noqa: F811
    configured, monkeypatch
):
    runtime, provider, _ = configured
    runtime, catalog = restart(runtime, provider)
    provider.responses = [page(1, at(NOW - 40 * DAY))]
    poll(catalog, offset=0)

    def refuse(method, path, credential, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(provider, "request", lambda *a, **k: page(2, at(NOW, id="n")))
            poll(catalog)
        raise WriteNotSubmitted(
            "upstream_unavailable",
            "synthetic",
            plugin="whatsapp",
            domain_code="transport_failed",
        )

    with monkeypatch.context() as patch:
        patch.setattr(provider, "request", refuse)
        with pytest.raises(WriteNotSubmitted):
            invoke(catalog)
    assert "inbound-1" in rows(runtime).sources
    assert_unanswerable(catalog, provider, "inbound-1")


def test_deletion_is_batched_and_waiting_rows_are_unanswerable(  # noqa: F811
    configured, monkeypatch
):
    monkeypatch.setattr(state_module, "DELETE_BATCH", 2)
    runtime, provider, _ = configured
    runtime, catalog = restart(runtime, provider)
    old = [at(NOW - 40 * DAY + i, id=f"old-{i}") for i in range(5)]
    provider.responses = [page(1, *old), page(2, at(NOW, id="new"))]
    poll(catalog, offset=0)
    poll(catalog)
    assert rows(runtime).sources == ["new", "old-2", "old-3", "old-4"]
    assert_unanswerable(catalog, provider, "old-4")
    # The first poll of a new process finishes the remaining batches.
    runtime, catalog = restart(runtime, provider)
    provider.responses = [ProviderResponse(204)]
    poll(catalog)
    assert rows(runtime).sources == ["new"]


def test_only_the_first_poll_trims_every_configured_account(  # noqa: F811
    configured, monkeypatch
):
    runtime, provider, _ = configured
    runtime, catalog = restart(runtime, provider)
    provider.responses = [page(1, at(NOW - 5 * DAY, id="older"), at(NOW, id="new"))]
    poll(catalog, offset=0)
    runtime.bindings.publish("whatsapp/second", "provider-2", "token", previous=None)
    current = runtime.bindings.snapshot("whatsapp/first")
    runtime.bindings.publish("whatsapp/first", "provider-1", None, previous=current)
    fresh = WhatsAppRuntime(
        {
            "first": {"credential": "whatsapp/first", "history_days": 1},
            "second": {"credential": "whatsapp/second"},
        },
        {"default": {}},
        ServiceRuntimeContext(
            dependencies={
                "plugin_storage": PluginStorage(
                    plugin_name="whatsapp", root=runtime.state.path.parent
                ),
                "whatsapp_client": provider,
                "whatsapp_now": lambda: NOW,
            }
        ),
    )
    before = rows(fresh)
    provider.responses = [ProviderResponse(204)]
    fresh.test_accounts()  # config check --live
    assert rows(fresh) == before
    catalog = OperationCatalog(
        [WhatsAppServicePlugin()],
        ServicePluginContext(RuntimeRegistry({"whatsapp": fresh})),
        max_account_preview_limit=8,
        max_operation_preview_limit=8,
    )

    def request(*args, **kwargs):
        assert rows(fresh).sources == ["new"]  # Trimmed before provider I/O.
        return ProviderResponse(204)

    provider.request = request
    catalog.invoke_operation(
        "whatsapp:receive_updates", {"account": "second", "offset": 0}
    )
    # Only the first poll of a process trims.
    calls = []
    original = fresh.state.trim_history

    def trim(*args):
        calls.append(args)
        original(*args)

    monkeypatch.setattr(fresh.state, "trim_history", trim)
    catalog.invoke_operation("whatsapp:receive_updates", {"account": "second"})
    assert not calls


def test_removed_account_is_trimmed_after_it_is_added_back(configured):  # noqa: F811
    runtime, provider, _ = configured
    runtime, catalog = restart(runtime, provider)
    provider.responses = [page(1, at(NOW - 5 * DAY, id="older"), at(NOW, id="new"))]
    poll(catalog, offset=0)
    runtime.bindings.publish("whatsapp/second", "provider-2", "token", previous=None)
    provider.request = lambda *args, **kwargs: ProviderResponse(204)

    def serve(accounts):
        fresh = WhatsAppRuntime(
            accounts,
            {"default": {}},
            ServiceRuntimeContext(
                dependencies={
                    "plugin_storage": PluginStorage(
                        plugin_name="whatsapp", root=runtime.state.path.parent
                    ),
                    "whatsapp_client": provider,
                    "whatsapp_now": lambda: NOW,
                }
            ),
        )
        receive_updates(fresh, "second", 0)

    second = {"credential": "whatsapp/second"}
    serve({"second": second})
    assert rows(runtime).sources == ["new", "older"]
    serve(
        {"second": second, "back": {"credential": "whatsapp/first", "history_days": 1}}
    )
    assert rows(runtime).sources == ["new"]


def test_full_storage_never_submits_an_unreserved_reply(  # noqa: F811
    configured, monkeypatch
):
    runtime, provider, _ = configured
    runtime, catalog = restart(runtime, provider)
    provider.responses = [page(1, at(NOW))]
    poll(catalog, offset=0)
    calls = len(provider.calls)
    original = sqlite3.connect

    class Full(sqlite3.Connection):
        def commit(self):
            raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(
            sqlite3, "connect", lambda *a, **k: original(*a, **k, factory=Full)
        )
        with pytest.raises(OperationError) as error:
            invoke(catalog)
    assert error.value.domain_code == "storage_exhausted"
    assert len(provider.calls) == calls and rows(runtime).replies == {}


def test_busy_database_is_transient(configured, monkeypatch):  # noqa: F811
    runtime, provider, catalog = configured

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", locked)
        with pytest.raises(OperationError) as error:
            poll(catalog, offset=0)
    assert error.value.domain_code == "private_state_busy"
    assert error.value.transient == "yes" and not provider.calls


def test_account_has_no_lifetime_message_limit(configured):  # noqa: F811
    runtime, provider, _ = configured
    largest = 0
    for day in range(60):
        batch = [
            (f"m-{day}-{i}", "user:creator", NOW + day * DAY, "text")
            for i in range(1000)
        ]
        runtime.state.commit_poll(
            "provider-1", day, day + 1, batch, False, 5, NOW + day * DAY
        )
        with runtime.state.database() as db:
            count = db.execute("SELECT COUNT(*) FROM sources").fetchone()[0]
        largest = max(largest, count)
    assert largest == 6000
    _, catalog = restart(runtime, provider, now=NOW + 60 * DAY, history_days=5)
    provider.responses = [page(61, at(NOW + 60 * DAY, id="next")), success()]
    assert poll(catalog)["next_offset"] == 61
    assert invoke(catalog, reply_to_message_id="next")["delivery"] == "accepted"


def test_full_database_recovers_after_shortening_history(  # noqa: F811
    configured, monkeypatch
):
    runtime, provider, _ = configured
    monkeypatch.setattr(state_module, "MAX_DATABASE_BYTES", 256 * 1024)
    day = 0
    with pytest.raises(OperationError) as error:
        while True:
            batch = [
                (f"m-{day}-{i}-" + "x" * 200, "user:creator", NOW + day * DAY, "text")
                for i in range(50)
            ]
            runtime.state.commit_poll(
                "provider-1", day, day + 1, batch, False, 3650, NOW + day * DAY
            )
            day += 1
    assert error.value.to_dict()["error"]["domain_code"] == "storage_exhausted"
    assert "history_days" in error.value.message and day > 3
    with runtime.state.database() as db:
        assert db.execute("SELECT normal_offset FROM agents").fetchone() == (day,)
        kept = db.execute("SELECT COUNT(*) FROM sources").fetchone()[0]
    assert kept == day * 50
    runtime, catalog = restart(runtime, provider, now=NOW + day * DAY, history_days=1)
    provider.responses = [page(day + 1, at(NOW + day * DAY, id="after"))]
    assert poll(catalog)["next_offset"] == day + 1


def test_oversized_page_reduces_limit_and_stays_bounded(configured):  # noqa: F811
    _, provider, catalog = configured
    limits = []

    def request(method, path, credential, **kwargs):
        limits.append(kwargs["query"]["limit"])
        if kwargs["query"]["limit"] > fits:
            raise failure("upstream_protocol_error", "response_too_large")
        return page(7, at(NOW))

    provider.request = request
    fits = 25
    assert poll(catalog, offset=0)["next_offset"] == 7
    assert limits == [100, 25]
    limits.clear()
    fits = 0
    with pytest.raises(OperationError) as error:
        poll(catalog)
    assert error.value.domain_code == "page_too_large"
    assert limits == [100, 25, 1]


def test_empty_first_page_at_nonzero_offset_is_unverified(configured):  # noqa: F811
    runtime, provider, catalog = configured
    provider.responses = [
        ProviderResponse(204),
        page(9, at(NOW)),
        ProviderResponse(204),
    ]
    with pytest.raises(OperationError) as error:
        poll(catalog, offset=5)
    assert error.value.domain_code == "cursor_unverified"
    assert error.value.transient == "yes"
    assert runtime.state.poll_offset("provider-1", 5, False) == 5
    assert poll(catalog, offset=5)["next_offset"] == 9
    assert poll(catalog)["next_offset"] == 9


def test_malformed_contact_and_status_do_not_block_the_page(configured):  # noqa: F811
    runtime, provider, catalog = configured
    data = envelope(messages=[], statuses=[{"id": "s-1", "status": "secret-canary"}])
    data["entry"][0]["changes"][0]["value"]["contacts"] = [{"wa_id": 1}]
    provider.responses = [response(data)]
    value = poll(catalog, offset=0)["updates"][0]["entry"][0]["changes"][0]["value"]
    assert value["contacts"] == []
    assert value["statuses"] == [
        {
            "id": "s-1",
            "status": "unsupported",
            "unsupported": {"category": "projection_failed"},
        }
    ]
    assert rows(runtime).sources == []


def test_older_state_version_needs_explicit_recovery(configured):  # noqa: F811
    runtime, provider, catalog = configured
    with sqlite3.connect(runtime.state.path / "state.sqlite") as db:
        db.execute("PRAGMA user_version=1")
    with pytest.raises(OperationError) as error:
        poll(catalog, offset=0)
    assert error.value.domain_code == "recovery_required"
    assert error.value.replay == "unsafe" and not provider.calls

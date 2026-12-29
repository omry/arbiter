from itertools import product
import hashlib
import json

import pytest

from arbiter_server.artifacts import ArtifactConsumed, ArtifactStore
from arbiter_server.errors import OperationError
from arbiter_whatsapp.config import WhatsAppPolicy
from arbiter_whatsapp.transport import ProviderResponse, failure
from plugins.whatsapp.tests.unit.test_messages import (
    arguments,
    invoke,
    observe,
    success,
)
from plugins.whatsapp.tests.unit.test_updates import configured, response
from plugins.whatsapp.tests.unit.test_upload import upload_setup

CONTENT = b"stored bytes"
TARGET = "https://lookaside.fbsbx.com/agent/v1/media/media-1/content"
ARGS = {"account": "first", "media_id": "media-1"}


def metadata(**changes):
    return response(
        {
            "id": "media-1",
            "messaging_product": "whatsapp",
            "mime_type": "text/plain",
            "file_size": len(CONTENT),
            "sha256": hashlib.sha256(CONTENT).hexdigest(),
            "url": TARGET + "?signature=opaque-canary",
            **changes,
        }
    )


@pytest.mark.parametrize(
    "kind,part",
    [
        ("text", {"body": "one", "preview_url": False}),
        ("image", {"id": "media-1", "caption": "📷" * 1024}),
        ("video", {"id": "media-1", "caption": "\nvideo"}),
        ("document", {"id": "media-1", "caption": "report", "filename": "日" * 255}),
        ("audio", {"id": "media-1"}),
        ("sticker", {"id": "media-1"}),
    ],
)
def test_typed_send_reuses_reply_reservation(configured, kind, part):
    runtime, provider, catalog = configured
    observe(runtime)
    message = {"type": kind, kind: part, "context": {"message_id": "quoted"}}
    catalog.check_operation("whatsapp:send_message", arguments(message=message))
    assert not provider.calls
    provider.responses.append(success())
    assert invoke(catalog, message=message)["delivery"] == "accepted"
    assert invoke(catalog, message=message)["idempotency_replayed"] is True
    assert provider.calls[0][3]["json_body"] == {
        "messaging_product": "whatsapp",
        "to": "user:creator",
        **message,
    }
    for key in part:
        if key == "preview_url":
            continue
        with pytest.raises(OperationError) as error:
            invoke(catalog, message={**message, kind: {**part, key: "other"}})
        assert error.value.domain_code == "reply_payload_conflict"
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    "message",
    [
        {"type": "reaction", "reaction": {"id": "a"}},
        {"type": "image", "image": {"id": "a"}, "text": {"body": "no"}},
        {"type": "image", "video": {"id": "a"}},
        {"type": "document", "document": {}},
        {"type": "image", "image": {"id": ""}},
        {"type": "audio", "audio": {"id": "a", "caption": "no"}},
        {"type": "sticker", "sticker": {"id": "a", "caption": "no"}},
        {"type": "video", "video": {"id": "a", "filename": "no"}},
        {"type": "document", "document": {"id": "a", "filename": "x" * 256}},
        {"type": "image", "image": {"id": "a", "caption": "x" * 1025}},
        {"type": "document", "document": {"id": "a", "filename": "../unsafe"}},
        {"type": "document", "document": {"id": "a", "filename": "a\\b"}},
        {"type": "document", "document": {"id": "a", "filename": "a\x00b"}},
        {"type": "document", "document": {"id": "a", "filename": ".."}},
        {"type": "image", "image": {"link": TARGET}},
        {"type": "image", "image": {"id": "a" * 257}},
    ],
)
def test_invalid_payload_never_reserves(configured, message):
    runtime, provider, catalog = configured
    observe(runtime)
    for op in [catalog.check_operation, catalog.invoke_operation]:
        with pytest.raises(OperationError):
            op("whatsapp:send_message", arguments(message=message))
    assert not provider.calls
    with runtime.state.database() as db:
        assert db.execute("SELECT COUNT(*) FROM replies").fetchone() == (0,)


@pytest.mark.parametrize(
    "operation,effect",
    [
        ("get_media", "media_ingress"),
        ("download_media", "media_ingress"),
        ("download_media", "media_download"),
        ("delete_media", "media_delete"),
        ("send_message", "send_messages"),
        ("send_message", "media_egress"),
    ],
)
def test_each_required_effect_precedes_io(upload_setup, operation, effect):
    runtime, provider, catalog, _ = upload_setup
    observe(runtime)
    runtime.policies["default"] = WhatsAppPolicy(**{effect: False})
    args = (
        arguments(message={"type": "audio", "audio": {"id": "a"}})
        if operation == "send_message"
        else ARGS
    )
    for op in [catalog.check_operation, catalog.invoke_operation]:
        with pytest.raises(OperationError) as exc:
            op("whatsapp:" + operation, args)
        assert exc.value.code == "policy_denied"
    assert not provider.calls


MEDIA_EFFECTS = {
    "get_media": {"media_ingress"},
    "download_media": {"media_ingress", "media_download"},
    "delete_media": {"media_delete"},
    "send_message": {"send_messages", "media_egress"},
}


@pytest.mark.parametrize("operation", MEDIA_EFFECTS)
def test_every_media_policy_combination(upload_setup, operation, tmp_path):
    runtime, provider, catalog, _ = upload_setup
    observe(runtime)
    names: list[str] = sorted({e for need in MEDIA_EFFECTS.values() for e in need})
    args = (
        arguments(message={"type": "audio", "audio": {"id": "a"}})
        if operation == "send_message"
        else ARGS
    )

    calls = []

    def request(*args, **kwargs):
        calls.append(args)
        raise failure("upstream_unavailable", "synthetic")

    provider.request = request

    def artifacts():
        # Locks and private state may change. A denied call creates no artifact.
        return sorted(p for p in tmp_path.rglob("*") if "whatsapp" not in p.parts)

    files = artifacts()
    for values in product([True, False], repeat=len(names)):
        policy = dict(zip(names, values))
        runtime.policies["default"] = WhatsAppPolicy(**policy)
        allowed = all(policy[effect] for effect in MEDIA_EFFECTS[operation])
        calls.clear()
        try:
            catalog.invoke_operation("whatsapp:" + operation, args)
        except OperationError as error:
            assert (error.code == "policy_denied") is not allowed
        else:
            assert allowed
        assert len(calls) == int(allowed)
        with runtime.state.database() as db:
            # Clear a permitted attempt. A denied one must have reserved nothing.
            count = db.execute("DELETE FROM replies").rowcount
        assert count == int(allowed and operation == "send_message")
        assert artifacts() == files


@pytest.mark.parametrize("operation", ["get_media", "download_media", "delete_media"])
def test_ambiguous_media_rejection_also_names_the_credential(upload_setup, operation):
    _, provider, catalog, _ = upload_setup
    provider.responses = [ProviderResponse(400, b'{"error":{"code":100}}')]
    with pytest.raises(OperationError) as error:
        catalog.invoke_operation("whatsapp:" + operation, ARGS)
    assert error.value.domain_code == "media_unavailable"
    assert "credential" in error.value.message


@pytest.mark.parametrize(
    "bad", ["", ".", "../a", "a/b", "x?token", "a#x", "a%2fb", "a\n", "a" * 257, "é"]
)
def test_invalid_handle(configured, bad):
    _, provider, catalog = configured
    for operation in ("get_media", "download_media", "delete_media"):
        with pytest.raises(OperationError):
            catalog.invoke_operation("whatsapp:" + operation, dict(ARGS, media_id=bad))
    assert not provider.calls


def test_metadata_is_sanitized_and_does_not_require_download(configured):
    runtime, provider, catalog = configured
    runtime.policies["default"] = WhatsAppPolicy(
        media_download=False, media_delete=False
    )
    catalog.check_operation("whatsapp:get_media", ARGS)
    assert not provider.calls
    provider.responses.append(metadata(extra="private-canary"))
    result = catalog.invoke_operation("whatsapp:get_media", ARGS)
    assert result == {
        "media_id": "media-1",
        "size": len(CONTENT),
        "media_type": "text/plain",
        "sha256": hashlib.sha256(CONTENT).hexdigest(),
    }
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    "bad",
    [
        {"id": "other"},
        {"messaging_product": "other"},
        {"mime_type": "text/html"},
        {"mime_type": "audio/ogg; codecs=vorbis"},
        {"file_size": True},
        {"file_size": -1},
        {"file_size": 1.5},
        {"sha256": "z" * 64},
        {"sha256": "1" * 63},
        {"url": None},
    ],
)
def test_invalid_metadata_never_fetches_bytes(upload_setup, bad):
    _, provider, catalog, _ = upload_setup
    provider.responses.append(metadata(**bad))
    with pytest.raises(OperationError) as exc:
        catalog.invoke_operation("whatsapp:download_media", ARGS)
    assert exc.value.code == "upstream_protocol_error"
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    "url",
    [
        TARGET.replace("https:", "http:"),
        TARGET.replace(".com", ".com.attacker.invalid"),
        TARGET.replace(".com", ".com:444"),
        TARGET.replace(".com", ".com:"),
        TARGET.replace("//", "//someone@"),
        TARGET.replace(".com", ".com@else.invalid"),
        TARGET + "#",
        TARGET + "#fragment",
        TARGET + "/",
        TARGET.replace("media-1", "media-2"),
        TARGET.replace("media-1", "%252D"),
        TARGET.replace("media-1", "../media-1"),
        TARGET.replace("media-1", "%2fmedia-1"),
        TARGET.replace("agent", "other"),
        TARGET + "?s=\tcanary",
        TARGET + "?s=\\canary",
        TARGET + "?x=1#canary",
        pytest.param(TARGET + "?s=" + "x" * 8193, id="long-query"),
        TARGET + "?\n",
        " " + TARGET,
    ],
)
def test_bad_url_never_receives_credentials(upload_setup, url, capsys):
    _, provider, catalog, _ = upload_setup
    provider.responses.append(metadata(url=url))
    with pytest.raises(OperationError) as exc:
        catalog.invoke_operation("whatsapp:download_media", ARGS)
    assert len(provider.calls) == 1
    assert "canary" not in json.dumps(exc.value.to_dict())
    assert capsys.readouterr() == ("", "")


def test_download_refreshes_url_and_publishes_only_verified_bytes(
    upload_setup, tmp_path
):
    runtime, provider, catalog, store = upload_setup
    runtime.policies["default"] = WhatsAppPolicy(media_egress=False, media_delete=False)
    catalog.check_operation("whatsapp:download_media", ARGS)
    assert not provider.calls
    for i in range(2):
        query = f"?token=private-canary%2B+&x={i}&x="
        url = (
            TARGET.replace(".com/", ".com:443/").replace("media-1", "media%2D1") + query
        )
        provider.responses.extend([metadata(url=url), ProviderResponse(200, CONTENT)])
        result = catalog.invoke_operation("whatsapp:download_media", ARGS)
        assert "canary" not in json.dumps(result)
        desc = result["artifact"]
        assert (
            desc["one_time"] and desc["sha256"] == hashlib.sha256(CONTENT).hexdigest()
        )
        assert provider.calls[-1][1] == "/agent/v1/media/media-1/content" + query
        assert provider.calls[-1][3]["response_limit"] == len(CONTENT)
        assert provider.calls[-2][3]["deadline"] == provider.calls[-1][3]["deadline"]
        opts = dict(allowed_content_types={"text/plain"}, max_bytes=len(CONTENT))
        assert (
            runtime.artifacts.read_once(desc["id"], desc["url"], **opts).content
            == CONTENT
        )
        with pytest.raises(ArtifactConsumed):
            runtime.artifacts.read_once(desc["id"], desc["url"], **opts)
    assert len(provider.calls) == 4
    records = list((tmp_path / "artifacts").rglob("metadata.json"))
    assert records and all("canary" not in f.read_text() for f in records)


@pytest.mark.parametrize(
    "result",
    [
        ProviderResponse(302),
        ProviderResponse(200, CONTENT[:-1]),
        ProviderResponse(200, CONTENT + b"x"),
        ProviderResponse(200, b"z" * len(CONTENT)),
    ],
)
def test_no_publication_on_bad_download(upload_setup, result, monkeypatch):
    runtime, provider, catalog, _ = upload_setup
    monkeypatch.setattr(
        runtime.artifacts, "create", lambda **k: pytest.fail("published")
    )
    provider.responses.extend([metadata(), result])
    with pytest.raises(OperationError) as exc:
        catalog.invoke_operation("whatsapp:download_media", ARGS)
    assert exc.value.code == "upstream_protocol_error"
    assert len(provider.calls) == 2


@pytest.mark.parametrize(
    "mime_type,size,cap",
    [
        ("image/png", 5_000_001, 16_000_000),
        ("audio/ogg; codecs=opus", 16_000_001, 20_000_000),
        ("audio/ogg; codecs=opus", 500, 499),
    ],
)
def test_declared_size_bounded_before_download(
    upload_setup, mime_type, size, cap, monkeypatch
):
    _, provider, catalog, store = upload_setup
    monkeypatch.setattr(store, "_max_artifact_bytes", cap)
    provider.responses.append(metadata(mime_type=mime_type, file_size=size))
    with pytest.raises(OperationError) as exc:
        catalog.invoke_operation("whatsapp:download_media", ARGS)
    assert exc.value.code == "resource_exhausted"
    assert len(provider.calls) == 1


def test_capacity_exhaustion_returns_no_descriptor(configured, tmp_path):
    runtime, provider, catalog = configured
    runtime.artifacts = ArtifactStore(
        root=tmp_path / "artifacts",
        base_url="https://127.0.0.1:8075/api/v1/artifacts",
        max_artifact_count=1,
    ).for_plugin("whatsapp")
    runtime.artifacts.create(
        content=b"x", filename=None, content_type="text/plain", source={}
    )
    provider.responses.extend([metadata(), ProviderResponse(200, CONTENT)])
    with pytest.raises(OperationError) as exc:
        catalog.invoke_operation("whatsapp:download_media", ARGS)
    assert exc.value.code == "resource_exhausted"


@pytest.mark.parametrize("status", [400, 403, 404, 410])
@pytest.mark.parametrize("op", ["get_media", "download_media", "delete_media"])
def test_absent_or_inaccessible_indistinguishable(upload_setup, status, op):
    _, provider, catalog, _ = upload_setup
    provider.responses.append(
        ProviderResponse(status, b'{"error":{"code":100,"message":"private-canary"}}')
    )
    with pytest.raises(OperationError) as exc:
        catalog.invoke_operation("whatsapp:" + op, ARGS)
    assert (
        exc.value.domain_code == "media_unavailable"
        and exc.value.code == "upstream_rejected"
    )
    assert "canary" not in str(exc.value.to_dict())
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    "result",
    [
        response({"success": 1}),
        response({"success": False}),
        response({}),
        ProviderResponse(204),
        ProviderResponse(302),
        ProviderResponse(503),
        ProviderResponse(200, b"bad"),
    ],
)
def test_ambiguous_delete_never_claims_success_or_retries(configured, result):
    _, provider, catalog = configured
    provider.responses.append(result)
    with pytest.raises(OperationError) as exc:
        catalog.invoke_operation("whatsapp:delete_media", ARGS)
    assert exc.value.replay == "unsafe"
    assert len(provider.calls) == 1


def test_delete_only_needs_delete_policy(configured):
    runtime, provider, catalog = configured
    runtime.policies["default"] = WhatsAppPolicy(
        media_ingress=False, media_egress=False, media_download=False
    )
    catalog.check_operation("whatsapp:delete_media", ARGS)
    assert not provider.calls
    provider.responses.append(response({"success": True}))
    assert catalog.invoke_operation("whatsapp:delete_media", ARGS) == {
        "status": "deleted"
    }
    assert provider.calls[0][:2] == ("DELETE", "/agent/v1/media/media-1")

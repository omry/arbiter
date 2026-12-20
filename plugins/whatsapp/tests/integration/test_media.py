"""Exercise the catalog, real HTTP serialization and the one-time artifact store."""

import json

import pytest

from arbiter_server.errors import OperationError
from plugins.whatsapp.tests.unit.test_media import ARGS, CONTENT, TARGET, metadata
from plugins.whatsapp.tests.unit.test_messages import invoke, observe, success
from plugins.whatsapp.tests.unit.test_transport import wire_endpoint
from plugins.whatsapp.tests.unit.test_updates import configured
from plugins.whatsapp.tests.unit.test_upload import upload_setup

API = "api.whatsapp.com"
DOWNLOAD = "lookaside.fbsbx.com"
PATH = "/agent/v1/media/media-1"
AUTH = "Bearer credential-canary"


def test_catalog_media_journey(upload_setup, wire_endpoint):
    runtime, _, catalog, _ = upload_setup
    runtime.client, requests, responses, hosts = wire_endpoint
    observe(runtime)
    query = "?sig=a%2fb%2B+&part=1&part=&last"
    responses.extend(
        [
            (200, metadata().body, {}),
            (200, metadata(url=TARGET + query).body, {}),
            (200, CONTENT, {}),
            (200, success().body, {}),
            (200, b'{"success":true}', {}),
        ]
    )
    info = catalog.invoke_operation("whatsapp:get_media", ARGS)
    assert "url" not in info
    artifact = catalog.invoke_operation("whatsapp:download_media", ARGS)["artifact"]
    assert artifact["sha256"] == info["sha256"]
    assert (
        runtime.artifacts.read_once(
            artifact["id"],
            artifact["url"],
            allowed_content_types={"text/plain"},
            max_bytes=len(CONTENT),
        ).content
        == CONTENT
    )
    message = {
        "type": "document",
        "document": {"id": "media-1", "filename": "note.txt", "caption": "Résumé"},
    }
    assert invoke(catalog, message=message)["delivery"] == "accepted"
    assert invoke(catalog, message=message)["idempotency_replayed"]
    assert catalog.invoke_operation("whatsapp:delete_media", ARGS) == {
        "status": "deleted"
    }
    assert hosts == [API, API, DOWNLOAD, API, API]
    assert requests[:3] == [
        (PATH, AUTH),
        (PATH, AUTH),
        (PATH + "/content" + query, AUTH),
    ]
    path, auth, body = requests[3]
    assert (path, auth) == ("/agent/v1/messages", AUTH)
    assert json.loads(body) == {
        "messaging_product": "whatsapp",
        "to": "user:creator",
        **message,
    }
    assert requests[4] == ("DELETE", PATH, AUTH, None)
    assert not responses


def test_catalog_normalizes_stored_opus_metadata(upload_setup, wire_endpoint):
    runtime, _, catalog, _ = upload_setup
    runtime.client, requests, responses, hosts = wire_endpoint
    stored_opus = metadata(mime_type="audio/ogg; codecs=opus")
    responses.extend(
        [
            (200, stored_opus.body, {}),
            (200, stored_opus.body, {}),
            (200, CONTENT, {}),
        ]
    )

    info = catalog.invoke_operation("whatsapp:get_media", ARGS)
    artifact = catalog.invoke_operation("whatsapp:download_media", ARGS)["artifact"]

    assert info["media_type"] == "audio/ogg"
    assert "url" not in info
    assert artifact["content_type"] == "audio/ogg"
    assert artifact["size"] == len(CONTENT)
    assert artifact["sha256"] == info["sha256"]
    assert artifact["one_time"] is True
    assert (
        runtime.artifacts.read_once(
            artifact["id"],
            artifact["url"],
            allowed_content_types={"audio/ogg"},
            max_bytes=16_000_000,
        ).content
        == CONTENT
    )
    assert hosts == [API, API, DOWNLOAD]
    assert requests[2] == (PATH + "/content?signature=opaque-canary", AUTH)
    assert not responses


@pytest.mark.parametrize(
    "status,body,domain",
    [
        (302, b"", "invalid_media_response"),
        (200, CONTENT + b"!", "response_too_large"),
        (200, CONTENT[:-1], "media_content_mismatch"),
        (200, b"X" * len(CONTENT), "media_content_mismatch"),
        (
            404,
            b'{"error":{"code":100,"message":"provider-canary"}}',
            "media_unavailable",
        ),
        (429, b"limited", "provider_rate_limited"),
        (500, b"x" * 16385, "response_too_large"),
    ],
    ids=["redirect", "oversize", "short", "digest", "expired", "limited", "error-cap"],
)
def test_download_refuses_invalid_content(
    upload_setup, wire_endpoint, status, body, domain, tmp_path, capsys
):
    runtime, _, catalog, _ = upload_setup
    runtime.client, requests, responses, hosts = wire_endpoint
    responses.extend(
        [
            (200, metadata().body, {}),
            (status, body, {"Location": "https://example.invalid/canary"}),
        ]
    )
    with pytest.raises(OperationError) as exc:
        catalog.invoke_operation("whatsapp:download_media", ARGS)
    assert exc.value.domain_code == domain
    assert "canary" not in json.dumps(exc.value.to_dict())
    assert capsys.readouterr() == ("", "")
    assert hosts == [API, DOWNLOAD] and len(requests) == 2
    assert not list((tmp_path / "artifacts").rglob("metadata.json"))


def test_metadata_can_exhaust_download_budget(upload_setup, wire_endpoint):
    runtime, _, catalog, _ = upload_setup
    runtime.client, requests, responses, hosts = wire_endpoint
    runtime.clock = runtime.client.clock = lambda: 30 if requests else 0
    responses.append((200, metadata().body, {}))
    with pytest.raises(OperationError) as exc:
        catalog.invoke_operation("whatsapp:download_media", ARGS)
    assert exc.value.code == "upstream_timeout"
    assert hosts == [API]

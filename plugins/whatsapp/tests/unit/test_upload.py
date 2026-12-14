from email import policy
from email.parser import BytesParser
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
from pathlib import Path
import threading
import warnings

from PIL import Image
import pytest

from arbiter_server.artifacts import ArtifactConsumed, ArtifactStore
from arbiter_server.errors import OperationError
from arbiter_whatsapp.config import WhatsAppPolicy
from arbiter_whatsapp.media import MIME_LIMITS, upload_media, validate_image
from arbiter_whatsapp.transport import MediaUpload, ProviderResponse, failure
from plugins.whatsapp.tests.unit.test_transport import endpoint
from plugins.whatsapp.tests.unit.test_updates import configured


@pytest.fixture
def upload_setup(configured, tmp_path):
    runtime, provider, catalog = configured
    store = ArtifactStore(
        root=tmp_path / "artifacts", base_url="https://127.0.0.1:8075/api/v1/artifacts"
    )
    runtime.artifacts = store.for_plugin("whatsapp")
    return runtime, provider, catalog, store


def artifact_input(store, data=b"example", mime="text/plain"):
    descriptor = store.for_plugin("imap").create(
        content=data, filename="private-canary.txt", content_type=mime, source={}
    )
    return {"id": descriptor.id, "url": descriptor.url}


def invoke(catalog, content, media_type="text/plain"):
    return catalog.invoke_operation(
        "whatsapp:upload_media",
        {"account": "first", "content": content, "media_type": media_type},
    )


def test_catalog_upload_consumes_cross_plugin_artifact_and_returns_only_media_id(
    upload_setup,
):
    runtime, provider, catalog, store = upload_setup
    content = artifact_input(store)
    arguments = {"account": "first", "content": content, "media_type": "text/plain"}
    catalog.check_operation("whatsapp:upload_media", arguments)
    assert provider.calls == []
    provider.responses.append(
        ProviderResponse(200, b'{"id":"media-123","url":"private-canary"}')
    )
    assert invoke(catalog, content) == {"media_id": "media-123"}
    method, path, token, options = provider.calls[0]
    assert (method, path, token) == ("POST", "/agent/v1/media", "credential-canary")
    assert options["multipart"] == MediaUpload(b"example", "text/plain")
    with pytest.raises(OperationError) as error:
        invoke(catalog, content)
    assert error.value.domain_code == "artifact_unavailable"
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    "egress,send", [(False, True), (False, False), (True, False), (True, True)]
)
def test_upload_permission_and_send_independence(upload_setup, egress, send):
    runtime, provider, catalog, store = upload_setup
    runtime.policies["default"] = WhatsAppPolicy(
        media_egress=egress, send_messages=send
    )
    content = artifact_input(store)
    if egress:
        provider.responses.append(ProviderResponse(200, b'{"id":"media-1"}'))
        assert invoke(catalog, content) == {"media_id": "media-1"}
    else:
        with pytest.raises(OperationError) as error:
            invoke(catalog, content)
        assert error.value.code == "policy_denied"
        assert provider.calls == []
        assert (
            runtime.artifacts.read_once(
                content["id"],
                content["url"],
                allowed_content_types={"text/plain"},
                max_bytes=10,
            ).content
            == b"example"
        )


@pytest.mark.parametrize(
    "mime,declared,limit",
    [
        ("text/plain", "application/pdf", 100),
        ("text/html", "text/html", 100),
        ("text/plain", "text/plain", 6),
    ],
)
def test_type_and_known_size_reject_before_consumption(
    upload_setup, monkeypatch, mime, declared, limit
):
    runtime, provider, catalog, store = upload_setup
    content = artifact_input(store, mime=mime)
    if mime == "text/plain" and declared == mime:
        monkeypatch.setitem(MIME_LIMITS, mime, limit)
    with pytest.raises(OperationError):
        invoke(catalog, content, declared)
    assert provider.calls == []
    assert (
        runtime.artifacts.read_once(
            content["id"], content["url"], allowed_content_types={mime}, max_bytes=100
        ).size
        == 7
    )


@pytest.mark.parametrize(
    "response",
    [
        ProviderResponse(200, b"{}"),
        ProviderResponse(200, b'{"id":"../invalid"}'),
        ProviderResponse(200, b'{"id":"a","id":"b"}'),
        ProviderResponse(200, b"canary"),
        ProviderResponse(204),
        ProviderResponse(302),
    ],
)
def test_upload_bad_response_never_retries_and_input_remains_consumed(
    upload_setup, response, capsys
):
    runtime, provider, catalog, store = upload_setup
    content = artifact_input(store)
    provider.responses.append(response)
    with pytest.raises(OperationError) as error:
        invoke(catalog, content)
    assert error.value.replay == "unsafe"
    assert len(provider.calls) == 1
    with pytest.raises(OperationError):
        invoke(catalog, content)
    assert len(provider.calls) == 1
    assert "canary" not in json.dumps(error.value.to_dict())
    assert "canary" not in str(capsys.readouterr())


@pytest.mark.parametrize(
    "status,body,code,domain,transient",
    [
        (
            400,
            b'{"error":{"code":100}}',
            "upstream_auth_failed",
            "credential_rejected",
            "no",
        ),
        (400, b'{"error":{"code":"100"}}', "upstream_rejected", "media_rejected", "no"),
        (400, b"canary", "upstream_rejected", "media_rejected", "no"),
        (401, b"", "upstream_auth_failed", "credential_rejected", "no"),
        (403, b"", "upstream_rejected", "media_rejected", "no"),
        (409, b"", "upstream_rejected", "media_rejected", "no"),
        (413, b"", "upstream_rejected", "media_rejected", "no"),
        (415, b"", "upstream_rejected", "media_rejected", "no"),
        (422, b"", "upstream_rejected", "media_rejected", "no"),
        (429, b"", "rate_limited", "provider_rate_limited", "yes"),
        (500, b"", "upstream_unavailable", "provider_unavailable", "yes"),
    ],
)
def test_upload_refusal_consumes_once(
    upload_setup, status, body, code, domain, transient
):
    _, provider, catalog, store = upload_setup
    content = artifact_input(store)
    provider.responses.append(ProviderResponse(status, body))
    with pytest.raises(OperationError) as caught:
        invoke(catalog, content)
    error = caught.value
    assert (error.code, error.domain_code, error.transient, error.replay) == (
        code,
        domain,
        transient,
        "unsafe",
    )
    assert "canary" not in json.dumps(error.to_dict())
    with pytest.raises(OperationError) as replay:
        invoke(catalog, content)
    assert replay.value.domain_code == "artifact_unavailable"
    assert len(provider.calls) == 1


def test_transport_failure_requires_fresh_input_even_before_submission(upload_setup):
    runtime, provider, catalog, store = upload_setup
    content = artifact_input(store)
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise failure("upstream_timeout", "transport_timeout")

    runtime.client.request = fail
    with pytest.raises(OperationError) as error:
        invoke(catalog, content)
    assert error.value.replay == "unsafe" and len(calls) == 1
    with pytest.raises(OperationError):
        invoke(catalog, content)
    assert len(calls) == 1


def image_bytes(fmt="PNG", mode="RGB", size=(2, 2)):
    buffer = BytesIO()
    Image.new(mode, size).save(buffer, format=fmt)
    return buffer.getvalue()


@pytest.mark.parametrize(
    "fmt,mime", [("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp")]
)
def test_valid_image_formats_upload(upload_setup, fmt, mime):
    _, provider, catalog, store = upload_setup
    content = artifact_input(store, image_bytes(fmt), mime)
    provider.responses.append(ProviderResponse(200, b'{"id":"media-1"}'))
    assert invoke(catalog, content, mime) == {"media_id": "media-1"}


@pytest.mark.parametrize("tail", [b"", b"\xff\xd9"])
def test_truncated_jpeg_scan_consumes_without_provider_submission(upload_setup, tail):
    _, provider, catalog, store = upload_setup
    data = image_bytes("JPEG")
    marker = data.index(b"\xff\xda")
    scan_start = marker + 2 + int.from_bytes(data[marker + 2 : marker + 4], "big")
    content = artifact_input(store, data[:scan_start] + tail, "image/jpeg")
    with pytest.raises(OperationError) as error:
        invoke(catalog, content, "image/jpeg")
    assert error.value.domain_code == "invalid_media_content"
    assert error.value.replay == "unsafe"
    assert provider.calls == []
    with pytest.raises(OperationError) as error:
        invoke(catalog, content, "image/jpeg")
    assert error.value.domain_code == "artifact_unavailable"


@pytest.mark.parametrize(
    "fault", ["missing-one", "missing-four", "crc", "length", "early-end"]
)
def test_invalid_png_end_consumes_without_provider_submission(upload_setup, fault):
    _, provider, catalog, store = upload_setup
    provider.responses.append(ProviderResponse(200, b'{"id":"media-1"}'))
    data = image_bytes()
    if fault == "missing-one":
        data = data[:-1]
    elif fault == "missing-four":
        data = data[:-4]
    elif fault == "crc":
        data = data[:-1] + bytes([data[-1] ^ 1])
    elif fault == "length":
        data = data[:-12] + b"\x00\x00\x00\x01" + data[-8:]
    else:
        # A later valid-looking tail must not hide the first malformed IEND.
        data = data[:-4] + bytes(4) + data[-12:]
    content = artifact_input(store, data, "image/png")
    with pytest.raises(OperationError) as error:
        invoke(catalog, content, "image/png")
    assert error.value.domain_code == "invalid_media_content"
    assert error.value.replay == "unsafe"
    assert provider.calls == []
    with pytest.raises(OperationError) as error:
        invoke(catalog, content, "image/png")
    assert error.value.domain_code == "artifact_unavailable"


@pytest.mark.parametrize("failing_second", [False, True])
def test_overlapping_image_checks_preserve_warning_filters(monkeypatch, failing_second):
    first_entered, second_entered, first_done = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    role = threading.local()
    original_open = Image.open
    valid = image_bytes()
    invalid = bytearray(valid)
    invalid[invalid.index(b"IDAT") + 4] ^= 1

    def overlapping_open(*args, **kwargs):
        image = original_open(*args, **kwargs)
        if role.name == "first":
            first_entered.set()
            assert second_entered.wait(5)
        else:
            assert first_entered.wait(5)
            second_entered.set()
            assert first_done.wait(5)
        return image

    def check(name, content):
        role.name = name
        try:
            validate_image(content, "image/png")
            return "valid"
        except OperationError as error:
            return error.domain_code
        finally:
            if name == "first":
                first_done.set()

    monkeypatch.setattr(Image, "open", overlapping_open)
    with warnings.catch_warnings():
        warnings.simplefilter("default", Image.DecompressionBombWarning)
        before = list(warnings.filters)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(check, "first", valid)
            second = pool.submit(
                check, "second", bytes(invalid) if failing_second else valid
            )
            assert first.result(timeout=10) == "valid"
            assert second.result(timeout=10) == (
                "invalid_media_content" if failing_second else "valid"
            )
        assert warnings.filters == before


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_upload_access_failure_has_truthful_replay_guidance(
    upload_setup, monkeypatch, rollback_fails
):
    _, provider, catalog, store = upload_setup
    content = artifact_input(store)

    def fail_record(*args, **kwargs):
        raise OSError("private bookkeeping canary")

    unlink = Path.unlink

    def fail_rollback(path, *args, **kwargs):
        if path.name == "consumed" and path.parent.name == content["id"]:
            raise OSError("private rollback canary")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(store, "_record_access", fail_record)
    if rollback_fails:
        monkeypatch.setattr(Path, "unlink", fail_rollback)
    with pytest.raises(OperationError) as error:
        invoke(catalog, content)
    assert error.value.domain_code == "artifact_unavailable"
    assert error.value.replay == ("unsafe" if rollback_fails else "safe")
    assert provider.calls == []
    assert "canary" not in json.dumps(error.value.to_dict())


@pytest.mark.parametrize(
    "data",
    [
        b"not-an-image",
        image_bytes("PNG", "L"),
        image_bytes("PNG", "I;16"),
        image_bytes("JPEG"),
        image_bytes()[:30],
    ],
)
def test_image_validation_failure_consumes_without_transport(upload_setup, data):
    _, provider, catalog, store = upload_setup
    content = artifact_input(store, data, "image/png")
    with pytest.raises(OperationError) as error:
        invoke(catalog, content, "image/png")
    assert (
        error.value.domain_code == "invalid_media_content"
        and error.value.replay == "unsafe"
    )
    assert provider.calls == []
    with pytest.raises(OperationError) as error:
        invoke(catalog, content, "image/png")
    assert error.value.domain_code == "artifact_unavailable"


def test_image_dimensions_at_limit_and_above_without_decode():
    # Compressible solid-color inputs exercise actual headers, not a mocked PIL image.
    validate_image(image_bytes(size=(5000, 5000)), "image/png")
    with pytest.raises(OperationError):
        validate_image(image_bytes(size=(5001, 5000)), "image/png")
    validate_image(image_bytes("WEBP", size=(4096, 1)), "image/webp")
    with pytest.raises(OperationError):
        validate_image(image_bytes("WEBP", size=(4097, 1)), "image/webp")


def test_animated_webp_upload_is_supported():
    buffer = BytesIO()
    Image.new("RGB", (2, 2), "red").save(
        buffer,
        format="WEBP",
        save_all=True,
        append_images=[Image.new("RGB", (2, 2), "blue")],
        duration=100,
        loop=0,
    )
    validate_image(buffer.getvalue(), "image/webp")


def test_actual_transport_multipart_is_bounded_and_contains_only_fixed_fields(
    upload_setup, endpoint
):
    runtime, provider, catalog, store = upload_setup
    client, observed, responses = endpoint
    runtime.client = client
    data = b"file bytes\x00\xff\r\n"
    content = artifact_input(store, data)
    responses.append((200, b'{"id":"media-1"}', {}))
    assert invoke(catalog, content) == {"media_id": "media-1"}
    path, auth, body = observed[0]
    assert path == "/agent/v1/media" and auth == "Bearer credential-canary"
    boundary = body.split(b"\r\n", 1)[0][2:]
    message = BytesParser(policy=policy.default).parsebytes(
        b'Content-Type: multipart/form-data; boundary="'
        + boundary
        + b'"\r\nMIME-Version: 1.0\r\n\r\n'
        + body
    )
    parts = list(message.iter_parts())
    assert [p.get_param("name", header="content-disposition") for p in parts] == [
        "messaging_product",
        "type",
        "file",
    ]
    assert [p.get_payload(decode=True) for p in parts] == [
        b"whatsapp",
        b"text/plain",
        data,
    ]
    assert parts[-1].get_filename() == "upload"
    assert b"private-canary" not in body and content["url"].encode() not in body
    assert provider.calls == []


def test_maximum_upload_size_is_admitted_and_one_more_is_rejected():
    data = b"x" * 16_000_000
    body, content_type = MediaUpload(data, "application/octet-stream").encode()
    assert data in body and len(body) < len(data) + 1024
    assert content_type.startswith("multipart/form-data; boundary=")
    with pytest.raises(OperationError):
        MediaUpload(data + b"x", "application/octet-stream").encode()


@pytest.mark.parametrize("chunk", [b"VP8 ", b"VP8L", b"VP8X"])
@pytest.mark.parametrize("axis", ["width", "height"])
def test_webp_oversize_header_rejected_before_native_decoder(monkeypatch, chunk, axis):
    header = bytearray(b"RIFF" + bytes(4) + b"WEBP" + chunk + bytes(14))
    width, height = (4097, 1) if axis == "width" else (1, 4097)
    if chunk == b"VP8X":
        header[24:27] = (width - 1).to_bytes(3, "little")
        header[27:30] = (height - 1).to_bytes(3, "little")
    elif chunk == b"VP8L":
        del header[25:]
        header[20] = 0x2F
        header[21:25] = ((width - 1) | ((height - 1) << 14)).to_bytes(4, "little")
    else:
        header[23:26] = b"\x9d\x01\x2a"
        header[26:28] = width.to_bytes(2, "little")
        header[28:30] = height.to_bytes(2, "little")

    def forbidden(*args, **kwargs):
        pytest.fail("oversized WebP entered the native decoder")

    monkeypatch.setattr(Image, "open", forbidden)
    with pytest.raises(OperationError) as error:
        validate_image(bytes(header), "image/webp")
    assert error.value.domain_code == "invalid_media_content"


def test_lossless_webp_header_is_supported():
    buffer = BytesIO()
    Image.new("RGBA", (2, 2), (255, 0, 0, 128)).save(
        buffer, format="WEBP", lossless=True
    )
    validate_image(buffer.getvalue(), "image/webp")


@pytest.mark.parametrize("side", [1, 512])
def test_compact_lossless_webp_upload(upload_setup, side: int):
    # A constant transparent image needs only five single-symbol trees.
    dimensions = (side - 1) | ((side - 1) << 14) | (1 << 28)
    data = (
        b"RIFF\x14\0\0\0WEBPVP8L\x08\0\0\0\x2f"
        + dimensions.to_bytes(4, "little")
        + b"\x88\x88\x08"
    )
    with Image.open(BytesIO(data)) as image:
        image.load()
        assert image.size == (side, side)
    _, provider, catalog, store = upload_setup
    content = artifact_input(store, data, "image/webp")
    provider.responses.append(ProviderResponse(200, b'{"id":"sticker"}'))
    assert invoke(catalog, content, "image/webp") == {"media_id": "sticker"}
    assert provider.calls[0][3]["multipart"].content == data


@pytest.mark.parametrize("chunk", [b"VP8L", b"VP8X", b"VP8 "])
def test_truncated_webp_dimensions_rejected_before_decode(monkeypatch, chunk):
    def forbidden(*args, **kwargs):
        pytest.fail("truncated WebP entered the native decoder")

    monkeypatch.setattr(Image, "open", forbidden)
    header = b"RIFF" + bytes(4) + b"WEBP" + chunk + bytes(4)
    if chunk == b"VP8L":
        header += b"\x2f" + bytes(3)
    else:
        header += bytes(3) + b"\x9d\x01\x2a\x01\x00\x01"
    with pytest.raises(OperationError) as error:
        validate_image(header, "image/webp")
    assert error.value.domain_code == "invalid_media_content"

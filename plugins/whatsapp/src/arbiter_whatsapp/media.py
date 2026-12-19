from __future__ import annotations

from dataclasses import dataclass
import hashlib
from io import BytesIO
import re
from typing import TypedDict

from PIL import Image, UnidentifiedImageError

from arbiter_server.artifacts import ArtifactError, PluginArtifactStore
from arbiter_server.errors import OperationError
from arbiter_server.services import OperationDescriptor

from .messages import _provider_error_code
from .transport import (
    MEDIA_ID,
    MediaUpload,
    ProviderResponse,
    decode_json,
    download_target,
    failure,
)


# Decimal provider limits. The artifact store also applies its configured cap.
MIME_LIMITS = {
    "image/jpeg": 5_000_000,
    "image/png": 5_000_000,
    "image/webp": 500_000,
    **dict.fromkeys(
        (
            "video/mp4",
            "video/3gpp",
            "audio/aac",
            "audio/mp4",
            "audio/mpeg",
            "audio/amr",
            "audio/ogg",
            "audio/opus",
            "application/pdf",
            "text/plain",
            "application/msword",
            "application/vnd.ms-excel",
            "application/vnd.ms-powerpoint",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "application/octet-stream",
        ),
        16_000_000,
    ),
}


@dataclass(frozen=True)
class ArtifactInput:
    id: str
    url: str


@dataclass(frozen=True)
class UploadMediaInput:
    account: str
    content: ArtifactInput
    media_type: str


UPLOAD_MEDIA = OperationDescriptor(
    "upload_media",
    "Consume an existing Arbiter artifact and upload it once.",
    UploadMediaInput,
)


def check_upload(runtime, account, content, media_type):
    if not isinstance(account, str) or not account:
        raise failure("validation_error", "unknown_account")
    if isinstance(content, ArtifactInput):
        content = {"id": content.id, "url": content.url}
    if (
        not isinstance(content, dict)
        or set(content) != {"id", "url"}
        or not all(isinstance(content[k], str) and content[k] for k in content)
        or not isinstance(media_type, str)
        or media_type not in MIME_LIMITS
    ):
        raise failure("validation_error", "invalid_media")
    binding = runtime.authorize("upload_media", account)
    if not isinstance(runtime.artifacts, PluginArtifactStore):
        raise failure("plugin_error", "artifact_store_unavailable")
    return binding, content


def _webp_dimensions(content: bytes) -> tuple[int, int]:
    # Pillow's WebP Image.open constructs a native canvas decoder. Check the
    # container's first-chunk dimensions before that allocation, without
    # altering global Pillow limits. Pillow still validates the full structure.
    header = content[:30]
    if header[:4] != b"RIFF" or header[8:12] != b"WEBP":
        raise ValueError
    chunk = header[12:16]
    # Lossless images can fit in 28 bytes. Their dimensions end at byte 25.
    if chunk == b"VP8L" and len(header) >= 25 and header[20] == 0x2F:
        bits = int.from_bytes(header[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if len(header) < 30:
        raise ValueError
    if chunk == b"VP8X":
        return (
            int.from_bytes(header[24:27], "little") + 1,
            int.from_bytes(header[27:30], "little") + 1,
        )
    if chunk == b"VP8 " and header[23:26] == b"\x9d\x01\x2a":
        return (
            int.from_bytes(header[26:28], "little") & 0x3FFF,
            int.from_bytes(header[28:30], "little") & 0x3FFF,
        )
    raise ValueError


def validate_image(content, media_type):
    if media_type not in {"image/jpeg", "image/png", "image/webp"}:
        return
    expected = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}[
        media_type
    ]
    try:
        if media_type == "image/webp":
            width, height = _webp_dimensions(content)
            if not (1 <= width <= 4096 and 1 <= height <= 4096):
                raise ValueError
        # Keep process-wide warning filters and Pillow limits unchanged.
        # Check dimensions before any JPEG pixel allocation. PNG verifies its
        # structure without decoding; WebP was bounded before opening.
        with (
            BytesIO(content) as stream,
            Image.open(stream, formats=[expected]) as image,
        ):
            width, height = image.size
            if width < 1 or height < 1 or image.mode not in {"RGB", "RGBA"}:
                raise ValueError
            if media_type == "image/webp":
                if width > 4096 or height > 4096:
                    raise ValueError
            elif width * height > 25_000_000:
                raise ValueError
            if media_type == "image/png" and content[24] != 8:
                raise ValueError
            if media_type == "image/jpeg":
                # JPEG's verify() does not inspect scan data. Decode only
                # after the pixel cap above bounds the work and allocation.
                # Pillow also accepts an EOI immediately after the scan
                # header by filling missing pixels. Require actual scan data.
                if (
                    image.fp is None
                    or content[image.fp.tell() : image.fp.tell() + 2] == b"\xff\xd9"
                ):
                    raise ValueError
                image.load()
            else:
                image.verify()
                # Pillow stops just after the actual IEND header, before its
                # checksum. Check that chunk, not a possibly unrelated tail.
                if media_type == "image/png" and (
                    content[stream.tell() - 8 : stream.tell() + 4]
                    != b"\x00\x00\x00\x00IEND\xae\x42\x60\x82"
                ):
                    raise ValueError
    except (
        OSError,
        ValueError,
        SyntaxError,
        IndexError,
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ):
        raise failure("validation_error", "invalid_media_content") from None


def _check_media_response(response: ProviderResponse, *, upload: bool = False) -> None:
    status = response.status
    if status == 401 or (
        upload and status == 400 and _provider_error_code(response) == 100
    ):
        raise failure("upstream_auth_failed", "credential_rejected")
    if status == 429:
        raise failure("rate_limited", "provider_rate_limited", transient="yes")
    if 400 <= status < 500:
        raise failure(
            "upstream_rejected", "media_rejected" if upload else "media_unavailable"
        )
    if 500 <= status < 600:
        raise failure("upstream_unavailable", "provider_unavailable", transient="yes")
    if status != 200:
        raise failure("upstream_protocol_error", "invalid_media_response")


def _uploaded_media_id(response: ProviderResponse) -> str:
    _check_media_response(response, upload=True)
    media_id = decode_json(response.body).get("id")
    if not isinstance(media_id, str) or not MEDIA_ID.fullmatch(media_id):
        raise failure("upstream_protocol_error", "invalid_media_response")
    return media_id


def upload_media(runtime, account, content, media_type):
    binding, content = check_upload(runtime, account, content, media_type)
    try:
        artifact = runtime.artifacts.read_once(
            content["id"],
            content["url"],
            allowed_content_types={media_type},
            max_bytes=MIME_LIMITS[media_type],
        )
    except ArtifactError:
        # Keep invalid, expired and consumed capabilities indistinguishable.
        # Obtain fresh input rather than promising that this one is reusable.
        raise failure(
            "validation_error", "artifact_unavailable", replay="unsafe"
        ) from None
    except OSError:
        raise failure("plugin_error", "artifact_unavailable") from None
    # From here on, the input capability has been consumed even if no request
    # is submitted. Replay requires a fresh artifact, never a hidden retry.
    try:
        validate_image(artifact.content, media_type)
        response = runtime.client.request(
            "POST",
            "/agent/v1/media",
            binding.token,
            query={},
            multipart=MediaUpload(artifact.content, media_type),
            deadline=runtime.clock() + 30,
            response_limit=16384,
        )
        return {"media_id": _uploaded_media_id(response)}
    except OperationError as error:
        error.replay = "unsafe"
        raise


@dataclass(frozen=True)
class MediaInput:
    account: str
    media_id: str


MEDIA_OPERATIONS = (
    OperationDescriptor(
        "get_media",
        "Read media metadata without exposing the download URL.",
        MediaInput,
    ),
    OperationDescriptor(
        "download_media",
        "Verify media and create a one-time Arbiter artifact.",
        MediaInput,
    ),
    OperationDescriptor(
        "delete_media",
        "Delete provider media. This does not retract delivered messages.",
        MediaInput,
    ),
)


def check_media(runtime, operation, account, media_id):
    if not isinstance(account, str) or not account:
        raise failure("validation_error", "unknown_account")
    if not isinstance(media_id, str) or not MEDIA_ID.fullmatch(media_id):
        raise failure("validation_error", "invalid_media_id")
    binding = runtime.authorize(operation, account)
    if operation == "download_media" and not isinstance(
        runtime.artifacts, PluginArtifactStore
    ):
        raise failure("plugin_error", "artifact_store_unavailable")
    return binding


class MediaMetadata(TypedDict):
    media_id: str
    media_type: str
    size: int
    sha256: str


def _metadata(response: ProviderResponse, media_id: str) -> tuple[MediaMetadata, str]:
    _check_media_response(response)
    data = decode_json(response.body)
    size, mime, digest = (
        data.get("file_size"),
        data.get("mime_type"),
        data.get("sha256"),
    )
    if mime == "audio/ogg; codecs=opus":
        mime = "audio/ogg"
    if (
        data.get("id") != media_id
        or data.get("messaging_product") != "whatsapp"
        or type(size) is not int
        or size < 0
        or not isinstance(mime, str)
        or mime not in MIME_LIMITS
        or not isinstance(digest, str)
        or not re.fullmatch("[0-9a-fA-F]{64}", digest)
    ):
        raise failure("upstream_protocol_error", "invalid_media_response")
    target = download_target(data.get("url"), media_id)
    return {
        "media_id": media_id,
        "media_type": mime,
        "size": size,
        "sha256": digest.lower(),
    }, target


def manage_media(runtime, operation, account, media_id):
    binding = check_media(runtime, operation, account, media_id)
    path = "/agent/v1/media/" + media_id
    deadline = runtime.clock() + 30
    if operation == "delete_media":
        response = runtime.client.request(
            "DELETE",
            path,
            binding.token,
            query={},
            deadline=deadline,
            response_limit=16384,
        )
        try:
            _check_media_response(response)
            if decode_json(response.body).get("success") is not True:
                raise failure("upstream_protocol_error", "invalid_media_response")
        except OperationError as error:
            if not 400 <= response.status < 500:
                error.replay = "unsafe"
            raise
        return {"status": "deleted"}

    response = runtime.client.request(
        "GET", path, binding.token, query={}, deadline=deadline, response_limit=16384
    )
    metadata, target = _metadata(response, media_id)
    if operation == "get_media":
        return metadata
    size, mime = metadata["size"], metadata["media_type"]
    if size > min(MIME_LIMITS[mime], runtime.artifacts.max_artifact_bytes):
        raise failure("resource_exhausted", "media_too_large")
    content = runtime.client.request(
        "GET", target, binding.token, query={}, deadline=deadline, response_limit=size
    )
    _check_media_response(content)
    if (
        len(content.body) != size
        or hashlib.sha256(content.body).hexdigest() != metadata["sha256"]
    ):
        raise failure("upstream_protocol_error", "media_content_mismatch")
    try:
        artifact = runtime.artifacts.create(
            content=content.body,
            filename=None,
            content_type=mime,
            source={"operation": "download_media"},
        )
    except (ArtifactError, OSError):
        raise failure("plugin_error", "artifact_storage_failed") from None
    return {"artifact": artifact.to_dict()}

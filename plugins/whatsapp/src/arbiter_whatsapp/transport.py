from __future__ import annotations

from dataclasses import dataclass, field
import http.client
import io
import json
import ssl
import secrets
import re
from time import monotonic
from urllib.parse import unquote_to_bytes, urlencode

from arbiter_server.errors import OperationError, Replay, Transient


# Fixed public guidance. Never include provider text or identities.
_GUIDANCE = {
    "unknown_reply_source": (
        "This message cannot be answered. It was never received, had an "
        "unsupported type, is older than history_days, or came from a "
        "different participant."
    ),
    "cursor_unverified": (
        "The first poll at this offset was empty, so the offset is unverified. "
        "Retry the same offset, or start from offset 0."
    ),
    "storage_exhausted": (
        "WhatsApp history storage is full. Shorten history_days for the "
        "accounts with the most history, restart and poll again. If the disk "
        "is full, free space first."
    ),
    "account_busy": (
        "The running server or another command is using this account. Stop the "
        "server or pause polling, then retry."
    ),
    "credential_rejected": (
        "WhatsApp rejected this account's credential. The operator must replace it."
    ),
    "media_unavailable": (
        "WhatsApp has no such media for this account, or it rejected the "
        "credential. Run config check --live to tell them apart."
    ),
    "account_not_enrolled": (
        "This WhatsApp account is not enrolled. The operator must enroll it."
    ),
    "private_state_busy": "Private WhatsApp state is busy. Retry shortly.",
    "page_too_large": "One WhatsApp update is too large to receive safely.",
    "recovery_required": (
        "Private WhatsApp state needs operator recovery. It is missing, "
        "inconsistent or from an unsupported version."
    ),
}


def failure(
    code: str, domain: str, *, transient: Transient = "no", replay: Replay = "safe"
) -> OperationError:
    return OperationError(
        code,
        _GUIDANCE.get(domain, "WhatsApp operation could not complete safely."),
        plugin="whatsapp",
        domain_code=domain,
        transient=transient,
        replay=replay,
    )


class WriteNotSubmitted(OperationError):
    """Transport proved that no HTTP request submission began."""


def token_text(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value.encode("utf-8")) > 8192
        or any(c in value for c in "\x00\r\n")
    ):
        raise failure("validation_error", "invalid_credential")
    # HTTP header encoding must fail before any request is submitted.
    try:
        value.encode("latin-1")
    except UnicodeError:
        raise failure("validation_error", "invalid_credential") from None
    return value


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def decode_json(body: bytes) -> dict:
    try:

        def invalid_constant(value: str) -> None:
            raise ValueError("nonfinite JSON number")

        result = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=invalid_constant,
        )
        if not isinstance(result, dict):
            raise ValueError("expected JSON object")
        return result
    except (ValueError, UnicodeError, RecursionError):
        raise failure("upstream_protocol_error", "invalid_response") from None


@dataclass(frozen=True)
class ProviderResponse:
    status: int
    body: bytes = field(default=b"", repr=False)


@dataclass(frozen=True)
class MediaUpload:
    content: bytes = field(repr=False)
    content_type: str

    def encode(self) -> tuple[bytes, str]:
        if (
            not isinstance(self.content, bytes)
            or len(self.content) > 16_000_000
            or not isinstance(self.content_type, str)
            or re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", self.content_type) is None
            or len(self.content_type) > 128
        ):
            raise failure("validation_error", "invalid_media")
        boundary = "arbiter-" + secrets.token_hex(24)
        while boundary.encode() in self.content:
            boundary = "arbiter-" + secrets.token_hex(24)
        prefix = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="messaging_product"\r\n\r\nwhatsapp\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="type"\r\n\r\n{self.content_type}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="upload.bin"\r\n'
            f"Content-Type: {self.content_type}\r\n\r\n"
        ).encode("ascii")
        return (
            prefix + self.content + f"\r\n--{boundary}--\r\n".encode("ascii"),
            "multipart/form-data; boundary=" + boundary,
        )


class _DeadlineReader(io.RawIOBase):
    """Recheck the budget even during header and chunk framing reads."""

    def __init__(self, raw, before_read):
        self.raw = raw
        self.before_read = before_read
        self.eof = False

    def readable(self) -> bool:
        return True

    def readinto(self, buffer):
        self.before_read()
        count = self.raw.readinto(buffer)
        self.eof = count == 0
        return count

    def close(self) -> None:
        try:
            self.raw.close()
        finally:
            super().close()


MEDIA_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
_MEDIA_PATH = rf"/agent/v1/media/{MEDIA_ID.pattern}"
_QUERY = r"(?:\?[!-\x22\x24-\x5b\x5d-\x7e]{0,8192})?"
_CONTENT_PATH = _MEDIA_PATH + "/content" + _QUERY
_DOWNLOAD_URL = re.compile(
    r"(?ai:https://lookaside\.fbsbx\.com(?::443)?)/agent/v1/media/"
    r"([A-Za-z0-9_%\-]{1,768})/content(" + _QUERY + ")"
)


def download_target(url: object, media_id: str) -> str:
    """Copy only the opaque query. Avoid caching signed URLs in a URL parser."""
    match = _DOWNLOAD_URL.fullmatch(url) if isinstance(url, str) else None
    if not match or unquote_to_bytes(match[1]) != media_id.encode("ascii"):
        raise failure("upstream_protocol_error", "invalid_media_response")
    return f"/agent/v1/media/{media_id}/content" + match[2]


class ProviderClient:
    """Fixed HTTPS origin; no proxy, redirect handling or hidden retries."""

    def __init__(self, *, clock=monotonic, connection_factory=None):
        self.clock = clock
        self.connection_factory = connection_factory or http.client.HTTPSConnection

    def request(
        self,
        method: str,
        path: str,
        credential: str,
        *,
        query: dict,
        json_body=None,
        multipart=None,
        deadline: float | None = None,
        response_limit: int = 4 * 1024 * 1024,
    ) -> ProviderResponse:
        upload = method == "POST" and path == "/agent/v1/media"
        media = re.fullmatch(_MEDIA_PATH, path) is not None
        download = method == "GET" and re.fullmatch(_CONTENT_PATH, path) is not None
        delete = method == "DELETE" and media
        send = method == "POST" and path in {"/agent/v1/messages", "/agent/v1/statuses"}
        poll = method == "GET" and path == "/agent/v1/updates"
        write = send or upload or delete
        if (
            not (write or poll or download or (method == "GET" and media))
            or (query and not poll)
            or (not isinstance(json_body, dict) if send else json_body is not None)
            or (
                not isinstance(multipart, MediaUpload)
                if upload
                else multipart is not None
            )
        ):
            raise failure("validation_error", "unsupported_request")
        token_text(credential)
        body = None
        content_type = "application/json"
        if upload:
            assert isinstance(multipart, MediaUpload)
            body, content_type = multipart.encode()
        elif send:
            try:
                body = json.dumps(
                    json_body, sort_keys=True, separators=(",", ":"), allow_nan=False
                ).encode("utf-8")
                if len(body) > 4 * 1024 * 1024:
                    raise ValueError
            except (TypeError, ValueError, UnicodeError, RecursionError):
                raise failure("validation_error", "invalid_message") from None
        end = min(deadline if deadline is not None else float("inf"), self.clock() + 30)
        connection = None
        response = None
        submitted = False
        try:

            def remaining() -> float:
                left = end - self.clock()
                if left <= 0:
                    raise TimeoutError
                return left

            connection = self.connection_factory(
                "lookaside.fbsbx.com" if download else "api.whatsapp.com",
                443,
                timeout=min(5.0, remaining()),
                context=ssl.create_default_context(),
            )
            connection.connect()
            sock = connection.sock

            def set_io_timeout() -> None:
                left = remaining()
                if sock is not None and sock.fileno() >= 0:
                    sock.settimeout(min(20.0, left))

            def timed_body(data: bytes):
                # http.client consumes the iterable after sending the headers.
                set_io_timeout()
                yield data

            headers = {
                "Authorization": "Bearer " + credential,
                "Accept": "*/*" if download else "application/json",
            }
            if body is not None:
                headers["Content-Type"] = content_type
                headers["Content-Length"] = str(len(body))
            # DNS may exceed the socket timeout. Check again before submission.
            set_io_timeout()
            # request() may partially send before raising. Mark before entering it.
            submitted = True
            connection.request(
                method,
                path + ("?" + urlencode(query) if query else ""),
                body=timed_body(body) if body is not None else None,
                headers=headers,
            )

            class TimedResponse(http.client.HTTPResponse):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    # Install the guard before http.client parses the status line.
                    self.reader = _DeadlineReader(self.fp.detach(), set_io_timeout)
                    self.fp = io.BufferedReader(self.reader)

                def read1(self, n=-1):
                    data = super().read1(n)
                    # http.client tolerates EOF in place of the final trailer CRLF.
                    if not data and (self.length or (self.chunked and self.reader.eof)):
                        raise failure("upstream_protocol_error", "incomplete_response")
                    return data

            connection.response_class = TimedResponse
            set_io_timeout()
            response = connection.getresponse()
            limit = response_limit
            if not 200 <= response.status < 300:
                # A media error is JSON, even when the expected file is empty.
                limit = 16384 if download else min(response_limit, 16384)
            chunks: list[bytes] = []
            size = 0
            while True:
                set_io_timeout()
                chunk = response.read1(min(65536, limit + 1 - size))
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise failure("upstream_protocol_error", "response_too_large")
                chunks.append(chunk)
            remaining()
            return ProviderResponse(response.status, b"".join(chunks))
        except OperationError as error:
            if write and submitted:
                error.replay = "unsafe"
            raise
        except (OSError, http.client.HTTPException, ValueError) as cause:
            code, domain = (
                ("upstream_timeout", "transport_timeout")
                if isinstance(cause, TimeoutError)
                else ("upstream_unavailable", "transport_failed")
            )
            error = failure(code, domain, transient="yes")
            if write and not submitted:
                error = WriteNotSubmitted(
                    code,
                    error.message,
                    plugin="whatsapp",
                    domain_code=domain,
                    transient="yes",
                    replay="safe",
                )
            elif write:
                error.replay = "unsafe"
            raise error from None
        finally:
            if response is not None:
                response.close()
            if connection is not None:
                connection.close()


def check_response(response: ProviderResponse) -> None:
    if response.status in {200, 204}:
        return
    code, domain = {
        400: ("upstream_auth_failed", "credential_rejected"),
        401: ("upstream_auth_failed", "credential_rejected"),
        409: ("conflict", "poll_replaced"),
        429: ("rate_limited", "provider_rate_limited"),
    }.get(response.status, ("upstream_unavailable", "provider_unavailable"))
    raise failure(code, domain, transient="yes" if response.status >= 500 else "no")

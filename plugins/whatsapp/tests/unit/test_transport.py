from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import ssl
import threading
from unittest.mock import Mock

import pytest

from arbiter_server.errors import OperationError
from arbiter_whatsapp.transport import ProviderClient, decode_json, token_text


@contextmanager
def _endpoint():
    hosts = []
    observed = []
    responses = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            request = (self.path, self.headers.get("Authorization"), body)
            if self.path == "/agent/v1/media":
                observed.append((*request, self.headers["Content-Type"]))
            else:
                observed.append(request)
            status, data, headers = responses.pop(0)
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            observed.append((self.path, self.headers.get("Authorization")))
            status, body, headers = responses.pop(0)
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_DELETE(self):
            observed.append(
                (
                    "DELETE",
                    self.path,
                    self.headers.get("Authorization"),
                    self.headers.get("Content-Length"),
                )
            )
            status, body, headers = responses.pop(0)
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def factory(host, port, *, timeout, context):
        assert port == 443 and host in {"api.whatsapp.com", "lookaside.fbsbx.com"}
        hosts.append(host)
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        return http.client.HTTPConnection(
            "127.0.0.1", server.server_port, timeout=timeout
        )

    try:
        yield ProviderClient(connection_factory=factory), observed, responses, hosts
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.fixture
def wire_endpoint():
    with _endpoint() as wire:
        yield wire


@pytest.fixture
def endpoint():
    with _endpoint() as (client, observed, responses, hosts):
        yield client, observed, responses
        assert all(host == "api.whatsapp.com" for host in hosts)


def test_fixed_origin_serialization_and_no_redirect(endpoint):
    client, observed, responses = endpoint
    responses.append((302, b"", {"Location": "https://untrusted.invalid/steal"}))
    response = client.request(
        "GET",
        "/agent/v1/updates",
        "synthetic-secret",
        query={"offset": 0, "limit": 100, "timeout": 0},
    )
    assert response.status == 302
    assert observed == [
        ("/agent/v1/updates?offset=0&limit=100&timeout=0", "Bearer synthetic-secret")
    ]
    assert not responses


def test_successful_bounded_body_is_read_exactly(endpoint):
    client, observed, responses = endpoint
    body = b'{"ok":true}'
    responses.append((200, body, {}))
    response = client.request(
        "GET",
        "/agent/v1/updates",
        "synthetic",
        query={"offset": 0},
        response_limit=len(body),
    )
    assert response.body == body and decode_json(response.body) == {"ok": True}
    assert len(observed) == 1


@pytest.mark.parametrize(
    "path",
    [
        "https://untrusted.invalid",
        "//untrusted.invalid/x",
        "/agent/v1/updates\r\nX: bad",
        "/other",
    ],
)
def test_unrecognized_request_never_connects(path):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected transport")

    with pytest.raises(OperationError):
        ProviderClient(connection_factory=forbidden).request(
            "GET", path, "synthetic", query={}
        )


def test_response_bounds_and_safe_error(endpoint, capsys):
    client, observed, responses = endpoint
    responses.append((200, b"x" * 1025, {}))
    with pytest.raises(OperationError) as error:
        client.request(
            "GET",
            "/agent/v1/updates",
            "redaction-canary",
            query={},
            response_limit=1024,
        )
    assert error.value.domain_code == "response_too_large"
    assert "redaction-canary" not in json.dumps(error.value.to_dict())
    assert "redaction-canary" not in str(error.value)
    assert capsys.readouterr() == ("", "")
    assert len(observed) == 1


def test_dns_budget_overrun_prevents_submission():
    clock = [0.0]

    class Connection:
        sock = None

        def connect(self):
            clock[0] = 31

        def request(self, *args, **kwargs):
            pytest.fail("request after DNS overrun")

        def close(self):
            pass

    client = ProviderClient(
        clock=lambda: clock[0], connection_factory=lambda *a, **k: Connection()
    )
    with pytest.raises(OperationError) as error:
        client.request("GET", "/agent/v1/updates", "synthetic", query={})
    assert error.value.code == "upstream_timeout"


def test_transport_failure_has_no_hidden_retry_or_exception_diagnostic():
    calls = []

    class Connection:
        def connect(self):
            calls.append("connect")
            raise OSError("sensitive-canary")

        def close(self):
            calls.append("close")

    with pytest.raises(OperationError) as error:
        ProviderClient(connection_factory=lambda *a, **k: Connection()).request(
            "GET", "/agent/v1/updates", "synthetic", query={}
        )
    assert calls == ["connect", "close"]
    assert error.value.domain_code == "transport_failed"
    assert "sensitive-canary" not in json.dumps(error.value.to_dict())


@pytest.mark.parametrize(
    "body", [b'{"x":1,"x":2}', b'{"x":NaN}', b"[]", b'{"x":Infinity}', b"\xff"]
)
def test_untrusted_json_rejected(body):
    with pytest.raises(OperationError):
        decode_json(body)


@pytest.mark.parametrize("value", ["", "a\nb", "a\rb", "a\x00b", "x" * 8193, "\u2603"])
def test_invalid_token_is_rejected_without_diagnostics(value):
    with pytest.raises(OperationError) as error:
        token_text(value)
    assert error.value.domain_code == "invalid_credential"


@pytest.mark.parametrize("phase", ["connect", "request", "response", "read"])
@pytest.mark.parametrize("timeout", [False, True])
@pytest.mark.parametrize(
    "path", ["/agent/v1/messages", "/agent/v1/statuses", "/agent/v1/media/id"]
)
def test_write_transport_phase_proves_non_submission_only_before_request(
    phase, timeout, path
):
    from arbiter_whatsapp.transport import WriteNotSubmitted

    method = "DELETE" if path.endswith("/id") else "POST"
    calls = []

    class Response:
        status = 200

        def read1(self, size):
            calls.append("read")
            if phase == "read":
                raise TimeoutError("secret") if timeout else OSError("secret")
            return b""

        def close(self):
            calls.append("response-close")

    class Connection:
        sock = None

        def connect(self):
            calls.append("connect")
            if phase == "connect":
                raise TimeoutError("secret") if timeout else OSError("secret")

        def request(self, *args, **kwargs):
            calls.append("request")
            assert args == (method, path)
            if method == "DELETE":
                assert kwargs["body"] is None
                assert "Content-Type" not in kwargs["headers"]
            else:
                assert kwargs["headers"]["Content-Type"] == "application/json"
                assert kwargs["headers"]["Content-Length"] == str(
                    len(b'{"type":"text"}')
                )
                assert json.loads(b"".join(kwargs["body"])) == {"type": "text"}
            if phase == "request":
                raise TimeoutError("secret") if timeout else OSError("secret")

        def getresponse(self):
            calls.append("response")
            if phase == "response":
                raise TimeoutError("secret") if timeout else OSError("secret")
            return Response()

        def close(self):
            calls.append("close")

    with pytest.raises(OperationError) as error:
        ProviderClient(connection_factory=lambda *a, **k: Connection()).request(
            method,
            path,
            "credential-canary",
            query={},
            json_body={"type": "text"} if method == "POST" else None,
        )
    assert isinstance(error.value, WriteNotSubmitted) == (phase == "connect")
    assert error.value.replay == ("safe" if phase == "connect" else "unsafe")
    assert error.value.code == (
        "upstream_timeout" if timeout else "upstream_unavailable"
    )
    assert calls.count("request") == (0 if phase == "connect" else 1)
    assert calls[-1] == "close"
    assert "secret" not in json.dumps(error.value.to_dict())
    assert "credential-canary" not in str(error.value)


@pytest.mark.parametrize("send_seconds,timeout", [(1, 20), (15, 11), (26, None)])
def test_upload_response_headers_use_remaining_budget(send_seconds, timeout):
    from arbiter_whatsapp.transport import MediaUpload

    connection = Mock()
    connection.sock.fileno.return_value = 1
    connection.getresponse.side_effect = TimeoutError

    def clock():
        if connection.request.called:
            return 4 + send_seconds
        return 4 if connection.connect.called else 0

    client = ProviderClient(clock=clock, connection_factory=lambda *a, **k: connection)
    with pytest.raises(OperationError) as caught:
        client.request(
            "POST",
            "/agent/v1/media",
            "synthetic",
            query={},
            multipart=MediaUpload(b"payload", "text/plain"),
        )
    assert (caught.value.code, caught.value.replay) == ("upstream_timeout", "unsafe")
    if timeout is None:
        connection.getresponse.assert_not_called()
    else:
        connection.getresponse.assert_called_once()
        connection.sock.settimeout.assert_called_with(timeout)
    connection.close.assert_called_once()


def scripted_upload(chunks, clock, *, on_send=None):
    from arbiter_whatsapp.transport import MediaUpload

    class Wire(io.RawIOBase):
        def readable(self):
            return True

        def readinto(self, buffer):
            if not chunks:
                return 0
            data = chunks.pop(0)
            buffer[: len(data)] = data
            clock[0] += 1
            return len(data)

    connection = http.client.HTTPConnection("example.invalid")
    sock = Mock()
    sock.fileno.return_value = 1
    if on_send is not None:
        sock.sendall.side_effect = lambda data: on_send(sock, data)
    sock.makefile.return_value = io.BufferedReader(Wire())
    connection.connect = Mock()
    connection.sock = sock
    client = ProviderClient(
        clock=lambda: clock[0], connection_factory=lambda *a, **k: connection
    )
    return client.request(
        "POST",
        "/agent/v1/media",
        "synthetic",
        query={},
        multipart=MediaUpload(b"example", "text/plain"),
        deadline=4,
    )


def test_upload_checks_deadline_between_header_reads():
    chunks = [
        b"HTTP/1.1 200 OK\r\n",
        b"X-Test: a\r\n",
        b"X-Test: b\r\n",
        b"X-Test: c\r\n",
        b"\r\n",
    ]
    with pytest.raises(OperationError) as caught:
        scripted_upload(chunks, [0])
    assert (caught.value.code, caught.value.replay) == ("upstream_timeout", "unsafe")
    assert chunks == [b"\r\n"]


@pytest.mark.parametrize("header_seconds", [3, 4])
def test_upload_refreshes_budget_before_body(header_seconds):
    clock = [0]
    timeouts = []

    def sent(sock, data):
        timeouts.append(sock.settimeout.call_args.args[0])
        if len(timeouts) == 1:
            assert b"Content-Length:" in data
            clock[0] += header_seconds
        else:
            assert b"example" in data
            raise TimeoutError

    with pytest.raises(OperationError) as caught:
        scripted_upload([], clock, on_send=sent)
    assert (caught.value.code, caught.value.replay) == ("upstream_timeout", "unsafe")
    assert timeouts == ([4, 1] if header_seconds == 3 else [4])


@pytest.mark.parametrize(
    "trailer", [b"", b"X-Test: ok\r\n", b"\r\n", b"X-Test: ok\r\n\r\n"]
)
def test_upload_requires_complete_chunked_acknowledgement(trailer):
    body = b'{"id":"m"}'
    chunks = [
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n",
        b"A\r\n" + body + b"\r\n0\r\n" + trailer,
    ]
    if trailer in (b"", b"X-Test: ok\r\n"):
        with pytest.raises(OperationError) as caught:
            scripted_upload(chunks, [0])
        assert (caught.value.code, caught.value.replay) == (
            "upstream_protocol_error",
            "unsafe",
        )
    else:
        assert scripted_upload(chunks, [0]).body == body


@pytest.mark.parametrize("length", [None, 10, 11])
def test_upload_requires_complete_acknowledgement(length):
    header = b"" if length is None else f"Content-Length: {length}\r\n".encode()
    body = b'{"id":"m"}'
    chunks = [b"HTTP/1.1 200 OK\r\n" + header + b"\r\n", body]
    if length == 11:
        with pytest.raises(OperationError) as caught:
            scripted_upload(chunks, [0])
        assert (caught.value.code, caught.value.replay) == (
            "upstream_protocol_error",
            "unsafe",
        )
    else:
        assert scripted_upload(chunks, [0]).body == body


@pytest.mark.parametrize("stage", ["connect", "request", "response"])
def test_upload_transport_failure_keeps_submission_boundary_and_closes(stage):
    from arbiter_whatsapp.transport import MediaUpload, WriteNotSubmitted

    calls = []

    class Connection:
        sock = None

        def connect(self):
            calls.append("connect")
            if stage == "connect":
                raise TimeoutError("private-canary")

        def request(self, method, path, *, body, headers):
            calls.append("request")
            assert (method, path) == ("POST", "/agent/v1/media")
            assert headers["Content-Type"].startswith("multipart/form-data; boundary=")
            data = b"".join(body)
            assert len(data) == int(headers["Content-Length"])
            assert b'filename="upload.bin"' in data and b"payload" in data
            if stage == "request":
                raise OSError("private-canary")

        def getresponse(self):
            calls.append("response")
            raise OSError("private-canary")

        def close(self):
            calls.append("close")

    with pytest.raises(OperationError) as caught:
        ProviderClient(connection_factory=lambda *a, **k: Connection()).request(
            "POST",
            "/agent/v1/media",
            "synthetic",
            query={},
            multipart=MediaUpload(b"payload", "application/octet-stream"),
        )
    assert isinstance(caught.value, WriteNotSubmitted) == (stage == "connect")
    assert caught.value.replay == ("safe" if stage == "connect" else "unsafe")
    assert calls.count("connect") == 1 and calls[-1] == "close"
    assert "private-canary" not in json.dumps(caught.value.to_dict())


@pytest.mark.parametrize("multipart", [b"raw", {"content": b"raw"}, None])
def test_upload_transport_rejects_untyped_payload_before_connection(multipart):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected connection")

    with pytest.raises(OperationError):
        ProviderClient(connection_factory=forbidden).request(
            "POST", "/agent/v1/media", "synthetic", query={}, multipart=multipart
        )


@pytest.mark.parametrize(
    "method,path,kwargs",
    [
        ("DELETE", "/agent/v1/media/id/content", {}),
        ("DELETE", "/agent/v1/media/id", {"json_body": {}}),
        ("GET", "/agent/v1/media/id", {"query": {"s": "value"}}),
        ("GET", "/agent/v1/media/id/content", {"query": {"s": "value"}}),
        ("GET", "/agent/v1/media/id/content?s=x#y", {}),
        ("GET", "/agent/v1/media/id/content?\r\nHeader:x", {}),
        ("GET", "/agent/v1/media/id/../other/content", {}),
        ("POST", "/agent/v1/media/id", {"json_body": {}}),
    ],
)
def test_media_request_shapes_are_closed(method, path, kwargs):
    factory = Mock()
    with pytest.raises(OperationError) as error:
        ProviderClient(connection_factory=factory).request(
            method,
            path,
            "synthetic",
            query=kwargs.get("query", {}),
            json_body=kwargs.get("json_body"),
        )
    assert error.value.domain_code == "unsupported_request"
    factory.assert_not_called()


def test_download_stops_at_original_deadline_during_body_read():
    now = [28]
    connection = Mock()
    connection.sock.fileno.return_value = 1
    response = connection.getresponse.return_value
    response.status = 200

    def read(size):
        assert size == 4
        connection.sock.settimeout.assert_called_with(2)
        now[0] = 30
        return b"a"

    response.read1.side_effect = read
    factory = Mock(return_value=connection)
    with pytest.raises(OperationError) as exc:
        ProviderClient(clock=lambda: now[0], connection_factory=factory).request(
            "GET",
            "/agent/v1/media/id/content?token=canary",
            "synthetic",
            query={},
            deadline=30,
            response_limit=3,
        )
    assert factory.call_args.kwargs["timeout"] == 2
    assert (exc.value.code, exc.value.replay) == ("upstream_timeout", "safe")
    response.read1.assert_called_once()
    response.close.assert_called_once()
    connection.close.assert_called_once()
    assert "canary" not in str(exc.value.to_dict())

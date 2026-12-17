from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from email.message import EmailMessage, MIMEPart
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
import imaplib
import re
import socket
import threading
from typing import Any, cast

import pytest

from arbiter_server.errors import OperationError
from arbiter_imap.client import IMAPClient, IMAPOperationError
from arbiter_imap.archive import ArchiveTarget
from arbiter_imap.policy import IMAPPolicyResolver
from arbiter_imap.config import (
    IMAPAccessPolicyConfig,
    IMAPConfig,
    IMAPFolderAccessConfig,
    IMAPFolderAccessRuleConfig,
    IMAPFolderNameRuleConfig,
    IMAPFolderRenameRuleConfig,
    IMAPFolderConfig,
    IMAPFolderKind,
    IMAPFolderPolicyDefaultsConfig,
    IMAPOperationDecision,
    MailTlsMode,
)


def _message_bytes(uid: str) -> bytes:
    message = EmailMessage()
    message["From"] = "Sender <sender@example.com>"
    message["To"] = "Bot <bot@example.com>"
    message["Cc"] = "Watcher <watcher@example.com>"
    message["Subject"] = f"Status update {uid}"
    message["Date"] = "Tue, 03 Mar 2026 12:00:00 +0000"
    message["Message-ID"] = f"<message-{uid}@example.com>"
    message.set_content(f"Plain text body for {uid}")
    return message.as_bytes()


def _multipart_message_bytes(uid: str) -> bytes:
    message = EmailMessage()
    message["From"] = "Sender <sender@example.com>"
    message["To"] = "Bot <bot@example.com>"
    message["Subject"] = f"Multipart update {uid}"
    message["Date"] = "Tue, 03 Mar 2026 12:00:00 +0000"
    message["Message-ID"] = f"<multipart-{uid}@example.com>"
    message.set_content(f"Plain multipart body for {uid}")
    message.add_alternative(f"<p>HTML multipart body for {uid}</p>", subtype="html")
    message.add_attachment(
        b"ignored attachment",
        maintype="application",
        subtype="octet-stream",
        filename="ignored.bin",
    )
    return message.as_bytes()


def _imap_value(value: object) -> bytes:
    if value is None:
        return b"NIL"
    if isinstance(value, list):
        return b"(" + b" ".join(_imap_value(item) for item in value) + b")"
    if isinstance(value, int):
        return str(value).encode()
    raw = str(value).encode()
    if b"\r" in raw or b"\n" in raw:
        return b"{" + str(len(raw)).encode() + b"}\r\n" + raw
    return b'"' + raw.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'


def _envelope(message: MIMEPart) -> list[object]:
    def addresses(name: str) -> list[object] | None:
        values = []
        for personal, address in getaddresses(message.get_all(name, [])):
            mailbox, _, host = address.partition("@")
            values.append([personal or None, None, mailbox, host])
        return values or None

    return [
        message.get("Date"),
        message.get("Subject"),
        addresses("From"),
        None,
        None,
        addresses("To"),
        addresses("Cc"),
        None,
        None,
        message.get("Message-ID"),
    ]


def _body_structure(message: MIMEPart) -> list[object]:
    def params(header: str) -> list[object] | None:
        values = []
        for name, value in message.get_params(header=header, failobj=[])[1:]:
            values.extend([name.upper(), value])
        return values or None

    disposition = message.get_content_disposition()
    dsp = [disposition.upper(), params("Content-Disposition")] if disposition else None
    if message.is_multipart() and message.get_content_maintype() != "message":
        return [
            *[_body_structure(part) for part in message.iter_parts()],
            message.get_content_subtype().upper(),
            params("Content-Type"),
            dsp,
        ]
    payload = message.get_payload()
    encoded = payload.encode() if isinstance(payload, str) else message.as_bytes()
    result: list[object] = [
        message.get_content_maintype().upper(),
        message.get_content_subtype().upper(),
        params("Content-Type"),
        message.get("Content-ID"),
        None,
        message.get("Content-Transfer-Encoding", "7BIT"),
        len(encoded),
    ]
    if message.get_content_maintype() == "text":
        result.append(encoded.count(b"\n"))
    elif message.get_content_type() == "message/rfc822":
        assert isinstance(payload, list)
        nested = payload[0]
        assert isinstance(nested, MIMEPart)
        result.extend(
            [_envelope(nested), _body_structure(nested), encoded.count(b"\n")]
        )
    result.extend([None, dsp])
    return result


def _section_part(message: MIMEPart, section: str) -> MIMEPart:
    for index in section.split("."):
        if message.is_multipart():
            message = list(message.iter_parts())[int(index) - 1]
        else:
            assert index == "1"
    return message


@dataclass(frozen=True)
class LocalIMAPServer:
    host: str
    port: int
    commands: list[str]
    stop: object


class _LocalIMAPServerRunner:
    def __init__(
        self,
        port: int,
        *,
        host: str = "127.0.0.1",
        close_host: str | None = None,
        login_ok: bool = True,
        search_ok: bool = True,
        support_move: bool = True,
        support_partial_search: bool = False,
        raw_search_capability: str | None = None,
        non_message_literal: bool = False,
        selectable_mailboxes: set[str] | None = None,
        search_uids: tuple[str, ...] = ("40", "41", "42"),
        unseen_uids: tuple[str, ...] | None = None,
        messages: dict[str, bytes] | None = None,
    ) -> None:
        self.host = host
        self.close_host = close_host or host
        self.port = port
        self.commands: list[str] = []
        self.search_literals: list[bytes] = []
        self.search_tails: list[bytes] = []
        self.charset_rejection: str | None = None
        self.close_after_response = False
        self.login_ok = login_ok
        self.search_ok = search_ok
        self.support_move = support_move
        self.support_partial_search = support_partial_search
        self.raw_search_capability = raw_search_capability
        self.logged_in = False
        self.non_message_literal = non_message_literal
        self.selectable_mailboxes = selectable_mailboxes or {"INBOX", "Archive"}
        self.search_uids = search_uids
        self.unseen_uids = unseen_uids
        self.saved_unseen = False
        self.messages = messages or {}
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._socket: socket.socket | None = None

    def start(self) -> LocalIMAPServer:
        self._thread.start()
        assert self._ready.wait(timeout=5)
        return LocalIMAPServer(
            host=self.host,
            port=self.port,
            commands=self.commands,
            stop=self,
        )

    def close(self) -> None:
        self._stop.set()
        try:
            with socket.create_connection((self.close_host, self.port), timeout=1):
                pass
        except OSError:
            pass
        self._thread.join(timeout=5)
        if self._socket is not None:
            self._socket.close()

    def _serve(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            self._socket = listener
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((self.host, self.port))
            listener.listen()
            listener.settimeout(0.2)
            self._ready.set()
            while not self._stop.is_set():
                try:
                    connection, _addr = listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with connection:
                    self._handle_connection(connection)

    def _handle_connection(self, connection: socket.socket) -> None:
        connection.sendall(b"* OK Arbiter test IMAP server ready\r\n")
        reader = connection.makefile("rb")
        while not self._stop.is_set():
            raw_line = reader.readline()
            if not raw_line:
                return
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line:
                continue
            self.commands.append(line)
            tag, command, rest = self._split_command(line)
            literal = re.search(r" \{([0-9]+)\}$", rest)
            if command == "APPEND" and literal:
                connection.sendall(b"+ send draft\r\n")
                assert len(reader.read(int(literal[1]))) == int(literal[1])
                assert reader.readline() == b"\r\n"
                connection.sendall(f"{tag} OK [APPENDUID 1 43] saved\r\n".encode())
                continue
            rejected = False
            while command == "UID" and rest.startswith("SEARCH") and literal:
                if self.charset_rejection is not None:
                    connection.sendall(
                        f"{tag} {self.charset_rejection} [BADCHARSET (US-ASCII)] unsupported charset private-query\r\n".encode()
                    )
                    rejected = True
                    break
                connection.sendall(b"+ send literal\r\n")
                content = reader.read(int(literal[1]))
                tail = reader.readline()
                assert tail.endswith(b"\r\n")
                self.search_literals.append(content)
                self.search_tails.append(tail)
                rest = (
                    rest[: literal.start()]
                    + ' "<literal>"'
                    + tail.decode("ascii").rstrip("\r\n")
                )
                literal = re.search(r" \{([0-9]+)\}$", rest)
            if rejected:
                continue
            response = self._response(tag, command, rest)
            connection.sendall(response)
            if self.close_after_response:
                self.close_after_response = False
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return
            if command == "LOGOUT":
                return

    def _split_command(self, line: str) -> tuple[str, str, str]:
        parts = line.split(" ", 2)
        tag = parts[0]
        command = parts[1].upper() if len(parts) >= 2 else ""
        rest = parts[2] if len(parts) >= 3 else ""
        return tag, command, rest

    def _response(self, tag: str, command: str, rest: str) -> bytes:
        if command == "LOGIN":
            if not self.login_ok:
                return f"{tag} NO LOGIN failed\r\n".encode()
            self.logged_in = True
            return f"{tag} OK LOGIN completed\r\n".encode()
        if command == "CAPABILITY":
            if self.raw_search_capability and self.logged_in:
                caps = f"IMAP4rev1 {self.raw_search_capability}"
                if self.support_partial_search:
                    caps += " ESEARCH SEARCHRES CONTEXT=SEARCH"
                return (
                    f"* CAPABILITY {caps}\r\n{tag} OK CAPABILITY completed\r\n".encode()
                )
            if self.support_partial_search and self.logged_in:
                return (
                    b"* CAPABILITY IMAP4rev1 ESEARCH SEARCHRES CONTEXT=SEARCH\r\n"
                    + f"{tag} OK CAPABILITY completed\r\n".encode()
                )
            return (
                b"* CAPABILITY IMAP4rev1 UIDPLUS MOVE\r\n"
                + f"{tag} OK CAPABILITY completed\r\n".encode()
            )
        if command == "NOOP":
            if self.non_message_literal:
                literal = b"ordinary IMAP response"
                return (
                    b"* OK {"
                    + str(len(literal)).encode()
                    + b"}\r\n"
                    + literal
                    + b"\r\n"
                    + f"{tag} OK NOOP completed\r\n".encode()
                )
            return f"{tag} OK NOOP completed\r\n".encode()
        if command in {"EXAMINE", "SELECT"}:
            mailbox = self._mailbox_name(rest)
            if mailbox not in self.selectable_mailboxes:
                return f"{tag} NO no such mailbox\r\n".encode()
            state = "READ-ONLY" if command == "EXAMINE" else "READ-WRITE"
            return (
                f"* {len(self.search_uids)} EXISTS\r\n".encode()
                + b"* OK [UIDVALIDITY 1] UIDs valid\r\n"
                + f"{tag} OK [{state}] {command} completed\r\n".encode()
            )
        if command == "UID":
            return self._uid_response(tag, rest)
        if command == "EXPUNGE":
            return b"* 42 EXPUNGE\r\n" + f"{tag} OK EXPUNGE completed\r\n".encode()
        if command == "LOGOUT":
            return b"* BYE logging out\r\n" + f"{tag} OK LOGOUT completed\r\n".encode()
        return f"{tag} BAD unsupported command\r\n".encode()

    def _uid_response(self, tag: str, rest: str) -> bytes:
        subcommand, _, args = rest.partition(" ")
        subcommand = subcommand.upper()
        if subcommand == "SEARCH":
            if not self.search_ok:
                return f"{tag} NO SEARCH failed\r\n".encode()
            if not args.endswith("UID $"):
                self.saved_unseen = args.split()[-1] == "UNSEEN"
            matched = (
                self.unseen_uids
                if self.saved_unseen and self.unseen_uids is not None
                else self.search_uids
            )
            if args.startswith("RETURN (SAVE COUNT)") or args == "RETURN (COUNT) UID $":
                return (
                    f'* ESEARCH (TAG "{tag}") UID COUNT {len(matched)}\r\n'
                    f"{tag} OK SEARCH completed\r\n"
                ).encode()
            partial = re.fullmatch(
                r"RETURN \(COUNT PARTIAL ([0-9]+):([0-9]+)\) UID \$", args
            )
            if partial:
                uids = matched[int(partial[1]) - 1 : int(partial[2])]
                uid_list = ",".join(uids) or "NIL"
                return (
                    f'* ESEARCH (TAG "{tag}") UID COUNT {len(matched)} PARTIAL ({partial[1]}:{partial[2]} {uid_list})\r\n'
                    f"{tag} OK SEARCH completed\r\n"
                ).encode()
            uid_list = " ".join(matched)
            return f"* SEARCH {uid_list}\r\n{tag} OK SEARCH completed\r\n".encode()
        if subcommand == "FETCH":
            uid, _, fetch_items = args.partition(" ")
            if "," in uid:
                complete = f"{tag} OK FETCH completed\r\n".encode()
                return (
                    b"".join(
                        self._uid_response(tag, f"FETCH {item} {fetch_items}")[
                            : -len(complete)
                        ]
                        for item in sorted(uid.split(","), key=int)
                    )
                    + complete
                )
            if fetch_items == "(FLAGS)":
                return (
                    f"* {uid} FETCH (UID {uid} FLAGS (\\Seen bot.followed_up))\r\n"
                    f"{tag} OK FETCH completed\r\n"
                ).encode()
            body = self.messages.get(uid, _message_bytes(uid))
            if fetch_items == "(ENVELOPE FLAGS BODYSTRUCTURE)":
                message = BytesParser(policy=policy.default).parsebytes(body)
                return (
                    f"* {uid} FETCH (UID {uid} FLAGS (\\Seen bot.followed_up) ENVELOPE ".encode()
                    + _imap_value(_envelope(message))
                    + b" BODYSTRUCTURE "
                    + _imap_value(_body_structure(message))
                    + f")\r\n{tag} OK FETCH completed\r\n".encode()
                )
            preview = re.fullmatch(
                r"\(BODY\.PEEK\[([0-9.]+)\]<0\.([0-9]+)>\)", fetch_items
            )
            if preview:
                message = BytesParser(policy=policy.default).parsebytes(body)
                part = _section_part(message, preview[1])
                payload = part.get_payload()
                assert isinstance(payload, str)
                content = payload.encode()[: int(preview[2])]
                return (
                    f"* {uid} FETCH (UID {uid} BODY[{preview[1]}]<0> {{{len(content)}}}\r\n".encode()
                    + content
                    + f")\r\n{tag} OK FETCH completed\r\n".encode()
                )
            if fetch_items == "(RFC822.SIZE)":
                return f"* {uid} FETCH (UID {uid} RFC822.SIZE {len(body)})\r\n{tag} OK FETCH completed\r\n".encode()
            return (
                f"* {uid} FETCH (UID {uid} BODY[]<0> {{{len(body)}}}\r\n".encode()
                + body
                + b")\r\n"
                + f"{tag} OK FETCH completed\r\n".encode()
            )
        if subcommand == "MOVE":
            if not self.support_move:
                return f"{tag} BAD MOVE unsupported\r\n".encode()
            return f"{tag} OK MOVE completed\r\n".encode()
        if subcommand == "STORE":
            uid, _, flags = args.partition(" ")
            if self.unseen_uids is not None and "+FLAGS" in flags and "\\Seen" in flags:
                self.unseen_uids = tuple(u for u in self.unseen_uids if u != uid)
            return (
                f"* {uid} FETCH (UID {uid} FLAGS (\\Seen))\r\n"
                f"{tag} OK STORE completed\r\n"
            ).encode()
        if subcommand == "COPY":
            return f"{tag} OK COPY completed\r\n".encode()
        if subcommand == "EXPUNGE":
            uid = args.strip()
            return (
                f"* {uid} EXPUNGE\r\n" f"{tag} OK UID EXPUNGE completed\r\n"
            ).encode()
        return f"{tag} BAD unsupported UID command\r\n".encode()

    def _mailbox_name(self, value: str) -> str:
        return value.strip().strip('"')


@pytest.fixture
def imap_server_factory(
    free_tcp_port_factory: Callable[[], int],
) -> Iterator[Callable[..., LocalIMAPServer]]:
    runners: list[_LocalIMAPServerRunner] = []

    def start_server(
        *,
        login_ok: bool = True,
        search_ok: bool = True,
        support_move: bool = True,
        support_partial_search: bool = False,
        raw_search_capability: str | None = None,
        non_message_literal: bool = False,
        selectable_mailboxes: set[str] | None = None,
        search_uids: tuple[str, ...] = ("40", "41", "42"),
        unseen_uids: tuple[str, ...] | None = None,
        messages: dict[str, bytes] | None = None,
    ) -> LocalIMAPServer:
        runner = _LocalIMAPServerRunner(
            free_tcp_port_factory(),
            login_ok=login_ok,
            search_ok=search_ok,
            support_move=support_move,
            support_partial_search=support_partial_search,
            raw_search_capability=raw_search_capability,
            non_message_literal=non_message_literal,
            selectable_mailboxes=selectable_mailboxes,
            search_uids=search_uids,
            unseen_uids=unseen_uids,
            messages=messages,
        )
        runners.append(runner)
        return runner.start()

    try:
        yield start_server
    finally:
        for runner in reversed(runners):
            runner.close()


@pytest.fixture
def imap_server(
    imap_server_factory: Callable[..., LocalIMAPServer],
) -> LocalIMAPServer:
    return imap_server_factory()


def _client(
    server: LocalIMAPServer, *, max_message_bytes: int | None = None
) -> IMAPClient:
    config = IMAPConfig(
        host=server.host,
        port=server.port,
        username="user@example.com",
        password="secret",
        tls=MailTlsMode.none,
    )
    if max_message_bytes is not None:
        config.limits.max_message_bytes = max_message_bytes
    return IMAPClient(config)


def test_imap_non_message_literal_can_exceed_message_limit(
    imap_server_factory: Callable[..., LocalIMAPServer],
) -> None:
    server = imap_server_factory(non_message_literal=True)

    _client(server, max_message_bytes=8).test_connection(folders=[])

    assert any(command.endswith("NOOP") for command in server.commands)


@pytest.mark.parametrize(
    "target,operation,arguments",
    [
        ("NOOP", "test_connection", {"folders": []}),
        ("LIST", "list_folders", {}),
        ("EXAMINE", "test_connection", {"folders": ["INBOX"]}),
        ("SEARCH", "list_messages", {"folder": "INBOX", "limit": 1}),
        ("FLAGS", "get_message", {"folder": "INBOX", "uid": "42"}),
        (
            "RFC822.SIZE",
            "get_attachment",
            {"folder": "INBOX", "uid": "42", "attachment_id": "part-1"},
        ),
    ],
)
def test_upstream_limit_closes_real_connection_without_logout(
    imap_server, monkeypatch, target, operation, arguments
):
    from arbiter_server.errors import OperationError

    runner = imap_server.stop
    assert isinstance(runner, _LocalIMAPServerRunner)
    original = runner._response

    def response(tag, command, rest):
        if target == command or target in rest:
            return (
                b"* 9 FETCH (UID 99 BODY[] {512}\r\n"
                + b"x" * 512
                + b")\r\n"
                + f"{tag} OK done\r\n".encode()
            )
        return original(tag, command, rest)

    monkeypatch.setattr(runner, "_response", response)
    client = _client(imap_server)
    client._config.limits.upstream_server.max_response_bytes = 320
    with pytest.raises(OperationError) as caught:
        getattr(client, operation)(**arguments).messages
    assert caught.value.code == "upstream_protocol_error"
    assert caught.value.domain_code == "response_too_large"
    assert caught.value.details == {"max_response_bytes": 320}
    assert not any("LOGOUT" in command for command in imap_server.commands)


@pytest.mark.parametrize(
    "operation", ["get_message", "get_attachment", "get_raw_message"]
)
def test_imap_rejects_an_oversized_literal_when_server_lies_about_size(
    imap_server: LocalIMAPServer, monkeypatch, operation
) -> None:
    from arbiter_server.errors import OperationError

    runner = imap_server.stop
    assert isinstance(runner, _LocalIMAPServerRunner)
    original = runner._uid_response

    def response(tag, rest):
        if rest == "FETCH 42 (RFC822.SIZE)":
            return f"* 42 FETCH (UID 42 RFC822.SIZE 8)\r\n{tag} OK FETCH completed\r\n".encode()
        return original(tag, rest)

    monkeypatch.setattr(runner, "_uid_response", response)
    monkeypatch.setattr(
        "arbiter_imap.client.BytesParser",
        lambda **kwargs: pytest.fail(
            "oversized content must not reach the MIME parser"
        ),
    )
    config = IMAPConfig(
        host=imap_server.host,
        port=imap_server.port,
        tls=MailTlsMode.none,
        username="user@example.com",
        password="secret",
    )
    config.limits.max_message_bytes = 8
    client = IMAPClient(config)
    arguments: dict[str, object] = {"folder": "INBOX", "uid": "42"}
    if operation == "get_attachment":
        arguments["attachment_id"] = "part-1"

    with pytest.raises(OperationError) as caught:
        getattr(client, operation)(**arguments).messages

    assert caught.value.domain_code == "message_too_large"
    assert any(
        command.endswith("UID FETCH 42 (BODY.PEEK[]<0.9>)")
        for command in imap_server.commands
    )
    assert not any(
        " STORE " in command or " APPEND " in command
        for command in imap_server.commands
    )


@pytest.mark.parametrize("operation", ["get_message", "get_attachment"])
@pytest.mark.parametrize("estimate_delta", [-1, 1])
def test_imap_reads_messages_with_estimated_sizes(
    imap_server_factory: Callable[..., LocalIMAPServer],
    monkeypatch,
    operation,
    estimate_delta,
) -> None:
    content = _multipart_message_bytes("42")
    server = imap_server_factory(messages={"42": content})
    runner = server.stop
    assert isinstance(runner, _LocalIMAPServerRunner)
    original = runner._uid_response

    def response(tag, rest):
        if rest == "FETCH 42 (RFC822.SIZE)":
            size = len(content) + estimate_delta
            return f"* 42 FETCH (UID 42 RFC822.SIZE {size})\r\n{tag} OK FETCH completed\r\n".encode()
        return original(tag, rest)

    monkeypatch.setattr(runner, "_uid_response", response)
    client = _client(server, max_message_bytes=len(content))
    if operation == "get_message":
        assert (
            client.get_message(folder="INBOX", uid="42").subject
            == "Multipart update 42"
        )
    else:
        assert (
            client.get_attachment(
                folder="INBOX", uid="42", attachment_id="part-3"
            ).content
            == b"ignored attachment"
        )
    assert not any(" STORE " in command for command in server.commands)


@pytest.mark.parametrize("operation", ["list_messages", "search_messages"])
def test_imap_summary_wire_fetches_skip_attachments_and_keep_large_mail_visible(
    imap_server_factory, operation
) -> None:
    content = _multipart_message_bytes("42")
    server = imap_server_factory(messages={"42": content}, search_uids=("42",))
    config = IMAPConfig(
        host=server.host,
        port=server.port,
        tls=MailTlsMode.none,
        username="user",
        password="secret",
    )
    config.limits.max_message_bytes = 16
    config.limits.max_preview_bytes = 12
    client = IMAPClient(config)
    arguments = {"folder": "INBOX", "limit": 1}
    if operation == "search_messages":
        arguments["query"] = "multipart"
    messages = getattr(client, operation)(**arguments).messages
    assert messages[0].subject == "Multipart update 42"
    assert messages[0].snippet == "Plain multip"
    assert messages[0].text_body is None and messages[0].html_body is None
    attachment = messages[0].attachments[0]
    assert attachment.id == "part-3" and attachment.filename == "ignored.bin"
    assert any(
        command.endswith("UID FETCH 42 (BODY.PEEK[1.1]<0.12>)")
        for command in server.commands
    )
    assert not any(
        "BODY.PEEK[]" in command or "BODY.PEEK[2]" in command or " STORE " in command
        for command in server.commands
    )
    # The metadata id continues to identify the same explicit retrieval.
    config.limits.max_message_bytes = len(content)
    assert (
        IMAPClient(config)
        .get_attachment(folder="INBOX", uid="42", attachment_id=attachment.id)
        .content
        == b"ignored attachment"
    )


@pytest.mark.parametrize("operation", ["list_messages", "search_messages"])
@pytest.mark.parametrize("multipart", [False, True])
def test_imap_normal_inline_body_keeps_a_bounded_snippet_on_wire(
    imap_server_factory, operation, multipart
) -> None:
    message = EmailMessage()
    message["Subject"] = "Inline body"
    message.set_content("Ordinary inline text body")
    if multipart:
        message.add_alternative("<p>Ordinary inline HTML body</p>", subtype="html")
    message["Content-Disposition"] = "inline"
    server = imap_server_factory(
        messages={"42": message.as_bytes()}, search_uids=("42",)
    )
    config = IMAPConfig(
        host=server.host,
        port=server.port,
        tls=MailTlsMode.none,
        username="user",
        password="secret",
    )
    config.limits.max_preview_bytes = 8
    arguments = {"folder": "INBOX", "limit": 1}
    if operation == "search_messages":
        arguments["query"] = "inline"

    result = getattr(IMAPClient(config), operation)(**arguments).messages

    assert result[0].snippet == "Ordinary"
    assert any(
        command.endswith("UID FETCH 42 (BODY.PEEK[1]<0.8>)")
        for command in server.commands
    )
    assert not any("BODY.PEEK[]" in command for command in server.commands)


def test_imap_preview_literal_larger_than_budget_is_rejected_before_read(
    imap_server_factory, monkeypatch
) -> None:
    server = imap_server_factory(search_uids=("42",))
    runner = server.stop
    original = runner._uid_response

    def response(tag, rest):
        if "BODY.PEEK[1]" in rest:
            # No payload is sent. The operation must close immediately rather
            # than waiting for bytes or accepting the dishonest literal size.
            return b"* 42 FETCH (UID 42 BODY[1]<0> {999999999}\r\n"
        return original(tag, rest)

    monkeypatch.setattr(runner, "_uid_response", response)
    config = IMAPConfig(
        host=server.host,
        port=server.port,
        tls=MailTlsMode.none,
        username="user",
        password="secret",
    )
    config.limits.max_preview_bytes = 8
    with pytest.raises(IMAPOperationError) as caught:
        IMAPClient(config).list_messages(folder="INBOX", limit=1).messages
    assert caught.value.code == "upstream_protocol_error"
    assert not any(" STORE " in command for command in server.commands)


def test_imap_metadata_literal_and_uid_after_it_are_supported_on_wire(
    imap_server_factory, monkeypatch
) -> None:
    server = imap_server_factory(search_uids=("42",))
    runner = server.stop
    original = runner._uid_response

    def response(tag, rest):
        result = original(tag, rest)
        if "ENVELOPE" in rest:
            subject = b"Status update 42"
            result = result.replace(b'"Status update 42"', b"{16}\r\n" + subject)
            result = result.replace(b"(UID 42 FLAGS", b"(FLAGS").replace(
                b")\r\n" + tag.encode(), b" UID 42)\r\n" + tag.encode()
            )
        return result

    monkeypatch.setattr(runner, "_uid_response", response)
    message = (
        _client(server, max_message_bytes=8)
        .list_messages(folder="INBOX", limit=1)
        .messages[0]
    )
    assert message.uid == "42" and message.subject == "Status update 42"
    assert message.snippet == "Plain text body for 42"


def test_imap_unsolicited_same_uid_flags_do_not_replace_requested_data(
    imap_server_factory, monkeypatch
) -> None:
    server = imap_server_factory(search_uids=("42",))
    runner = server.stop
    original = runner._uid_response

    def response(tag, rest):
        result = original(tag, rest)
        if rest.startswith("FETCH"):
            result = b"* 42 FETCH (UID 42 FLAGS (\\Seen))\r\n" + result
        return result

    monkeypatch.setattr(runner, "_uid_response", response)
    result = _client(server).list_messages(folder="INBOX", limit=1).messages
    assert result[0].snippet == "Plain text body for 42"


@pytest.mark.parametrize("operation", ["get_message", "get_attachment"])
def test_imap_reads_a_body_with_uid_after_the_literal(
    imap_server_factory: Callable[..., LocalIMAPServer], monkeypatch, operation
) -> None:
    server = imap_server_factory(messages={"42": _multipart_message_bytes("42")})
    runner = server.stop
    assert isinstance(runner, _LocalIMAPServerRunner)
    original = runner._uid_response

    def response(tag, rest):
        result = original(tag, rest)
        if rest.startswith("FETCH 42 (BODY.PEEK"):
            result = result.replace(b"(UID 42 BODY[]", b"(BODY[]", 1)
            result = result.replace(
                b")\r\n" + tag.encode() + b" OK FETCH",
                b" UID 42)\r\n" + tag.encode() + b" OK FETCH",
                1,
            )
        return result

    monkeypatch.setattr(runner, "_uid_response", response)
    client = _client(server)
    if operation == "get_message":
        assert (
            client.get_message(folder="INBOX", uid="42").subject
            == "Multipart update 42"
        )
    else:
        assert (
            client.get_attachment(
                folder="INBOX", uid="42", attachment_id="part-3"
            ).content
            == b"ignored attachment"
        )


@pytest.mark.parametrize("variant", ["case", "nested-flags"])
def test_imap_accepts_numeric_fetch_attributes_on_real_wire(
    imap_server: LocalIMAPServer, monkeypatch, variant
) -> None:
    runner = imap_server.stop
    assert isinstance(runner, _LocalIMAPServerRunner)
    original = runner._uid_response

    def response(tag, rest):
        result = original(tag, rest)
        if rest.startswith("FETCH 42") and "(FLAGS)" not in rest:
            header, separator, remaining = result.partition(b"\r\n")
            if variant == "case":
                header = header.replace(b"UID ", b"uId ").replace(
                    b"RFC822.SIZE", b"rfc822.size"
                )
            else:
                header = header.replace(
                    b"(UID 42", b"(FLAGS (UID 42 RFC822.SIZE 9) UID 42", 1
                )
            return header + separator + remaining
        return result

    monkeypatch.setattr(runner, "_uid_response", response)
    assert (
        _client(imap_server).get_message(folder="INBOX", uid="42").subject
        == "Status update 42"
    )


def test_imap_client_reads_and_searches_against_local_server(
    imap_server: LocalIMAPServer,
) -> None:
    client = _client(imap_server)

    messages = client.list_messages(folder="INBOX", limit=2).messages
    search_results = client.search_messages(
        folder="INBOX", query="invoice", limit=1
    ).messages
    message = client.get_message(folder="INBOX", uid="42")

    assert [message.uid for message in messages] == ["42", "41"]
    assert messages[0].subject == "Status update 42"
    assert messages[0].from_addr == "Sender <sender@example.com>"
    assert messages[0].to == ["Bot <bot@example.com>"]
    assert messages[0].cc == ["Watcher <watcher@example.com>"]
    assert messages[0].flags == ["\\Seen", "bot.followed_up"]
    assert messages[0].text_body is None
    assert messages[0].snippet == "Plain text body for 42"
    assert [message.uid for message in search_results] == ["42"]
    assert message.rfc822_message_id == "<message-42@example.com>"

    assert any("LOGIN user@example.com" in command for command in imap_server.commands)
    assert any(command.endswith('EXAMINE "INBOX"') for command in imap_server.commands)
    assert any(command.endswith("UID SEARCH ALL") for command in imap_server.commands)
    assert any(
        command.endswith('UID SEARCH TEXT "invoice"')
        for command in imap_server.commands
    )
    assert any(
        command.endswith("UID FETCH 42 (BODY.PEEK[]<0.52428801>)")
        for command in imap_server.commands
    )


def test_imap_client_connection_probe_selects_mailbox_with_spaces(
    imap_server_factory: Callable[..., LocalIMAPServer],
) -> None:
    folder = "Archives._Misc.firestats.Various payments"
    imap_server = imap_server_factory(selectable_mailboxes={folder})
    client = _client(imap_server)

    client.test_connection(folders=[folder])

    assert any(
        command.endswith(f'EXAMINE "{folder}"') for command in imap_server.commands
    )


def test_imap_client_mutations_against_local_server(
    imap_server: LocalIMAPServer,
) -> None:
    client = _client(imap_server)

    client.move_message(source_folder="INBOX", uid="42", destination_folder="Archive")
    client.mark_message_read(folder="INBOX", uid="42", read=True)
    client.mark_message_read(folder="INBOX", uid="42", read=False)
    client.delete_message(folder="INBOX", uid="42")

    assert any(command.endswith('SELECT "INBOX"') for command in imap_server.commands)
    assert any(
        command.endswith('UID MOVE 42 "Archive"') for command in imap_server.commands
    )
    assert any(
        command.endswith(r"UID STORE 42 +FLAGS.SILENT (\Seen)")
        for command in imap_server.commands
    )
    assert any(
        command.endswith(r"UID STORE 42 -FLAGS.SILENT (\Seen)")
        for command in imap_server.commands
    )
    assert any(
        command.endswith(r"UID STORE 42 +FLAGS.SILENT (\Deleted)")
        for command in imap_server.commands
    )
    assert any(command.endswith("UID EXPUNGE 42") for command in imap_server.commands)


def test_imap_client_falls_back_when_move_is_unsupported(
    imap_server_factory: Callable[..., LocalIMAPServer],
) -> None:
    imap_server = imap_server_factory(support_move=False)
    client = _client(imap_server)

    client.move_message(source_folder="INBOX", uid="42", destination_folder="Archive")

    assert any(
        command.endswith('UID MOVE 42 "Archive"') for command in imap_server.commands
    )
    assert any(
        command.endswith('UID COPY 42 "Archive"') for command in imap_server.commands
    )
    assert any(
        command.endswith(r"UID STORE 42 +FLAGS.SILENT (\Deleted)")
        for command in imap_server.commands
    )
    assert any(command.endswith("UID EXPUNGE 42") for command in imap_server.commands)


def test_imap_client_quotes_text_search_query(
    imap_server: LocalIMAPServer,
) -> None:
    client = _client(imap_server)

    client.search_messages(
        folder="INBOX", query='invoice "special" \\path', limit=1
    ).messages

    assert any(
        command.endswith(r'UID SEARCH TEXT "invoice \"special\" \\path"')
        for command in imap_server.commands
    )


def test_imap_client_parses_multipart_messages(
    imap_server_factory: Callable[..., LocalIMAPServer],
) -> None:
    imap_server = imap_server_factory(
        search_uids=("43",),
        messages={"43": _multipart_message_bytes("43")},
    )
    client = _client(imap_server)

    message = client.get_message(folder="INBOX", uid="43")

    assert message.subject == "Multipart update 43"
    assert message.text_body == "Plain multipart body for 43\n"
    assert message.html_body == "<p>HTML multipart body for 43</p>\n"
    assert len(message.attachments) == 1
    attachment = message.attachments[0]
    assert attachment.id == "part-3"
    assert attachment.filename == "ignored.bin"
    assert attachment.content_type == "application/octet-stream"
    assert attachment.size == len(b"ignored attachment")
    assert attachment.disposition == "attachment"
    assert attachment.content_id is None
    assert attachment.inline is False
    assert message.snippet == "Plain multipart body for 43"


def test_imap_client_fetches_attachment_content(
    imap_server_factory: Callable[..., LocalIMAPServer],
) -> None:
    imap_server = imap_server_factory(
        search_uids=("43",),
        messages={"43": _multipart_message_bytes("43")},
    )
    client = _client(imap_server)

    attachment_content = client.get_attachment(
        folder="INBOX",
        uid="43",
        attachment_id="part-3",
    )

    assert attachment_content.attachment.filename == "ignored.bin"
    assert attachment_content.content == b"ignored attachment"


@pytest.mark.parametrize(
    ("content_type", "altered", "payload", "deleted"),
    [
        (
            "text/x-moz-deleted",
            "AttachmentDeleted; date=Fri Dec 12",
            b"placeholder",
            True,
        ),
        ("text/x-moz-deleted", None, b"", True),
        ("application/octet-stream", "AttachmentDeleted", b"placeholder", True),
        ("text/plain", " attachmentdeleted ; date=Fri Dec 12", b"placeholder", True),
        ("application/octet-stream", "AttachmentDetached", b"", False),
        ("application/octet-stream", "AttachmentDeletedExtra", b"original", False),
        ("application/octet-stream", None, b"", False),
        ("application/octet-stream", None, b"original", False),
    ],
)
def test_imap_client_preserves_deleted_inventory_and_refuses_placeholder_downloads(
    imap_server_factory: Callable[..., LocalIMAPServer],
    content_type: str,
    altered: str | None,
    payload: bytes,
    deleted: bool,
) -> None:
    message = EmailMessage()
    message.set_content("Original message body")
    maintype, subtype = content_type.split("/")
    message.add_attachment(
        payload, maintype=maintype, subtype=subtype, filename="private.bin"
    )
    part = list(message.iter_attachments())[0]
    if altered is not None:
        part["X-Mozilla-Altered"] = altered
    server = imap_server_factory(messages={"42": message.as_bytes()})
    client = _client(server)

    attachment = client.get_message(folder="INBOX", uid="42").attachments[0]

    assert attachment.id == "part-2"
    assert attachment.filename == "private.bin"
    assert attachment.size == len(payload)
    assert attachment.deleted is deleted
    if deleted:
        with pytest.raises(IMAPOperationError) as caught:
            client.get_attachment(folder="INBOX", uid="42", attachment_id=attachment.id)
        assert caught.value.to_dict() == {
            "error": {
                "code": "not_found",
                "message": "This attachment was deleted from the stored message. Its original content is unavailable.",
                "plugin": "imap",
                "domain_code": "attachment_deleted",
                "retry": {"transient": "no", "replay": "safe"},
            }
        }
    else:
        result = client.get_attachment(
            folder="INBOX", uid="42", attachment_id=attachment.id
        )
        assert result.content == payload
        assert result.attachment.deleted is False


def test_imap_client_reports_attachment_not_found_without_echoing_id(
    imap_server_factory: Callable[..., LocalIMAPServer],
) -> None:
    imap_server = imap_server_factory(
        messages={"43": _multipart_message_bytes("43")},
    )
    client = _client(imap_server)

    with pytest.raises(IMAPOperationError) as caught:
        client.get_attachment(
            folder="INBOX",
            uid="43",
            attachment_id="part-999-private-value",
        )

    assert caught.value.to_dict() == {
        "error": {
            "code": "not_found",
            "message": (
                "The requested attachment was not found in this message. "
                "Use an attachment ID returned by imap:get_message for the same "
                "account, folder, and message."
            ),
            "plugin": "imap",
            "domain_code": "attachment_not_found",
            "retry": {"transient": "no", "replay": "safe"},
        }
    }
    assert "private-value" not in str(caught.value.to_dict())


def test_raw_message_wire_preserves_bytes_and_uses_readonly_peek(
    imap_server_factory: Callable[..., LocalIMAPServer], monkeypatch
) -> None:
    raw = (
        b"Received: first\r\nReceived: second\r\n"
        b"DKIM-Signature: v=1;\r\n\tb=signature\r\n"
        b"Content-Type: text/plain; charset=iso-8859-1\r\n\r\n"
        b"original\xe9 body  \r\n"
    )
    server = imap_server_factory(messages={"42": raw})
    runner = server.stop
    assert isinstance(runner, _LocalIMAPServerRunner)
    original = runner._uid_response

    def response(tag, rest):
        result = original(tag, rest)
        if rest == "FETCH 42 (RFC822.SIZE)":
            return (
                b"* 7 FETCH (UID 42 FLAGS (\\Seen))\r\n"
                b"* 8 FETCH (FLAGS (\\Seen))\r\n" + result
            )
        return result

    monkeypatch.setattr(runner, "_uid_response", response)
    monkeypatch.setattr(
        "arbiter_imap.client.BytesParser",
        lambda **kwargs: pytest.fail("raw export must not parse or reserialize"),
    )
    assert (
        _client(server, max_message_bytes=len(raw)).get_raw_message(
            folder="INBOX", uid="42"
        )
        == raw
    )
    assert any(command.endswith('EXAMINE "INBOX"') for command in server.commands)
    assert any(
        command.endswith(f"UID FETCH 42 (BODY.PEEK[]<0.{len(raw) + 1}>)")
        for command in server.commands
    )
    assert not any(
        " STORE " in command or " APPEND " in command for command in server.commands
    )


@pytest.mark.parametrize(
    "unsolicited",
    [
        b"",
        b"* 7 FETCH (FLAGS (\\Seen))\r\n",
        b"* 7 FETCH (UID 99 FLAGS (\\Seen))\r\n",
        b"* 7 FETCH (UID 99 RFC822.SIZE 10)\r\n",
    ],
)
def test_raw_message_missing_uid_reports_not_found(
    imap_server, monkeypatch, unsolicited
):
    runner = imap_server.stop
    assert isinstance(runner, _LocalIMAPServerRunner)
    original = runner._uid_response

    def response(tag, rest):
        if rest == "FETCH 42 (RFC822.SIZE)":
            return unsolicited + f"{tag} OK FETCH completed\r\n".encode()
        return original(tag, rest)

    monkeypatch.setattr(runner, "_uid_response", response)
    with pytest.raises(IMAPOperationError) as caught:
        _client(imap_server).get_raw_message(folder="INBOX", uid="42")
    assert caught.value.code == "not_found"
    assert caught.value.domain_code == "message_not_found"
    assert caught.value.replay == "safe"
    assert not any("BODY.PEEK" in command for command in imap_server.commands)


def test_imap_client_surfaces_login_failure(
    imap_server_factory: Callable[..., LocalIMAPServer],
) -> None:
    imap_server = imap_server_factory(login_ok=False)

    from arbiter_imap.errors import IMAPAuthenticationError, imap_operation_error

    with pytest.raises(
        IMAPAuthenticationError, match="IMAP authentication failed"
    ) as caught:
        _client(imap_server).list_messages(folder="INBOX", limit=1).messages
    error = imap_operation_error(caught.value, replay="safe")
    assert error.code == "upstream_auth_failed"
    assert error.domain_code == "authentication_failed"


def test_imap_client_surfaces_folder_selection_failure(
    imap_server_factory: Callable[..., LocalIMAPServer],
) -> None:
    imap_server = imap_server_factory(selectable_mailboxes={"INBOX"})

    with pytest.raises(
        IMAPOperationError,
        match="select folder: NO",
    ):
        _client(imap_server).get_message(folder="Missing", uid="42")


def test_imap_client_surfaces_search_failure(
    imap_server_factory: Callable[..., LocalIMAPServer],
) -> None:
    imap_server = imap_server_factory(search_ok=False)

    with pytest.raises(IMAPOperationError, match="search messages"):
        _client(imap_server).search_messages(
            folder="INBOX", query="invoice", limit=1
        ).messages


@pytest.mark.parametrize("operation", ["list_messages", "search_messages"])
def test_large_search_uses_post_login_partial_results_and_batched_fetches(
    imap_server_factory, operation
):
    # A legacy SEARCH line for this result would exceed imaplib's 1 MB ceiling.
    server = imap_server_factory(
        support_partial_search=True,
        search_uids=tuple(str(uid) for uid in range(1, 170001)),
    )
    kwargs = {"folder": "INBOX", "limit": 20}
    if operation == "search_messages":
        kwargs["query"] = "invoice"
    messages = getattr(_client(server), operation)(**kwargs).messages
    assert [message.uid for message in messages] == [
        str(uid) for uid in range(170000, 169980, -1)
    ]
    assert all(
        message.snippet == f"Plain text body for {message.uid}" for message in messages
    )
    searches = [command for command in server.commands if "UID SEARCH" in command]
    assert len(searches) == 2
    assert "RETURN (SAVE COUNT)" in searches[0]
    assert searches[1].endswith("UID SEARCH RETURN (COUNT PARTIAL 169981:170000) UID $")
    assert len([command for command in server.commands if "UID FETCH" in command]) == 2
    assert any(command.endswith('EXAMINE "INBOX"') for command in server.commands)


def test_empty_partial_search_does_not_fetch_messages(imap_server_factory):
    server = imap_server_factory(support_partial_search=True, search_uids=())
    assert (
        _client(server)
        .search_messages(folder="INBOX", query="no-match", limit=20)
        .messages
        == []
    )
    assert len([command for command in server.commands if "UID SEARCH" in command]) == 1
    assert not any("UID FETCH" in command for command in server.commands)


@pytest.mark.parametrize("partial", [False, True])
def test_unicode_search_uses_real_utf8_literal_continuation(
    imap_server_factory, partial
):
    server = imap_server_factory(support_partial_search=partial, search_uids=("42",))
    page = _client(server).search_messages(folder="INBOX", query='מסך "\\end', limit=1)
    assert [message.uid for message in page.messages] == ["42"]
    assert page.matched_count == 1
    assert server.stop.search_literals == ['מסך "\\end'.encode("utf-8")]
    searches = [command for command in server.commands if "UID SEARCH" in command]
    assert "CHARSET UTF-8 TEXT {" in searches[0]
    assert len(searches) == (2 if partial else 1)
    assert any(command.endswith('EXAMINE "INBOX"') for command in server.commands)
    assert not any(
        "BODY[]" in command or "BODY[" in command for command in server.commands
    )


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("status", ["NO", "BAD"])
def test_unicode_charset_rejection_is_safe_and_not_retried(
    imap_server_factory, partial, status
):
    server = imap_server_factory(support_partial_search=partial)
    server.stop.charset_rejection = status
    with pytest.raises(IMAPOperationError) as caught:
        _client(server).search_messages(folder="INBOX", query="מסך", limit=1)
    error = caught.value.to_dict()["error"]
    assert error["domain_code"] == "unsupported_charset"
    assert error["details"] == {
        "stage": "search_messages",
        "imap_status": status,
        "imap_response_code": "BADCHARSET",
    }
    assert "private-query" not in str(caught.value) + str(error)
    assert server.stop.search_literals == []
    assert len([command for command in server.commands if "UID SEARCH" in command]) == 1


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("count", [0, 99, 100, 101])
@pytest.mark.parametrize("operation", ["list_messages", "search_messages"])
def test_message_page_counts_exact_and_capped_results_without_extra_fetches(
    imap_server_factory, partial, count, operation
):
    from arbiter_imap import IMAPRuntime
    from arbiter_imap.config import (
        IMAPAccessPolicyConfig,
        IMAPFolderAccessConfig,
        IMAPFolderAccessRuleConfig,
    )

    server = imap_server_factory(
        support_partial_search=partial,
        search_uids=tuple(str(uid) for uid in range(1, count + 1)),
    )
    client = _client(server)
    runtime = IMAPRuntime(
        accounts={"primary": IMAPConfig()},
        policies={
            "bot": IMAPAccessPolicyConfig(
                folder_access=IMAPFolderAccessConfig(
                    rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
                )
            )
        },
        imap_client_factory=lambda _: client,
    )
    kwargs = {"account": "primary", "folder": "INBOX", "limit": 100}
    if operation == "search_messages":
        kwargs["query"] = "invoice"
    result = getattr(runtime, operation)(**kwargs)
    assert result["matched_count"] == count
    assert result["truncated"] is (count > 100)
    assert result["limit"] == 100
    assert result["offset"] == 0 and result["pagination_supported"] is partial
    assert len(result["messages"]) == min(count, 100)
    fetched = [command for command in server.commands if "UID FETCH" in command]
    assert len(fetched) == (2 if count else 0)
    if count:
        metadata = next(command for command in fetched if "ENVELOPE" in command)
        requested = metadata.split("UID FETCH ")[1].split(" ")[0].split(",")
        assert len(requested) == min(count, 100)
        assert "1" not in requested if count > 100 else "1" in requested


@pytest.mark.parametrize("operation", ["list_folders", "search_folders"])
def test_folder_discovery_returns_all_matches_over_real_socket(
    imap_server_factory, monkeypatch, operation
):
    from arbiter_imap import IMAPRuntime
    from arbiter_imap.config import (
        IMAPAccessPolicyConfig,
        IMAPFolderAccessConfig,
        IMAPFolderAccessRuleConfig,
    )

    server = imap_server_factory()
    original = server.stop._response
    names = [f"Folder{index:03} " for index in range(250)]

    def response(tag, command, rest):
        if command == "LIST":
            return (
                b"".join(
                    f'* LIST () "/" "{name}"\r\n'.encode()
                    for name in ["private Folder", *reversed(names)]
                )
                + f"{tag} OK LIST complete\r\n".encode()
            )
        return original(tag, command, rest)

    monkeypatch.setattr(server.stop, "_response", response)
    runtime = IMAPRuntime(
        accounts={"primary": IMAPConfig()},
        policies={
            "bot": IMAPAccessPolicyConfig(
                folder_access=IMAPFolderAccessConfig(
                    rules=[
                        IMAPFolderAccessRuleConfig(allow_glob="*"),
                        IMAPFolderAccessRuleConfig(deny_exact="private Folder"),
                    ]
                )
            )
        },
        imap_client_factory=lambda _: _client(server),
    )
    arguments = {"account": "primary"}
    if operation == "search_folders":
        arguments["query"] = "folder"
    result = getattr(runtime, operation)(**arguments)
    assert [folder["name"] for folder in result["folders"]] == names
    assert "private Folder" not in str(result)
    assert "limit" not in result and "truncated" not in result


def test_list_folders_preserves_stdlib_split_literals_and_flags(
    imap_server_factory, monkeypatch
):
    from arbiter_imap.mailbox import IMAPMailbox

    server = imap_server_factory()
    original = server.stop._response

    def response(tag, command, rest):
        if command == "LIST":
            return (
                b'* LIST (\\Noselect \\HasChildren) "." "Archives"\r\n'
                b'* LIST () "." {0014}\r\nArchives.2026 \r\n'
                b'* LIST () NIL "literal.dot/slash"\r\n'
                b'* LIST () "/" a}b\r\n' + f"{tag} OK LIST complete\r\n".encode()
            )
        return original(tag, command, rest)

    monkeypatch.setattr(server.stop, "_response", response)
    assert _client(server).list_folders() == [
        IMAPMailbox("Archives", ".", ("\\Noselect", "\\HasChildren")),
        IMAPMailbox("Archives.2026 ", "."),
        IMAPMailbox("a}b", "/"),
        IMAPMailbox("literal.dot/slash", None),
    ]


@pytest.mark.parametrize("operation", ["list_messages", "search_messages"])
@pytest.mark.parametrize("uids", [("42",), ("40", "41", "42")])
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("personal", [None, "=?utf-8?q?caf=C3=A9?="])
def test_summary_preserves_quoted_envelope_address_on_real_imap_wire(
    imap_server_factory, monkeypatch, operation, uids, partial, personal
):
    server = imap_server_factory(search_uids=uids, support_partial_search=partial)
    runner = server.stop
    original = runner._uid_response
    # ENVELOPE carries the unquoted local-part component, unlike an RFC5322
    # string header. Keep the fixture wire value independent of header parsing.
    address = (
        b"(("
        + _imap_value(personal)
        + b' NIL "Undisclosed-Recipient:;" "example.net"))'
    )
    envelope = (
        b'(NIL "Synthetic summary" '
        + address
        + b" NIL NIL "
        + address
        + b" "
        + address
        + b' NIL NIL "<quoted-42@example.net>")'
    )
    metadata = (
        b"* 42 FETCH (UID 42 FLAGS (\\Seen bot.followed_up) ENVELOPE "
        + envelope
        + b" BODYSTRUCTURE "
        + _imap_value(
            _body_structure(
                BytesParser(policy=policy.default).parsebytes(_message_bytes("42"))
            )
        )
        + b")\r\n"
    )

    def response(tag, rest):
        data = original(tag, rest)
        if rest.startswith("FETCH ") and rest.endswith(
            "(ENVELOPE FLAGS BODYSTRUCTURE)"
        ):
            data = re.sub(rb"\* 42 FETCH [^\r\n]*\r\n", lambda _: metadata, data)
        return data

    monkeypatch.setattr(runner, "_uid_response", response)
    kwargs = {"folder": "INBOX", "limit": len(uids)}
    if operation == "search_messages":
        kwargs["query"] = "synthetic"

    page = getattr(_client(server), operation)(**kwargs)

    assert [message.uid for message in page.messages] == sorted(
        uids, key=int, reverse=True
    )
    affected = page.messages[0]
    expected = '"Undisclosed-Recipient:;"@example.net'
    if personal is not None:
        expected = '=?utf-8?b?Y2Fmw6k=?= <"Undisclosed-Recipient:;"@example.net>'
    assert affected.subject == "Synthetic summary"
    assert affected.from_addr == expected
    assert affected.to == [expected]
    assert affected.cc == [expected]
    assert affected.snippet == "Plain text body for 42"
    assert page.matched_count == len(uids)
    fetched = [command for command in server.commands if "UID FETCH" in command]
    assert len(fetched) == 2
    assert fetched[0].endswith("(ENVELOPE FLAGS BODYSTRUCTURE)")
    assert fetched[1].endswith("(BODY.PEEK[1]<0.16384>)")
    assert any(command.endswith('EXAMINE "INBOX"') for command in server.commands)
    assert not any(
        "BODY.PEEK[]" in command or " STORE " in command for command in server.commands
    )


@pytest.mark.parametrize("operation", ["list_messages", "search_messages"])
@pytest.mark.parametrize(
    "offset,partial_range",
    [(0, "148:247"), (100, "48:147"), (200, "1:47"), (247, None), (999, None)],
)
def test_native_partial_search_random_access_and_page_boundaries(
    imap_server_factory, operation, offset, partial_range
):
    uids = tuple(str(n * 7) for n in range(1, 248))
    server = imap_server_factory(support_partial_search=True, search_uids=uids)
    kwargs = {"folder": "INBOX", "limit": 100, "offset": offset}
    if operation == "search_messages":
        kwargs["query"] = "invoice"
    page = getattr(_client(server), operation)(**kwargs)
    assert [message.uid for message in page.messages] == list(reversed(uids))[
        offset : offset + 100
    ]
    assert page.matched_count == 247 and page.pagination_supported
    searches = [command for command in server.commands if "UID SEARCH" in command]
    assert len(searches) == (2 if partial_range else 1)
    if partial_range:
        assert searches[1].endswith(
            f"UID SEARCH RETURN (COUNT PARTIAL {partial_range}) UID $"
        )
    else:
        assert not any("UID FETCH" in command for command in server.commands)


@pytest.mark.parametrize("query", ["invoice", "מסך"])
def test_unsupported_pagination_does_not_send_query_on_logout(
    imap_server_factory, query
):
    server = imap_server_factory(support_partial_search=False)
    with pytest.raises(OperationError) as caught:
        _client(server).search_messages(
            folder="INBOX", query=query, limit=20, offset=20
        )
    assert caught.value.domain_code == "pagination_not_supported"
    assert not any("SEARCH" in command for command in server.commands)
    assert server.stop.search_literals == []
    assert any(command.endswith(" LOGOUT") for command in server.commands)


@pytest.mark.parametrize("operation", ["list_messages", "search_messages"])
def test_native_offset_window_recounts_full_response_after_expunge(
    imap_server_factory, monkeypatch, operation
):
    server = imap_server_factory(
        support_partial_search=True, search_uids=tuple(str(n) for n in range(1, 101))
    )
    original = server.stop._uid_response
    expunged = False

    def response(tag, rest):
        nonlocal expunged
        if "COUNT PARTIAL" in rest and not expunged:
            server.stop.search_uids = server.stop.search_uids[1:]
            expunged = True
        return original(tag, rest)

    monkeypatch.setattr(server.stop, "_uid_response", response)
    kwargs = {"folder": "INBOX", "limit": 20, "offset": 20}
    if operation == "search_messages":
        kwargs["query"] = "invoice"
    page = getattr(_client(server), operation)(**kwargs)
    assert [message.uid for message in page.messages] == [
        str(n) for n in range(80, 60, -1)
    ]
    assert page.matched_count == 99
    searches = [command for command in server.commands if "UID SEARCH" in command]
    assert len(searches) == 4
    assert searches[1].endswith("UID SEARCH RETURN (COUNT PARTIAL 61:80) UID $")
    assert searches[2].endswith("UID SEARCH RETURN (COUNT) UID $")
    assert searches[3].endswith("UID SEARCH RETURN (COUNT PARTIAL 60:79) UID $")


@pytest.mark.parametrize(
    "field,key",
    [
        ("from_text", "FROM"),
        ("to_text", "TO"),
        ("cc_text", "CC"),
        ("subject", "SUBJECT"),
        ("body", "BODY"),
    ],
)
@pytest.mark.parametrize("partial", [False, True])
def test_native_field_search_uses_only_requested_scope(
    imap_server_factory, field, key, partial
):
    server = imap_server_factory(support_partial_search=partial, search_uids=("42",))
    arguments: dict[str, Any] = {"folder": "INBOX", "limit": 20, field: "invoice"}
    page = _client(server).search_messages(**arguments)
    searches = [command for command in server.commands if "UID SEARCH" in command]
    assert searches[0].endswith(f'{key} "invoice"')
    assert " TEXT " not in searches[0]
    # The server's selected UID is authoritative; Arbiter does no local matching.
    assert [message.uid for message in page.messages] == ["42"]
    assert page.matched_count == 1 and page.pagination_supported is partial


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("whole_account", [False, True])
def test_batch_search_reuses_native_folder_searches_and_reports_missing_folder(
    imap_server_factory, partial, whole_account, monkeypatch
):
    from arbiter_imap import IMAPRuntime
    from arbiter_imap.config import (
        IMAPAccessPolicyConfig,
        IMAPFolderAccessConfig,
        IMAPFolderAccessRuleConfig,
    )

    server = imap_server_factory(
        support_partial_search=partial,
        selectable_mailboxes={"INBOX", "Sent"},
        search_uids=("41", "42"),
    )
    original_response = server.stop._response

    def response(tag, command, rest):
        if command == "LIST":
            return (
                b'* LIST () "." "INBOX"\r\n'
                b'* LIST () "." "Missing"\r\n'
                b'* LIST () "." "Sent"\r\n' + f"{tag} OK LIST complete\r\n".encode()
            )
        return original_response(tag, command, rest)

    monkeypatch.setattr(server.stop, "_response", response)
    runtime = IMAPRuntime(
        accounts={"test": _client(server)._config},
        imap_client_factory=IMAPClient,
        policies={
            "bot": IMAPAccessPolicyConfig(
                folder_access=IMAPFolderAccessConfig(
                    rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
                )
            )
        },
    )
    search = runtime.search_account if whole_account else runtime.search_messages
    arguments: dict[str, Any] = (
        {"limit_per_folder": 1}
        if whole_account
        else {"folder": ["INBOX", "Missing", "Sent"], "limit": 1}
    )
    result = search(account="test", from_text="sender", body="invoice", **arguments)
    pages = cast(dict[str, dict[str, Any]], result["results"])
    assert list(pages) == ["INBOX", "Missing", "Sent"]
    first, missing, last = pages.values()
    for page, folder in [(first, "INBOX"), (last, "Sent")]:
        assert page["account"] == "test" and page["folder"] == folder
        assert [message["uid"] for message in page["messages"]] == ["42"]
        assert page["matched_count"] == 2 and page["truncated"] is True
        assert page["offset"] == 0 and page["pagination_supported"] is partial
    assert missing["folder"] == "Missing" and "error" in missing
    searches = [command for command in server.commands if "UID SEARCH" in command]
    assert (
        sum(command.endswith('FROM "sender" BODY "invoice"') for command in searches)
        == 2
    )
    assert sum("LOGOUT" in command for command in server.commands) == 3 + whole_account
    # Missing-mailbox diagnosis also uses LIST on that folder's connection.
    assert sum(" LIST " in command for command in server.commands) == 1 + whole_account


@pytest.mark.parametrize("partial", [False, True])
def test_native_unicode_combined_filters_preserve_each_literal_and_date_tail(
    imap_server_factory, partial
):
    server = imap_server_factory(support_partial_search=partial, search_uids=("42",))
    page = _client(server).search_messages(
        folder="INBOX",
        query="מסך",
        from_text="José",
        subject='חשבונית "\\end',
        since="2026-01-01",
        before="2027-01-01",
        limit=20,
    )
    assert [message.uid for message in page.messages] == ["42"]
    assert server.stop.search_literals == [
        "מסך".encode(),
        "José".encode(),
        'חשבונית "\\end'.encode(),
    ]
    tails = server.stop.search_tails
    assert tails[0].startswith(b" FROM {") and tails[1].startswith(b" SUBJECT {")
    assert tails[2] == b" SINCE 01-Jan-2026 BEFORE 01-Jan-2027\r\n"
    searches = [command for command in server.commands if "UID SEARCH" in command]
    assert "CHARSET UTF-8 TEXT {" in searches[0]
    assert len(searches) == (2 if partial else 1)


def test_native_rejection_before_second_search_literal_does_not_leak_it_to_logout(
    imap_server_factory,
):
    server = imap_server_factory()

    class RejectAfterFirst(list):
        def append(self, value):
            super().append(value)
            server.stop.charset_rejection = "NO"

    server.stop.search_literals = RejectAfterFirst()
    with pytest.raises(IMAPOperationError) as caught:
        _client(server).search_messages(
            folder="INBOX", from_text="José", subject="מסך", limit=1
        )
    assert caught.value.domain_code == "unsupported_charset"
    assert server.stop.search_literals == ["José".encode()]
    assert any(command.endswith(" LOGOUT") for command in server.commands)
    assert not any("מסך" in command for command in server.commands)


@pytest.mark.parametrize(
    "capability,query",
    [
        ("X-GM-EXT-1", "+Dino"),
        ("X-GM-EXT-1", "has:attachment in:unread"),
        ("X-GM-EXT-1", "from:person@example.com subject:(invoice OR receipt)"),
        ("X-GM-RAW-PROTOTYPE-4", "+Dino"),
        ("X-GM-RAW-PROTOTYPE-4", "subject:Dino"),
        ("X-GM-RAW-PROTOTYPE-4", "from:person@example.com"),
        ("X-GM-RAW-PROTOTYPE-4", "(+Dino OR +the) AND NOT subject:Dino"),
        ("X-GM-EXT-1 X-GM-RAW-PROTOTYPE-4", "has:attachment in:unread"),
    ],
)
def test_gmail_native_search_uses_post_login_capability_and_truthful_count(
    imap_server_factory, capability, query
):
    server = imap_server_factory(raw_search_capability=capability)
    page = _client(server).search_messages(folder="INBOX", gmail_query=query, limit=2)
    assert [m.uid for m in page.messages] == ["42", "41"]
    assert page.matched_count == 3
    assert not page.pagination_supported
    login_index = next(i for i, c in enumerate(server.commands) if " LOGIN " in c)
    search_index = next(i for i, c in enumerate(server.commands) if " UID SEARCH " in c)
    assert any(
        " CAPABILITY" in c for c in server.commands[login_index + 1 : search_index]
    )
    searches = [c for c in server.commands if "UID SEARCH" in c]
    assert len(searches) == 1 and searches[0].endswith(f'UID SEARCH X-GM-RAW "{query}"')
    assert "RETURN" not in searches[0] and "TEXT" not in searches[0]
    assert any('EXAMINE "INBOX"' in c for c in server.commands)


@pytest.mark.parametrize("capability", ["X-GM-EXT-1", "X-GM-RAW-PROTOTYPE-4"])
def test_gmail_unicode_and_native_filter_share_real_literal_framing(
    imap_server_factory, capability
):
    server = imap_server_factory(raw_search_capability=capability)
    query = "subject:מסך +Dino"
    page = _client(server).search_messages(
        folder="INBOX", gmail_query=query, from_text="José", limit=1
    )
    runner = server.stop
    assert isinstance(runner, _LocalIMAPServerRunner)
    assert runner.search_literals == ["José".encode(), query.encode()]
    assert page.matched_count == 3 and page.messages[0].uid == "42"
    assert any("UID SEARCH CHARSET UTF-8 FROM {5}" in c for c in server.commands)


@pytest.mark.parametrize("capability", ["X-GM-EXT-1", "X-GM-RAW-PROTOTYPE-4"])
def test_gmail_query_rejection_never_falls_back_to_substring(
    imap_server_factory, capability
):
    server = imap_server_factory(raw_search_capability=capability, search_ok=False)
    with pytest.raises(OperationError) as caught:
        _client(server).search_messages(
            folder="INBOX", gmail_query="private-query", limit=1
        )
    assert caught.value.domain_code == "command_rejected"
    assert "private-query" not in str(caught.value.to_dict())
    assert len([c for c in server.commands if "UID SEARCH" in c]) == 1
    assert not any("UID FETCH" in c for c in server.commands)


def test_non_gmail_server_rejects_explicit_gmail_query_before_selection(
    imap_server_factory,
):
    server = imap_server_factory()
    with pytest.raises(OperationError) as caught:
        _client(server).search_messages(folder="INBOX", gmail_query="+Dino", limit=1)
    assert caught.value.domain_code == "gmail_search_not_supported"
    assert not any("EXAMINE" in c or "UID SEARCH" in c for c in server.commands)


@pytest.mark.parametrize("capability", ["X-GM-EXT-1", "X-GM-RAW-PROTOTYPE-4"])
def test_gmail_raw_search_uses_real_partial_extension_only_when_advertised(
    imap_server_factory, capability
):
    server = imap_server_factory(
        raw_search_capability=capability, support_partial_search=True
    )
    page = _client(server).search_messages(
        folder="INBOX", gmail_query="+Dino", limit=1, offset=1
    )
    assert [m.uid for m in page.messages] == ["41"]
    assert page.matched_count == 3 and page.pagination_supported
    searches = [c for c in server.commands if "UID SEARCH" in c]
    assert len(searches) == 2 and 'RETURN (SAVE COUNT) X-GM-RAW "+Dino"' in searches[0]
    assert searches[1].endswith("RETURN (COUNT PARTIAL 2:2) UID $")


def test_gmail_native_search_retains_upstream_response_byte_budget(imap_server_factory):
    server = imap_server_factory(
        raw_search_capability="X-GM-EXT-1",
        search_uids=tuple(str(uid) for uid in range(1, 151)),
    )
    client = _client(server)
    client._config.limits.upstream_server.max_response_bytes = 200
    with pytest.raises(OperationError) as caught:
        client.search_messages(folder="INBOX", gmail_query="+Dino", limit=1)
    assert caught.value.domain_code == "response_too_large"
    assert not any("UID FETCH" in c for c in server.commands)


def test_managed_replacement_over_imap(imap_server_factory, monkeypatch):
    original = _LocalIMAPServerRunner._response

    def respond(self, tag, command, rest):
        if (
            command == "UID"
            and rest.startswith("FETCH ")
            and rest.endswith("(UID FLAGS)")
        ):
            uid = rest.split()[1]
            return (
                f"* 1 FETCH (UID {uid} FLAGS (\\Draft arbiter-managed))\r\n"
                f"{tag} OK done\r\n"
            ).encode()
        data = original(self, tag, command, rest)
        if command == "SELECT":
            data = b"* OK [PERMANENTFLAGS (\\Draft \\Seen \\*)] permitted\r\n" + data
        return data

    monkeypatch.setattr(_LocalIMAPServerRunner, "_response", respond)
    server = imap_server_factory(selectable_mailboxes={"Drafts", "Trash"})
    result = _client(server).change_managed_draft(
        folder="Drafts",
        uid="42",
        uid_validity="1",
        trash="Trash",
        replacement=b"Subject: test\r\n\r\nNew body",
        flags=(r"\Draft", r"\Seen"),
    )
    assert result == {"managed": True, "message_id": "43", "replaced_message_id": "42"}
    actions = [
        line.split(" ", 1)[1]
        for line in server.commands
        if " UID " in line or " APPEND " in line
    ]
    assert actions[1].startswith(r'APPEND "Drafts" (\Draft \Seen arbiter-managed)')
    assert actions[2:] == [
        "UID FETCH 43 (UID FLAGS)",
        "UID FETCH 42 (UID FLAGS)",
        'UID MOVE 42 "Trash"',
    ]


@pytest.fixture
def managed_server(imap_server_factory, monkeypatch, request):
    from arbiter_imap import IMAPRuntime

    original = _LocalIMAPServerRunner._response
    mail: dict[str, dict[str, set[str]]] = {
        "INBOX": {},
        "Work": {},
        "Archive.2026": {},
        "Trash": {},
    }
    mode = getattr(request, "param", False)
    annotated = mode is True
    if isinstance(mode, str):
        mail.update({"Isolation": {}, "All Mail": {}})

    def identity(flags):
        # Shared views point to the same message object under unrelated UIDs.
        if mode == "dovecot":
            return f"{id(flags)}.M1234P123.test,S=65,W=68"
        return str(id(flags))

    origins: dict[tuple[str, str, str], str] = {}
    if annotated:
        mail["Résumé"] = {}
    selected = ""
    utf8 = False

    def respond(self, tag, command, rest):
        nonlocal selected, utf8
        if command == "LOGIN":
            utf8 = False
        if isinstance(mode, str) and command == "CAPABILITY":
            extension = "" if mode == "dovecot" else f" {mode}"
            return f"* CAPABILITY IMAP4rev1 UIDPLUS MOVE{extension} ESEARCH SEARCHRES CONTEXT=SEARCH\r\n{tag} OK done\r\n".encode()
        if annotated and command == "CAPABILITY":
            return f"* CAPABILITY IMAP4rev1 UIDPLUS MOVE ENABLE UTF8=ACCEPT ANNOTATE-EXPERIMENT-1\r\n{tag} OK done\r\n".encode()
        if annotated and command == "ENABLE":
            utf8 = rest == "UTF8=ACCEPT"
            return f"* ENABLED UTF8=ACCEPT\r\n{tag} OK done\r\n".encode()
        if command == "LIST":
            names = [
                name if utf8 or name.isascii() else "R&AOk-sum&AOk-" for name in mail
            ]
            return (
                "".join(f'* LIST () "/" "{name}"\r\n' for name in names)
                + f"{tag} OK listed\r\n"
            ).encode()
        if command in ("SELECT", "EXAMINE"):
            selected = self._mailbox_name(rest)
            support = b"* OK [ANNOTATIONS 2048] supported\r\n" if annotated else b""
            return (
                support
                + b"* OK [PERMANENTFLAGS (\\Seen \\*)] permanent\r\n"
                + original(self, tag, command, rest)
            )
        if command != "UID":
            return original(self, tag, command, rest)

        if rest.startswith("SEARCH "):
            if not rest.endswith("UID $"):
                hidden = re.findall(r"NOT (?:EMAILID|X-GM-MSGID) ([0-9]+)", rest)
                hidden += re.findall(r'NOT X-GUID "([^"]+)"', rest)
                positive = re.fullmatch(r'SEARCH (?:UID \d+ )?X-GUID "([^"]+)"', rest)
                scoped = re.match(r"SEARCH UID (\d+) ", rest)
                self.search_uids = tuple(
                    uid
                    for uid, flags in mail[selected].items()
                    if identity(flags) not in hidden
                    and (not scoped or uid == scoped[1])
                    and (not positive or identity(flags) == positive[1])
                )
                if rest == "SEARCH UID *":
                    self.search_uids = self.search_uids[-1:]
            return original(self, tag, command, rest)
        action, uid_set, args = rest.split(" ", 2)
        ids = uid_set.split(",")
        source = mail[selected]
        done = f"{tag} OK done\r\n"
        if action == "FETCH":
            if args == "(UID X-GUID)" and mode == "dovecot":
                rows = [
                    f"UID {uid} X-GUID {identity(source[uid])}"
                    for uid in ids
                    if uid in source
                ]
            elif args in ("(UID EMAILID)", "(UID X-GM-MSGID)"):
                rows = [
                    (
                        f"UID {uid} EMAILID ({identity(source[uid])})"
                        if mode == "OBJECTID"
                        else f"UID {uid} X-GM-MSGID {identity(source[uid])}"
                    )
                    for uid in ids
                    if uid in source
                ]
            elif isinstance(mode, str) and args != "(UID FLAGS)":
                return original(self, tag, command, rest)
            elif annotated and args.startswith("(UID ANNOTATION "):
                entry = args.split()[2][1:]
                rows = [
                    f"UID {uid} ANNOTATION ({entry} (value.priv {origins.get((selected, uid, entry), 'NIL')}))"
                    for uid in ids
                    if uid in source
                ]
            elif args in ("(UID FLAGS)", "(FLAGS)"):
                rows = [
                    f"UID {uid} FLAGS ({' '.join(source[uid])})"
                    for uid in ids
                    if uid in source
                ]
            else:
                rows = [
                    f'UID {uid} INTERNALDATE "12-Mar-2026 00:00:00 +0000"'
                    for uid in ids
                    if uid in source
                ]
            return (
                "".join(f"* {i} FETCH ({row})\r\n" for i, row in enumerate(rows, 1))
                + done
            ).encode()
        if action == "MOVE":
            folder = self._mailbox_name(args)
            destination = mail[folder]
            moved = [str(int(uid) + 50) for uid in ids]
            for uid, new_uid in zip(ids, moved):
                destination[new_uid] = source.pop(uid)
                for box, old, entry in list(origins):
                    if (box, old) == (selected, uid):
                        origins[folder, new_uid, entry] = origins.pop((box, old, entry))
            code = f"[COPYUID 1 {uid_set} {','.join(moved)}]"
            return f"* OK {code} moved\r\n".encode() + done.encode()
        if action == "STORE":
            if annotated and args.startswith("ANNOTATION "):
                match = re.fullmatch(
                    r"ANNOTATION \((/vendor/arbiter/(?:archive|trash)-origin) \(value.priv (.*)\)\)",
                    args,
                )
                assert match
                entry, value = match.groups()
                for uid in ids:
                    assert uid in source
                    if value == "NIL":
                        origins.pop((selected, uid, entry), None)
                    else:
                        origins[selected, uid, entry] = value
                return done.encode()
            op, marker = args.split()
            assert op in {"+FLAGS.SILENT", "-FLAGS.SILENT"}
            assert marker in {"(arbiter-archived)", "(arbiter-deleted)"}
            for uid in ids:
                flags = source[uid]
                (flags.add if op.startswith("+") else flags.discard)(marker[1:-1])
            return done.encode()
        pytest.fail(action)

    monkeypatch.setattr(_LocalIMAPServerRunner, "_response", respond)
    server = imap_server_factory(selectable_mailboxes=set(mail))
    config = IMAPConfig(
        host=server.host,
        port=server.port,
        username="user@example.com",
        password="secret",
        tls=MailTlsMode.none,
        folders={
            "Archive.{year}": IMAPFolderConfig(kind=IMAPFolderKind.ACTIVE_ARCHIVE),
            "Trash": IMAPFolderConfig(kind=IMAPFolderKind.TRASH),
        },
    )
    policy = IMAPAccessPolicyConfig(
        folder_access=IMAPFolderAccessConfig(
            rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
        ),
        operation_defaults=IMAPFolderPolicyDefaultsConfig(
            archive=IMAPOperationDecision.allow,
            unarchive=IMAPOperationDecision.allow,
            delete=IMAPOperationDecision.allow,
            undelete=IMAPOperationDecision.allow,
        ),
    )
    if isinstance(mode, str):
        config.folders["Isolation"] = IMAPFolderConfig(kind=IMAPFolderKind.QUARANTINE)
        policy.operation_defaults.quarantine = IMAPOperationDecision.allow
        policy.operation_defaults.delete = IMAPOperationDecision.deny
    runtime = IMAPRuntime({"test": config}, {"bot": policy}, IMAPClient)
    return runtime, mail, server


@pytest.mark.parametrize("managed_server", ["dovecot"], indirect=True)
def test_quarantine_doctor_needs_a_real_guid_match(managed_server):
    runtime, mail, server = managed_server
    assert "Cannot verify X-GUID" in str(runtime.test_accounts()["test"])
    # A permitted source need not have an entry in the account's folder map.
    mail["Work"]["42"] = set()
    assert "Quarantine supported" in str(runtime.test_accounts()["test"])
    assert any("UID FETCH 42 (UID X-GUID)" in line for line in server.commands)
    assert not any(" SELECT " in line for line in server.commands)


@pytest.mark.parametrize(
    "managed_server", ["OBJECTID", "X-GM-EXT-1", "dovecot"], indirect=True
)
def test_quarantine_filters_all_views_before_count_and_pagination(managed_server):
    runtime, mail, server = managed_server
    flags = {r"\Seen", "project"}
    mail["Work"]["1"] = flags
    mail["All Mail"] = {"1": set(), "7": set(), "80": flags}
    result = runtime.quarantine_message("test", "1", "Work")
    assert result["status"] == "quarantined" and result["undo_window_seconds"] == 120
    assert mail["Work"] == {} and mail["Isolation"] == {"51": flags}
    assert flags == {r"\Seen", "project"}
    page = runtime.list_messages("test", "All Mail", limit=1, offset=1)
    assert page["matched_count"] == 2 and page["truncated"] is False
    assert [m["uid"] for m in page["messages"]] == ["1"]
    results = runtime.search_account("test", query="update")["results"]
    assert "Isolation" not in results
    assert results["Work"]["matched_count"] == 0
    assert [m["uid"] for m in results["All Mail"]["messages"]] == ["7", "1"]
    with pytest.raises(OperationError) as denied:
        runtime.get_message("test", "80", "All Mail")
    assert denied.value.domain_code == "message_access_denied"
    with pytest.raises(OperationError) as missing:
        runtime.get_message("test", "1", "Work")
    assert missing.value.domain_code == "message_not_found"
    assert not any("UID FETCH 80 (ENVELOPE" in line for line in server.commands)
    restored = runtime.undo_quarantine("test", result["receipt"])
    assert restored["destination_folder"] == "Work"
    assert mail["Isolation"] == {} and mail["Work"] == {"101": flags}
    assert runtime.list_messages("test", "All Mail")["matched_count"] == 3
    with pytest.raises(OperationError, match="already used"):
        runtime.undo_quarantine("test", result["receipt"])
    assert [
        line.split(" UID ")[1]
        for line in server.commands
        if re.search(r" UID (MOVE|STORE|COPY|EXPUNGE) ", line)
    ] == ['MOVE 1 "Isolation"', 'MOVE 51 "Work"']


@pytest.mark.parametrize("managed_server", [True], indirect=True)
def test_recorded_origins_survive_mixed_archive_and_trash_cycles(managed_server):
    runtime, mail, server = managed_server
    mail["Résumé"] = {"1": {"project"}, "2": {r"\Seen"}}
    mail["Work"]["3"] = set()
    folders = runtime.list_folders("test")["folders"]
    assert "Résumé" in [folder["name"] for folder in folders]
    batch = runtime.archive_message("test", ["1", "2"], "Résumé")["results"]
    work = runtime.archive_message("test", "3", "Work")
    for result, folder in [(work, "Work"), (batch[1], "Résumé"), (batch[0], "Résumé")]:
        assert result["origin_status"] == "verified" and result["undo_available"]
        restored = runtime.unarchive_message(
            "test", "Archive.2026", result["destination_message_id"], "1"
        )
        assert restored["destination_folder"] == folder
        assert restored["origin_cleanup"] == restored["marker_cleanup"] == "cleared"
    assert mail["Résumé"] == {"101": {"project"}, "102": {r"\Seen"}}
    assert mail["Work"] == {"103": set()}
    assert runtime.get_message_flags("test", "102", "Résumé")["flags"] == ["SEEN"]
    for uid in ("101", "201"):
        deleted = runtime.delete_message("test", uid, "Résumé")
        assert deleted["origin_status"] == "verified" and deleted["undo_available"]
        restored = runtime.undelete_message(
            "test", "Trash", deleted["destination_message_id"], "1"
        )
        assert (
            restored["destination_folder"] == "Résumé"
            and restored["origin_cleanup"] == "cleared"
        )
    assert mail["Résumé"] == {"301": {"project"}, "102": {r"\Seen"}}
    assert not mail["Trash"] and not mail["Archive.2026"] and not mail["INBOX"]
    assert any(
        "UID STORE 51,52 ANNOTATION (/vendor/arbiter/archive-origin" in c
        for c in server.commands
    )
    assert any(
        "UID STORE 301 ANNOTATION (/vendor/arbiter/trash-origin (value.priv NIL))" in c
        for c in server.commands
    )


def test_archive_batch_over_imap(managed_server):
    runtime, mail, server = managed_server
    mail["INBOX"] = {"40": set(), "41": {r"\Seen"}, "42": set(), "43": {r"\Deleted"}}
    batch = runtime.archive_message("test", ["40", "42"], folder="INBOX")
    assert batch["ok"] and [item["managed"] for item in batch["results"]] == [
        True,
        True,
    ]
    assert mail["INBOX"] == {"41": {r"\Seen"}, "43": {r"\Deleted"}}
    assert mail["Archive.2026"] == {
        "90": {"arbiter-archived"},
        "92": {"arbiter-archived"},
    }
    commands = [line.split(" ", 1)[1] for line in server.commands]
    assert sum(c.startswith("LOGIN ") for c in commands) == 1
    assert sum(c.startswith("LIST ") for c in commands) == 1
    assert [c for c in commands if c.startswith(("SELECT ", "UID "))] == [
        'SELECT "INBOX"',
        "UID FETCH 40,42 (UID ENVELOPE INTERNALDATE)",
        'UID MOVE 40,42 "Archive.2026"',
        'SELECT "Archive.2026"',
        "UID STORE 90,92 +FLAGS.SILENT (arbiter-archived)",
        "UID FETCH 90,92 (UID FLAGS)",
    ]


def test_undelete_uses_only_the_mapped_trash_uid(managed_server) -> None:
    runtime, mail, server = managed_server
    mail["Work"]["1"] = {"project"}
    mail["Trash"]["1"] = {r"\Seen"}
    deleted = runtime.delete_message("test", "1", folder="Work")
    assert deleted["managed"] and deleted["undo_available"] and not deleted["permanent"]
    assert deleted["destination_message_id"] == "51"
    assert mail["Trash"]["51"] == {"project", "arbiter-deleted"}
    args = dict(
        account="test",
        folder=deleted["destination_folder"],
        message_id=deleted["destination_message_id"],
        uid_validity=deleted["destination_uid_validity"],
    )
    restored = runtime.undelete_message(**args)
    assert restored["marker_cleanup"] == "cleared"
    assert restored["destination_message_id"] == "101"
    assert mail["INBOX"] == {"101": {"project"}}
    assert not mail["Work"] and mail["Trash"] == {"1": {r"\Seen"}}
    with pytest.raises(OperationError) as exc:
        runtime.undelete_message(**args)
    assert exc.value.domain_code == "message_not_found"
    assert sum(" UID MOVE " in cmd for cmd in server.commands) == 2


def test_generic_move_cannot_carry_delete_marker_back_into_trash(
    managed_server,
) -> None:
    runtime, mail, server = managed_server
    mail["Work"]["1"] = {"project"}
    deleted = runtime.delete_message("test", "1", folder="Work")
    assert deleted["undo_available"]
    original_args = {
        "account": "test",
        "folder": "Trash",
        "message_id": deleted["destination_message_id"],
        "uid_validity": deleted["destination_uid_validity"],
    }

    client = _client(server)
    client._config.folders["Trash"] = IMAPFolderConfig(kind=IMAPFolderKind.TRASH)
    client.move_message(source_folder="Trash", uid="51", destination_folder="Work")
    assert mail["Work"]["101"] == {"project", "arbiter-deleted"}

    with pytest.raises(OperationError) as exc:
        client.move_message(source_folder="Work", uid="101", destination_folder="Trash")

    assert exc.value.domain_code == "trash_not_managed"
    assert mail["Work"]["101"] == {"project", "arbiter-deleted"}
    assert "151" not in mail["Trash"]
    assert not any(
        command.endswith('UID MOVE 101 "Trash"') for command in server.commands
    )
    with pytest.raises(OperationError) as exc:
        runtime.undelete_message(**original_args)
    assert exc.value.domain_code == "message_not_found"


def test_unarchive_round_trip_to_inbox_over_imap(managed_server) -> None:
    runtime, mail, _ = managed_server
    mail["INBOX"]["1"] = {r"\Seen", "project"}
    mail["Work"]["2"] = {"other"}
    archive = mail["Archive.2026"]

    def archive_message(folder, uid):
        result = runtime.archive_message("test", uid, folder=folder)
        assert result["managed"] and result["undo_available"]
        assert result["destination_uid_validity"] == "1"
        archived_uid = result["destination_message_id"]
        assert "arbiter-archived" in archive[archived_uid]
        return archived_uid

    def restore(uid):
        result = runtime.unarchive_message("test", "Archive.2026", uid, "1")
        assert result["marker_cleanup"] == "cleared"
        restored_uid = result["destination_message_id"]
        assert "arbiter-archived" not in mail["INBOX"][restored_uid]
        return restored_uid

    first = archive_message("INBOX", "1")
    second = archive_message("Work", "2")
    restored = restore(first)
    restore(second)
    repeated = archive_message("INBOX", restored)
    assert restore(repeated) == "201"
    assert not archive and not mail["Work"]
    assert mail["INBOX"] == {"201": {r"\Seen", "project"}, "102": {"other"}}


@pytest.mark.parametrize("rejection", ["NO", "BAD"])
def test_archive_rejected_hierarchy_list_keeps_next_year_independent(
    imap_server_factory, monkeypatch, rejection
):
    original = _LocalIMAPServerRunner._response

    def respond(self, tag, command, rest):
        if command == "LIST":
            if rest == '"Archive.2022" ""':
                return (
                    b'* LIST () "." ""\r\n'
                    + f"{tag} {rejection} private LIST rejection\r\n".encode()
                )
            if rest == '"Archive.2023" ""':
                return b'* LIST () "." ""\r\n' + f"{tag} OK listed\r\n".encode()
            return b'* LIST (\\Noselect \\HasChildren) "." "Archive"\r\n' + (
                f"{tag} OK listed\r\n".encode()
            )
        if command == "CREATE":
            mailbox = self._mailbox_name(rest)
            self.selectable_mailboxes.add(mailbox)
            return f"{tag} OK created\r\n".encode()
        if command == "UID":
            action, uid_set, *args = rest.split()
            if action == "FETCH" and args == ["(UID", "ENVELOPE", "INTERNALDATE)"]:
                rows: list[str] = []
                for index, uid in enumerate(uid_set.split(","), 1):
                    year = "2022" if uid == "40" else "2023"
                    rows.append(
                        f"* {index} FETCH (UID {uid} ENVELOPE "
                        f'("3 Mar {year} 12:00:00 +0000" NIL NIL NIL NIL NIL NIL NIL NIL NIL) '
                        f'INTERNALDATE "03-Mar-{year} 12:00:00 +0000")\r\n'
                    )
                return "".join(rows).encode() + f"{tag} OK fetched\r\n".encode()
            if action == "MOVE":
                destination_uid = str(int(uid_set) + 100)
                return (
                    f"* OK [COPYUID 1 {uid_set} {destination_uid}] moved\r\n"
                    f"{tag} OK moved\r\n"
                ).encode()
        return original(self, tag, command, rest)

    monkeypatch.setattr(_LocalIMAPServerRunner, "_response", respond)
    server = imap_server_factory(
        support_move=True,
        selectable_mailboxes={"INBOX", "Archive"},
    )
    resolver = IMAPPolicyResolver(
        folder_metadata={
            "Archive.{year}": IMAPFolderConfig(kind=IMAPFolderKind.ACTIVE_ARCHIVE)
        },
        policy=IMAPAccessPolicyConfig(
            folder_access=IMAPFolderAccessConfig(
                rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
            )
        ),
    )

    items = _client(server).archive_message(
        target=ArchiveTarget("INBOX", "Archive.{year}", resolver), uids=["40", "42"]
    )

    assert [item.status for item in items] == ["failed", "moved"]
    commands = [line.split(" ", 1)[1] for line in server.commands]
    assert f'LIST "Archive.2022" ""' in commands
    assert f'LIST "Archive.2023" ""' in commands
    assert not any(command.startswith('CREATE "Archive.2022"') for command in commands)
    assert 'CREATE "Archive.2023"' in commands
    assert 'UID MOVE 42 "Archive.2023"' in commands


@pytest.mark.parametrize("list_rejection", ["NO", "BAD"])
def test_archive_rejected_concurrent_create_list_keeps_next_year_independent(
    imap_server_factory, monkeypatch, list_rejection
):
    original = _LocalIMAPServerRunner._response
    ordinary_list_calls = 0

    def respond(self, tag, command, rest):
        nonlocal ordinary_list_calls
        if command == "LIST":
            if rest == '"Archive.2022" ""':
                return b'* LIST () "." ""\r\n' + f"{tag} OK listed\r\n".encode()
            if rest == '"Archive.2023" ""':
                return b'* LIST () "." ""\r\n' + f"{tag} OK listed\r\n".encode()
            ordinary_list_calls += 1
            if ordinary_list_calls == 1:
                return b'* LIST (\\Noselect \\HasChildren) "." "Archive"\r\n' + (
                    f"{tag} OK listed\r\n".encode()
                )
            return (
                b'* LIST () "." "Archive.2022"\r\n'
                + f"{tag} {list_rejection} private LIST rejection\r\n".encode()
            )
        if command == "CREATE":
            mailbox = self._mailbox_name(rest)
            if mailbox == "Archive.2022":
                return f"{tag} NO [ALREADYEXISTS] created concurrently\r\n".encode()
            self.selectable_mailboxes.add(mailbox)
            return f"{tag} OK created\r\n".encode()
        if command == "UID":
            action, uid_set, *args = rest.split()
            if action == "FETCH" and args == ["(UID", "ENVELOPE", "INTERNALDATE)"]:
                rows: list[str] = []
                for index, uid in enumerate(uid_set.split(","), 1):
                    year = "2022" if uid == "40" else "2023"
                    rows.append(
                        f"* {index} FETCH (UID {uid} ENVELOPE "
                        f'("3 Mar {year} 12:00:00 +0000" NIL NIL NIL NIL NIL NIL NIL NIL NIL) '
                        f'INTERNALDATE "03-Mar-{year} 12:00:00 +0000")\r\n'
                    )
                return "".join(rows).encode() + f"{tag} OK fetched\r\n".encode()
            if action == "MOVE":
                destination_uid = str(int(uid_set) + 100)
                return (
                    f"* OK [COPYUID 1 {uid_set} {destination_uid}] moved\r\n"
                    f"{tag} OK moved\r\n"
                ).encode()
        return original(self, tag, command, rest)

    monkeypatch.setattr(_LocalIMAPServerRunner, "_response", respond)
    server = imap_server_factory(
        support_move=True,
        selectable_mailboxes={"INBOX", "Archive"},
    )
    resolver = IMAPPolicyResolver(
        folder_metadata={
            "Archive.{year}": IMAPFolderConfig(kind=IMAPFolderKind.ACTIVE_ARCHIVE)
        },
        policy=IMAPAccessPolicyConfig(
            folder_access=IMAPFolderAccessConfig(
                rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
            )
        ),
    )

    items = _client(server).archive_message(
        target=ArchiveTarget("INBOX", "Archive.{year}", resolver), uids=["40", "42"]
    )

    assert [item.status for item in items] == ["failed", "moved"]
    assert ordinary_list_calls == 2
    commands = [line.split(" ", 1)[1] for line in server.commands]
    assert 'CREATE "Archive.2022"' in commands
    assert 'CREATE "Archive.2023"' in commands
    assert not any(command.startswith("UID MOVE 40 ") for command in commands)
    assert 'UID MOVE 42 "Archive.2023"' in commands


def test_archive_without_native_move_rejects_before_create_over_uidplus_wire(
    imap_server_factory, monkeypatch
):
    original = _LocalIMAPServerRunner._response

    def respond(self, tag, command, rest):
        if command == "CAPABILITY":
            return (
                b"* CAPABILITY IMAP4rev1 UIDPLUS\r\n"
                + f"{tag} OK CAPABILITY completed\r\n".encode()
            )
        if command == "LIST":
            return (f'* LIST () "/" "Archive"\r\n{tag} OK listed\r\n').encode()
        if command == "UID":
            action, uid_set, *args = rest.split()
            if action == "FETCH" and args == ["(UID", "ENVELOPE", "INTERNALDATE)"]:
                return (
                    f"* 1 FETCH (UID {uid_set} ENVELOPE ".encode()
                    + b'("3 Mar 2026 12:00:00 +0000" NIL NIL NIL NIL NIL NIL NIL NIL NIL) '
                    + b'INTERNALDATE "03-Mar-2026 12:00:00 +0000")\r\n'
                    + f"{tag} OK FETCH completed\r\n".encode()
                )
        return original(self, tag, command, rest)

    monkeypatch.setattr(_LocalIMAPServerRunner, "_response", respond)
    server = imap_server_factory(
        support_move=False, selectable_mailboxes={"INBOX", "Archive"}
    )
    template = "Archive/{year}"
    resolver = IMAPPolicyResolver(
        folder_metadata={
            template: IMAPFolderConfig(kind=IMAPFolderKind.ACTIVE_ARCHIVE)
        },
        policy=IMAPAccessPolicyConfig(
            folder_access=IMAPFolderAccessConfig(
                rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
            )
        ),
    )

    items = _client(server).archive_message(
        target=ArchiveTarget("INBOX", template, resolver), uids=["40"]
    )

    assert [item.status for item in items] == ["failed"]
    assert items[0].error is not None
    assert items[0].error.domain_code == "archive_unavailable"
    commands = [line.split(" ", 1)[1] for line in server.commands]
    assert not any(
        command.startswith(
            ("CREATE ", "UID MOVE ", "UID COPY ", "UID STORE ", "UID EXPUNGE ")
        )
        for command in commands
    )


def test_archive_uses_rev2_capability_after_compatible_connection(
    imap_server_factory, monkeypatch
):
    original = _LocalIMAPServerRunner._response

    def respond(self, tag, command, rest):
        if command == "CAPABILITY":
            return (
                b"* CAPABILITY IMAP4rev1 IMAP4rev2 MOVE\r\n"
                + f"{tag} OK CAPABILITY completed\r\n".encode()
            )
        if command == "LIST":
            return b'* LIST () "/" "Archive.2026"\r\n' + f"{tag} OK listed\r\n".encode()
        if command == "UID":
            action, uid_set, *args = rest.split()
            if action == "FETCH" and args == ["(UID", "ENVELOPE", "INTERNALDATE)"]:
                rows: list[str] = []
                for index, uid in enumerate(uid_set.split(","), 1):
                    rows.append(
                        f"* {index} FETCH (UID {uid} ENVELOPE "
                        '("3 Mar 2026 12:00:00 +0000" NIL NIL NIL NIL NIL NIL NIL NIL NIL) '
                        'INTERNALDATE "03-Mar-2026 12:00:00 +0000")\r\n'
                    )
                return "".join(rows).encode() + f"{tag} OK FETCH completed\r\n".encode()
            if action == "MOVE":
                return f"* OK [COPYUID 1 {uid_set} 90,92] moved\r\n{tag} OK MOVE completed\r\n".encode()
        return original(self, tag, command, rest)

    monkeypatch.setattr(_LocalIMAPServerRunner, "_response", respond)
    server = imap_server_factory(
        support_move=True,
        selectable_mailboxes={"INBOX", "Archive.2026"},
    )
    resolver = IMAPPolicyResolver(
        folder_metadata={
            "Archive.{year}": IMAPFolderConfig(kind=IMAPFolderKind.ACTIVE_ARCHIVE)
        },
        policy=IMAPAccessPolicyConfig(
            folder_access=IMAPFolderAccessConfig(
                rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
            )
        ),
    )

    items = _client(server).archive_message(
        target=ArchiveTarget("INBOX", "Archive.{year}", resolver),
        uids=["40", "42"],
    )

    assert [item.status for item in items] == ["moved", "moved"]
    commands = [line.split(" ", 1)[1] for line in server.commands]
    assert "CAPABILITY" in commands
    assert [command for command in commands if command.startswith("UID MOVE ")] == [
        'UID MOVE 40,42 "Archive.2026"'
    ]


@pytest.mark.parametrize("mode", ["conflict", "trailing", "lowercase"])
def test_archive_copyuid_capture_handles_case_and_brackets(
    imap_server_factory, monkeypatch, mode
):
    original = _LocalIMAPServerRunner._response

    def respond(self, tag, command, rest):
        if command == "LIST":
            return f'* LIST () "/" "Saved"\r\n{tag} OK listed\r\n'.encode()
        if command == "SELECT":
            return b"* OK [PERMANENTFLAGS (\\Seen \\*)] permanent\r\n" + original(
                self, tag, command, rest
            )
        if command == "UID":
            if rest == "FETCH 42 (UID)":
                return f"* 1 FETCH (UID 42)\r\n{tag} OK fetched\r\n".encode()
            if rest.startswith("MOVE 42 "):
                if mode == "conflict":
                    return (
                        b"* OK [COPYUID 1 42 142] moved\r\n"
                        + f"{tag} OK [copyuid 1 42 144] moved\r\n".encode()
                    )
                code = "COPYUID" if mode == "trailing" else "copyuid"
                detail = " [extra]" if mode == "trailing" else ""
                return (
                    f"* OK [{code} 1 42 142] moved{detail}\r\n" f"{tag} OK moved\r\n"
                ).encode()
            if rest == "STORE 142 +FLAGS.SILENT (arbiter-archived)":
                return f"{tag} OK stored\r\n".encode()
            if rest == "FETCH 142 (UID FLAGS)":
                return (
                    f"* 1 FETCH (UID 142 FLAGS (arbiter-archived))\r\n"
                    f"{tag} OK fetched\r\n"
                ).encode()
        return original(self, tag, command, rest)

    monkeypatch.setattr(_LocalIMAPServerRunner, "_response", respond)
    server = imap_server_factory(
        support_move=True, selectable_mailboxes={"INBOX", "Saved"}
    )
    resolver = IMAPPolicyResolver(
        folder_metadata={"Saved": IMAPFolderConfig(kind=IMAPFolderKind.ACTIVE_ARCHIVE)},
        policy=IMAPAccessPolicyConfig(
            folder_access=IMAPFolderAccessConfig(
                rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
            )
        ),
    )

    items = _client(server).archive_message(
        target=ArchiveTarget("INBOX", "Saved", resolver), uids=["42"]
    )

    commands = [line.split(" ", 1)[1] for line in server.commands]
    if mode == "conflict":
        assert items[0].status == "uncertain"
        assert items[0].destination_uid is None
        assert not any(command.startswith("UID STORE ") for command in commands)
    else:
        assert items[0].status == "moved"
        assert items[0].destination_uid == "142"
        assert items[0].managed
        assert "UID STORE 142 +FLAGS.SILENT (arbiter-archived)" in commands


@pytest.mark.parametrize(
    "mode, expected_managed",
    [("lowercase_and_brackets", True), ("mixed_validity_conflict", False)],
)
def test_archive_selection_response_codes_handle_case_and_brackets(
    imap_server_factory, monkeypatch, mode, expected_managed
):
    original = _LocalIMAPServerRunner._response

    def respond(self, tag, command, rest):
        if command == "LIST":
            return f'* LIST () "/" "Saved"\r\n{tag} OK listed\r\n'.encode()
        if command == "SELECT" and self._mailbox_name(rest) == "Saved":
            if mode == "mixed_validity_conflict":
                validity = (
                    b"* OK [uIdVaLiDiTy 98] conflicting\r\n"
                    b"* OK [UIDVALIDITY 73] valid\r\n"
                )
                permanent = b"* OK [PERMANENTFLAGS (\\Seen \\*)] supported\r\n"
            else:
                validity = b"* OK [uIdVaLiDiTy 73] UIDs valid\r\n"
                permanent = (
                    b"* OK [pErMaNeNtFlAgS (\\Seen \\*)] supported [details]\r\n"
                )
            return (
                b"* 1 EXISTS\r\n"
                + validity
                + permanent
                + f"{tag} OK [READ-WRITE] SELECT completed\r\n".encode()
            )
        if command != "UID":
            return original(self, tag, command, rest)
        if rest == "FETCH 42 (UID)":
            return f"* 1 FETCH (UID 42)\r\n{tag} OK fetched\r\n".encode()
        if rest.startswith("MOVE 42 "):
            return (
                b"* OK [COPYUID 73 42 142] moved\r\n" + f"{tag} OK moved\r\n".encode()
            )
        if rest == "STORE 142 +FLAGS.SILENT (arbiter-archived)":
            return f"{tag} OK stored\r\n".encode()
        if rest == "FETCH 142 (UID FLAGS)":
            return (
                f"* 1 FETCH (UID 142 FLAGS (arbiter-archived))\r\n"
                f"{tag} OK fetched\r\n"
            ).encode()
        return original(self, tag, command, rest)

    monkeypatch.setattr(_LocalIMAPServerRunner, "_response", respond)
    server = imap_server_factory(
        support_move=True, selectable_mailboxes={"INBOX", "Saved"}
    )
    resolver = IMAPPolicyResolver(
        folder_metadata={"Saved": IMAPFolderConfig(kind=IMAPFolderKind.ACTIVE_ARCHIVE)},
        policy=IMAPAccessPolicyConfig(
            folder_access=IMAPFolderAccessConfig(
                rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
            )
        ),
    )

    (item,) = _client(server).archive_message(
        target=ArchiveTarget("INBOX", "Saved", resolver), uids=["42"]
    )

    commands = [line.split(" ", 1)[1] for line in server.commands]
    stores = [command for command in commands if command.startswith("UID STORE ")]
    marker_fetches = [
        command for command in commands if command == "UID FETCH 142 (UID FLAGS)"
    ]
    assert item.status == "moved" and item.destination_uid == "142"
    assert item.managed is expected_managed
    assert len(stores) == int(expected_managed)
    assert len(marker_fetches) == int(expected_managed)


def test_archive_keeps_copyuid_received_before_connection_drop(
    imap_server_factory, monkeypatch
):
    original = _LocalIMAPServerRunner._response

    def respond(self, tag, command, rest):
        if command == "LIST":
            return (
                b'* LIST () "/" "Archive.2026"\r\n'
                b'* LIST () "/" "Archive.2023"\r\n' + f"{tag} OK listed\r\n".encode()
            )
        if command == "UID":
            action, uid_set, *args = rest.split()
            if action == "FETCH" and args == ["(UID", "ENVELOPE", "INTERNALDATE)"]:
                rows: list[str] = []
                for index, uid in enumerate(uid_set.split(","), 1):
                    year = "2023" if uid == "43" else "2026"
                    rows.append(
                        f"* {index} FETCH (UID {uid} ENVELOPE "
                        f'("3 Mar {year} 12:00:00 +0000" NIL NIL NIL NIL NIL NIL NIL NIL NIL) '
                        f'INTERNALDATE "03-Mar-{year} 12:00:00 +0000")\r\n'
                    )
                return "".join(rows).encode() + f"{tag} OK FETCH completed\r\n".encode()
            if action == "MOVE" and uid_set == "40,42":
                self.close_after_response = True
                return b"* OK [COPYUID 73 40,42 90,92] moved\r\n"
        return original(self, tag, command, rest)

    monkeypatch.setattr(_LocalIMAPServerRunner, "_response", respond)
    server = imap_server_factory(
        support_move=True,
        selectable_mailboxes={"INBOX", "Archive.2026", "Archive.2023"},
    )
    resolver = IMAPPolicyResolver(
        folder_metadata={
            "Archive.{year}": IMAPFolderConfig(kind=IMAPFolderKind.ACTIVE_ARCHIVE)
        },
        policy=IMAPAccessPolicyConfig(
            folder_access=IMAPFolderAccessConfig(
                rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
            )
        ),
    )

    items = _client(server).archive_message(
        target=ArchiveTarget("INBOX", "Archive.{year}", resolver),
        uids=["40", "42", "43"],
    )

    assert [item.status for item in items] == ["uncertain", "uncertain", "unattempted"]
    assert [(item.destination_uid, item.validity) for item in items[:2]] == [
        ("90", "73"),
        ("92", "73"),
    ]
    assert items[2].error is not None and items[2].error.replay == "safe"
    commands = [line.split(" ", 1)[1] for line in server.commands]
    assert 'UID MOVE 40,42 "Archive.2026"' in commands
    assert not any(command.startswith("UID MOVE 43 ") for command in commands)
    assert not any(
        command.startswith(("UID STORE ", "UID EXPUNGE ")) for command in commands
    )


@pytest.mark.parametrize("uids", [("42",), ("40", "42")])
def test_move_only_archive_over_imap_uses_one_move_per_uid(
    imap_server_factory, monkeypatch, uids
):
    original = _LocalIMAPServerRunner._response

    def respond(self, tag, command, rest):
        if command == "CAPABILITY":
            return (
                b"* CAPABILITY IMAP4rev1 MOVE\r\n"
                + f"{tag} OK CAPABILITY completed\r\n".encode()
            )
        if command == "LIST":
            return b'* LIST () "/" "Archive.2026"\r\n' + f"{tag} OK listed\r\n".encode()
        if command == "SELECT":
            return b"* OK [PERMANENTFLAGS (\\Seen \\*)] permanent\r\n" + original(
                self, tag, command, rest
            )
        if command != "UID":
            return original(self, tag, command, rest)
        action, uid_set, *args = rest.split()
        if action == "FETCH" and args == ["(UID", "ENVELOPE", "INTERNALDATE)"]:
            rows: list[str] = []
            for index, uid in enumerate(uid_set.split(","), 1):
                rows.append(
                    f"* {index} FETCH (UID {uid} ENVELOPE "
                    '("3 Mar 2026 12:00:00 +0000" NIL NIL NIL NIL NIL NIL NIL NIL NIL) '
                    'INTERNALDATE "03-Mar-2026 12:00:00 +0000")\r\n'
                )
            return "".join(rows).encode() + f"{tag} OK FETCH completed\r\n".encode()
        if action == "MOVE":
            return f"{tag} OK MOVE completed\r\n".encode()
        return original(self, tag, command, rest)

    monkeypatch.setattr(_LocalIMAPServerRunner, "_response", respond)
    server = imap_server_factory(
        support_move=True,
        selectable_mailboxes={"INBOX", "Archive.2026"},
    )
    resolver = IMAPPolicyResolver(
        folder_metadata={
            "Archive.{year}": IMAPFolderConfig(kind=IMAPFolderKind.ACTIVE_ARCHIVE)
        },
        policy=IMAPAccessPolicyConfig(
            folder_access=IMAPFolderAccessConfig(
                rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
            )
        ),
    )

    items = _client(server).archive_message(
        target=ArchiveTarget("INBOX", "Archive.{year}", resolver), uids=list(uids)
    )

    assert [item.status for item in items] == ["moved"] * len(uids)
    assert all(item.destination_uid is None and item.validity is None for item in items)
    assert all(item.managed is False for item in items)
    commands = [line.split(" ", 1)[1] for line in server.commands]
    assert "CAPABILITY" in commands
    assert sum(command.startswith("LOGIN ") for command in commands) == 1
    assert [command for command in commands if command.startswith("UID MOVE ")] == [
        f'UID MOVE {uid} "Archive.2026"' for uid in uids
    ]
    assert not any(
        command.startswith(("UID COPY ", "UID STORE ", "UID EXPUNGE "))
        for command in commands
    )
    assert 'SELECT "Archive.2026"' not in commands


def test_archive_readonly_destination_logs_out_cleanly(
    imap_server_factory, monkeypatch
):
    original_response = _LocalIMAPServerRunner._response

    def respond(self, tag, command, rest):
        if command == "LIST":
            return b'* LIST () "/" "Archive.2026"\r\n' + f"{tag} OK listed\r\n".encode()
        if command == "SELECT" and self._mailbox_name(rest) == "Archive.2026":
            return (
                b"* 1 EXISTS\r\n"
                b"* OK [UIDVALIDITY 1] UIDs valid\r\n"
                b"* OK [PERMANENTFLAGS (\\Seen \\*)] permanent\r\n"
                + f"{tag} OK [READ-ONLY] SELECT completed\r\n".encode()
            )
        if command == "UID":
            action, uid_set, *args = rest.split()
            if action == "FETCH" and args == ["(UID", "ENVELOPE", "INTERNALDATE)"]:
                return (
                    f"* 1 FETCH (UID {uid_set} ENVELOPE ".encode()
                    + b'("3 Mar 2026 12:00:00 +0000" NIL NIL NIL NIL NIL NIL NIL NIL NIL) '
                    + b'INTERNALDATE "03-Mar-2026 12:00:00 +0000")\r\n'
                    + f"{tag} OK FETCH completed\r\n".encode()
                )
            if action == "MOVE":
                return (
                    b"* OK [COPYUID 1 42 142] moved\r\n"
                    + f"{tag} OK MOVE completed\r\n".encode()
                )
        return original_response(self, tag, command, rest)

    monkeypatch.setattr(_LocalIMAPServerRunner, "_response", respond)
    original_shutdown = imaplib.IMAP4.shutdown
    shutdowns: list[imaplib.IMAP4] = []

    def track_shutdown(server):
        shutdowns.append(server)
        original_shutdown(server)

    monkeypatch.setattr(imaplib.IMAP4, "shutdown", track_shutdown)
    server = imap_server_factory(
        support_move=True,
        selectable_mailboxes={"INBOX", "Archive.2026"},
    )
    resolver = IMAPPolicyResolver(
        folder_metadata={
            "Archive.{year}": IMAPFolderConfig(kind=IMAPFolderKind.ACTIVE_ARCHIVE)
        },
        policy=IMAPAccessPolicyConfig(
            folder_access=IMAPFolderAccessConfig(
                rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
            )
        ),
    )

    items = _client(server).archive_message(
        target=ArchiveTarget("INBOX", "Archive.{year}", resolver), uids=["42"]
    )

    assert len(items) == 1
    assert items[0].status == "moved" and items[0].managed is False
    commands = [line.split(" ", 1)[1] for line in server.commands]
    assert 'SELECT "Archive.2026"' in commands
    assert commands[-1] == "LOGOUT"
    assert len(shutdowns) == 1
    assert shutdowns[0].sock.fileno() == -1


def _summary_fetch_uids(server: LocalIMAPServer) -> list[str]:
    fetched = [c for c in server.commands if "UID FETCH" in c and "ENVELOPE" in c]
    return [
        uid for c in fetched for uid in c.split("UID FETCH ")[1].split()[0].split(",")
    ]


def test_unread_search_finds_unread_mail_older_than_a_page_of_read_mail(
    imap_server_factory,
):
    # UID 3 is unread; UIDs 4-30 are newer read mail, more than one 20-message page.
    server = imap_server_factory(
        search_uids=tuple(str(uid) for uid in range(1, 31)), unseen_uids=("3",)
    )
    everything = _client(server).search_messages(
        folder="INBOX", since="2000-01-01", limit=20
    )
    assert "3" not in [message.uid for message in everything.messages]
    server.commands.clear()

    page = _client(server).search_messages(folder="INBOX", seen=False, limit=20)
    assert [message.uid for message in page.messages] == ["3"]
    assert page.matched_count == 1
    assert _summary_fetch_uids(server) == ["3"]
    assert any(c.endswith('EXAMINE "INBOX"') for c in server.commands)
    searches = [c for c in server.commands if "UID SEARCH" in c]
    assert len(searches) == 1 and searches[0].endswith("UID SEARCH UNSEEN")
    assert not any(" STORE " in c or " SELECT " in c for c in server.commands)


def test_unread_search_paginates_over_the_filtered_set(imap_server_factory):
    unseen = tuple(str(uid) for uid in range(1, 51, 2))
    server = imap_server_factory(
        support_partial_search=True,
        search_uids=tuple(str(uid) for uid in range(1, 51)),
        unseen_uids=unseen,
    )
    page = _client(server).search_messages(
        folder="INBOX", seen=False, limit=10, offset=10
    )
    assert [m.uid for m in page.messages] == list(reversed(unseen))[10:20]
    assert page.matched_count == len(unseen) and page.pagination_supported
    searches = [c for c in server.commands if "UID SEARCH" in c]
    assert "RETURN (SAVE COUNT) UNSEEN" in searches[0]


def test_unread_search_with_no_matches_fetches_nothing(imap_server_factory):
    server = imap_server_factory(unseen_uids=())
    page = _client(server).search_messages(folder="INBOX", seen=False, limit=20)
    assert page.messages == [] and page.matched_count == 0
    assert not any("UID FETCH" in c for c in server.commands)


def test_personal_inbox_unread_search_and_read_preserve_the_unread_set(
    imap_server_factory,
):
    # Default personal policy: SEEN is read_only and mark_read is deny.
    from arbiter_imap import IMAPRuntime
    from arbiter_server.errors import PluginPolicyError

    server = imap_server_factory(
        search_uids=("1", "2", "3"), unseen_uids=("3",), support_partial_search=True
    )
    runtime = IMAPRuntime(
        accounts={"test": _client(server)._config},
        imap_client_factory=IMAPClient,
        policies={
            "bot": IMAPAccessPolicyConfig(
                folder_access=IMAPFolderAccessConfig(
                    rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
                )
            )
        },
    )

    def unread_uids() -> list[str]:
        result = runtime.search_messages(account="test", folder="INBOX", seen=False)
        return [m["uid"] for m in cast(list[dict[str, Any]], result["messages"])]

    assert unread_uids() == ["3"]
    message = runtime.get_message(account="test", message_id="3", folder="INBOX")
    assert cast(dict[str, Any], message["message"])["uid"] == "3"
    assert unread_uids() == ["3"]

    commands_before_denials = len(server.commands)
    with pytest.raises(PluginPolicyError):
        runtime.mark_message_read(account="test", message_id="3", folder="INBOX")
    with pytest.raises(PluginPolicyError):
        runtime.update_message_flags(
            account="test", message_id="3", folder="INBOX", add_flags=["\\Seen"]
        )
    assert len(server.commands) == commands_before_denials
    assert unread_uids() == ["3"]

    commands = server.commands
    assert not any(" STORE " in c or " SELECT " in c for c in commands)
    assert any(c.endswith('EXAMINE "INBOX"') for c in commands)
    assert any("UID FETCH 3 (BODY.PEEK[" in c for c in commands)
    assert not any(re.search(r"BODY\[", c) and "PEEK" not in c for c in commands)


@pytest.mark.parametrize("status", ["OK", "BAD"])
def test_create_folder_over_imap(imap_server_factory, monkeypatch, status):
    original = _LocalIMAPServerRunner._response

    def respond(self, tag, command, rest):
        if command == "LOGOUT":
            # A response limit error must not replace either CREATE outcome.
            return b"* BYE " + b"x" * 1024 + b"\r\n"
        if command == "LIST":
            if rest == '"Work.My Tasks" ""':
                return b'* LIST () "." ""\r\n' + f"{tag} OK listed\r\n".encode()
            rows = "".join(
                f'* LIST () "." "{name}"\r\n' for name in self.selectable_mailboxes
            )
            return (rows + f"{tag} OK listed\r\n").encode()
        if command == "CREATE":
            assert rest == '"Work.My Tasks"'
            if status == "OK":
                self.selectable_mailboxes.add("Work.My Tasks")
            return f"{tag} {status} private diagnostic\r\n".encode()
        return original(self, tag, command, rest)

    monkeypatch.setattr(_LocalIMAPServerRunner, "_response", respond)
    server = imap_server_factory(selectable_mailboxes={"Work"})
    resolver = IMAPPolicyResolver(
        folder_metadata={},
        policy=IMAPAccessPolicyConfig(
            folder_access=IMAPFolderAccessConfig(
                rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
            ),
            create_folders=[IMAPFolderNameRuleConfig(allow_exact="Work.My Tasks")],
        ),
    )
    client = _client(server)
    client._config.limits.upstream_server.max_response_bytes = 512
    if status == "OK":
        client.create_folder("Work.My Tasks", resolver)
    else:
        with pytest.raises(OperationError) as error:
            client.create_folder("Work.My Tasks", resolver)
        assert error.value.domain_code == "folder_create_rejected"
        assert "private" not in str(error.value.to_dict())
    assert sum(" CREATE " in line for line in server.commands) == 1


@pytest.mark.parametrize("status", ["OK", "BAD"])
def test_rename_folder_over_imap(imap_server_factory, monkeypatch, status):
    original = _LocalIMAPServerRunner._response

    def respond(self, tag, command, rest):
        if command == "LIST":
            if rest == '"Work.New Name" ""':
                return b'* LIST () "." ""\r\n' + f"{tag} OK listed\r\n".encode()
            rows = "".join(
                f'* LIST () "." "{name}"\r\n' for name in self.selectable_mailboxes
            )
            return (rows + f"{tag} OK listed\r\n").encode()
        if command == "RENAME":
            assert rest == '"Work.Old" "Work.New Name"'
            if status == "OK":
                self.selectable_mailboxes = {
                    "Work",
                    "Work.New Name",
                    "Work.New Name.Child",
                }
                return (
                    b'* LIST () "." "Work.New Name"\r\n'
                    + f"{tag} OK renamed\r\n".encode()
                )
            return f"{tag} BAD private diagnostic\r\n".encode()
        return original(self, tag, command, rest)

    monkeypatch.setattr(_LocalIMAPServerRunner, "_response", respond)
    server = imap_server_factory(
        selectable_mailboxes={"Work", "Work.Old", "Work.Old.Child"}
    )
    resolver = IMAPPolicyResolver(
        folder_metadata={},
        policy=IMAPAccessPolicyConfig(
            folder_access=IMAPFolderAccessConfig(
                rules=[IMAPFolderAccessRuleConfig(allow_glob="*")]
            ),
            rename_folders=[
                IMAPFolderRenameRuleConfig(
                    source=IMAPFolderNameRuleConfig(allow_regex=r"Work\.Old(\.Child)?"),
                    destination=IMAPFolderNameRuleConfig(
                        allow_regex=r"Work\.New Name(\.Child)?"
                    ),
                )
            ],
        ),
    )
    client = _client(server)
    if status == "OK":
        client.rename_folder("Work.Old", "Work.New Name", resolver)
    else:
        with pytest.raises(OperationError) as error:
            client.rename_folder("Work.Old", "Work.New Name", resolver)
        assert error.value.domain_code == "folder_rename_rejected"
        assert "private" not in str(error.value.to_dict())
    assert sum(" RENAME " in line for line in server.commands) == 1
    assert not any(" CREATE " in line or " DELETE " in line for line in server.commands)


@pytest.mark.parametrize("result", ["OK", "BAD", "nonempty", "literal", "status-no"])
def test_delete_folder_over_imap(imap_server_factory, monkeypatch, result):
    original = _LocalIMAPServerRunner._response

    def respond(self, tag, command, rest):
        if command == "LIST":
            rows = "".join(
                f'* LIST () "." "{name}"\r\n' for name in self.selectable_mailboxes
            )
            return (rows + f"{tag} OK listed\r\n").encode()
        if command == "STATUS":
            assert rest == '"Work.My Tasks" (MESSAGES)'
            if result == "status-no":
                return f"{tag} NO private detail\r\n".encode()
            name = "{13}\r\nWork.My Tasks" if result == "literal" else '"Work.My Tasks"'
            count = 1 if result == "nonempty" else 0
            return (
                f"* STATUS {name} (MESSAGES {count})\r\n{tag} OK counted\r\n".encode()
            )
        if command == "DELETE":
            assert rest == '"Work.My Tasks"'
            if result == "BAD":
                return f"{tag} BAD private detail\r\n".encode()
            self.selectable_mailboxes.remove("Work.My Tasks")
            return (
                b'* LIST () "." "Work.My Tasks"\r\n' + f"{tag} OK deleted\r\n".encode()
            )
        return original(self, tag, command, rest)

    monkeypatch.setattr(_LocalIMAPServerRunner, "_response", respond)
    server = imap_server_factory(
        selectable_mailboxes={"Work", "Work.My Tasks", "Work.My Tasks2"}
    )
    client = _client(server)
    if result in ("OK", "literal"):
        client.delete_folder("Work.My Tasks")
    else:
        with pytest.raises(OperationError) as exc:
            client.delete_folder("Work.My Tasks")
        assert "private" not in str(exc.value.to_dict())
        if result == "nonempty":
            assert exc.value.domain_code == "folder_not_empty"
        if result == "BAD":
            assert exc.value.domain_code == "folder_delete_rejected"
    commands = [line.split()[1] for line in server.commands]
    assert commands.count("DELETE") == int(result not in ("nonempty", "status-no"))
    if "DELETE" in commands:
        assert commands[commands.index("DELETE") - 1] == "STATUS"
    assert not {"CREATE", "RENAME", "EXPUNGE", "STORE"}.intersection(commands)

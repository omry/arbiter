from __future__ import annotations

import base64
from dataclasses import dataclass, field
import re

from arbiter_server.errors import OperationError
from arbiter_server.services import OperationDescriptor

from .state import reference_key
from .transport import check_response, decode_json, failure


@dataclass(frozen=True)
class ReceiveUpdatesInput:
    account: str = field(metadata={"description": "Configured WhatsApp account."})
    offset: int | None = field(
        default=None,
        metadata={
            "description": "Exact provider cursor. Required initially and for replay.",
            "minimum": 0,
            "maximum": 2**63 - 1,
        },
    )
    replay: bool = field(
        default=False,
        metadata={"description": "Read history without replacing normal continuation."},
    )


RECEIVE_UPDATES = OperationDescriptor(
    "receive_updates",
    "Receive projected updates and commit their sources before returning. "
    "Replay requires an explicit offset and preserves normal continuation.",
    ReceiveUpdatesInput,
)


def validate_arguments(account, offset, replay) -> None:
    if not isinstance(account, str) or not account:
        raise failure("validation_error", "unknown_account")
    if offset is not None and (type(offset) is not int or not 0 <= offset < 2**63):
        raise failure("validation_error", "invalid_cursor")
    if type(replay) is not bool:
        raise failure("validation_error", "invalid_replay")
    if replay and offset is None:
        raise failure("validation_error", "cursor_required")


def identity(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value.encode("utf-8")) > 512
        or any(ord(c) < 32 for c in value)
    ):
        raise failure("upstream_protocol_error", "invalid_identity")
    return value


def participant(value: object, *, quoted: bool = False) -> str:
    prefixes = ("user:", "agent:") if quoted else ("user:",)
    if (
        not isinstance(value, str)
        or len(value.encode("utf-8")) > 256
        or not any(value.startswith(p) and len(value) > len(p) for p in prefixes)
        or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)
    ):
        raise ValueError("invalid participant")
    return value


# Entries to request when a page exceeds the response limit.
PAGE_LIMITS = (100, 25, 1)
MAX_TIMESTAMP = 253402300799  # 9999-12-31T23:59:59Z


def timestamp(value: object) -> int:
    """Parse canonical whole Unix seconds. History expiry compares these."""
    if (
        not isinstance(value, str)
        or re.fullmatch(r"0|[1-9][0-9]{0,11}", value) is None
        or int(value) > MAX_TIMESTAMP
    ):
        raise ValueError("invalid timestamp")
    return int(value)


def _text(value: object) -> None:
    if not isinstance(value, str):
        raise ValueError("invalid text")
    value.encode("utf-8")  # Reject lone surrogates that cannot be returned.


def validate_contact(contact: dict) -> None:
    participant(contact["wa_id"])
    if "profile" in contact:
        _text(contact["profile"]["name"])


def validate_status(status: dict) -> None:
    identity(status["id"])
    participant(status["recipient_id"])
    timestamp(status["timestamp"])
    if status["status"] not in ("delivered", "read"):
        raise ValueError("unsupported status")


def validate_message(message: dict) -> None:
    payloads = {"text", "image", "audio", "video", "document", "sticker", "reaction"}
    identity(message["id"])
    participant(message["from"])
    timestamp(message["timestamp"])
    kind = message["type"]
    if kind not in payloads or payloads.intersection(message) != {kind}:
        raise ValueError("invalid message payload selection")
    payload = message[kind]
    if not isinstance(payload, dict):
        raise ValueError("invalid message payload")
    if "context" in message:
        context = message["context"]
        if not isinstance(context, dict):
            raise ValueError("invalid quoted context")
        identity(context["id"])
        participant(context["from"], quoted=True)
    if kind == "text":
        _text(payload["body"])
    elif kind == "reaction":
        identity(payload["message_id"])
        _text(payload["emoji"])
    else:
        identity(payload["id"])
        identity(payload["mime_type"])
        digest = payload["sha256"]
        if (
            not isinstance(digest, str)
            or len(base64.b64decode(digest, validate=True)) != 32
        ):
            raise ValueError("invalid media digest")
        for key in ("caption", "filename"):
            if key in payload:
                _text(payload[key])
        for key in ("voice", "animated"):
            if key in payload and type(payload[key]) is not bool:
                raise ValueError("invalid media flag")
        if kind == "sticker" and payload.get("animated") is not False:
            raise ValueError("unsupported incoming sticker")


def is_valid(validate, record: dict) -> bool:
    """Classify one record. A bad record never fails its whole page."""
    try:
        validate(record)
        return True
    except (KeyError, TypeError, ValueError, OperationError):
        return False


def read_envelope(response, offset: int) -> tuple[str | None, dict, int]:
    """Validate everything the cursor and provider identity depend on."""
    check_response(response)
    if response.status == 204:
        if response.body:
            raise failure("upstream_protocol_error", "invalid_response")
        return None, {}, offset
    try:
        data = decode_json(response.body)
        if data.get("object") != "whatsapp_agent_platform":
            raise ValueError
        entries = data["entry"]
        if not isinstance(entries, list) or len(entries) != 1:
            raise ValueError
        provider_id = identity(entries[0]["id"])
        changes = entries[0]["changes"]
        if (
            not isinstance(changes, list)
            or len(changes) != 1
            or changes[0]["field"] != "messages"
        ):
            raise ValueError
        value = changes[0]["value"]
        if value["messaging_product"] != "whatsapp":
            raise ValueError
        for key in ("contacts", "messages", "statuses"):
            if (
                not isinstance(value[key], list)
                or len(value[key]) > 100
                or any(not isinstance(record, dict) for record in value[key])
            ):
                raise ValueError
        next_offset = data["next_offset"]
        if type(next_offset) is not int or not offset < next_offset < 2**63:
            raise ValueError
        return provider_id, value, next_offset
    except (KeyError, TypeError, ValueError, IndexError):
        raise failure("upstream_protocol_error", "invalid_response") from None


def update_page(response, offset: int) -> tuple[str | None, list[dict], int]:
    """Return only fully valid messages for administrative scans."""
    provider_id, value, next_offset = read_envelope(response, offset)
    messages = [
        message
        for message in value.get("messages", [])
        if is_valid(validate_message, message)
    ]
    return provider_id, messages, next_offset


def _placeholder(record: dict, participant_key: str, kind_key: str) -> dict:
    """Describe an unreadable record using only fields that validate alone."""
    result = {}
    for key, validate in (
        ("id", identity),
        (participant_key, participant),
        ("timestamp", timestamp),
    ):
        try:
            validate(record[key])
        except (KeyError, TypeError, ValueError, OperationError):
            continue
        result[key] = record[key]
    return {
        **result,
        kind_key: "unsupported",
        "unsupported": {"category": "projection_failed"},
    }


def _project_message(message: dict, media_ingress: bool) -> dict:
    kind = message["type"]
    payload = message[kind]
    projected = {key: message[key] for key in ("id", "from", "timestamp", "type")}
    if kind == "text":
        projected[kind] = {"body": payload["body"]}
    elif kind == "reaction":
        projected[kind] = {key: payload[key] for key in ("message_id", "emoji")}
    elif not media_ingress:
        # The input was still validated. Drop every usable handle and detail.
        projected[kind] = {"withheld": True}
    else:
        fields = {"id", "mime_type", "sha256"}
        if kind in {"image", "video", "document"}:
            fields.add("caption")
        if kind == "document":
            fields.add("filename")
        if kind == "audio":
            fields.add("voice")
        if kind == "sticker":
            fields.add("animated")
        projected[kind] = {key: payload[key] for key in fields if key in payload}
    if "context" in message:
        projected["context"] = {key: message["context"][key] for key in ("id", "from")}
    return projected


def project_page(
    response, requested: int, provider_id: str, media_ingress: bool
) -> tuple[list[dict], list[tuple[str, str, int, str]], int]:
    observed_id, value, next_offset = read_envelope(response, requested)
    if observed_id is None:
        return [], [], next_offset
    if observed_id != provider_id:
        raise failure("upstream_protocol_error", "identity_changed")
    contacts = []
    for contact in value["contacts"]:
        if is_valid(validate_contact, contact):
            projected = {"wa_id": contact["wa_id"]}
            if "profile" in contact:
                projected["profile"] = {"name": contact["profile"]["name"]}
            contacts.append(projected)
    statuses = [
        (
            {key: status[key] for key in ("id", "recipient_id", "timestamp", "status")}
            if is_valid(validate_status, status)
            else _placeholder(status, "recipient_id", "status")
        )
        for status in value["statuses"]
    ]
    messages = []
    sources = []
    for message in value["messages"]:
        if not is_valid(validate_message, message):
            # A placeholder never becomes a source, so it cannot be answered.
            messages.append(_placeholder(message, "from", "type"))
            continue
        messages.append(_project_message(message, media_ingress))
        sources.append(
            (
                message["id"],
                message["from"],
                timestamp(message["timestamp"]),
                message["type"],
            )
        )
    update = {
        "object": "whatsapp_agent_platform",
        "entry": [
            {
                "id": provider_id,
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "contacts": contacts,
                            "messages": messages,
                            "statuses": statuses,
                        },
                    }
                ],
            }
        ],
    }
    return [update], sources, next_offset


def _fetch(runtime, token: str, requested: int):
    """Fetch one page. Ask for fewer entries only when a page is too large."""
    end = runtime.clock() + 90
    for limit in PAGE_LIMITS:
        try:
            return runtime.client.request(
                "GET",
                "/agent/v1/updates",
                token,
                query={"offset": requested, "limit": limit, "timeout": 15},
                deadline=min(end, runtime.clock() + 30),
                response_limit=4 * 1024 * 1024,
            )
        except OperationError as error:
            if error.domain_code != "response_too_large":
                raise
    raise failure("upstream_unavailable", "page_too_large")


def check_receive(runtime, account: str, offset: int | None, replay: bool):
    validate_arguments(account, offset, replay)
    binding = runtime.authorize("receive_updates", account)
    runtime.state.poll_offset(binding.provider_id, offset, replay)
    return {"operation": "whatsapp:receive_updates", "allowed": True}


def receive_updates(runtime, account: str, offset: int | None = None, replay=False):
    validate_arguments(account, offset, replay)
    runtime.authorize("receive_updates", account)
    selected, policy = runtime.account(account)
    runtime.trim_history_once()
    with runtime.state.lock(reference_key(selected.credential) + ".poll"):
        with runtime.state.lock("root-binding"):
            runtime.bindings.bound_identities()
            binding = runtime.bindings.bound(selected.credential)
            requested = runtime.state.poll_offset(binding.provider_id, offset, replay)
        response = _fetch(runtime, binding.token, requested)
        updates, sources, next_offset = project_page(
            response, requested, binding.provider_id, policy.media_ingress
        )
        changed = runtime.state.commit_poll(
            binding.provider_id,
            requested,
            next_offset,
            sources,
            replay,
            selected.history_days,
            int(runtime.now()),
        )
        if changed:
            value = updates[0]["entry"][0]["changes"][0]["value"]
            value["messages"] = [
                (
                    _placeholder(message, "from", "type")
                    if message.get("id") in changed
                    else message
                )
                for message in value["messages"]
            ]
        return {"updates": updates, "next_offset": next_offset, "replay": replay}

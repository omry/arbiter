from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, fields, is_dataclass
import re
from typing import Any, cast

from hydra.core.config_store import ConfigStore
from omegaconf import OmegaConf

from arbiter_server.services import ConfigCheckError, ConfigCheckIssue


@dataclass
class WhatsAppAccount:
    credential: Any = field(
        default="whatsapp/default",
        metadata={
            "help": "Name of the stored token, such as whatsapp/bot. Enrollment stores the token itself.",
            "type": str,
        },
    )
    policy: Any = field(
        default="default",
        metadata={
            "help": "Policy that limits what agents can do with this account.",
            "type": str,
        },
    )
    # Days of source and reply history to keep. The default matches the
    # provider's documented update retention.
    history_days: Any = field(
        default=30,
        metadata={
            "help": "Days of message history to keep, from 1 to 3650.",
            "type": int,
        },
    )


@dataclass(frozen=True)
class ResolvedAccount:
    credential: str
    policy: str
    history_days: int


@dataclass
class WhatsAppPolicyConfig:
    # Preserve raw values during Hydra composition. Authorization never coerces.
    updates: Any = field(
        default=True,
        metadata={
            "help": "Receive messages and read message history.",
            "type": bool,
        },
    )
    send_messages: Any = field(
        default=True, metadata={"help": "Send messages.", "type": bool}
    )
    read_receipts: Any = field(
        default=True, metadata={"help": "Mark messages as read.", "type": bool}
    )
    typing: Any = field(
        default=True,
        metadata={
            "help": "Show that the agent is typing. This also needs read_receipts.",
            "type": bool,
        },
    )
    media_ingress: Any = field(
        default=True,
        metadata={"help": "See information about received files.", "type": bool},
    )
    media_download: Any = field(
        default=True,
        metadata={
            "help": "Download received files. This also needs media_ingress.",
            "type": bool,
        },
    )
    media_egress: Any = field(
        default=True, metadata={"help": "Upload and send files.", "type": bool}
    )
    media_delete: Any = field(
        default=True, metadata={"help": "Delete uploaded files.", "type": bool}
    )


@dataclass(frozen=True)
class WhatsAppPolicy:
    updates: bool = True
    send_messages: bool = True
    read_receipts: bool = True
    typing: bool = True
    media_ingress: bool = True
    media_download: bool = True
    media_egress: bool = True
    media_delete: bool = True


EFFECTS = {
    "receive_updates": ("updates",),
    "send_message": ("send_messages",),
    "mark_read": ("read_receipts",),
    "typing": ("typing", "read_receipts"),
    "get_media": ("media_ingress",),
    "download_media": ("media_ingress", "media_download"),
    "upload_media": ("media_egress",),
    "delete_media": ("media_delete",),
}


def plain(value: object) -> dict[str, Any]:
    if OmegaConf.is_config(value):
        value = OmegaConf.to_container(value, resolve=True)
    elif is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    if not isinstance(value, Mapping):
        raise ValueError("configuration must be a mapping")
    if any(not isinstance(key, str) for key in value):
        raise ValueError("configuration keys must be strings")
    return dict(cast(Mapping[str, Any], value))


def reference(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value.encode("utf-8")) > 256
        or re.fullmatch(r"whatsapp/[A-Za-z0-9_-]+", value) is None
    ):
        raise ValueError("invalid WhatsApp credential reference")
    return value


def validate_config(
    accounts: Mapping[str, object], policies: Mapping[str, object]
) -> tuple[dict[str, ResolvedAccount], dict[str, WhatsAppPolicy]]:
    """Check every value exactly. An error names the setting, never its value."""
    issues: list[ConfigCheckIssue] = []
    typed_policies: dict[str, WhatsAppPolicy] = {}
    for name, raw in policies.items():

        def policy_issue(message: str, setting: str | None = None) -> None:
            issues.append(ConfigCheckIssue(message, policy=str(name), setting=setting))

        values = _values(raw, WhatsAppPolicy, policy_issue)
        for key, value in values.items():
            if type(value) is not bool:
                policy_issue(f"{key} must be true or false", key)
                values[key] = False
        typed_policies[name] = WhatsAppPolicy(**values)
    typed_accounts: dict[str, ResolvedAccount] = {}
    seen: set[str] = set()
    for name, raw in accounts.items():

        def account_issue(message: str, setting: str | None = None) -> None:
            issues.append(ConfigCheckIssue(message, account=str(name), setting=setting))

        account = WhatsAppAccount(**_values(raw, WhatsAppAccount, account_issue))
        try:
            credential = reference(account.credential)
        except ValueError:
            account_issue("credential must have the form whatsapp/<name>", "credential")
        else:
            if credential in seen:
                account_issue("another account uses this credential", "credential")
            seen.add(credential)
        if not isinstance(account.policy, str) or account.policy not in typed_policies:
            account_issue("policy must name a configured policy", "policy")
        days = account.history_days
        if type(days) is not int or not 1 <= days <= 3650:
            account_issue(
                "history_days must be a whole number from 1 to 3650", "history_days"
            )
        typed_accounts[name] = ResolvedAccount(account.credential, account.policy, days)
    if issues:
        raise ConfigCheckError(issues)
    return typed_accounts, typed_policies


def _values(
    raw: object, schema: type[Any], add_issue: Callable[[str], None]
) -> dict[str, Any]:
    try:
        values = plain(raw)
    except (ValueError, TypeError):
        add_issue("the configuration must be a mapping with readable values")
        return {}
    known = {item.name for item in fields(schema)}
    if set(values) - known:
        # The key can be a misplaced secret, so do not repeat it.
        add_issue(f"unknown setting; the known settings are {', '.join(sorted(known))}")
    return {key: value for key, value in values.items() if key in known}


def register_configs(config_store: ConfigStore) -> None:
    for kind, schema in [
        ("account", WhatsAppAccount),
        ("policy", WhatsAppPolicyConfig),
    ]:
        for name in ("schema", "example"):
            config_store.store(
                group=f"arbiter/{kind}/whatsapp",
                name=name,
                node=schema,
                provider="arbiter-whatsapp",
            )

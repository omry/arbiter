from __future__ import annotations

from dataclasses import dataclass, field

from hydra.core.config_store import ConfigStore

from arbiter_server.config import Policy


@dataclass
class EchoConfig(Policy):
    policy: str = field(
        default="example_policy",
        metadata={"help": "Policy that limits what agents can do with this account."},
    )
    description: str = field(
        default="", metadata={"help": "Summary that agents see in the account list."}
    )
    guidance: str = field(
        default="", metadata={"help": "Instructions for agents that use this account."}
    )
    prefix: str = field(
        default="echo: ", metadata={"help": "Text to add before every message."}
    )
    suffix: str = field(
        default="", metadata={"help": "Text to add after every message."}
    )


@dataclass
class EchoPolicyConfig(Policy):
    max_message_length: int = field(
        default=200, metadata={"help": "Longest message to accept."}
    )
    allowed_prefixes: list[str] = field(
        default_factory=list,
        metadata={
            "help": "A message must start with one of these texts. Empty allows every message."
        },
    )


ECHO_ACCOUNT_EXAMPLE = EchoConfig(
    policy="example_policy",
    description="Example echo account",
    guidance="Use this account for safe plugin wiring tests.",
    prefix="echo: ",
    suffix="",
)

ECHO_POLICY_EXAMPLE = EchoPolicyConfig(
    max_message_length=200,
    allowed_prefixes=[],
)


def register_configs(config_store: ConfigStore) -> None:
    config_store.store(
        group="arbiter/account/echo",
        name="schema",
        node=EchoConfig,
        provider="arbiter-echo-example",
    )
    config_store.store(
        group="arbiter/account/echo",
        name="example",
        node=ECHO_ACCOUNT_EXAMPLE,
        provider="arbiter-echo-example",
    )
    config_store.store(
        group="arbiter/policy/echo",
        name="schema",
        node=EchoPolicyConfig,
        provider="arbiter-echo-example",
    )
    config_store.store(
        group="arbiter/policy/echo",
        name="example",
        node=ECHO_POLICY_EXAMPLE,
        provider="arbiter-echo-example",
    )

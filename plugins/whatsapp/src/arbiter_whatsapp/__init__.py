from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict
from threading import Lock
from time import monotonic, sleep, time
from typing import cast

from arbiter_server.errors import OperationError
from arbiter_server.services import (
    CapabilityDescriptor,
    ServicePluginContext,
    ServiceRuntimeContext,
)
from arbiter_server.storage import PluginStorage
from arbiter_server.version import distribution_version

from .config import EFFECTS, WhatsAppPolicy, plain, register_configs, validate_config
from .credentials import AccountAdministrator, BindingStore
from .media import (
    MEDIA_OPERATIONS,
    UPLOAD_MEDIA,
    check_media,
    check_upload,
    manage_media,
    upload_media,
)
from .messages import SEND_MESSAGE, check_send, send_message
from .state import StateStore, reference_key
from .statuses import MARK_READ, TYPING, check_status, submit_status
from .transport import ProviderClient, failure
from .updates import RECEIVE_UPDATES, check_receive, receive_updates, update_page


class WhatsAppRuntime:
    def __init__(self, accounts, policies, context: ServiceRuntimeContext):
        self.accounts, self.policies = validate_config(accounts, policies)
        storage = context.dependencies.get("plugin_storage")
        if not isinstance(storage, PluginStorage):
            raise failure("plugin_error", "private_state_unavailable")
        self.artifacts = context.dependencies.get("artifact_store")
        self.state = StateStore(storage)
        self.bindings = BindingStore(self.state)
        self.clock = cast(
            Callable[[], float], context.dependencies.get("whatsapp_clock", monotonic)
        )
        self.wait = cast(
            Callable[[float], None], context.dependencies.get("whatsapp_wait", sleep)
        )
        self.now = cast(
            Callable[[], float], context.dependencies.get("whatsapp_now", time)
        )
        self._trim_lock = Lock()
        self._trimmed = False
        self.client = cast(
            ProviderClient, context.dependencies.get("whatsapp_client")
        ) or ProviderClient(clock=self.clock)

    def account(self, account: str):
        if account not in self.accounts:
            raise failure("validation_error", "unknown_account")
        selected = self.accounts[account]
        return selected, self.policies[selected.policy]

    def authorize(self, operation: str, account: str, *, media: bool = False):
        if operation not in EFFECTS:
            raise failure("validation_error", "unknown_operation")
        selected, policy = self.account(account)
        effects = EFFECTS[operation] + (
            ("media_egress",) if operation == "send_message" and media else ()
        )
        if not all(getattr(policy, effect) for effect in effects):
            raise failure("policy_denied", "operation_denied")
        return self.bindings.bound(selected.credential)

    def trim_history_once(self) -> None:
        """Apply history_days to every configured account on the first poll.

        Construction and config checks never call this, so they delete nothing.
        """
        with self._trim_lock:
            if self._trimmed:
                return
            self._trimmed = True
            for account in self.accounts.values():
                try:
                    binding = self.bindings.optional(account.credential)
                    if binding is not None:
                        self.state.trim_history(
                            binding.provider_id, account.history_days
                        )
                except OperationError:
                    # Later polls continue the deletion. Do not block this one.
                    continue

    def test_accounts(self, *, progress=None):
        result = {}
        for name, account in self.accounts.items():
            if progress is not None:
                progress(name)
            try:
                # Readiness never initializes an absent cursor or creates a challenge.
                # Policy limits agents, not this check: a failure here stops startup.
                self.bindings.bound(account.credential)
                with self.state.lock(reference_key(account.credential) + ".poll"):
                    with self.state.lock("root-binding"):
                        self.bindings.bound_identities()
                        binding = self.bindings.bound(account.credential)
                        assert binding.token is not None
                        with self.state.database() as db:
                            offset = db.execute(
                                "SELECT normal_offset FROM agents WHERE provider_id=?",
                                (binding.provider_id,),
                            ).fetchone()[0]
                    response = self.client.request(
                        "GET",
                        "/agent/v1/updates",
                        binding.token,
                        query={
                            "offset": offset if offset is not None else 0,
                            "limit": 100,
                            "timeout": 0,
                        },
                        deadline=self.clock() + 30,
                        response_limit=4 * 1024 * 1024,
                    )
                    provider_id, _, _ = update_page(
                        response, offset if offset is not None else 0
                    )
                    if provider_id is not None and provider_id != binding.provider_id:
                        raise failure("upstream_protocol_error", "identity_changed")
                result[name] = {"status": "ok"}
            except OperationError as error:
                if error.domain_code == "account_busy":
                    # An agent can receive updates as soon as the server starts.
                    result[name] = {
                        "status": "skipped",
                        "message": "The account is in use, so it was not checked.",
                    }
                else:
                    result[name] = {"status": "failed", "message": error.message}
        return result


_OPERATIONS = (
    RECEIVE_UPDATES,
    SEND_MESSAGE,
    MARK_READ,
    TYPING,
    UPLOAD_MEDIA,
    *MEDIA_OPERATIONS,
)
_MEDIA_NAMES = {descriptor.name for descriptor in MEDIA_OPERATIONS}


SERVER_API_VERSION = "0.9"


class WhatsAppServicePlugin:
    name = "whatsapp"
    version = distribution_version("arbiter-whatsapp", package_file=__file__)
    server_api_version = SERVER_API_VERSION
    activation_guidance = "Enroll this account explicitly before use. Policies are shared by all local callers."

    def register_configs(self, config_store):
        register_configs(config_store)

    def bootstrap_config(self, *, kind: str, name: str):
        if kind == "account":
            return f"# @package arbiter.account.whatsapp.{name}\ndefaults:\n  - schema@_here_\n  - _self_\n\ncredential: whatsapp/{name}\npolicy: {name}_policy\nhistory_days: 30\n"
        if kind == "policy":
            return (
                f"# @package arbiter.policy.whatsapp.{name}\ndefaults:\n  - schema@_here_\n  - _self_\n\n"
                + "\n".join(f"{key}: true" for key in asdict(WhatsAppPolicy()))
                + "\n"
            )
        return None

    def check_config(self, *, accounts, policies):
        validate_config(accounts, policies)

    def build_runtime(self, accounts, policies, context):
        return WhatsAppRuntime(accounts, policies, context)

    def public_account_config(self, config: object) -> Mapping[str, object]:
        values = plain(config)
        return {
            key: values.get(key) for key in ("credential", "policy", "history_days")
        }

    def public_policy_config(self, config: object) -> Mapping[str, object]:
        return plain(config)

    def describe_capability(self, context: ServicePluginContext):
        return CapabilityDescriptor(
            "whatsapp", "WhatsApp Agent Platform account operations."
        )

    def describe_operations(self, context: ServicePluginContext):
        if self.name not in context.runtimes.keys():
            return ()
        return _OPERATIONS

    def invoke_operation(self, operation, arguments, context):
        if operation not in EFFECTS:
            raise failure("validation_error", "unknown_operation")
        if not isinstance(context, ServicePluginContext):
            raise failure("plugin_error", "runtime_unavailable")
        runtime = context.runtimes.require(self.name, WhatsAppRuntime)
        if operation in _MEDIA_NAMES:
            return manage_media(runtime, operation, **arguments)
        if operation == "upload_media":
            return upload_media(runtime, **arguments)
        if operation in {"mark_read", "typing"}:
            return submit_status(runtime, operation, **arguments)
        if operation == "send_message":
            return send_message(runtime, **arguments)
        return receive_updates(runtime, **arguments)

    def check_operation(self, operation, arguments, context):
        if operation not in EFFECTS:
            raise failure("validation_error", "unknown_operation")
        if not isinstance(context, ServicePluginContext):
            raise failure("plugin_error", "runtime_unavailable")
        runtime = context.runtimes.require(self.name, WhatsAppRuntime)
        if operation in _MEDIA_NAMES:
            check_media(runtime, operation, **arguments)
            return None
        if operation == "upload_media":
            check_upload(runtime, **arguments)
            return None
        if operation in {"mark_read", "typing"}:
            check_status(runtime, operation, **arguments)
            return None
        if operation == "send_message":
            check_send(runtime, **arguments)
            return None
        return check_receive(
            runtime,
            arguments["account"],
            arguments.get("offset"),
            arguments.get("replay", False),
        )

    def administer_account(
        self,
        *,
        action,
        account,
        resolved_accounts,
        resolved_policies,
        runtime_context,
        secret_input,
        challenge_output,
        forward_verify_requested=False,
    ):
        runtime = self.build_runtime(
            resolved_accounts, resolved_policies, runtime_context
        )
        selected, _ = runtime.account(account)
        admin = AccountAdministrator(
            runtime.bindings,
            runtime.client,
            clock=runtime.clock,
            wait=runtime.wait,
        )
        return admin.run(
            action,
            selected.credential,
            secret_input,
            challenge_output,
            forward_verify=forward_verify_requested,
        )


def plugin():
    return WhatsAppServicePlugin()

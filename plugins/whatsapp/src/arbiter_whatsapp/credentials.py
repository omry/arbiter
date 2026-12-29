from __future__ import annotations

from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
import hmac
import json
import os
import re
import secrets
from time import monotonic, sleep

from arbiter_server.authority import _publish
from arbiter_server.errors import OperationError

from .state import StateStore, check_private, reference_key
from .transport import ProviderClient, failure, token_text, decode_json
from .updates import PAGE_LIMITS, identity, update_page


@dataclass(frozen=True)
class Binding:
    schema_version: int
    store_uuid: str
    state: str
    provider_id: str = field(repr=False)
    token: str | None = field(repr=False)


BINDING_VERSION = 2
_BINDING_FIELDS = {"schema_version", "store_uuid", "state", "provider_id", "token"}
_PENDING = r"\.pending-[a-f0-9]{64}-[a-f0-9]{32}\.json"


class BindingStore:
    def __init__(self, state: StateStore):
        self.state = state

    def snapshot(self, reference: str) -> Binding:
        binding = self.optional(reference)
        if binding is None:
            raise failure("plugin_error", "account_not_enrolled")
        return binding

    def bound(self, reference: str) -> Binding:
        """Return a usable binding. An unenrolled account has none."""
        binding = self.snapshot(reference)
        if binding.token is None:
            raise failure("plugin_error", "account_not_enrolled")
        return binding

    def optional(self, reference: str) -> Binding | None:
        # Before the first enrollment there is no private root. A dangling
        # symlink is unsafe, not absent, so the checks below must reject it.
        if not os.path.lexists(self.state.path) or not os.path.lexists(
            self.state.path / "bindings"
        ):
            return None
        directory = self.state.directory("bindings")
        path = directory / (reference_key(reference) + ".json")
        if not os.path.lexists(path):
            return None
        with self.state.database() as db:
            return self._read_record(path, db)

    def bound_identities(self) -> dict[str, str]:
        result: dict[str, str] = {}
        directory = self.state.directory("bindings")
        # Records are hashed references. Read them with the exact same validator.
        with self.state.database() as db:
            self._scan(directory, db, result)
        return result

    def _scan(self, directory, db, result: dict[str, str]) -> None:
        for path in directory.iterdir():
            if re.fullmatch(_PENDING, path.name):
                continue  # Never active. The next publication removes it.
            if not re.fullmatch(r"[a-f0-9]{64}\.json", path.name):
                raise failure("plugin_error", "binding_unavailable")
            binding = self._read_record(path, db)
            if binding.provider_id in result:
                raise failure("plugin_error", "duplicate_provider_identity")
            result[binding.provider_id] = path.name

    def _read_record(self, path, db) -> Binding:
        try:
            check_private(path)
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as handle:
                stat, named = os.fstat(handle.fileno()), path.lstat()
                if (stat.st_dev, stat.st_ino) != (named.st_dev, named.st_ino):
                    raise ValueError("binding identity drift")
                data = handle.read(16385)
            if len(data) > 16384:
                raise ValueError("oversized binding")
            record = decode_json(data)
            version = record.get("schema_version")
            if type(version) is not int:
                raise ValueError("invalid binding")
            if version != BINDING_VERSION:
                raise failure("plugin_error", "recovery_required", replay="unsafe")
            if set(record) != _BINDING_FIELDS:
                raise ValueError("invalid binding")
            result = Binding(**record)
            identity(result.provider_id)
            if result.state == "bound":
                token_text(result.token)
            elif result.state != "unbound" or result.token is not None:
                raise ValueError("invalid binding state")
            if (
                result.store_uuid
                != db.execute("SELECT store_uuid FROM store").fetchone()[0]
            ):
                raise ValueError("binding store mismatch")
            if (
                db.execute(
                    "SELECT 1 FROM agents WHERE provider_id=?",
                    (result.provider_id,),
                ).fetchone()
                is None
            ):
                raise ValueError("missing agent")
            return result
        except (OSError, ValueError, OperationError) as error:
            if getattr(error, "domain_code", None) == "recovery_required":
                raise
            raise failure("plugin_error", "binding_unavailable") from None

    def remove_pending(self, reference: str) -> None:
        """Delete this account's unfinished records. The caller holds root-binding."""
        prefix = ".pending-" + reference_key(reference) + "-"
        directory = self.state.directory("bindings")
        for path in list(directory.iterdir()):
            if path.name.startswith(prefix) and re.fullmatch(_PENDING, path.name):
                check_private(path)
                path.unlink()
        if os.name != "nt":
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def publish(
        self,
        reference: str,
        provider_id: str,
        token: str | None,
        *,
        previous: Binding | None,
        locked: bool = False,
    ) -> Binding:
        """Replace one record atomically. A null token publishes an unbound marker."""
        with nullcontext() if locked else self.state.lock("root-binding"):
            current = self.optional(reference)
            if current != previous:
                raise failure("conflict", "binding_changed")
            occupied = self.bound_identities().get(provider_id)
            filename = reference_key(reference) + ".json"
            if occupied is not None and occupied != filename:
                raise failure("conflict", "provider_already_bound")
            with self.state.database() as db:
                store_uuid = db.execute("SELECT store_uuid FROM store").fetchone()[0]
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "INSERT OR IGNORE INTO agents(provider_id) VALUES(?)",
                    (provider_id,),
                )
                db.commit()
            binding = Binding(
                BINDING_VERSION,
                store_uuid,
                "unbound" if token is None else "bound",
                identity(provider_id),
                None if token is None else token_text(token),
            )
            data = json.dumps(asdict(binding), ensure_ascii=False).encode("utf-8")
            if len(data) > 16384:
                raise failure("validation_error", "invalid_credential")
            directory = self.state.directory("bindings")
            key = reference_key(reference)
            pending = directory / f".pending-{key}-{secrets.token_hex(16)}.json"
            try:
                self.remove_pending(reference)
                fd = os.open(
                    pending,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                with os.fdopen(fd, "wb") as handle:
                    check_private(pending)
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                # Validate the complete protected record before its activation point.
                with self.state.database() as db:
                    if self._read_record(pending, db) != binding:
                        raise ValueError("publication validation failed")
                _publish(pending, directory / filename)
                return self.snapshot(reference)
            except (OSError, ValueError):
                # Leave possible publication/temp evidence for operator inspection.
                raise failure("plugin_error", "binding_publication_uncertain") from None


class AdministrativePoller:
    """One owner for all request starts, pacing and retry budgets."""

    def __init__(
        self, client: ProviderClient, token: str, *, clock=monotonic, wait=sleep
    ):
        self.client, self.token = client, token
        self.clock, self.wait = clock, wait
        self.next_start = 0.0
        self.backoff = 0
        self.starts = 0

    def page(self, offset: int, *, timeout: int, end: float, maximum: int):
        limits = iter(PAGE_LIMITS)
        limit = next(limits)
        while True:
            delay = max(0.0, self.next_start - self.clock())
            if self.starts >= maximum or self.clock() + delay >= end:
                raise failure("upstream_unavailable", "enrollment_budget_exhausted")
            if delay:
                self.wait(delay)
            if self.starts >= maximum or self.clock() >= end:
                raise failure("upstream_unavailable", "enrollment_budget_exhausted")
            started = self.clock()
            self.starts += 1
            self.next_start = started + 4.1
            try:
                response = self.client.request(
                    "GET",
                    "/agent/v1/updates",
                    self.token,
                    query={"offset": offset, "limit": limit, "timeout": timeout},
                    deadline=min(end, started + 30),
                    response_limit=4 * 1024 * 1024,
                )
            except OperationError as error:
                if error.domain_code != "response_too_large":
                    raise
                smaller = next(limits, None)
                if smaller is None:
                    raise failure("upstream_unavailable", "page_too_large") from None
                limit = smaller
                continue
            if self.clock() >= end:
                raise failure("upstream_unavailable", "enrollment_budget_exhausted")
            if response.status != 429:
                self.backoff = 0
                return update_page(response, offset)
            pause = (4.1, 8.2, 16.4, 32.8, 60)[min(self.backoff, 4)]
            self.backoff += 1
            self.next_start = max(self.next_start, self.clock() + pause)


class AccountAdministrator:
    def __init__(
        self,
        store: BindingStore,
        client: ProviderClient,
        *,
        clock=monotonic,
        wait=sleep,
        challenge_factory=None,
    ):
        self.store, self.client = store, client
        self.clock, self.wait = clock, wait
        self.challenge_factory = challenge_factory or (lambda: secrets.token_hex(16))

    def run(
        self,
        action: str,
        reference: str,
        secret_input,
        challenge_output,
        *,
        forward_verify: bool = False,
    ) -> dict[str, str]:
        if action not in {"enroll", "replace", "unenroll"} or (
            forward_verify and action != "replace"
        ):
            raise failure("validation_error", "unsupported_administration")
        if action == "unenroll":
            return self._unenroll(reference)
        state = self.store.state
        # Create only protected directories. Existing unsafe objects are rejected.
        state.root(create=True)
        state.directory("bindings", create=True)
        state.directory("locks", create=True)
        with state.lock(reference_key(reference) + ".poll"):
            with state.lock("root-binding"):
                with state.database(initialize=True):
                    pass
                previous = self.store.optional(reference)
                self.store.bound_identities()
                enrolled = previous is not None and previous.token is not None
                if action == "enroll" and enrolled:
                    return {"status": "ready", "action": action}
                if action == "replace" and not enrolled:
                    raise failure("plugin_error", "account_not_enrolled")
            candidate_token = token_text(secret_input())
            poller = AdministrativePoller(
                self.client, candidate_token, clock=self.clock, wait=self.wait
            )
            if action == "replace":
                assert previous is not None
                candidate_id = self._verify_replacement(
                    poller, previous, challenge_output, forward_verify
                )
            else:
                candidate_id = self._verify_enrollment(
                    poller, previous, challenge_output
                )
            self.store.publish(
                reference, candidate_id, candidate_token, previous=previous
            )
            return {"status": "ready", "action": action}

    def _check_candidate(
        self, provider_id: str, known: str | None, previous: Binding | None
    ) -> str:
        """Accept one consistent identity that belongs to this account."""
        if known is not None and provider_id != known:
            raise failure("upstream_protocol_error", "identity_changed")
        if previous is not None and previous.provider_id == provider_id:
            return provider_id
        with self.store.state.lock("root-binding"):
            if provider_id in self.store.bound_identities():
                raise failure("conflict", "provider_already_bound")
        if previous is not None:
            # History belongs to the retained identity. Never attach another one.
            raise failure("upstream_rejected", "replacement_identity_mismatch")
        return provider_id

    def _verify_replacement(
        self, poller, previous: Binding, output, forward_verify: bool
    ) -> str:
        # One response with the bound identity is enough. An empty chat has none.
        provider_id, _, offset = poller.page(
            0, timeout=0, end=self.clock() + 1500, maximum=300
        )
        if provider_id is None and forward_verify:
            output("Send any new message to your agent in WhatsApp within 1 minute.")
            poller.starts = 0
            end = self.clock() + 60
            while provider_id is None:
                try:
                    provider_id, _, _ = poller.page(
                        offset, timeout=15, end=end, maximum=3
                    )
                except OperationError as error:
                    if error.domain_code != "enrollment_budget_exhausted":
                        raise
                    raise failure(
                        "upstream_rejected", "replacement_verification_inconclusive"
                    ) from None
        if provider_id is None:
            raise failure("upstream_rejected", "replacement_identity_unproved")
        return self._check_candidate(provider_id, None, previous)

    def _verify_enrollment(self, poller, previous: Binding | None, output) -> str:
        offset = 0
        candidate: str | None = None
        end = self.clock() + 1500
        while True:
            provider_id, _, offset = poller.page(
                offset, timeout=0, end=end, maximum=300
            )
            if provider_id is None:
                break
            candidate = self._check_candidate(provider_id, candidate, previous)
        challenge = "Arbiter enrollment " + self.challenge_factory()
        output("Send the next line to your agent in WhatsApp within 3 minutes:")
        output(challenge)
        poller.starts = 0
        end = self.clock() + 180
        while True:
            provider_id, messages, offset = poller.page(
                offset, timeout=15, end=end, maximum=180
            )
            if provider_id is None:
                continue
            candidate = self._check_candidate(provider_id, candidate, previous)
            if any(
                message["type"] == "text"
                and hmac.compare_digest(
                    message["text"]["body"].encode("utf-8"), challenge.encode("utf-8")
                )
                for message in messages
            ):
                return candidate

    def _unenroll(self, reference: str) -> dict[str, str]:
        """Remove the token. Keep the identity, cursor, sources and replies."""
        state = self.store.state
        key = reference_key(reference)
        try:
            with (
                state.lock(key + ".poll"),
                state.lock(key + ".send"),
                state.lock("root-binding"),
            ):
                current = self.store.optional(reference)
                self.store.bound_identities()
                # A failed first enrollment can leave a token here.
                self.store.remove_pending(reference)
                if current is None:
                    raise ValueError("no binding to unenroll")
                if current.token is None:
                    result = "unchanged"
                else:
                    self.store.publish(
                        reference,
                        current.provider_id,
                        None,
                        previous=current,
                        locked=True,
                    )
                    result = "changed"
            return {"status": "unbound", "action": "unenroll", "result": result}
        except (OSError, ValueError, OperationError) as error:
            if getattr(error, "domain_code", None) == "account_busy":
                raise
            raise failure(
                "plugin_error", "recovery_required", replay="unsafe"
            ) from None

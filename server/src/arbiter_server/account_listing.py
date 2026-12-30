"""List configured accounts from the Arbiter config files, without composing them."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from omegaconf import DictConfig, OmegaConf
from omegaconf.errors import OmegaConfBaseException
import yaml


@dataclass(frozen=True)
class AccountListing:
    plugin: str
    name: str
    configured: bool
    active: bool
    # The value as written in the account file. It can be an interpolation.
    policy: str | None = None
    problem: str | None = None


def list_accounts(
    config_dir: Path,
    *,
    active_items: Sequence[str],
    installed_plugins: Sequence[str],
) -> list[AccountListing]:
    """List account files of installed plugins and every active account.

    ``active_items`` holds the ``PLUGIN/ACCOUNT`` selections from plugins.yaml.
    """
    active: set[tuple[str, str]] = set()
    for item in active_items:
        plugin, separator, account = item.partition("/")
        if separator and plugin and account:
            active.add((plugin, account))
    configured = {
        (plugin, account_file.stem)
        for plugin in installed_plugins
        if (account_dir := config_dir / "arbiter" / "account" / plugin).is_dir()
        for account_file in account_dir.glob("*.yaml")
    }
    listings: list[AccountListing] = []
    for plugin, name in sorted(active | configured):
        policy, problem = None, None
        if plugin not in installed_plugins:
            problem = "plugin is not installed"
        elif (plugin, name) not in configured:
            problem = "account file not found"
        else:
            policy, problem = _account_policy(config_dir, plugin, name)
        listings.append(
            AccountListing(
                plugin=plugin,
                name=name,
                configured=(plugin, name) in configured,
                active=(plugin, name) in active,
                policy=policy,
                problem=problem,
            )
        )
    return listings


def _account_policy(
    config_dir: Path, plugin: str, name: str
) -> tuple[str | None, str | None]:
    """Return the policy as written and a problem. Never include file contents."""
    account_file = config_dir / "arbiter" / "account" / plugin / f"{name}.yaml"
    try:
        config = OmegaConf.load(account_file)
        values = OmegaConf.to_container(config, resolve=False)
    except (OSError, UnicodeError):
        return None, "cannot read account file"
    except (yaml.YAMLError, OmegaConfBaseException, ValueError):
        # YAML constructors raise ValueError for a bad tagged value.
        return None, "account file is not valid YAML"
    policy = (
        values.get("policy")
        if isinstance(config, DictConfig) and isinstance(values, dict)
        else None
    )
    if not isinstance(policy, str) or not policy:
        return None, "no policy set"
    policy_dir = config_dir / "arbiter" / "policy" / plugin
    # Activation accepts a policy file named after the policy or the account.
    try:
        if "${" not in policy and not any(
            (policy_dir / f"{candidate}.yaml").exists() for candidate in (policy, name)
        ):
            return policy, "policy file not found"
    except OSError:
        return policy, "cannot read policy file"
    return policy, None

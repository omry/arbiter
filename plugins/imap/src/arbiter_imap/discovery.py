"""Explicit public projections; never serialize entire account or policy objects."""

from collections.abc import Callable, Sequence
from typing import cast
from omegaconf import MISSING, OmegaConf

from .config import (
    IMAPAccessPolicyConfig,
    IMAPConfig,
    IMAPFolderNameRuleConfig,
    IMAPFolderOperationPolicyConfig,
    IMAPFolderPolicyDefaultsConfig,
    IMAPSystemFlag,
    IMAPSystemFlagsPolicyConfig,
)
from .policy import IMAPPolicyResolver, _normalize_move_policy


def public_account_config(config: object) -> dict[str, object]:
    account = cast(IMAPConfig, config)
    return {
        "default_folder": account.default_folder,
        "quarantine_undo_seconds": account.quarantine_undo_seconds,
        "folders": {
            name: {"description": folder.description, "kind": folder.kind}
            for name, folder in account.folders.items()
        },
    }


def _public_selector(value: object) -> object:
    return (
        list(value)
        if isinstance(value, Sequence) and not isinstance(value, str)
        else value
    )


def _system_flags(
    config: IMAPSystemFlagsPolicyConfig | None,
) -> dict[str, object] | None:
    if config is None:
        return None
    result: dict[str, object] = {}
    for flag in IMAPSystemFlag:
        if OmegaConf.is_config(config) and OmegaConf.is_missing(config, flag.name):
            continue
        mode = getattr(config, flag.name)
        if mode != MISSING:
            result[flag.name] = mode
    return result


def _operation_policy(
    config: IMAPFolderOperationPolicyConfig | IMAPFolderPolicyDefaultsConfig,
) -> dict[str, object]:
    move = config.move
    if move is not None and not isinstance(move, bool):
        move_config = _normalize_move_policy(move)
        move = {
            "allowed": move_config.allowed,
            "to_exact": _public_selector(move_config.to_exact),
            "to_glob": _public_selector(move_config.to_glob),
            "to_regex": _public_selector(move_config.to_regex),
            "to_kind": _public_selector(move_config.to_kind),
        }
    return {
        "read": config.read,
        "search": config.search,
        "move": move,
        "archive": config.archive,
        "unarchive": config.unarchive,
        "undelete": config.undelete,
        "quarantine": config.quarantine,
        "mark_read": config.mark_read,
        "delete": config.delete,
        "update_draft": config.update_draft,
        "delete_draft": config.delete_draft,
        "folder_append": config.folder_append,
        "system_flags": _system_flags(config.system_flags),
        "user_flags": (
            dict(config.user_flags) if config.user_flags is not None else None
        ),
    }


def folder_name_rules(
    selectors: Sequence[IMAPFolderNameRuleConfig],
    allowed: Callable[[str], bool] | None = None,
) -> list[dict[str, str]]:
    rules: list[dict[str, str]] = []
    for rule in selectors:
        if rule.allow_exact is not None:
            if allowed is None or allowed(rule.allow_exact):
                rules.append({"allow_exact": rule.allow_exact})
        elif rule.allow_regex is not None:
            rules.append({"allow_regex": rule.allow_regex})
    return rules


def rename_rules(
    policy: IMAPAccessPolicyConfig, resolver: IMAPPolicyResolver | None = None
) -> list[dict[str, dict[str, str]]]:
    def selector(rule: IMAPFolderNameRuleConfig) -> dict[str, str]:
        if rule.allow_exact is not None:
            return {"allow_exact": rule.allow_exact}
        return {"allow_regex": cast(str, rule.allow_regex)}

    return [
        {"source": selector(pair.source), "destination": selector(pair.destination)}
        for pair in policy.rename_folders
        if resolver is None
        or all(
            rule.allow_exact is None
            or resolver.ordinary_folder_allowed(rule.allow_exact)
            for rule in (pair.source, pair.destination)
        )
    ]


def public_policy_config(config: object) -> dict[str, object]:
    policy = cast(IMAPAccessPolicyConfig, config)
    return {
        "create_folders": folder_name_rules(policy.create_folders),
        "delete_folders": folder_name_rules(policy.delete_folders),
        "rename_folders": rename_rules(policy),
        "folder_access": {
            "rules": [
                {
                    name: getattr(rule, name)
                    for name in (
                        "allow_exact",
                        "deny_exact",
                        "allow_glob",
                        "deny_glob",
                        "allow_regex",
                        "deny_regex",
                        "allow_kind",
                        "deny_kind",
                    )
                }
                for rule in policy.folder_access.rules
            ]
        },
        "operation_defaults": _operation_policy(policy.operation_defaults),
        "folders": {
            name: _operation_policy(folder) for name, folder in policy.folders.items()
        },
    }

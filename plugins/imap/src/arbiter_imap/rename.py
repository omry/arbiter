"""Validate the complete LIST inventory before and after a native RENAME."""

from __future__ import annotations

from collections.abc import Sequence

from arbiter_server.errors import OperationError, PluginPolicyError

from .doctor import parent_problem
from .mailbox import IMAPMailbox
from .policy import IMAPPolicyResolver, validate_folder_name


def _conflict(
    message: str, code: str = "folder_hierarchy_unavailable"
) -> OperationError:
    return OperationError(
        "conflict", message, plugin="imap", domain_code=code, replay="safe"
    )


def _subtree(
    boxes: Sequence[IMAPMailbox], root: str, delimiter: str | None
) -> dict[str, IMAPMailbox]:
    # Treat alternate spellings as ambiguous, even on case-sensitive servers.
    folded = root.casefold()
    return {
        box.name: box
        for box in boxes
        if box.name.casefold() == folded
        or (
            delimiter is not None
            and box.name.casefold().startswith(folded + delimiter.casefold())
        )
    }


def _consistent_tree(
    tree: dict[str, IMAPMailbox], root: str, delimiter: str | None
) -> bool:
    parents = set()
    for name, box in tree.items():
        if box.delimiter != delimiter or not box.selectable:
            return False
        if name == root:
            continue
        if not delimiter or not name.startswith(root + delimiter):
            return False
        parent, _, leaf = name.rpartition(delimiter)
        if not leaf or parent not in tree:
            return False
        parents.add(parent)
    for name, box in tree.items():
        flags = {flag.lower() for flag in box.flags}
        if name in parents:
            if flags.intersection({r"\noinferiors", r"\hasnochildren"}):
                return False
        elif r"\haschildren" in flags:
            return False
    return True


def rename_targets(
    boxes: Sequence[IMAPMailbox],
    source: str,
    destination: str,
    delimiter: str | None,
    resolver: IMAPPolicyResolver,
) -> set[str]:
    tree = _subtree(boxes, source, delimiter)
    if source not in tree:
        raise OperationError(
            "not_found",
            "Source folder not found.",
            plugin="imap",
            domain_code="folder_not_found",
            replay="safe",
        )
    if _subtree(boxes, destination, delimiter):
        raise _conflict(
            "Destination folder or subtree already exists.", "folder_exists"
        )
    if delimiter and destination.casefold().startswith((source + delimiter).casefold()):
        raise _conflict("Cannot rename a folder into itself.")
    for name in (source, destination):
        problem = parent_problem(name, delimiter, boxes, resolver)
        if problem:
            raise _conflict(problem)

    expected: set[str] = set()
    if not _consistent_tree(tree, source, delimiter):
        raise _conflict("Cannot verify a complete, selectable folder hierarchy.")
    for name, box in tree.items():
        target = destination + name[len(source) :]
        try:
            validate_folder_name(name, "rename_folders")
            validate_folder_name(target, "rename_folders")
        except ValueError:
            raise _conflict("Unsupported folder name in the hierarchy.") from None
        if box.special_use or not resolver.rename_allowed(name, target):
            raise PluginPolicyError(
                "imap",
                "Rename is not permitted for the complete folder tree.",
                domain_code="operation_denied",
            )
        expected.add(target)
    return expected


def rename_verified(
    boxes: Sequence[IMAPMailbox],
    source: str,
    destination: str,
    delimiter: str | None,
    expected: set[str],
) -> bool:
    result = _subtree(boxes, destination, delimiter)
    return (
        not _subtree(boxes, source, delimiter)
        and result.keys() == expected
        and _consistent_tree(result, destination, delimiter)
        and not any(box.special_use for box in result.values())
    )

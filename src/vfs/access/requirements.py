"""The access requirements of each VFS operation and the path-policy rules each requirement brings.

An access requirement is a path, an operation type, and a scope.  Path policy decides whether an
operation can happen at a path for any principal (no write into the trash); the operation type of
a requirement selects its rules from ``POLICY_BY_OPERATION``, so an operation cannot list a
requirement without that requirement's policy.  Authorization, which needs the principal's grants,
is decided by ``VFS``.

Each ``<operation>_access`` function returns the requirements in the order the operation decides them,
so the first refusal a caller sees is the same for the operation and for
``VFS.require_permission``.  Nothing here reads storage.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import enum
from functools import partial

from vfs._paths import TRASH_PREFIX, dir_prefix, in_trash
from vfs.errors import PathRefusedError

_TRASH_WRITE_REFUSAL = (
    "The trash holds only deleted files and cannot be written to. To edit a deleted file, restore it "
    "by moving it out of the trash, then edit it at the path you restored it to."
)

_TRASH_EXECUTE_REFUSAL = (
    "Code cannot run with the working directory in the trash. Change to a directory outside the trash "
    "first; deleted files can still be read by their trash paths."
)

_TRASH_GRANT_ADVICE = "Restore it by moving it out of the trash, then grant access on the path you restored it to."

_TRASH_GRANT_REFUSAL = (
    "Access cannot be granted on the trash: a deleted file keeps the access of the place it came from. "
    + _TRASH_GRANT_ADVICE
)


class Scope(enum.Enum):
    """The paths an access requirement covers."""

    PATH = "path"
    """The requirement's path itself."""
    SUBTREE = "subtree"
    """Every path beneath the requirement's directory path, as a directory move needs."""


@dataclass(frozen=True, kw_only=True)
class AccessRequirement:
    """One permission an operation needs: ``operation`` on ``path`` over ``scope``."""

    path: str
    operation: str
    scope: Scope = Scope.PATH


OperationRule = Callable[[], None]
"""A rule of an operation's own over all its paths together; it raises ``PathRefusedError``."""


@dataclass(frozen=True, kw_only=True)
class OperationAccess:
    """What an operation needs before it acts: its requirements in decision order and its own rules."""

    requirements: tuple[AccessRequirement, ...]
    rules: tuple[OperationRule, ...] = ()


def require_writable(path: str) -> None:
    """Reject a write to a path in the trash prefix, which holds only displaced files."""
    if in_trash(path):
        raise PathRefusedError(_TRASH_WRITE_REFUSAL)


def require_runnable_cwd(cwd: str) -> None:
    """Reject a working directory in the trash prefix, which no ``execute`` grant can cover."""
    if in_trash(cwd):
        raise PathRefusedError(_TRASH_EXECUTE_REFUSAL)


def require_grantable(path_prefix: str) -> None:
    """Reject a grant in the trash prefix, where access follows each entry's former path.

    The message names the entry's file name only, taken from ``path_prefix`` itself, so the
    refusal needs no storage access and reveals nothing about which entries exist.
    """
    if not in_trash(path_prefix):
        return
    segments = path_prefix.split("/")
    # An entry path ``/.trash/<id>/<name>`` splits into four or more segments ending in the name;
    # the trash root and an entry directory get the generic refusal.
    if len(segments) >= 4 and segments[-1]:
        raise PathRefusedError(f"{segments[-1]} is in the trash. {_TRASH_GRANT_ADVICE}")
    raise PathRefusedError(_TRASH_GRANT_REFUSAL)


POLICY_BY_OPERATION: Mapping[str, tuple[Callable[[str], None], ...]] = {
    "read": (),
    "write": (require_writable,),
    "delete": (),
    "execute": (require_runnable_cwd,),
    "admin": (require_grantable,),
}
"""The path-policy rules of a requirement, by its operation type; each rule takes its path."""


def check_policy(access: OperationAccess) -> None:
    """Run the rules of every requirement, then the operation's own rules; raise on the first refusal.

    Raises:
        PathRefusedError: a rule refuses a path.
    """
    for requirement in access.requirements:
        for rule in POLICY_BY_OPERATION[requirement.operation]:
            rule(requirement.path)
    for rule in access.rules:
        rule()


def _require_same_kind(*, src: str, dst: str) -> None:
    """Reject a move that mixes a file path with a directory prefix."""
    if src.endswith("/") != dst.endswith("/"):
        raise PathRefusedError(
            "move source and destination must both be directory prefixes (ending in '/') "
            f"or both be file paths: {src!r} -> {dst!r}"
        )


def _require_destination_outside_source(*, src: str, dst: str) -> None:
    """Reject a directory move into its own subtree."""
    # POSIX ``mv`` refuses this too; from ``/`` it would also carry ``/.trash/`` entries
    # out of the reserved prefix with their former paths still recorded.
    if src.endswith("/") and dst.startswith(src):
        raise PathRefusedError(f"move destination is inside its own source: {src!r} -> {dst!r}")


def _require_source_outside_trash(*, src: str, dst: str) -> None:
    """Reject a directory move out of the trash."""
    # A trash entry is governed by its former path, which a grants-only subtree check
    # cannot see, so entries leave the trash one file at a time.
    if src.endswith("/") and src.startswith(TRASH_PREFIX):
        raise PathRefusedError(f"trash entries are restored one file at a time, not as a directory: {src!r}")


def _move_rules(*, src: str, dst: str) -> tuple[OperationRule, ...]:
    return tuple(
        partial(rule, src=src, dst=dst)
        for rule in (_require_same_kind, _require_destination_outside_source, _require_source_outside_trash)
    )


def stat_access(path: str) -> OperationAccess:
    """Return the access ``stat`` and ``lookup`` need on a file path: ``read``."""
    return OperationAccess(requirements=(AccessRequirement(path=path, operation="read"),))


def read_access(path: str) -> OperationAccess:
    """Return the access ``read`` needs: ``read`` on ``path``."""
    return OperationAccess(requirements=(AccessRequirement(path=path, operation="read"),))


def versions_access(path: str) -> OperationAccess:
    """Return the access ``versions`` needs: ``read`` on ``path``."""
    return OperationAccess(requirements=(AccessRequirement(path=path, operation="read"),))


def write_access(path: str) -> OperationAccess:
    """Return the access ``write`` needs: ``write`` on ``path``."""
    return OperationAccess(requirements=(AccessRequirement(path=path, operation="write"),))


def delete_access(path: str) -> OperationAccess:
    """Return the access ``delete`` needs, as a rollback to a tombstone does too: ``delete`` on ``path``."""
    return OperationAccess(requirements=(AccessRequirement(path=path, operation="delete"),))


def rollback_access(path: str) -> OperationAccess:
    """Return the access every ``rollback`` needs: ``write`` on ``path``.

    A rollback to a tombstone also needs ``delete_access(path)``, decided after the target version is read.
    """
    return OperationAccess(requirements=(AccessRequirement(path=path, operation="write"),))


def copy_access(*, src: str, dst: str) -> OperationAccess:
    """Return the access ``copy`` needs: ``read`` on ``src``, then ``write`` on ``dst``."""
    return OperationAccess(
        requirements=(AccessRequirement(path=src, operation="read"), AccessRequirement(path=dst, operation="write"))
    )


def file_move_access(*, src: str, dst: str) -> OperationAccess:
    """Return the access a file ``move`` needs: ``read`` and ``delete`` on ``src``, then ``write`` on ``dst``."""
    return OperationAccess(
        requirements=(
            AccessRequirement(path=src, operation="read"),
            AccessRequirement(path=src, operation="delete"),
            AccessRequirement(path=dst, operation="write"),
        ),
        rules=_move_rules(src=src, dst=dst),
    )


def directory_move_access(*, src: str, dst: str) -> OperationAccess:
    """Return the access a directory ``move`` needs over both subtrees.

    ``read`` and ``delete`` across ``src``, and ``write`` across ``dst``.  The destination of each
    moved file is checked against ``require_writable`` inside the move, once the members are known.
    """
    return OperationAccess(
        requirements=(
            AccessRequirement(path=src, operation="read", scope=Scope.SUBTREE),
            AccessRequirement(path=src, operation="delete", scope=Scope.SUBTREE),
            AccessRequirement(path=dst, operation="write", scope=Scope.SUBTREE),
        ),
        rules=_move_rules(src=src, dst=dst),
    )


def execute_access(cwd: str) -> OperationAccess:
    """Return the access ``execute`` needs on its working directory: ``execute``, then ``read``.

    A run reads its ``cwd``, so it needs ``read`` there as well.  Both slash forms of ``cwd`` give
    the same requirements.
    """
    prefix = dir_prefix(cwd)
    return OperationAccess(
        requirements=(
            AccessRequirement(path=prefix, operation="execute"),
            AccessRequirement(path=prefix, operation="read"),
        )
    )


def grant_access(path_prefix: str) -> OperationAccess:
    """Return the access ``grant`` needs from the grantor: ``admin`` on ``path_prefix``."""
    return OperationAccess(requirements=(AccessRequirement(path=path_prefix, operation="admin"),))

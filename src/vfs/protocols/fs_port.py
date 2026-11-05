"""FS-port: the filesystem an execution provider mounts to give sandboxed code access to the VFS.

An execution provider runs untrusted code in a sandbox, such as Monty or just-bash.
The sandbox expects a filesystem.
``FsPort`` is that filesystem, backed by a :class:`Session`.
A provider author adapts the sandbox's filesystem interface (Monty ``AbstractOS``, just-bash
``IFileSystem``) to ``FsPort``, and does not touch the host filesystem.

``FsPort`` is async, whole-file, and path-based.
A file is read or written as one ``bytes`` value, and there are no streams, handles, or offsets.
Every call acts as the session's principal, so the VFS checks the principal's grants and records
audit events exactly as for a direct VFS call.
A write creates a version, and a delete leaves a tombstone version, so sandboxed code cannot destroy history.

The VFS has no directory objects.
A directory exists while a live file lies beneath it, and ``mkdir`` creates nothing.
The VFS has no symbolic links, permission modes, or modification times, so ``symlink``, ``readlink``,
``chmod``, and ``utime`` always raise ``UnsupportedOperationError``.

Start with :class:`FsPort`.
``SessionFsPort``, in the ``execution`` package, implements it, and ``VFS.execute`` builds one for each run.

Notes:
    An implementation bound to ``ResourceLimits`` charges each call, including a refused one, to the
    run's operation budget, and raises ``OperationBudgetExceededError`` when the budget is spent.
    The same implementation raises ``ResourceLimitExceededError`` for a read, write, or listing over
    the limit.

See Also:
    ExecutionProvider: the protocol that runs sandboxed code.
    FsOperations: the shell-verb view of the same session, which a provider injects beside the mount.
    ResourceLimits: the limits an FS-port enforces.
    Session: the principal, namespace, and working directory behind an FS-port.
"""

from __future__ import annotations

import builtins
from dataclasses import dataclass
from typing import NoReturn, Protocol, runtime_checkable


@dataclass(frozen=True, kw_only=True)
class FsStat:
    """What an FS-port reports about a path: its size, its kind, and its version.

    ``size`` is the content size in bytes of a file, and 0 for a directory.
    ``is_dir`` is true for a directory.
    ``version_number`` is the number of the file's current version, and ``None`` for a directory.
    """

    size: int
    is_dir: bool
    version_number: int | None


@runtime_checkable
class FsPort(Protocol):
    """A filesystem over a VFS namespace, acting as one principal.

    Every method takes every parameter by keyword.
    ``SessionFsPort`` resolves a relative path against the session's working directory and normalizes
    the result.  A directory path ends in ``/`` in a return value.
    The calls below are the whole interface; a sandbox adapter maps its own operations onto them.
    """

    async def read(self, *, path: str) -> bytes:
        """Return the content of the file at ``path``.

        Raises:
            NotFoundError: no live file holds ``path``.
            PermissionDeniedError: the principal has no ``read`` grant on ``path``.
            ResourceLimitExceededError: the file is larger than the bound ``max_read_bytes``.
        """
        ...

    async def write(self, *, path: str, data: bytes) -> int:
        """Write ``data`` as the content of the file at ``path`` and return the new version number.

        The call creates the file when none exists, and a new version when one does.
        The last writer wins: there is no version check.

        Raises:
            PermissionDeniedError: the principal has no ``write`` grant on ``path``.
            ResourceLimitExceededError: ``data`` is larger than the bound ``max_write_bytes``.
        """
        ...

    async def list(self, *, path: str) -> builtins.list[str]:
        """Return the paths of the files and child directories directly under ``path``, in name order.

        A child directory's path ends in ``/``.  A path with nothing under it returns an empty list.

        Raises:
            ResourceLimitExceededError: the directory has more children than the bound ``max_result_items``.
                The call refuses the whole listing and never returns part of it.
        """
        ...

    async def stat(self, *, path: str) -> FsStat:
        """Return an ``FsStat`` for the file at ``path``, or for a directory when a live file lies beneath it.

        Raises:
            NotFoundError: nothing is at ``path``.
            PermissionDeniedError: the principal may not read ``path`` and may not read a directory there.
        """
        ...

    async def exists(self, *, path: str) -> bool:
        """Return whether a live file, or a directory holding one, is at ``path``.

        A missing path returns False.  It is not an error, and it is not recorded as a failed operation.

        Raises:
            PermissionDeniedError: the principal may not read ``path`` and may not read a directory there.
        """
        ...

    async def delete(self, *, path: str) -> None:
        """Delete the file at ``path`` by adding a tombstone version.

        Earlier versions stay in the file's history.  After the call, ``exists`` returns False for ``path``.

        Raises:
            NotFoundError: no file holds ``path``.
            PermissionDeniedError: the principal has no ``delete`` grant on ``path``.
        """
        ...

    async def move(self, *, src: str, dst: str, replace: bool = False) -> int:
        """Move the file at ``src`` to ``dst`` and return its current version number.

        The call keeps the file's history and creates no version, so the number is the one ``src`` had.
        If a live file holds ``dst``, the call raises unless ``replace`` is true.
        When ``replace`` is true, the call moves that file to the trash.
        When ``src`` and ``dst`` both end in ``/``, the call moves a directory, and the number is that of one
        of the moved files.

        Raises:
            PathRefusedError: ``dst`` lies in the trash.
            NotFoundError: no live file holds ``src``.
            DestinationExistsError: a live file holds ``dst`` and ``replace`` is false.
            ConflictError: a path changed while the move ran.
            PermissionDeniedError: the principal lacks ``read`` and ``delete`` on ``src``, or ``write`` on ``dst``.
        """
        ...

    async def mkdir(self, *, path: str) -> None:
        """Check that the principal may write under ``path``, and create nothing.

        A directory exists only through the files beneath it, so a following ``write`` under ``path``
        is what makes it appear.

        Raises:
            PermissionDeniedError: the principal has no ``write`` grant on ``path``.
        """
        ...

    # --- Operations above the floor: each raises UnsupportedOperationError ---

    def symlink(self, *, path: str) -> NoReturn:
        """Always raise ``UnsupportedOperationError``: the VFS has no symbolic links."""
        ...

    def readlink(self, *, path: str) -> NoReturn:
        """Always raise ``UnsupportedOperationError``: the VFS has no symbolic links."""
        ...

    def chmod(self, *, path: str) -> NoReturn:
        """Always raise ``UnsupportedOperationError``: the VFS has no permission modes."""
        ...

    def utime(self, *, path: str) -> NoReturn:
        """Always raise ``UnsupportedOperationError``: the VFS has no modification-time changes."""
        ...

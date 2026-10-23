"""``SessionFsPort``: the ``FsPort`` implementation backed by a ``Session``.

Every call goes through the bound ``Session``, so the VFS checks the principal's grants and records
audit events as for a direct VFS call.
The host filesystem is never touched.
Both sandbox adapters (Monty ``AbstractOS``, just-bash ``IFileSystem``) build on this class.
"""

from __future__ import annotations

import builtins
from typing import TYPE_CHECKING, NoReturn

from vfs._paths import dir_prefix
from vfs.errors import NotFoundError, ResourceLimitExceededError, UnsupportedOperationError
from vfs.execution.fs_ops import _oversized, _oversized_message
from vfs.models import DirectoryEntry
from vfs.protocols.fs_port import FsStat
from vfs.session import resolve_path

if TYPE_CHECKING:
    from vfs.execution.fs_ops import OperationCounter, RunDiagnostics
    from vfs.protocols.execution import ResourceLimits
    from vfs.session import Session


class SessionFsPort:
    """``FsPort`` over a ``Session``.

    The class resolves a relative path against the session's working directory, as the shell verbs in
    ``fs_ops`` do.

    The class enforces ``ResourceLimits`` itself, because a sandbox mounts it as its filesystem and
    never calls the ``FsOperations`` verbs.
    Each call uses one operation from the ``counter`` budget.
    ``read`` checks the file size before it fetches the blob.
    ``resource_limits`` and ``counter`` default to ``None``, which disables enforcement.
    ``VFS.execute`` supplies both for a sandboxed run.
    ``diagnostics`` receives the flag set when ``list`` refuses a listing.
    """

    def __init__(
        self,
        session: Session,
        *,
        resource_limits: ResourceLimits | None = None,
        counter: OperationCounter | None = None,
        diagnostics: RunDiagnostics | None = None,
    ) -> None:
        self._session = session
        self._limits = resource_limits
        self._counter = counter
        self._diagnostics = diagnostics

    @property
    def cwd(self) -> str:
        """Return the session's working directory, so a sandbox can start in the same directory."""
        return self._session.pwd()

    def _resolve(self, path: str) -> str:
        return resolve_path(path, cwd=self._session.pwd())

    def _account(self) -> None:
        """Use one operation from the budget, and raise ``OperationBudgetExceededError`` when none is left."""
        if self._counter is not None:
            self._counter.check_and_increment()

    async def _enforce_read_size(self, resolved: str) -> None:
        """Raise ``ResourceLimitExceededError`` if the file at ``resolved`` is larger than ``max_read_bytes``.

        The check reads the file's metadata and never fetches the blob.
        A missing or unreadable path raises what ``Session.stat`` raises.
        """
        if self._limits is None or self._limits.max_read_bytes is None:
            return
        if _oversized(await self._session.stat(resolved), max_read_bytes=self._limits.max_read_bytes):
            raise ResourceLimitExceededError(_oversized_message(self._limits.max_read_bytes))

    def _enforce_write_size(self, data: bytes) -> None:
        """Raise ``ResourceLimitExceededError`` if ``data`` is larger than ``max_write_bytes``."""
        if self._limits is None or self._limits.max_write_bytes is None:
            return
        if len(data) > self._limits.max_write_bytes:
            raise ResourceLimitExceededError(
                f"Write exceeds max_write_bytes limit ({self._limits.max_write_bytes} bytes)"
            )

    async def read(self, *, path: str) -> bytes:
        """Implement ``FsPort.read``; the size check runs before the blob is fetched."""
        self._account()
        resolved = self._resolve(path)
        await self._enforce_read_size(resolved)
        return await self._session.read(resolved)

    async def write(self, *, path: str, data: bytes) -> int:
        """Implement ``FsPort.write``; the size check runs before the write."""
        self._account()
        self._enforce_write_size(data)
        version_meta = await self._session.write(self._resolve(path), data=data)
        return version_meta.version_number

    async def list(self, *, path: str) -> builtins.list[str]:
        """Implement ``FsPort.list``.

        A refusal over ``max_result_items`` also sets ``listing_refused`` on the run's diagnostics.
        """
        self._account()
        resolved = self._resolve(path)
        prefix = dir_prefix(resolved)
        ceiling = self._limits.max_result_items if self._limits is not None else None
        if ceiling is None:
            return [child.path async for child in self._session.iter_children(prefix)]
        page = await self._session.list_children(prefix, limit=ceiling)
        if page.next_cursor is not None:
            if self._diagnostics is not None:
                self._diagnostics.listing_refused = True
            raise ResourceLimitExceededError(
                f"directory has more than {ceiling} entries (max_result_items); use ls() with a cursor"
            )
        return [child.path for child in page.items]

    async def stat(self, *, path: str) -> FsStat:
        """Implement ``FsPort.stat``."""
        self._account()
        return await self._stat(self._resolve(path))

    async def _stat(self, resolved: str) -> FsStat:
        entry = await self._session.lookup(resolved)
        if entry is None:
            raise NotFoundError(f"No such file or directory: {resolved}")
        if isinstance(entry, DirectoryEntry):
            return FsStat(size=0, is_dir=True, version_number=None)
        return FsStat(size=entry.size, is_dir=False, version_number=entry.current_version_number)

    async def exists(self, *, path: str) -> bool:
        """Implement ``FsPort.exists``."""
        self._account()
        return await self._session.lookup(self._resolve(path)) is not None

    async def delete(self, *, path: str) -> None:
        """Implement ``FsPort.delete``."""
        self._account()
        await self._session.delete(self._resolve(path))

    async def move(self, *, src: str, dst: str, replace: bool = False) -> int:
        """Implement ``FsPort.move``."""
        self._account()
        version = await self._session.move(
            src=self._resolve(src),
            dst=self._resolve(dst),
            replace=replace,
        )
        return version.version_number

    async def mkdir(self, *, path: str) -> None:
        """Implement ``FsPort.mkdir``."""
        self._account()
        await self._session.require_permission(dir_prefix(self._resolve(path)), operation="write")

    # --- Operations above the floor (no VFS equivalent) -----------------------

    def symlink(self, *, path: str) -> NoReturn:
        """Implement ``FsPort.symlink``; the call uses one operation from the budget before it raises."""
        self._unsupported("symlink")

    def readlink(self, *, path: str) -> NoReturn:
        """Implement ``FsPort.readlink``; the call uses one operation from the budget before it raises."""
        self._unsupported("readlink")

    def chmod(self, *, path: str) -> NoReturn:
        """Implement ``FsPort.chmod``; the call uses one operation from the budget before it raises."""
        self._unsupported("chmod")

    def utime(self, *, path: str) -> NoReturn:
        """Implement ``FsPort.utime``; the call uses one operation from the budget before it raises."""
        self._unsupported("utime")

    def _unsupported(self, op: str) -> NoReturn:
        self._account()
        raise UnsupportedOperationError(f"Operation {op!r} has no VFS equivalent and is not supported by the FS-port.")

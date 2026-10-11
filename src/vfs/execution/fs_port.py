"""SessionFsPort — the session-backed FS-port implementation.

Every operation routes through the bound :class:`~vfs.session.Session`, so the
principal's permissions are enforced and state-changing operations are audited
exactly as for direct VFS calls. The host operating system's filesystem is never
touched. Operations with no VFS equivalent raise
:class:`~vfs.errors.UnsupportedOperationError`.

This is the single boundary both sandbox adapters (Monty ``AbstractOS``,
just-bash ``IFileSystem``) build on.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NoReturn

from vfs._paths import dir_prefix
from vfs.errors import NotFoundError, ResourceLimitExceededError, UnsupportedOperationError
from vfs.execution.fs_ops import _oversized
from vfs.protocols.fs_port import FsStat
from vfs.session import resolve_path

if TYPE_CHECKING:
    from vfs.execution.fs_ops import OperationCounter, RunDiagnostics
    from vfs.protocols.execution import ResourceLimits
    from vfs.session import Session


class SessionFsPort:
    """FS-port backed by a VFS :class:`~vfs.session.Session`.

    Relative paths are resolved through the session's ``cwd`` before delegating,
    consistent with the shell wrappers in :mod:`vfs.execution.fs_ops`.

    Resource governance
    -------------------
    This is the surface a sandbox mounts as its native filesystem (Monty
    ``AbstractOS``, just-bash ``IFileSystem``), so it — not just the injected
    ``FsOperations`` verbs — must enforce ``ResourceLimits``.  Each operation is
    charged against the shared ``max_operations`` budget, reads are refused
    before the blob is fetched when the target exceeds ``max_read_bytes``, and
    writes are refused when the payload exceeds ``max_write_bytes``.  ``resource_limits`` /
    ``counter`` default to ``None`` (no enforcement) for direct/trusted
    construction; ``vfs.execute`` always supplies both for sandboxed runs.
    """

    def __init__(
        self,
        session: Session,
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
        """The bound session's current working directory (for sandbox cwd alignment)."""
        return self._session.pwd()

    def _resolve(self, path: str) -> str:
        return resolve_path(self._session.pwd(), path)

    def _account(self) -> None:
        """Charge one operation against the shared budget (raises when exhausted)."""
        if self._counter is not None:
            self._counter.check_and_increment()

    async def _enforce_read_size(self, resolved: str) -> None:
        """Raise if the file at ``resolved`` exceeds ``max_read_bytes``.

        Uses the size ``Session.stat`` reports (it enforces read permission and raises
        ``NotFoundError`` when absent), so an oversized blob is never fetched into host memory.
        """
        if self._limits is None or self._limits.max_read_bytes is None:
            return
        if _oversized(await self._session.stat(resolved), self._limits.max_read_bytes):
            raise ResourceLimitExceededError(
                f"File exceeds max_read_bytes limit ({self._limits.max_read_bytes} bytes)"
            )

    def _enforce_write_size(self, data: bytes) -> None:
        """Raise if ``data`` exceeds ``max_write_bytes``."""
        if self._limits is None or self._limits.max_write_bytes is None:
            return
        if len(data) > self._limits.max_write_bytes:
            raise ResourceLimitExceededError(
                f"Write exceeds max_write_bytes limit ({self._limits.max_write_bytes} bytes)"
            )

    async def read(self, path: str) -> bytes:
        """Return the current content of ``path`` (refused when over ``max_read_bytes``)."""
        self._account()
        resolved = self._resolve(path)
        await self._enforce_read_size(resolved)
        return await self._session.read(resolved)

    async def write(self, path: str, data: bytes) -> int:
        """Write ``data`` (last-writer-wins) and return the new version number.

        Refused when ``data`` exceeds ``max_write_bytes``.
        """
        self._account()
        self._enforce_write_size(data)
        version_meta = await self._session.write(self._resolve(path), data)
        return version_meta.version_number

    async def list(self, path: str) -> list[str]:
        """Return the paths of the files and child directories directly under ``path``, in name order.

        A child directory's path ends in ``/``.  With ``max_result_items`` set, a directory
        holding more children is refused with ``ResourceLimitExceededError`` (and the
        refusal is recorded on the run's diagnostics) rather than listed in part.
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

    async def stat(self, path: str) -> FsStat:
        """Return an :class:`FsStat` for a file, or a synthesized directory prefix."""
        self._account()
        return await self._stat(self._resolve(path))

    async def _stat(self, resolved: str) -> FsStat:
        try:
            file_stat = await self._session.stat(resolved)
        except NotFoundError:
            # Not a file — it may be an implicit directory prefix (has children).
            # One entry settles it, so ask for a single-row page rather than the subtree.
            prefix = dir_prefix(resolved)
            page = await self._session.list(prefix, recursive=True, limit=1)
            if page.items:
                return FsStat(size=0, is_dir=True, version_number=None)
            raise
        return FsStat(size=file_stat.size, is_dir=False, version_number=file_stat.current_version_number)

    async def exists(self, path: str) -> bool:
        """Return True if ``path`` is an existing file or a non-empty directory prefix."""
        self._account()
        try:
            await self._stat(self._resolve(path))
        except NotFoundError:
            return False
        return True

    async def delete(self, path: str) -> None:
        """Tombstone the file at ``path``."""
        self._account()
        await self._session.delete(self._resolve(path))

    async def move(self, src: str, dst: str, replace: bool = False) -> int:
        """Rename a file, charging one operation against the shared budget."""
        self._account()
        version = await self._session.move(
            self._resolve(src),
            self._resolve(dst),
            replace=replace,
        )
        return version.version_number

    async def mkdir(self, path: str) -> None:
        """Check the write grant on ``path`` and create nothing (directories are implicit prefixes).

        Raises ``PermissionDeniedError`` where the principal may not write; the call is
        charged against the budget either way.
        """
        self._account()
        session = self._session
        await session._vfs.require_permission(
            session._namespace_id,
            dir_prefix(self._resolve(path)),
            principal_id=session._principal_id,
            operation="write",
        )

    # --- Operations above the floor (no VFS equivalent) -----------------------

    def symlink(self, *args: object, **kwargs: object) -> NoReturn:
        """Symbolic links have no VFS equivalent; charged, then refused."""
        self._unsupported("symlink")

    def readlink(self, *args: object, **kwargs: object) -> NoReturn:
        """Symbolic links have no VFS equivalent; charged, then refused."""
        self._unsupported("readlink")

    def chmod(self, *args: object, **kwargs: object) -> NoReturn:
        """Permission modes have no VFS equivalent; charged, then refused."""
        self._unsupported("chmod")

    def utime(self, *args: object, **kwargs: object) -> NoReturn:
        """Modification-time changes have no VFS equivalent; charged, then refused."""
        self._unsupported("utime")

    def _unsupported(self, op: str) -> NoReturn:
        self._account()
        raise UnsupportedOperationError(f"Operation {op!r} has no VFS equivalent and is not supported by the FS-port.")

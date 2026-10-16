"""Session — stateful CWD wrapper around a VFS for relative-path resolution."""

from __future__ import annotations

import posixpath
from typing import TYPE_CHECKING

from vfs.models import FullTextMatchMode

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from vfs.models import DirectoryEntry, FileMeta, FileStat, SearchResult, SearchType, VersionMeta
    from vfs.paging import Page
    from vfs.protocols.execution import ExecutionResult, ResourceLimits
    from vfs.protocols.search import FindPredicates
    from vfs.vfs import VFS


def resolve_path(path: str, *, cwd: str) -> str:
    """Resolve a possibly-relative path against a CWD using POSIX semantics.

    Absolute paths pass through normalization only; relative paths are joined onto ``cwd`` first.
    ``posixpath.normpath`` collapses ``.``, ``..``, and duplicate slashes, and clamps
    traversal above ``/`` (``normpath("/../x") == "/x"``).

    A trailing ``/`` is preserved when the joined input ends with one, so directory-style
    arguments (e.g. ``"src/"``) reach the VFS as directory prefixes — required by ``list``
    and ``search``, which match files by string-prefix on the path.
    """
    joined = path if posixpath.isabs(path) else posixpath.join(cwd, path)
    result = posixpath.normpath(joined)
    if joined.endswith("/") and result != "/":
        result += "/"
    return result


class Session:
    """Stateful (cwd-bearing) facade over a VFS for a single principal in a single namespace.

    Path arguments may be absolute or relative; relative paths are resolved against ``cwd``
    via :func:`resolve_path` before delegating to the underlying VFS.
    """

    def __init__(self, vfs: VFS, *, namespace_id: str, principal_id: str) -> None:
        self._vfs = vfs
        self._namespace_id = namespace_id
        self._principal_id = principal_id
        self._cwd: str = "/"

    def pwd(self) -> str:
        """Return the current working directory."""
        return self._cwd

    async def cd(self, path: str) -> None:
        """Change cwd to ``path`` after checking read permission on it.

        The new cwd is normalized as a directory prefix, always ending in ``/``.
        On ``PermissionDeniedError`` the cwd is unchanged.
        """
        resolved = resolve_path(path, cwd=self._cwd)
        # The directory form aligns with grants, which store directory-style path prefixes.
        if not resolved.endswith("/"):
            resolved += "/"
        # Check the stored form itself: resolving it again can change a path that starts with "//".
        await self._vfs.require_permission(
            resolved, namespace_id=self._namespace_id, principal_id=self._principal_id, operation="read"
        )
        self._cwd = resolved

    # --- VFS proxies — each resolves path args through cwd before delegating ---

    async def require_permission(self, path: str, *, operation: str) -> None:
        """Return when the session's principal may perform ``operation`` on ``path`` (resolved through cwd).

        Raises the error the action itself would raise otherwise.
        """
        await self._vfs.require_permission(
            resolve_path(path, cwd=self._cwd),
            namespace_id=self._namespace_id,
            principal_id=self._principal_id,
            operation=operation,
        )

    async def stat(self, path: str) -> FileStat:
        """Return the file record and current size for ``path``."""
        return await self._vfs.stat(
            resolve_path(path, cwd=self._cwd), namespace_id=self._namespace_id, principal_id=self._principal_id
        )

    async def lookup(self, path: str) -> FileStat | DirectoryEntry | None:
        """Return what is at ``path``: the file's ``FileStat``, a ``DirectoryEntry``, or ``None``."""
        return await self._vfs.lookup(
            resolve_path(path, cwd=self._cwd), namespace_id=self._namespace_id, principal_id=self._principal_id
        )

    async def stat_many(self, paths: list[str]) -> dict[str, FileStat]:
        """Return ``stat`` of each readable path, keyed by the path resolved through cwd."""
        resolved = [resolve_path(path, cwd=self._cwd) for path in paths]
        return await self._vfs.stat_many(resolved, namespace_id=self._namespace_id, principal_id=self._principal_id)

    async def list(
        self,
        directory: str,
        *,
        recursive: bool = False,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> Page[FileMeta]:
        """Return one page of files under ``directory``."""
        return await self._vfs.list(
            resolve_path(directory, cwd=self._cwd),
            namespace_id=self._namespace_id,
            principal_id=self._principal_id,
            recursive=recursive,
            limit=limit,
            cursor=cursor,
        )

    async def list_children(
        self,
        directory: str,
        *,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> Page[FileMeta | DirectoryEntry]:
        """Return one page of the direct files and child directories of ``directory``."""
        return await self._vfs.list_children(
            resolve_path(directory, cwd=self._cwd),
            namespace_id=self._namespace_id,
            principal_id=self._principal_id,
            limit=limit,
            cursor=cursor,
        )

    async def read(self, path: str, *, version_number: int | None = None) -> bytes:
        """Read content of ``path``."""
        return await self._vfs.read(
            resolve_path(path, cwd=self._cwd),
            namespace_id=self._namespace_id,
            principal_id=self._principal_id,
            version_number=version_number,
        )

    async def write(
        self,
        path: str,
        *,
        data: bytes,
        expected_version: int | None = None,
    ) -> VersionMeta:
        """Write ``data`` to ``path``."""
        return await self._vfs.write(
            resolve_path(path, cwd=self._cwd),
            namespace_id=self._namespace_id,
            data=data,
            principal_id=self._principal_id,
            expected_version=expected_version,
        )

    async def delete(self, path: str) -> VersionMeta:
        """Tombstone ``path``."""
        return await self._vfs.delete(
            resolve_path(path, cwd=self._cwd), namespace_id=self._namespace_id, principal_id=self._principal_id
        )

    async def copy(
        self,
        *,
        src: str,
        dst: str,
        expected_version: int | None = None,
    ) -> VersionMeta:
        """Copy ``src`` to ``dst``."""
        return await self._vfs.copy(
            namespace_id=self._namespace_id,
            src=resolve_path(src, cwd=self._cwd),
            dst=resolve_path(dst, cwd=self._cwd),
            principal_id=self._principal_id,
            expected_version=expected_version,
        )

    async def move(self, *, src: str, dst: str, replace: bool = False) -> VersionMeta:
        """Move ``src`` to ``dst``."""
        return await self._vfs.move(
            namespace_id=self._namespace_id,
            src=resolve_path(src, cwd=self._cwd),
            dst=resolve_path(dst, cwd=self._cwd),
            principal_id=self._principal_id,
            replace=replace,
        )

    async def versions(
        self,
        path: str,
        *,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> Page[VersionMeta]:
        """Return one page of the version history of ``path``, newest first."""
        return await self._vfs.versions(
            resolve_path(path, cwd=self._cwd),
            namespace_id=self._namespace_id,
            principal_id=self._principal_id,
            limit=limit,
            cursor=cursor,
        )

    async def rollback(self, path: str, *, target_version: int) -> VersionMeta:
        """Roll ``path`` back to ``target_version``."""
        return await self._vfs.rollback(
            resolve_path(path, cwd=self._cwd),
            namespace_id=self._namespace_id,
            target_version=target_version,
            principal_id=self._principal_id,
        )

    async def search(
        self,
        query: str,
        *,
        scope: str,
        search_type: SearchType,
        find_predicates: FindPredicates | None = None,
        match_mode: FullTextMatchMode = FullTextMatchMode.ALL,
        recursive: bool = True,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> Page[SearchResult]:
        """Return one page of results for ``query`` in ``scope``.

        ``match_mode`` applies only to ``FULLTEXT`` searches (``ALL`` = strict-AND,
        ``ANY`` = ranked-OR) and is ignored for GLOB, FIND, and REGEX.
        """
        return await self._vfs.search(
            query,
            namespace_id=self._namespace_id,
            scope=resolve_path(scope, cwd=self._cwd),
            search_type=search_type,
            principal_id=self._principal_id,
            find_predicates=find_predicates,
            match_mode=match_mode,
            recursive=recursive,
            limit=limit,
            cursor=cursor,
        )

    # --- iterate all — each resolves path args through cwd, then delegates to the VFS iterator ---

    def iter_list(self, directory: str, *, recursive: bool = False) -> AsyncIterator[FileMeta]:
        """Yield every file under ``directory``, one page at a time."""
        return self._vfs.iter_list(
            resolve_path(directory, cwd=self._cwd),
            namespace_id=self._namespace_id,
            principal_id=self._principal_id,
            recursive=recursive,
        )

    def iter_children(self, directory: str) -> AsyncIterator[FileMeta | DirectoryEntry]:
        """Yield every direct file and child directory of ``directory``."""
        return self._vfs.iter_children(
            resolve_path(directory, cwd=self._cwd), namespace_id=self._namespace_id, principal_id=self._principal_id
        )

    def iter_search(
        self,
        query: str,
        *,
        scope: str,
        search_type: SearchType,
        find_predicates: FindPredicates | None = None,
        match_mode: FullTextMatchMode = FullTextMatchMode.ALL,
        recursive: bool = True,
    ) -> AsyncIterator[SearchResult]:
        """Yield every result for ``query`` in ``scope``."""
        return self._vfs.iter_search(
            query,
            namespace_id=self._namespace_id,
            scope=resolve_path(scope, cwd=self._cwd),
            search_type=search_type,
            principal_id=self._principal_id,
            find_predicates=find_predicates,
            match_mode=match_mode,
            recursive=recursive,
        )

    def iter_versions(self, path: str) -> AsyncIterator[VersionMeta]:
        """Yield every version of ``path``, newest first."""
        return self._vfs.iter_versions(
            resolve_path(path, cwd=self._cwd),
            namespace_id=self._namespace_id,
            principal_id=self._principal_id,
        )

    async def execute(
        self,
        code: str,
        *,
        provider_name: str,
        timeout: float | None = None,
        resource_limits: ResourceLimits | None = None,
    ) -> ExecutionResult:
        """Execute ``code`` in the sandbox bound to this session's namespace, principal, and cwd.

        Delegates to :meth:`~vfs.vfs.VFS.execute` with the session's ``namespace_id``,
        ``principal_id``, and current ``cwd``.  The ``execute`` permission check is
        performed inside ``vfs.execute``, not here.
        """
        return await self._vfs.execute(
            code,
            namespace_id=self._namespace_id,
            principal_id=self._principal_id,
            provider_name=provider_name,
            timeout=timeout,
            resource_limits=resource_limits,
            cwd=self._cwd,
        )

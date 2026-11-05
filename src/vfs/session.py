"""Session — stateful CWD wrapper around a VFS for relative-path resolution."""

from __future__ import annotations

import builtins
import posixpath
from typing import TYPE_CHECKING

from vfs._paths import dir_prefix
from vfs.models import FullTextMatchMode

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from vfs.models import DirectoryEntry, FileMeta, FileStat, SearchResult, SearchType, VersionMeta
    from vfs.paging import Page
    from vfs.protocols.execution import ExecutionResult, ResourceLimits
    from vfs.protocols.search import FindPredicates
    from vfs.vfs import VFS


def resolve_path(path: str, *, cwd: str) -> str:
    """Return ``path`` as an absolute, normalized path, resolving a relative ``path`` against ``cwd``.

    An absolute ``path`` is only normalized.  A relative ``path`` is joined onto ``cwd`` first.
    Normalization follows POSIX: it removes ``.`` and duplicate slashes, applies ``..``, and
    stops ``..`` at the root, so ``"/../x"`` gives ``"/x"``.

    A trailing ``/`` on the joined path is kept, so ``"src/"`` stays a directory prefix.
    The function does not touch the file system and does not check permissions.

    Notes:
        POSIX leaves a path that starts with exactly two slashes unchanged, so ``"//x"`` stays
        ``"//x"``.

    Examples:
        ```python
        resolve_path("../b/c.txt", cwd="/a/x/")  # "/a/b/c.txt"
        resolve_path("src/", cwd="/")  # "/src/"
        ```
    """
    joined = path if posixpath.isabs(path) else posixpath.join(cwd, path)
    result = posixpath.normpath(joined)
    if joined.endswith("/") and result != "/":
        result += "/"
    return result


class Session:
    """A view of a :class:`VFS` that holds one namespace and one principal, and resolves relative paths.

    A session fixes the namespace and the principal, so a call names neither.  It also holds a
    working directory, which starts at ``/``; :meth:`cd` changes it.  Create a session with
    ``Session(vfs, namespace_id=..., principal_id=...)``.  A session holds no resources and has
    nothing to close.

    A path argument may be absolute or relative.  The session resolves a relative path against
    the working directory with :func:`resolve_path`, then calls the :class:`VFS` method of the
    same name for the session's namespace and principal.  The :class:`VFS` still checks the
    principal's grants on every call.  Errors, return values, and paging are those of the
    :class:`VFS` method.

    Notes:
        A cursor is bound to the resolved path.  After :meth:`cd`, a relative path can resolve
        to a different path, and the :class:`VFS` then rejects the cursor.

    See Also:
        VFS: the operations a session forwards to, and their full contracts.
    """

    def __init__(self, vfs: VFS, *, namespace_id: str, principal_id: str) -> None:
        self._vfs = vfs
        self._namespace_id = namespace_id
        self._principal_id = principal_id
        self._cwd: str = "/"

    @classmethod
    def _in_checked_directory(cls, vfs: VFS, *, namespace_id: str, principal_id: str, cwd: str) -> Session:
        """Return a session whose working directory is ``cwd``, a canonical directory, with no permission check.

        For ``VFS.execute``, which checks ``read`` on ``cwd`` itself inside its own span.
        """
        session = cls(vfs, namespace_id=namespace_id, principal_id=principal_id)
        session._cwd = dir_prefix(cwd)
        return session

    def pwd(self) -> str:
        """Return the current working directory.

        The value is ``/`` until the first :meth:`cd`, and after that it always ends in ``/``.
        """
        return self._cwd

    async def cd(self, path: str) -> None:
        """Make ``path`` the working directory, if the principal may read it.

        ``path`` may be relative to the current working directory.  The new working directory
        is the resolved path with a trailing ``/`` added when it has none.  The check is a
        ``read`` permission check on that directory.  Outside the trash, ``cd`` does not check
        that files exist there.  On any error the working directory does not change.

        Raises:
            PermissionDeniedError: the principal may not read the directory.
            NotFoundError: the directory is in the trash and holds no entry the principal may read, or does not exist.

        See Also:
            VFS.require_permission: the check that ``cd`` makes.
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
        """Return when the principal may perform ``operation`` on ``path``, resolved through the working directory.

        Otherwise raise the error that the operation itself would raise.  The check covers
        the single resolved path.

        See Also:
            VFS.require_permission: the check, its errors, and the accepted operations.
        """
        await self._vfs.require_permission(
            resolve_path(path, cwd=self._cwd),
            namespace_id=self._namespace_id,
            principal_id=self._principal_id,
            operation=operation,
        )

    async def stat(self, path: str) -> FileStat:
        """Return the file record and current size for ``path``, resolved through the working directory.

        See Also:
            VFS.stat: the contract and the errors.
        """
        return await self._vfs.stat(
            resolve_path(path, cwd=self._cwd), namespace_id=self._namespace_id, principal_id=self._principal_id
        )

    async def lookup(self, path: str) -> FileStat | DirectoryEntry | None:
        """Return what is at ``path``, resolved through the working directory.

        The result is a file's ``FileStat``, a ``DirectoryEntry``, or ``None`` when nothing is there.
        A trailing ``/`` on ``path`` is kept, and it limits the result to a directory.

        See Also:
            VFS.lookup: the contract, including which of a file and a directory wins.
        """
        return await self._vfs.lookup(
            resolve_path(path, cwd=self._cwd), namespace_id=self._namespace_id, principal_id=self._principal_id
        )

    async def stat_many(self, paths: builtins.list[str]) -> dict[str, FileStat]:
        """Return the ``FileStat`` of each readable path in ``paths``, keyed by the resolved path.

        Each key is the absolute path that results from resolving the entry through the working
        directory, not the entry as given.  A missing path, and a path the principal may not
        read, are absent from the result.

        See Also:
            VFS.stat_many: the contract, the limit on the number of paths, and the cost.
        """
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
        """Return one page of the files under ``directory``, resolved through the working directory.

        ``directory`` is relative to the working directory when it does not start with ``/``.
        ``limit`` and ``cursor`` work as in the :class:`VFS` method.

        See Also:
            VFS.list: the contract, the order, and the errors.
            iter_list: read every page.
        """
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
        """Return one page of the direct files and child directories of ``directory``.

        ``directory`` is resolved through the working directory.

        See Also:
            VFS.list_children: the contract, the order, and the errors.
            iter_children: read every page.
        """
        return await self._vfs.list_children(
            resolve_path(directory, cwd=self._cwd),
            namespace_id=self._namespace_id,
            principal_id=self._principal_id,
            limit=limit,
            cursor=cursor,
        )

    async def read(self, path: str, *, version_number: int | None = None) -> bytes:
        """Return the content of ``path``, resolved through the working directory.

        ``version_number`` selects an earlier version; ``None`` reads the current one.

        See Also:
            VFS.read: the contract and the errors.
        """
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
        """Write ``data`` to ``path``, resolved through the working directory, and return the new version.

        ``expected_version`` is passed to the :class:`VFS` method unchanged.

        See Also:
            VFS.write: the contract, the version check, and the errors.
        """
        return await self._vfs.write(
            resolve_path(path, cwd=self._cwd),
            namespace_id=self._namespace_id,
            data=data,
            principal_id=self._principal_id,
            expected_version=expected_version,
        )

    async def delete(self, path: str) -> VersionMeta:
        """Delete ``path``, resolved through the working directory, and return the version that records it.

        See Also:
            VFS.delete: the contract and the errors.
        """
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
        """Copy ``src`` to ``dst``, each resolved through the working directory, and return the new version.

        See Also:
            VFS.copy: the contract, ``expected_version``, and the errors.
        """
        return await self._vfs.copy(
            namespace_id=self._namespace_id,
            src=resolve_path(src, cwd=self._cwd),
            dst=resolve_path(dst, cwd=self._cwd),
            principal_id=self._principal_id,
            expected_version=expected_version,
        )

    async def move(self, *, src: str, dst: str, replace: bool = False) -> VersionMeta:
        """Move ``src`` to ``dst``, each resolved through the working directory, and return the new version.

        See Also:
            VFS.move: the contract, ``replace``, and the errors.
        """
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
        """Return one page of the version history of ``path``, newest first.

        ``path`` is resolved through the working directory.

        See Also:
            VFS.versions: the contract and the errors.
            iter_versions: read every page.
        """
        return await self._vfs.versions(
            resolve_path(path, cwd=self._cwd),
            namespace_id=self._namespace_id,
            principal_id=self._principal_id,
            limit=limit,
            cursor=cursor,
        )

    async def rollback(self, path: str, *, target_version: int) -> VersionMeta:
        """Roll ``path``, resolved through the working directory, back to ``target_version``.

        See Also:
            VFS.rollback: the contract, the version it creates, and the errors.
        """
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
        """Return one page of results for ``query`` in ``scope``, resolved through the working directory.

        ``scope`` is relative to the working directory when it does not start with ``/``.  A
        ``scope`` without a trailing ``/`` that names a file the principal may read raises ``PathRefusedError``.
        ``recursive`` defaults to ``True``.  ``match_mode`` applies only to ``FULLTEXT``: ``ALL``
        requires every term, and ``ANY`` returns files that match at least one term, ranked by
        relevance.  The other search types ignore it.

        See Also:
            VFS.search: the contract, the order of results, and the errors.
            iter_search: read every page.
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
        """Yield every file under ``directory``, resolved through the working directory.

        See Also:
            VFS.iter_list: the contract, the paging behavior, and the errors.
            list: read one page.
        """
        return self._vfs.iter_list(
            resolve_path(directory, cwd=self._cwd),
            namespace_id=self._namespace_id,
            principal_id=self._principal_id,
            recursive=recursive,
        )

    def iter_children(self, directory: str) -> AsyncIterator[FileMeta | DirectoryEntry]:
        """Yield every direct file and child directory of ``directory``.

        ``directory`` is resolved through the working directory.

        See Also:
            VFS.iter_children: the contract, the paging behavior, and the errors.
            list_children: read one page.
        """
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
        """Yield every result for ``query`` in ``scope``, resolved through the working directory.

        See Also:
            VFS.iter_search: the contract, the paging behavior, and the errors.
            search: read one page.
        """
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
        """Yield every version of ``path``, newest first, resolved through the working directory.

        See Also:
            VFS.iter_versions: the contract, the paging behavior, and the errors.
            versions: read one page.
        """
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
        """Run ``code`` in a sandbox provider as the session's principal, with the working directory as its ``cwd``.

        The code works in the session's namespace.  The working directory at the time of the call
        is the code's ``cwd``, and the :class:`VFS` checks ``execute`` and ``read`` permission on it.

        Raises:
            PermissionDeniedError: the principal lacks ``execute`` or ``read`` permission on the working directory.
            PathRefusedError: the working directory is in the trash.
            ValueError: ``provider_name`` is unknown.
            ImportError: the provider's optional dependency is not installed; the message names the extra.

        See Also:
            VFS.execute: the providers, the limits, and how errors in ``code`` appear in the result.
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

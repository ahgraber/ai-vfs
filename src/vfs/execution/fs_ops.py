"""FsOperations dataclass and fs_operations_for factory.

``FsOperations`` is the session-bound bridge between a sandboxed execution
provider and the VFS.  Every callable in the dataclass is wrapped by a shared
``OperationCounter`` that raises ``OperationBudgetExceededError`` once the
``max_operations`` budget is exhausted.

Design decisions
----------------
- ``ls``, ``grep``, ``find``, and ``glob`` are thin views over one page of the
  session operation (``list_children`` or ``search``).  Each returns a page dict
  ``{"items", "next_cursor", "truncated_by"}``; the page holds at most
  ``min(limit, max_result_items)`` items, and a ``next_cursor`` passed back to the
  same verb continues the listing.
- ``ls(long=True)`` sizes come from ``VersionMeta``, not ``FileMeta``: one batched
  ``get_current_versions`` lookup for the files on the page.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import posixpath
from typing import TYPE_CHECKING, Any

from vfs.errors import (
    NotFoundError,
    OperationBudgetExceededError,
    PermissionDeniedError,
    ResourceLimitExceededError,
)
from vfs.models import DirectoryEntry, FileMeta, SearchResult, SearchType
from vfs.paging import Page, decode_cursor, encode_cursor
from vfs.protocols.search import FindPredicates
from vfs.search._regex import RegexCompileError, compile_line_regex
from vfs.session import resolve_path

if TYPE_CHECKING:
    from vfs.protocols.execution import ResourceLimits
    from vfs.session import Session

_log = logging.getLogger(__name__)


class OperationCounter:
    """Shared counter that raises ``OperationBudgetExceededError`` at the limit.

    The counter is incremented BEFORE the underlying operation is invoked;
    when the limit is reached the operation is blocked and the error is raised.
    """

    def __init__(self, max_operations: int) -> None:
        self._max = max_operations
        self._count = 0

    def check_and_increment(self) -> None:
        """Increment counter; raise ``OperationBudgetExceededError`` if limit reached."""
        if self._count >= self._max:
            raise OperationBudgetExceededError(f"Operation budget exhausted ({self._max} operations).")
        self._count += 1

    @property
    def count(self) -> int:
        """Current operation count."""
        return self._count


@dataclass
class RunDiagnostics:
    """Per-run flags the sandbox surfaces set and ``vfs.execute`` reads after the run.

    ``output_truncated`` is set when a listing builtin wrote fewer results than existed
    because of ``max_result_items``, and ``notices`` holds the stderr notices it wrote.
    ``listing_refused`` is set when the FS-port refused a directory listing for exceeding
    ``max_result_items``; ``vfs.execute`` fails a just-bash run that set it even if a
    command caught the refusal.
    """

    output_truncated: bool = False
    listing_refused: bool = False
    notices: list[str] = field(default_factory=list)


@dataclass
class FsOperations:
    """Session-bound shell-operation callables for sandboxed execution.

    All public fields are async callables corresponding to the ten shell
    wrappers (``cd``, ``pwd``, ``cat``, ``head``, ``tail``, ``ls``, ``grep``,
    ``find``, ``glob``, ``write``) plus internal fields (``read``,
    ``stat``, ``delete``) for use within the execution layer.

    Every callable (except ``pwd`` and ``cd``, which never touch data) resolves
    relative paths through the session's ``cwd`` before invoking the underlying
    VFS operation.

    Use :func:`fs_operations_for` to construct an instance; do not instantiate
    directly.
    """

    # Public shell wrappers
    cd: Any
    pwd: Any
    cat: Any
    head: Any
    tail: Any
    ls: Any
    grep: Any
    find: Any
    glob: Any
    write: Any

    # Internal primitives (not part of the shell surface; used within the execution layer and tests)
    read: Any
    stat: Any
    delete: Any

    # Per-run flags the provider sets and ``vfs.execute`` reads after the run
    diagnostics: RunDiagnostics = field(default_factory=RunDiagnostics)


# ---------------------------------------------------------------------------
# Module-level helpers (used both directly and by closure wrappers below)
# ---------------------------------------------------------------------------


def _error_response(code: str, message: str) -> dict:
    """Return a structured read-error dict with empty lines."""
    return {"lines": [], "error": {"code": code, "message": message}}


def _decode_raw(raw: bytes, max_read_bytes: int | None, path: str) -> str | dict:
    """Decode ``raw`` bytes as strict UTF-8, enforcing the read-bytes cap.

    Returns the decoded ``str`` on success, or an error-response dict on failure.
    Callers check ``isinstance(result, dict)`` and return it directly.
    """
    if max_read_bytes is not None and len(raw) > max_read_bytes:
        _log.debug("read: oversized (%d bytes > %d limit) for %s", len(raw), max_read_bytes, path)
        return _error_response(
            "oversized_read",
            f"File exceeds max_read_bytes limit ({max_read_bytes} bytes)",
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        _log.debug("read: binary content for %s", path)
        return _error_response("binary_content", "File content is not valid UTF-8")


async def _oversized(session: Session, file_meta: FileMeta, max_read_bytes: int) -> bool:
    """Return whether the current version of ``file_meta`` exceeds ``max_read_bytes``.

    A missing version record passes; the post-read check in ``_decode_raw`` still fires.
    """
    version = await session._vfs._meta.get_version(file_meta.id)
    if version is None or version.size <= max_read_bytes:
        return False
    _log.debug("stat: oversized (%d bytes > %d limit) for %s", version.size, max_read_bytes, file_meta.path)
    return True


async def _check_size_before_read(
    session: Session,
    resource_limits: ResourceLimits,
    resolved: str,
) -> dict | None:
    """Pre-read size guard: return an oversized error dict before reading if stat shows too large.

    Returns ``None`` when no size limit is set or the file is within bounds.
    Returns a structured error dict when ``resource_limits.max_read_bytes`` is set and
    ``VersionMeta.size`` exceeds it, so the caller can return the error immediately
    without ever fetching the blob content.

    ``session.stat`` is called first (enforces read permission, raises NotFoundError when
    absent).  ``_meta.get_version`` is called to retrieve the size.  If the version
    record is absent the guard passes — the post-read check in ``_decode_raw`` still fires.
    """
    if resource_limits.max_read_bytes is None:
        return None
    if await _oversized(session, await session.stat(resolved), resource_limits.max_read_bytes):
        return _error_response(
            "oversized_read",
            f"File exceeds max_read_bytes limit ({resource_limits.max_read_bytes} bytes)",
        )
    return None


def _clamp(limit: int | None, max_result_items: int | None) -> tuple[int | None, bool]:
    """Return the page limit a verb requests, and whether ``max_result_items`` lowered the caller's ``limit``.

    An absent ``limit`` counts as ``max_result_items``; with no ceiling the caller's
    ``limit`` (or the session default) applies.
    """
    if max_result_items is None:
        return limit, False
    if limit is None:
        return max_result_items, False
    return min(limit, max_result_items), limit > max_result_items


def _page_dict(items: list[dict], page: Page[Any], clamped: bool) -> dict:
    """Return the marshalable page dict a verb returns for one page of ``items``.

    ``truncated_by`` names ``max_result_items`` only when the ceiling cut the page below
    the caller's ``limit`` and more results follow.
    """
    return {
        "items": items,
        "next_cursor": page.next_cursor,
        "truncated_by": "max_result_items" if clamped and page.next_cursor is not None else None,
    }


def _match_item(result: Any) -> dict:
    return {
        "path": result.path,
        "line_number": result.line_number,
        "match_context": result.match_context,
        "score": result.score,
    }


# ---------------------------------------------------------------------------
# Shell-wrapper implementations (module-level; accept captured state explicitly)
# ---------------------------------------------------------------------------


async def _op_cd(session: Session, counter: OperationCounter, path: str) -> None:
    """cd: change cwd with budget enforcement."""
    counter.check_and_increment()
    await session.cd(path)


async def _op_pwd(session: Session, counter: OperationCounter) -> str:
    """pwd: return cwd with budget enforcement."""
    counter.check_and_increment()
    return session.pwd()


async def _op_cat(
    session: Session,
    counter: OperationCounter,
    resource_limits: ResourceLimits,
    path: str,
) -> dict:
    r"""cat: read a file as strict UTF-8.

    Returns a dict with keys:

    - ``lines``: list of str (split on ``\n`` only; ``\r`` kept in content)
    - ``error``: None on success, or a dict with ``code`` and ``message`` on failure.

    Size check: ``_check_size_before_read`` stats the file first when
    ``max_read_bytes`` is set; if the stored size exceeds the limit the error
    is returned before the blob is fetched, preventing a host OOM.
    ``_decode_raw`` provides a belt-and-braces post-read size check.
    """
    counter.check_and_increment()
    resolved = resolve_path(session.pwd(), path)
    early_error = await _check_size_before_read(session, resource_limits, resolved)
    if early_error is not None:
        return early_error
    raw = await session.read(resolved)
    decoded = _decode_raw(raw, resource_limits.max_read_bytes, resolved)
    if isinstance(decoded, dict):
        return decoded
    lines = decoded.split("\n")
    return {"lines": lines, "error": None}


async def _op_head(
    session: Session,
    counter: OperationCounter,
    resource_limits: ResourceLimits,
    path: str,
    n: int,
) -> dict:
    """head: return first ``n`` lines.

    Stats before reading when ``max_read_bytes`` is set (same guard as ``cat``).
    """
    counter.check_and_increment()
    resolved = resolve_path(session.pwd(), path)
    early_error = await _check_size_before_read(session, resource_limits, resolved)
    if early_error is not None:
        return early_error
    raw = await session.read(resolved)
    decoded = _decode_raw(raw, resource_limits.max_read_bytes, resolved)
    if isinstance(decoded, dict):
        return decoded
    sliced = decoded.split("\n")[:n] if n > 0 else []
    return {"lines": sliced, "error": None}


async def _op_tail(
    session: Session,
    counter: OperationCounter,
    resource_limits: ResourceLimits,
    path: str,
    n: int,
) -> dict:
    """tail: return last ``n`` lines.

    Stats before reading when ``max_read_bytes`` is set (same guard as ``cat``).
    """
    counter.check_and_increment()
    resolved = resolve_path(session.pwd(), path)
    early_error = await _check_size_before_read(session, resource_limits, resolved)
    if early_error is not None:
        return early_error
    raw = await session.read(resolved)
    decoded = _decode_raw(raw, resource_limits.max_read_bytes, resolved)
    if isinstance(decoded, dict):
        return decoded
    all_lines = decoded.split("\n")
    sliced = all_lines[-n:] if n > 0 else []
    return {"lines": sliced, "error": None}


async def _op_ls(
    session: Session,
    counter: OperationCounter,
    max_result_items: int | None,
    path: str,
    *,
    long: bool = False,
    limit: int | None = None,
    cursor: str | None = None,
) -> dict:
    """ls: one page of the files and child directories directly under ``path``, in name order.

    Each item has ``name``, ``path``, ``is_dir``, ``version_number``, and ``updated_at``
    (``None`` for a directory, which has no version); ``long=True`` adds ``size`` from
    one batched lookup of the page's files' current versions.
    """
    counter.check_and_increment()
    resolved = resolve_path(session.pwd(), path)
    # The slashed prefix keeps a bare "/proj" from listing a sibling "/projector/".
    prefix = resolved if resolved.endswith("/") else resolved + "/"
    page_limit, clamped = _clamp(limit, max_result_items)
    page = await session.list_children(prefix, limit=page_limit, cursor=cursor)
    sizes: dict[str, int] = {}
    if long:
        file_ids = [child.id for child in page.items if not isinstance(child, DirectoryEntry)]
        current = await session._vfs._meta.get_current_versions(session._namespace_id, file_ids)
        sizes = {file_id: version.size for file_id, version in current.items()}
    items = []
    for child in page.items:
        is_dir = isinstance(child, DirectoryEntry)
        item: dict[str, Any] = {
            "name": posixpath.basename(child.path.rstrip("/")),
            "path": child.path,
            "is_dir": is_dir,
            "version_number": None if is_dir else child.current_version_number,
            "updated_at": None if is_dir else child.updated_at,
        }
        if long:
            item["size"] = None if is_dir else sizes.get(child.id)
        items.append(item)
    return _page_dict(items, page, clamped)


async def _op_grep(
    session: Session,
    counter: OperationCounter,
    resource_limits: ResourceLimits,
    pattern: str,
    path: str,
    *,
    recursive: bool = True,
    limit: int | None = None,
    cursor: str | None = None,
) -> dict:
    """grep: one page of REGEX matches for ``pattern`` under ``path``, or in the file ``path`` names.

    ``recursive=False`` matches only the files directly under ``path``.  Re-raises
    ``ReadBudgetExceededError``, ``ReindexRequiredError``, and ``IndexUnavailableError``
    unchanged; they propagate to the sandbox.
    """
    counter.check_and_increment()
    resolved = resolve_path(session.pwd(), path)
    page_limit, clamped = _clamp(limit, resource_limits.max_result_items)
    if not resolved.endswith("/"):
        try:
            file_meta = await session.stat(resolved)
        except (NotFoundError, PermissionDeniedError):
            # Not a file the principal may read: search it as a directory, whose results
            # are pruned to readable files, so nothing is disclosed.
            file_meta = None
        if file_meta is not None:
            return await _grep_file(session, resource_limits, pattern, file_meta, page_limit, clamped, cursor)
    # The slashed prefix keeps a bare "/proj" from matching a sibling "/projector/".
    prefix = resolved if resolved.endswith("/") else resolved + "/"
    page = await session.search(
        pattern, prefix, SearchType.REGEX, recursive=recursive, limit=page_limit, cursor=cursor
    )
    return _page_dict([_match_item(result) for result in page.items], page, clamped)


async def _grep_file(
    session: Session,
    resource_limits: ResourceLimits,
    pattern: str,
    file_meta: FileMeta,
    page_limit: int | None,
    clamped: bool,
    cursor: str | None,
) -> dict:
    """Grep of one file: its matching lines after the cursor's line number, read directly.

    A search scope is a path prefix, so it cannot select exactly one file; the file is
    read after the same ``max_read_bytes`` check as ``cat``.  The cursor holds the last
    line number returned and is bound to the pattern and path.
    """
    path = file_meta.path
    bind = {
        "namespace": session._namespace_id,
        "principal": session._principal_id,
        "path": path,
        "pattern": pattern,
    }
    after = 0
    if cursor is not None:
        key = decode_cursor(cursor, "grep", bind)
        if len(key) != 1 or type(key[0]) is not int:
            raise ValueError("invalid cursor")
        after = key[0]
    max_read_bytes = resource_limits.max_read_bytes
    if max_read_bytes is not None and await _oversized(session, file_meta, max_read_bytes):
        raise ResourceLimitExceededError(f"File exceeds max_read_bytes limit ({max_read_bytes} bytes)")
    try:
        compiled = compile_line_regex(pattern)
    except RegexCompileError:
        return _page_dict([], Page(items=[], next_cursor=None), clamped)
    text = (await session.read(path)).decode("utf-8", errors="replace")
    matches = [
        (number, line)
        for number, line in enumerate(text.splitlines(), start=1)
        if number > after and compiled.search(line)
    ]
    size = page_limit if page_limit is not None else session._vfs._config.page_size
    shown = matches[:size]
    next_cursor = encode_cursor("grep", bind, [shown[-1][0]]) if len(matches) > size else None
    results = [
        SearchResult(
            path=path,
            version_number=file_meta.current_version_number,
            line_number=number,
            match_context=line.strip(),
        )
        for number, line in shown
    ]
    return _page_dict(
        [_match_item(result) for result in results], Page(items=results, next_cursor=next_cursor), clamped
    )


async def _op_find(
    session: Session,
    counter: OperationCounter,
    max_result_items: int | None,
    path: str,
    *,
    limit: int | None = None,
    cursor: str | None = None,
    **predicates: Any,
) -> dict:
    """find: one page of files under ``path`` matching ``predicates`` (FIND).

    Accepted keyword args map to :class:`~vfs.protocols.search.FindPredicates`
    fields: ``name``, ``size_min``, ``size_max``, ``mtime_after``,
    ``mtime_before``, ``type``.
    """
    counter.check_and_increment()
    resolved = resolve_path(session.pwd(), path)
    find_preds = FindPredicates(**predicates)
    # The FIND provider uses the query as the name glob, so pass the ``name``
    # predicate as the query, or ``"*"`` (match all) without one.
    query = find_preds.name if find_preds.name is not None else "*"
    page_limit, clamped = _clamp(limit, max_result_items)
    page = await session.search(
        query, resolved, SearchType.FIND, find_predicates=find_preds, limit=page_limit, cursor=cursor
    )
    return _page_dict([_match_item(result) for result in page.items], page, clamped)


async def _op_glob(
    session: Session,
    counter: OperationCounter,
    max_result_items: int | None,
    pattern: str,
    *,
    path: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
) -> dict:
    """glob: one page of files matching ``pattern`` (GLOB) under ``path``, or under the cwd without one."""
    counter.check_and_increment()
    scope = resolve_path(session.pwd(), path) if path is not None else session.pwd()
    scope = scope if scope.endswith("/") else scope + "/"
    page_limit, clamped = _clamp(limit, max_result_items)
    page = await session.search(pattern, scope, SearchType.GLOB, limit=page_limit, cursor=cursor)
    return _page_dict([{"path": result.path, "score": result.score} for result in page.items], page, clamped)


async def _op_write(
    session: Session,
    counter: OperationCounter,
    resource_limits: ResourceLimits,
    path: str,
    content: bytes,
) -> Any:
    """write: write ``content`` to ``path``.

    Returns a plain marshalable dict ``{"version_number": int, "size": int,
    "error": None}`` rather than the raw ``VersionMeta`` pydantic model.  Returning
    the model directly causes Monty to raise ``TypeError: Cannot convert VersionMeta
    to Monty value`` even when the sandbox discards the return value — and the write
    side-effect has already committed at that point.

    Refuses with a structured ``oversized_write`` error (``version_number`` ``None``,
    nothing written) when ``content`` exceeds ``resource_limits.max_write_bytes`` —
    the injected-verb counterpart of the native-mount write cap, so sandboxed code
    cannot bypass ``max_write_bytes`` by calling the injected ``write``.
    """
    counter.check_and_increment()
    if resource_limits.max_write_bytes is not None and len(content) > resource_limits.max_write_bytes:
        _log.debug(
            "write: oversized (%d bytes > %d limit) for %s", len(content), resource_limits.max_write_bytes, path
        )
        return {
            "version_number": None,
            "size": 0,
            "error": {
                "code": "oversized_write",
                "message": f"Write exceeds max_write_bytes limit ({resource_limits.max_write_bytes} bytes)",
            },
        }
    resolved = resolve_path(session.pwd(), path)
    version_meta = await session.write(resolved, content)
    return {"version_number": version_meta.version_number, "size": version_meta.size, "error": None}


async def _op_read(session: Session, path: str, *, version_number: int | None = None) -> bytes:
    """read: raw byte read; no budget counter."""
    resolved = resolve_path(session.pwd(), path)
    return await session.read(resolved, version_number=version_number)


async def _op_stat(session: Session, path: str) -> Any:
    """stat: return FileMeta for path; no budget counter."""
    resolved = resolve_path(session.pwd(), path)
    return await session.stat(resolved)


async def _op_delete(session: Session, path: str) -> Any:
    """delete: tombstone path; no budget counter (internal)."""
    resolved = resolve_path(session.pwd(), path)
    return await session.delete(resolved)


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def fs_operations_for(
    session: Session,
    resource_limits: ResourceLimits,
    counter: OperationCounter | None = None,
    diagnostics: RunDiagnostics | None = None,
) -> FsOperations:
    """Construct a session-bound :class:`FsOperations` with budget enforcement.

    Parameters
    ----------
    session:
        The caller's :class:`~vfs.session.Session` (cwd + namespace + principal).
    resource_limits:
        Governs ``max_operations`` (shell-op budget), ``max_read_bytes`` (per-read
        content cap), and ``max_result_items`` (page ceiling for ls/grep/find/glob).
    counter:
        Shared :class:`OperationCounter` to charge each operation against.  When
        ``None`` a fresh counter scoped to this factory call is created.  Pass the
        same counter to :class:`~vfs.execution.fs_port.SessionFsPort` so the
        injected verbs and the native-mount file operations draw from one budget.
    diagnostics:
        The run's :class:`RunDiagnostics`, shared with the FS-port the same way.  When
        ``None`` a fresh one is created.
    """
    if counter is None:
        counter = OperationCounter(resource_limits.max_operations)
    mi = resource_limits.max_result_items

    return FsOperations(
        cd=lambda path: _op_cd(session, counter, path),
        pwd=lambda: _op_pwd(session, counter),
        cat=lambda path: _op_cat(session, counter, resource_limits, path),
        head=lambda path, n: _op_head(session, counter, resource_limits, path, n),
        tail=lambda path, n: _op_tail(session, counter, resource_limits, path, n),
        ls=lambda path, **kw: _op_ls(session, counter, mi, path, **kw),
        grep=lambda pattern, path, **kw: _op_grep(session, counter, resource_limits, pattern, path, **kw),
        find=lambda path, **kw: _op_find(session, counter, mi, path, **kw),
        glob=lambda pattern, **kw: _op_glob(session, counter, mi, pattern, **kw),
        write=lambda path, content: _op_write(session, counter, resource_limits, path, content),
        read=lambda path, **kw: _op_read(session, path, **kw),
        stat=lambda path: _op_stat(session, path),
        delete=lambda path: _op_delete(session, path),
        diagnostics=diagnostics if diagnostics is not None else RunDiagnostics(),
    )

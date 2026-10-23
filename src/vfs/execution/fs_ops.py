"""``FsOperations``, the shell verbs a sandbox calls, and ``fs_operations_for``, which binds them to a session.

Every verb uses one operation from a shared ``OperationCounter``.
The counter raises ``OperationBudgetExceededError`` once the ``max_operations`` budget is spent.

``ls``, ``grep``, ``find``, and ``glob`` each return one page of a session operation (``list_children`` or
``search``) as ``{"items", "next_cursor", "truncated_by"}``.
The page holds at most ``min(limit, max_result_items)`` items.
A ``next_cursor`` passed back to the same verb continues the listing.
``ls(long=True)`` costs one batched stat per page.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import posixpath
from typing import TYPE_CHECKING, Any

from vfs._paths import dir_prefix
from vfs.errors import (
    OperationBudgetExceededError,
    PermissionDeniedError,
    ResourceLimitExceededError,
    VFSError,
)
from vfs.models import DirectoryEntry, FileMeta, FileStat, SearchResult, SearchType
from vfs.paging import decode_cursor, encode_cursor
from vfs.protocols.search import FindPredicates
from vfs.search._builtin import find_entry_matches
from vfs.search._regex import RegexCompileError, compile_line_regex, matching_lines
from vfs.session import resolve_path

if TYPE_CHECKING:
    from vfs.protocols.execution import ResourceLimits
    from vfs.session import Session

_log = logging.getLogger(__name__)


class OperationCounter:
    """The count of operations a run has used, against a budget of ``max_operations``.

    The verbs and the ``SessionFsPort`` of one run share one counter.
    A call counts before its operation runs, so a call that then fails still uses one operation.
    The call that finds the budget spent raises and does not count.
    """

    def __init__(self, max_operations: int) -> None:
        self._max = max_operations
        self._count = 0

    def check_and_increment(self) -> None:
        """Use one operation, or raise ``OperationBudgetExceededError`` when the budget is spent."""
        if self._count >= self._max:
            raise OperationBudgetExceededError(f"Operation budget exhausted ({self._max} operations).")
        self._count += 1

    @property
    def count(self) -> int:
        """Return the number of operations used so far."""
        return self._count


@dataclass(kw_only=True)
class RunDiagnostics:
    """Per-run flags that the sandbox surfaces set and ``VFS.execute`` reads after the run.

    ``output_truncated`` is set when a listing builtin wrote fewer results than existed
    because of ``max_result_items``, and ``notices`` holds the stderr notices it wrote.
    ``listing_refused`` is set when the FS-port refused a directory listing for exceeding
    ``max_result_items``; ``VFS.execute`` fails a just-bash run that set it even if a
    command caught the refusal.
    ``failure`` holds the first VFS error that ended a just-bash run, and ``stderr`` what the
    run had written to standard error by then; ``VFS.execute`` reports the failure with that
    ``stderr``.
    """

    output_truncated: bool = False
    listing_refused: bool = False
    notices: list[str] = field(default_factory=list)
    failure: VFSError | None = None
    stderr: str = ""


@dataclass(kw_only=True)
class FsOperations:
    """The shell verbs that sandboxed code calls, bound to one session.

    Each field is an async function: ``cd``, ``pwd``, ``cat``, ``head``, ``tail``, ``ls``, ``grep``,
    ``find``, ``glob``, and ``write``.  Each call uses one operation from the run's operation budget
    and acts as the session's principal.  Relative paths resolve against the session's working
    directory.  A VFS error, such as ``PermissionDeniedError``, raises out of the call.

    ``cat``, ``head``, and ``tail`` return ``{"lines", "error"}``.  ``error`` is ``None``, or a dict
    with a ``code`` (``"oversized_read"`` or ``"binary_content"``) and a ``message``.  ``write``
    returns ``{"version_number", "size", "error"}``, with ``error`` code ``"oversized_write"`` when
    ``data`` exceeds ``max_write_bytes``.

    ``ls``, ``grep``, ``find``, and ``glob`` each return one page, ``{"items", "next_cursor",
    "truncated_by"}``, with at most ``max_result_items`` items.  Passing ``next_cursor`` back as
    ``cursor=`` to the same verb gets the next page.  ``truncated_by`` is ``"max_result_items"``
    when the cap lowered the call's ``limit`` and more results follow.  Otherwise it is ``None``.

    Get an instance from :func:`fs_operations_for`.  ``diagnostics`` holds the run's
    :class:`RunDiagnostics`.

    Notes:
        ``ls(long=True)`` costs one batched stat per page.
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

    # Per-run flags the provider sets and ``vfs.execute`` reads after the run
    diagnostics: RunDiagnostics = field(default_factory=RunDiagnostics)


# ---------------------------------------------------------------------------
# Module-level helpers (used both directly and by closure wrappers below)
# ---------------------------------------------------------------------------


def _error_response(code: str, *, message: str) -> dict:
    return {"lines": [], "error": {"code": code, "message": message}}


def _decode_raw(raw: bytes, *, max_read_bytes: int | None, path: str) -> str | dict:
    """Decode ``raw`` bytes as strict UTF-8, enforcing the read-bytes cap.

    Returns the decoded ``str`` on success, or an error-response dict on failure.
    Callers check ``isinstance(result, dict)`` and return it directly.
    """
    if max_read_bytes is not None and len(raw) > max_read_bytes:
        _log.debug("read: oversized (%d bytes > %d limit) for %s", len(raw), max_read_bytes, path)
        return _error_response(
            "oversized_read",
            message=_oversized_message(max_read_bytes),
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        _log.debug("read: binary content for %s", path)
        return _error_response("binary_content", message="File content is not valid UTF-8")


def _oversized_message(max_read_bytes: int) -> str:
    return f"File exceeds max_read_bytes limit ({max_read_bytes} bytes)"


def _oversized(file_stat: FileStat, *, max_read_bytes: int) -> bool:
    """Return whether the current version ``file_stat`` reports exceeds ``max_read_bytes``."""
    if file_stat.size <= max_read_bytes:
        return False
    _log.debug("stat: oversized (%d bytes > %d limit) for %s", file_stat.size, max_read_bytes, file_stat.path)
    return True


async def _check_size_before_read(
    resolved: str,
    *,
    session: Session,
    resource_limits: ResourceLimits,
) -> dict | None:
    """Return an ``oversized_read`` error dict when the file is larger than ``max_read_bytes``, else ``None``.

    The check uses the file's metadata, so the caller can return the error without fetching the blob.
    """
    if resource_limits.max_read_bytes is None:
        return None
    if _oversized(await session.stat(resolved), max_read_bytes=resource_limits.max_read_bytes):
        return _error_response(
            "oversized_read",
            message=_oversized_message(resource_limits.max_read_bytes),
        )
    return None


async def _read_text(
    path: str,
    *,
    session: Session,
    counter: OperationCounter,
    resource_limits: ResourceLimits,
) -> str | dict:
    """Count one operation and read ``path`` as strict UTF-8 under ``max_read_bytes``.

    Returns the decoded text, or the error-response dict a read verb returns as is.
    """
    counter.check_and_increment()
    resolved = resolve_path(path, cwd=session.pwd())
    early_error = await _check_size_before_read(resolved, session=session, resource_limits=resource_limits)
    if early_error is not None:
        return early_error
    raw = await session.read(resolved)
    return _decode_raw(raw, max_read_bytes=resource_limits.max_read_bytes, path=resolved)


def _clamp(limit: int | None, *, max_result_items: int | None) -> tuple[int | None, bool]:
    """Return the page limit a verb requests, and whether ``max_result_items`` lowered the caller's ``limit``.

    An absent ``limit`` counts as ``max_result_items``; with no ceiling the caller's
    ``limit`` (or the session default) applies.
    """
    if max_result_items is None:
        return limit, False
    if limit is None:
        return max_result_items, False
    return min(limit, max_result_items), limit > max_result_items


def _page_dict(items: list[dict], *, next_cursor: str | None, clamped: bool) -> dict:
    """Return the marshalable page dict a verb returns for one page of ``items``.

    ``truncated_by`` names ``max_result_items`` only when the ceiling cut the page below
    the caller's ``limit`` and more results follow.
    """
    return {
        "items": items,
        "next_cursor": next_cursor,
        "truncated_by": "max_result_items" if clamped and next_cursor is not None else None,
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


async def _op_cd(path: str, *, session: Session, counter: OperationCounter) -> None:
    counter.check_and_increment()
    await session.cd(path)


async def _op_pwd(*, session: Session, counter: OperationCounter) -> str:
    counter.check_and_increment()
    return session.pwd()


async def _op_cat(
    path: str,
    *,
    session: Session,
    counter: OperationCounter,
    resource_limits: ResourceLimits,
) -> dict:
    r"""Read a file as strict UTF-8 and return ``{"lines", "error"}``.

    ``lines`` splits the text on ``\n`` only, and keeps any ``\r`` in the line.
    ``error`` is ``None``, or a dict with ``code`` and ``message`` for an oversized or binary file.
    """
    decoded = await _read_text(path, session=session, counter=counter, resource_limits=resource_limits)
    if isinstance(decoded, dict):
        return decoded
    lines = decoded.split("\n")
    return {"lines": lines, "error": None}


async def _op_head(
    path: str,
    *,
    session: Session,
    counter: OperationCounter,
    resource_limits: ResourceLimits,
    n: int,
) -> dict:
    """head: return the first ``n`` lines, under the same read checks as ``cat``."""
    decoded = await _read_text(path, session=session, counter=counter, resource_limits=resource_limits)
    if isinstance(decoded, dict):
        return decoded
    sliced = decoded.split("\n")[:n] if n > 0 else []
    return {"lines": sliced, "error": None}


async def _op_tail(
    path: str,
    *,
    session: Session,
    counter: OperationCounter,
    resource_limits: ResourceLimits,
    n: int,
) -> dict:
    """tail: return the last ``n`` lines, under the same read checks as ``cat``."""
    decoded = await _read_text(path, session=session, counter=counter, resource_limits=resource_limits)
    if isinstance(decoded, dict):
        return decoded
    all_lines = decoded.split("\n")
    sliced = all_lines[-n:] if n > 0 else []
    return {"lines": sliced, "error": None}


def _ls_item(child: FileMeta | DirectoryEntry, *, found: FileStat | None, long: bool) -> dict[str, Any]:
    """Return the ``ls`` row of ``child``; ``found`` is the batched stat of its path, if any."""
    is_dir = isinstance(child, DirectoryEntry)
    # A file can replace a listed path before the batched stat; the row then describes the
    # file the stat found.  A file deleted in between keeps its listed row.
    record = found if found is not None and not found.is_deleted else child
    item: dict[str, Any] = {
        "name": posixpath.basename(child.path.rstrip("/")),
        "path": child.path,
        "is_dir": is_dir,
        "version_number": None if is_dir else record.current_version_number,
        "updated_at": None if is_dir else record.updated_at,
    }
    if long:
        item["size"] = record.size if isinstance(record, FileStat) else None
    return item


async def _op_ls(
    path: str,
    *,
    session: Session,
    counter: OperationCounter,
    max_result_items: int | None,
    long: bool = False,
    limit: int | None = None,
    cursor: str | None = None,
) -> dict:
    """Return one page of the files and child directories directly under ``path``, in name order.

    Each item has ``name``, ``path``, ``is_dir``, ``version_number``, and ``updated_at``
    (``None`` for a directory, which has no version).  ``long=True`` adds the current
    version's ``size`` (``None`` for a directory, or for a file deleted after the listing);
    a row never mixes the fields of two files.
    """
    counter.check_and_increment()
    resolved = resolve_path(path, cwd=session.pwd())
    # The slashed prefix keeps a bare "/proj" from listing a sibling "/projector/".
    prefix = dir_prefix(resolved)
    page_limit, clamped = _clamp(limit, max_result_items=max_result_items)
    page = await session.list_children(prefix, limit=page_limit, cursor=cursor)
    stats: dict[str, FileStat] = {}
    if long:
        files = [child.path for child in page.items if not isinstance(child, DirectoryEntry)]
        if files:
            stats = await session.stat_many(files)
    items = [_ls_item(child, found=stats.get(child.path), long=long) for child in page.items]
    return _page_dict(items, next_cursor=page.next_cursor, clamped=clamped)


async def _op_grep(
    pattern: str,
    *,
    session: Session,
    counter: OperationCounter,
    resource_limits: ResourceLimits,
    path: str,
    recursive: bool = True,
    limit: int | None = None,
    cursor: str | None = None,
) -> dict:
    """Return one page of regex matches for ``pattern`` under ``path``, or in the file ``path`` names.

    ``recursive=False`` matches only the files directly under ``path``.

    Raises:
        ResourceLimitExceededError: ``path`` names a readable file larger than ``max_read_bytes``.
        ValueError: ``cursor`` is invalid.  The error is not wrapped.
        ReadBudgetExceededError: ``path`` is a directory, and the content-read budget (``MAX_CONTENT_READS``)
            ran out before the page held any match.
        ReindexRequiredError: ``path`` is a directory on a store with a native text index, and a file in
            scope lacks a current index entry.
        IndexUnavailableError: ``path`` is a directory on a store with a native text index, and the index
            store failed.
    """
    counter.check_and_increment()
    resolved = resolve_path(path, cwd=session.pwd())
    page_limit, clamped = _clamp(limit, max_result_items=resource_limits.max_result_items)
    # Not a file the principal may read: search it as a directory, whose results
    # are pruned to readable files, so nothing is disclosed.
    file_stat = None if resolved.endswith("/") else await _readable_file(resolved, session=session)
    if file_stat is not None:
        return await _grep_file(
            file_stat,
            session=session,
            resource_limits=resource_limits,
            pattern=pattern,
            page_limit=page_limit,
            clamped=clamped,
            cursor=cursor,
        )
    # The slashed prefix keeps a bare "/proj" from matching a sibling "/projector/".
    prefix = dir_prefix(resolved)
    page = await session.search(
        pattern, scope=prefix, search_type=SearchType.REGEX, recursive=recursive, limit=page_limit, cursor=cursor
    )
    return _page_dict([_match_item(result) for result in page.items], next_cursor=page.next_cursor, clamped=clamped)


async def _grep_file(
    file_stat: FileStat,
    *,
    session: Session,
    resource_limits: ResourceLimits,
    pattern: str,
    page_limit: int | None,
    clamped: bool,
    cursor: str | None,
) -> dict:
    """Return one page of the file's matching lines that follow the cursor's line number.

    A search scope is a directory and cannot select one file, so the function reads the file
    after the same ``max_read_bytes`` check as ``cat``.  The cursor holds the last line number
    returned and is bound to the pattern and path.
    """
    size = session._vfs._page_limit(page_limit)
    path = file_stat.path
    bind = {
        "namespace": session._namespace_id,
        "principal": session._principal_id,
        "path": path,
        "pattern": pattern,
    }
    after = 0
    if cursor is not None:
        key = decode_cursor(cursor, op="grep", bind=bind)
        if len(key) != 1 or type(key[0]) is not int:
            raise ValueError("invalid cursor")
        after = key[0]
    max_read_bytes = resource_limits.max_read_bytes
    if max_read_bytes is not None and _oversized(file_stat, max_read_bytes=max_read_bytes):
        raise ResourceLimitExceededError(_oversized_message(max_read_bytes))
    try:
        compiled = compile_line_regex(pattern)
    except RegexCompileError:
        return _page_dict([], next_cursor=None, clamped=clamped)
    text = (await session.read(path)).decode("utf-8", errors="replace")
    matches = [(number, context) for number, context in matching_lines(text, compiled=compiled) if number > after]
    shown = matches[:size]
    next_cursor = encode_cursor("grep", bind=bind, key=[shown[-1][0]]) if len(matches) > size else None
    results = [
        SearchResult(
            path=path,
            version_number=file_stat.current_version_number,
            line_number=number,
            match_context=context,
        )
        for number, context in shown
    ]
    return _page_dict([_match_item(result) for result in results], next_cursor=next_cursor, clamped=clamped)


async def _op_find(
    path: str,
    *,
    session: Session,
    counter: OperationCounter,
    max_result_items: int | None,
    limit: int | None = None,
    cursor: str | None = None,
    **predicates: Any,
) -> dict:
    """Return one page of files under ``path`` that match ``predicates``.

    ``predicates`` are the fields of ``FindPredicates``: ``name``, ``size_min``, ``size_max``,
    ``mtime_after``, ``mtime_before``, and ``type``.
    """
    counter.check_and_increment()
    resolved = resolve_path(path, cwd=session.pwd())
    find_preds = FindPredicates(**predicates)
    # The FIND provider uses the query as the name glob, so pass the ``name``
    # predicate as the query, or ``"*"`` (match all) without one.
    query = find_preds.name if find_preds.name is not None else "*"
    page_limit, clamped = _clamp(limit, max_result_items=max_result_items)
    file_stat = None if resolved.endswith("/") else await _readable_file(resolved, session=session)
    if file_stat is not None:
        # A search scope is a directory, so test the one file's own metadata against the
        # predicates.  The page is always the last, so no cursor belongs to it.
        session._vfs._page_limit(page_limit)
        if cursor is not None:
            decode_cursor(cursor, op="find", bind={"namespace": session._namespace_id, "path": resolved})
            raise ValueError("invalid cursor")
        matched = find_entry_matches(file_stat, query=query, find_predicates=find_preds)
        version_number = file_stat.current_version_number
        items = [_match_item(SearchResult(path=resolved, version_number=version_number))] if matched else []
        return _page_dict(items, next_cursor=None, clamped=clamped)
    page = await session.search(
        query,
        scope=resolved,
        search_type=SearchType.FIND,
        find_predicates=find_preds,
        limit=page_limit,
        cursor=cursor,
    )
    return _page_dict([_match_item(result) for result in page.items], next_cursor=page.next_cursor, clamped=clamped)


async def _readable_file(path: str, *, session: Session) -> FileStat | None:
    """Return the file at ``path`` when the principal may read it, else ``None``."""
    try:
        entry = await session.lookup(path)
    except PermissionDeniedError:
        return None
    return entry if isinstance(entry, FileStat) else None


async def _op_glob(
    pattern: str,
    *,
    session: Session,
    counter: OperationCounter,
    max_result_items: int | None,
    path: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
) -> dict:
    """Return one page of files that match the glob ``pattern`` under ``path``, or under the working directory."""
    counter.check_and_increment()
    scope = resolve_path(path, cwd=session.pwd()) if path is not None else session.pwd()
    scope = dir_prefix(scope)
    page_limit, clamped = _clamp(limit, max_result_items=max_result_items)
    page = await session.search(pattern, scope=scope, search_type=SearchType.GLOB, limit=page_limit, cursor=cursor)
    return _page_dict(
        [{"path": result.path, "score": result.score} for result in page.items],
        next_cursor=page.next_cursor,
        clamped=clamped,
    )


async def _op_write(
    path: str,
    *,
    session: Session,
    counter: OperationCounter,
    resource_limits: ResourceLimits,
    data: bytes,
) -> Any:
    """Write ``data`` to ``path`` and return ``{"version_number", "size", "error"}``.

    When ``data`` is larger than ``max_write_bytes``, the function writes nothing and returns
    ``version_number`` ``None``, ``size`` 0, and an ``error`` with code ``"oversized_write"``.
    The cap matches the one ``SessionFsPort`` applies, so sandboxed code cannot bypass it through
    this verb.
    """
    counter.check_and_increment()
    if resource_limits.max_write_bytes is not None and len(data) > resource_limits.max_write_bytes:
        _log.debug("write: oversized (%d bytes > %d limit) for %s", len(data), resource_limits.max_write_bytes, path)
        return {
            "version_number": None,
            "size": 0,
            "error": {
                "code": "oversized_write",
                "message": f"Write exceeds max_write_bytes limit ({resource_limits.max_write_bytes} bytes)",
            },
        }
    resolved = resolve_path(path, cwd=session.pwd())
    version_meta = await session.write(resolved, data=data)
    # Return a plain dict, not the ``VersionMeta`` model.  Monty raises ``TypeError: Cannot convert
    # VersionMeta to Monty value`` for the model even when the sandbox discards it, and the write has
    # already committed by then.
    return {"version_number": version_meta.version_number, "size": version_meta.size, "error": None}


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def fs_operations_for(
    session: Session,
    *,
    resource_limits: ResourceLimits,
    counter: OperationCounter | None = None,
    diagnostics: RunDiagnostics | None = None,
) -> FsOperations:
    """Return the session-bound shell verbs that sandboxed code calls.

    The verbs (``ls``, ``cat``, ``grep``, ``write``, and others) are bound to ``session``.
    ``resource_limits`` sets the operation budget (``max_operations``), the largest read
    (``max_read_bytes``), the largest write (``max_write_bytes``), and the largest page
    (``max_result_items``).  ``counter`` and ``diagnostics`` default to new objects.

    Notes:
        Pass the same ``counter`` and ``diagnostics`` to ``SessionFsPort`` to give the verbs and the
        file mount one shared budget.  Without them, the verbs get their own counter, and a
        ``SessionFsPort`` built without ``counter`` has no budget.
    """
    if counter is None:
        counter = OperationCounter(resource_limits.max_operations)
    mi = resource_limits.max_result_items

    return FsOperations(
        cd=lambda path: _op_cd(path, session=session, counter=counter),
        pwd=lambda: _op_pwd(session=session, counter=counter),
        cat=lambda path: _op_cat(path, session=session, counter=counter, resource_limits=resource_limits),
        head=lambda path, n: _op_head(path, session=session, counter=counter, resource_limits=resource_limits, n=n),
        tail=lambda path, n: _op_tail(path, session=session, counter=counter, resource_limits=resource_limits, n=n),
        ls=lambda path, **kw: _op_ls(path, session=session, counter=counter, max_result_items=mi, **kw),
        grep=lambda pattern, path, **kw: _op_grep(
            pattern, path=path, session=session, counter=counter, resource_limits=resource_limits, **kw
        ),
        find=lambda path, **kw: _op_find(path, session=session, counter=counter, max_result_items=mi, **kw),
        glob=lambda pattern, **kw: _op_glob(pattern, session=session, counter=counter, max_result_items=mi, **kw),
        write=lambda path, data: _op_write(
            path, session=session, counter=counter, resource_limits=resource_limits, data=data
        ),
        diagnostics=diagnostics if diagnostics is not None else RunDiagnostics(),
    )

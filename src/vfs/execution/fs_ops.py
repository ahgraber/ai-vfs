"""FsOperations dataclass and fs_operations_for factory.

``FsOperations`` is the session-bound bridge between a sandboxed execution
provider and the VFS.  Every callable in the dataclass is wrapped by a shared
``OperationCounter`` that raises ``OperationBudgetExceededError`` once the
``max_operations`` budget is exhausted.

Behavior
--------
- ``ls``, ``grep``, ``find``, and ``glob`` are thin views over one page of the
  session operation (``list_children`` or ``search``).  Each returns a page dict
  ``{"items", "next_cursor", "truncated_by"}``; the page holds at most
  ``min(limit, max_result_items)`` items, and a ``next_cursor`` passed back to the
  same verb continues the listing.
- ``ls(long=True)`` costs one batched stat per page.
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
from vfs.models import DirectoryEntry, FileStat, SearchResult, SearchType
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


@dataclass(kw_only=True)
class RunDiagnostics:
    """Per-run flags the sandbox surfaces set and ``vfs.execute`` reads after the run.

    ``output_truncated`` is set when a listing builtin wrote fewer results than existed
    because of ``max_result_items``, and ``notices`` holds the stderr notices it wrote.
    ``listing_refused`` is set when the FS-port refused a directory listing for exceeding
    ``max_result_items``; ``vfs.execute`` fails a just-bash run that set it even if a
    command caught the refusal.
    ``failure`` holds the first VFS error that ended a just-bash run, and ``stderr`` what the
    run had written to standard error by then; ``vfs.execute`` reports the failure with that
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
    """Return a structured read-error dict with empty lines."""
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
    """Return the error message for a read refused by ``max_read_bytes``."""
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
    """Pre-read size guard: return an oversized error dict before reading if stat shows too large.

    Returns ``None`` when no size limit is set or the file is within bounds.
    Returns a structured error dict when ``resource_limits.max_read_bytes`` is set and
    ``FileStat.size`` exceeds it, so the caller can return the error immediately
    without ever fetching the blob content.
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
    """cd: change cwd with budget enforcement."""
    counter.check_and_increment()
    await session.cd(path)


async def _op_pwd(*, session: Session, counter: OperationCounter) -> str:
    """pwd: return cwd with budget enforcement."""
    counter.check_and_increment()
    return session.pwd()


async def _op_cat(
    path: str,
    *,
    session: Session,
    counter: OperationCounter,
    resource_limits: ResourceLimits,
) -> dict:
    r"""cat: read a file as strict UTF-8.

    Returns a dict with keys:

    - ``lines``: list of str (split on ``\n`` only; ``\r`` kept in content)
    - ``error``: None on success, or a dict with ``code`` and ``message`` on failure.

    A file over ``max_read_bytes`` is refused with an error dict before its content
    is fetched.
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
    """ls: one page of the files and child directories directly under ``path``, in name order.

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
    items = []
    for child in page.items:
        is_dir = isinstance(child, DirectoryEntry)
        # A file can replace a listed path before the batched stat; the row then describes the
        # file the stat found.  A file deleted in between keeps its listed row.
        found = stats.get(child.path)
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
        items.append(item)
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
    """grep: one page of REGEX matches for ``pattern`` under ``path``, or in the file ``path`` names.

    ``recursive=False`` matches only the files directly under ``path``.  Re-raises
    ``ReadBudgetExceededError``, ``ReindexRequiredError``, and ``IndexUnavailableError``
    unchanged; they propagate to the sandbox.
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
    """Grep of one file: its matching lines after the cursor's line number, read directly.

    A search scope is a directory, so it cannot select exactly one file; the file is
    read after the same ``max_read_bytes`` check as ``cat``.  The cursor holds the last
    line number returned and is bound to the pattern and path.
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
    """find: one page of files under ``path`` matching ``predicates`` (FIND).

    Accepted keyword args map to :class:`~vfs.protocols.search.FindPredicates`
    fields: ``name``, ``size_min``, ``size_max``, ``mtime_after``,
    ``mtime_before``, ``type``.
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
    """glob: one page of files matching ``pattern`` (GLOB) under ``path``, or under the cwd without one."""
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
    """write: write ``data`` to ``path``.

    Returns a plain marshalable dict ``{"version_number": int, "size": int,
    "error": None}`` rather than the raw ``VersionMeta`` pydantic model.  Returning
    the model directly causes Monty to raise ``TypeError: Cannot convert VersionMeta
    to Monty value`` even when the sandbox discards the return value — and the write
    side-effect has already committed at that point.

    Refuses with a structured ``oversized_write`` error (``version_number`` ``None``,
    nothing written) when ``data`` exceeds ``resource_limits.max_write_bytes`` —
    the injected-verb counterpart of the native-mount write cap, so sandboxed code
    cannot bypass ``max_write_bytes`` by calling the injected ``write``.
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

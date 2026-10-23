"""The search pipeline behind ``VFS.search``: one page of results from the stores and the built-in search."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import math
import posixpath
from typing import Any, Awaitable, Callable, Protocol

from vfs._paths import in_trash, parent_key
from vfs.errors import IndexUnavailableError, ReadBudgetExceededError, ReindexRequiredError
from vfs.models import FileMeta, FullTextMatchMode, Permission, SearchResult, SearchType, VersionMeta
from vfs.paging import DEFAULT_PAGE_SIZE
from vfs.protocols.blob import BlobStore
from vfs.protocols.metadata import MetadataStore
from vfs.protocols.search import FindPredicates, NativeTextSearch
from vfs.search._builtin import find_search, glob_search, regex_line_results
from vfs.search._literal import mandatory_literal
from vfs.search._regex import RegexCompileError, compile_line_regex, matching_lines
from vfs.search._types import SearchMetaEntry

#: Content candidates a native REGEX page verifies per store query.  Each candidate carries its
#: whole indexed text, so this bounds the texts held in memory at once.
_REGEX_CANDIDATE_BATCH: int = 64

#: Content reads a brute-force REGEX page may spend on a store without ``NativeTextSearch``.
MAX_CONTENT_READS: int = 10


def _is_line_number(value: Any) -> bool:
    return type(value) is int and value >= 1


#: The check each field of a search cursor key must pass.
_SEARCH_KEY_FIELDS: dict[str, Callable[[Any], bool]] = {
    "path": lambda value: isinstance(value, str),
    "content_hash": lambda value: isinstance(value, str),
    "line": _is_line_number,
    "line_or_none": lambda value: value is None or _is_line_number(value),
    "score": lambda value: type(value) in (int, float) and math.isfinite(value),
}


class _OccurrenceResults(Protocol):
    """Return the ``(key, result)`` pairs of one occurrence: the content's ``version`` at ``path``."""

    def __call__(self, *, path: str, version: VersionMeta) -> list[tuple[tuple[Any, ...], SearchResult]]: ...


def _regex_occurrence(content_hash: str, *, matches: list[tuple[int, str]]) -> _OccurrenceResults:
    """Return the results of a REGEX occurrence: one per matching line of ``content_hash``, keyed by path and line."""

    def results(*, path: str, version: VersionMeta) -> list[tuple[tuple[Any, ...], SearchResult]]:
        return [
            (
                (content_hash, path, number),
                SearchResult(
                    path=path, version_number=version.version_number, line_number=number, match_context=context
                ),
            )
            for number, context in matches
        ]

    return results


def _fulltext_occurrence(content_hash: str, *, score: float) -> _OccurrenceResults:
    """Return the result of a FULLTEXT occurrence: one per path holding ``content_hash``, keyed by score."""

    def results(*, path: str, version: VersionMeta) -> list[tuple[tuple[Any, ...], SearchResult]]:
        return [
            ((score, content_hash, path), SearchResult(path=path, version_number=version.version_number, score=score))
        ]

    return results


def validated_search_start(
    key: list[Any], *, search_type: SearchType, native: bool, scope: str, parent_dir: str | None
) -> tuple[Any, ...]:
    """Return a decoded search cursor key as the page's start position.

    The key shape follows the search type: ``(path,)`` for GLOB and FIND, ``(content_hash,
    path, line)`` for native REGEX, ``(path, line or None)`` for brute-force REGEX, and
    ``(score, content_hash, path)`` for FULLTEXT.  Its path must be one the minting query
    selects: in ``scope``, directly under ``parent_dir`` when set, and outside the trash
    unless ``scope`` is in it.  A page fetches the cursor's path on its own to resume
    inside it, so this check keeps a forged key inside the caller's query.

    Raises:
        ValueError: the key has another shape, or its path is outside the minting query.
    """
    if search_type == SearchType.FULLTEXT:
        shape: tuple[str, ...] = ("score", "content_hash", "path")
    elif search_type == SearchType.REGEX:
        shape = ("content_hash", "path", "line") if native else ("path", "line_or_none")
    else:
        shape = ("path",)
    if len(key) != len(shape) or not all(_SEARCH_KEY_FIELDS[name](value) for name, value in zip(shape, key)):
        raise ValueError("invalid cursor")
    path = key[shape.index("path")]
    if (
        not path.startswith(scope)
        or (parent_dir is not None and posixpath.dirname(path) != parent_key(parent_dir))
        or (in_trash(path) and not in_trash(scope))
    ):
        raise ValueError("invalid cursor")
    return tuple(key)


@dataclass(kw_only=True)
class SearchRun:
    """State of one search page: its arguments, the cursor position, and the results collected.

    ``collected`` holds ``(key, result)`` pairs in result order; the page stops once it
    holds ``limit + 1``, the look-ahead that decides whether more results follow.
    ``stop_key`` is set when a brute-force page ends on a file boundary: its read budget
    ran out, or its look-ahead result lies in a later file than its last result.  The next
    page then resumes after that file instead of reading it again.
    """

    namespace_id: str
    query: str
    scope: str
    search_type: SearchType
    find_predicates: FindPredicates | None
    match_mode: FullTextMatchMode
    parent_dir: str | None
    read_rules: list[Permission]
    limit: int
    start: tuple[Any, ...] | None
    collected: list[tuple[tuple[Any, ...], SearchResult]] = field(default_factory=list)
    stop_key: tuple[Any, ...] | None = None
    provider_key: str | None = None
    accepted_params_hashes: set[str] = field(default_factory=set)

    @property
    def full(self) -> bool:
        """Whether the page holds its results plus the look-ahead result."""
        return len(self.collected) > self.limit

    def _position(self, key: tuple[Any, ...]) -> tuple[Any, ...]:
        """Return ``key`` as a value that sorts in result order (FULLTEXT ranks descending)."""
        if self.search_type == SearchType.FULLTEXT:
            return (-key[0], *key[1:])
        return key

    def decided_non_match(self, version: VersionMeta) -> bool:
        """Whether ``version``'s native index artifact confirms it cannot match a text query.

        An identity-current ``unsupported`` or ``failed`` artifact (binary or un-indexable
        content) is a decided non-match and is excluded without further work, even when
        another version holding the same content was indexed ``ready``.
        """
        if self.provider_key is None:
            return False
        artifact = version.search_meta.get(self.provider_key)
        if not isinstance(artifact, dict):
            return False
        return (
            artifact.get("status") in ("unsupported", "failed")
            and artifact.get("content_hash") == version.content_hash
            and artifact.get("params_hash") in self.accepted_params_hashes
        )

    def resume_path(self, group: tuple[Any, ...]) -> str | None:
        """Return the cursor's path when the cursor lies in the occurrence group ``group``, else ``None``.

        A native cursor key is its group, ``(content_hash,)`` for REGEX or ``(score, content_hash)``
        for FULLTEXT, followed by the path of the occurrence it stopped in.
        """
        if self.start is None or self.start[: len(group)] != group:
            return None
        return self.start[len(group)]

    def add(self, key: tuple[Any, ...], *, result: SearchResult) -> None:
        """Collect ``result`` unless its key is at or before the cursor position."""
        if self.start is None or self._position(key) > self._position(self.start):
            self.collected.append((key, result))

    def page(self) -> tuple[list[SearchResult], tuple[Any, ...] | None]:
        """Return the page's results and the key the next page starts after, ``None`` on the last page."""
        items = [result for _key, result in self.collected[: self.limit]]
        next_key = self.stop_key if self.stop_key is not None or not self.full else self.collected[self.limit - 1][0]
        return items, next_key


def search_entry(file: FileMeta, *, version: VersionMeta) -> SearchMetaEntry:
    """Return the built-in search's entry for one visible file and its current version."""
    return SearchMetaEntry(
        path=file.path,
        content_hash=version.content_hash,
        size=version.size,
        updated_at=file.updated_at,
        version_number=version.version_number,
        is_deleted=file.is_deleted,
    )


def search_bind(
    *,
    namespace_id: str,
    principal_id: str,
    query: str,
    scope: str,
    search_type: SearchType,
    match_mode: FullTextMatchMode,
    find_predicates: FindPredicates | None,
    recursive: bool,
) -> dict[str, Any]:
    """Return the search arguments a cursor is bound to, as JSON values."""
    predicates = (
        None
        if find_predicates is None
        else {
            name: value.isoformat() if isinstance(value, datetime) else value
            for name, value in asdict(find_predicates).items()
        }
    )
    return {
        "namespace": namespace_id,
        "principal": principal_id,
        "query": query,
        "scope": scope,
        "search_type": search_type.value,
        "match_mode": match_mode.value,
        "find_predicates": predicates,
        "recursive": recursive,
    }


class SearchPipeline:
    """Fill a ``SearchRun`` from the metadata store, the blob store, and the built-in search.

    Cheap to build; a caller builds one per search.
    """

    def __init__(self, meta: MetadataStore, *, blob: BlobStore) -> None:
        self._meta = meta
        self._blob = blob

    async def dispatch(self, nts: NativeTextSearch | None, *, run: SearchRun) -> None:
        """Fill ``run`` through the path its search type and the store's capability select."""
        if nts is not None:
            run.provider_key = nts.provider_key
            run.accepted_params_hashes = await nts.accepted_params_hashes()
            await self._require_fresh_index(nts, run=run)
            if run.search_type == SearchType.REGEX:
                await self._search_native_regex(nts, run=run)
            else:
                await self._search_fulltext(nts, run=run)
        elif run.search_type == SearchType.REGEX:
            await self._search_brute_force_regex(run)
        else:
            await self._search_metadata(run)

    async def _search_files(self, run: SearchRun, *, after: str | None, limit: int) -> tuple[list[Any], bool]:
        """Return a path-ordered batch of the run's visible, live search files after ``after``."""
        return await self._meta.list_search_files(
            namespace_id=run.namespace_id,
            scope=run.scope,
            parent_dir=run.parent_dir,
            read_rules=run.read_rules,
            after=after,
            limit=limit,
        )

    async def _search_file_at(self, run: SearchRun, *, path: str) -> tuple[FileMeta, VersionMeta] | None:
        """Return the visible, live search file at exactly ``path``, or ``None``.

        ``path`` is a cursor path, which ``validated_search_start`` has already confined to the
        run's query.  Scoping the selection to ``path`` itself makes the exact path the
        first row, since a path sorts before every longer path it prefixes.
        """
        rows, _ = await self._meta.list_search_files(
            namespace_id=run.namespace_id,
            scope=path,
            parent_dir=posixpath.dirname(path),
            read_rules=run.read_rules,
            limit=1,
        )
        return rows[0] if rows and rows[0][0].path == path else None

    async def _search_metadata(self, run: SearchRun) -> None:
        """Serve GLOB or FIND from path-ordered batches of visible files; key ``(path,)``."""
        after = run.start[0] if run.start else None
        while not run.full:
            rows, has_more = await self._search_files(run, after=after, limit=max(run.limit + 1, DEFAULT_PAGE_SIZE))
            entries = [search_entry(file, version=version) for file, version in rows]
            if run.search_type == SearchType.GLOB:
                results = glob_search(entries, pattern=run.query, scope=run.scope)
            else:
                results = find_search(entries, query=run.query, find_predicates=run.find_predicates)
            for result in results:
                run.add((result.path,), result=result)
            if not has_more:
                return
            after = rows[-1][0].path

    async def _search_brute_force_regex(self, run: SearchRun) -> None:
        """Serve REGEX by reading visible files in path order within one read budget per page.

        Key ``(path, line)``.  A cursor inside a file re-reads that file and skips the lines
        already returned.  A page that ends on a file boundary records the position
        ``(path, None)`` of the last file it read completely, so the next page starts after
        it: on a budget stop after at least one result, the last file read; when the
        look-ahead result lies in a later file than the page's last result, the file read
        just before the look-ahead's file.

        Raises:
            ReadBudgetExceededError: The budget runs out before the page holds any result.
        """
        try:
            compiled = compile_line_regex(run.query)
        except RegexCompileError:
            return
        budget = MAX_CONTENT_READS
        after: str | None = None
        pending: list[tuple[FileMeta, VersionMeta]] = []
        if run.start is not None:
            start_path, start_line = run.start
            after = start_path
            if start_line is not None:
                resumed = await self._search_file_at(run, path=start_path)
                pending = [resumed] if resumed is not None else []
        last_read: str | None = None
        while not run.full:
            if pending:
                rows, has_more = pending, True
                pending = []
            else:
                # One row past the remaining budget, so a spent budget ends the page in the loop.
                rows, has_more = await self._search_files(run, after=after, limit=budget + 1)
            for file, version in rows:
                if budget == 0:
                    if not run.collected:
                        raise ReadBudgetExceededError(
                            f"Content read budget ({MAX_CONTENT_READS}) exhausted before any "
                            f"match in scope {run.scope!r}; narrow the scope or the pattern."
                        )
                    run.stop_key = (last_read, None)
                    return
                # Read the enumerated version by its immutable hash, so a concurrent write to
                # the path cannot change what this page matches.
                content = await self._blob.get(content_hash=version.content_hash)
                budget -= 1
                previous_read, last_read = last_read, file.path
                text = content.decode("utf-8", errors="replace")
                for result in regex_line_results(search_entry(file, version=version), text=text, compiled=compiled):
                    run.add((result.path, result.line_number), result=result)
                if run.full:
                    if run.collected[run.limit - 1][0][0] != file.path:
                        # Every file before this one is fully read, so the next page starts here.
                        run.stop_key = (previous_read, None)
                    return
            if not has_more:
                return
            after = rows[-1][0].path

    async def _search_native_regex(self, nts: NativeTextSearch, *, run: SearchRun) -> None:
        """Serve REGEX from native candidates verified with RE2; key ``(content_hash, path, line)``.

        Candidates start inclusively at the cursor's content hash, so a cursor inside a
        content group finishes that content before moving on.
        """
        try:
            compiled = compile_line_regex(run.query)
        except RegexCompileError:
            return
        literal = mandatory_literal(run.query)
        start_at = run.start[0] if run.start else None
        finished: str | None = None
        while not run.full:
            candidates = await self._index_query(
                run,
                query=nts.regex_candidates(
                    namespace_id=run.namespace_id,
                    scope=run.scope,
                    literal=literal,
                    read_rules=run.read_rules,
                    parent_dir=run.parent_dir,
                    start_at=start_at,
                    limit=_REGEX_CANDIDATE_BATCH,
                ),
            )
            for content_hash, text in candidates:
                if content_hash == finished:
                    continue
                finished = content_hash
                matches = matching_lines(text, compiled=compiled)
                if not matches:
                    continue
                line_results = _regex_occurrence(content_hash, matches=matches)
                resume_path = run.resume_path((content_hash,))
                if resume_path is not None:
                    await self._reopen_occurrence(
                        run, content_hash=content_hash, results_for=line_results, path=resume_path
                    )
                await self._emit_occurrences(
                    nts, run=run, content_hash=content_hash, results_for=line_results, resume_path=resume_path
                )
                if run.full:
                    return
            if len(candidates) < _REGEX_CANDIDATE_BATCH:
                return
            start_at = candidates[-1][0]

    async def _search_fulltext(self, nts: NativeTextSearch, *, run: SearchRun) -> None:
        """Serve FULLTEXT from store-ranked candidates; key ``(score, content_hash, path)``.

        Candidates start inclusively at the cursor's ``(score, content_hash)``, so a cursor
        inside a content group finishes that content's occurrences before moving on.
        """
        start_at = (run.start[0], run.start[1]) if run.start else None
        finished: tuple[float, str] | None = None
        while not run.full:
            candidates = await self._index_query(
                run,
                query=nts.fulltext_candidates(
                    namespace_id=run.namespace_id,
                    scope=run.scope,
                    query=run.query,
                    match_mode=run.match_mode,
                    read_rules=run.read_rules,
                    parent_dir=run.parent_dir,
                    start_at=start_at,
                    limit=run.limit + 1,
                ),
            )
            for content_hash, score in candidates:
                if (score, content_hash) == finished:
                    continue
                finished = (score, content_hash)

                await self._emit_occurrences(
                    nts,
                    run=run,
                    content_hash=content_hash,
                    results_for=_fulltext_occurrence(content_hash, score=score),
                    resume_path=run.resume_path((score, content_hash)),
                )
                if run.full:
                    return
            if len(candidates) < run.limit + 1:
                return
            start_at = (candidates[-1][1], candidates[-1][0])

    async def _index_query(self, run: SearchRun, *, query: Awaitable[Any]) -> Any:
        """Await a native candidate query and return its candidates.

        Raises:
            ReindexRequiredError: the query raised it; it is not wrapped.
            ValueError: the query raised it; it is not wrapped.
            IndexUnavailableError: the query failed with any other exception.
        """
        try:
            return await query
        except (ReindexRequiredError, ValueError):
            raise
        except Exception as exc:
            raise IndexUnavailableError(
                f"The native search index is unavailable. "
                f"Run vfs.reindex({run.namespace_id!r}) after resolving the store issue. "
                f"Cause: {exc}"
            ) from exc

    async def _emit_occurrences(
        self,
        nts: NativeTextSearch,
        *,
        run: SearchRun,
        content_hash: str,
        results_for: _OccurrenceResults,
        resume_path: str | None = None,
    ) -> None:
        """Add the results of the visible occurrences of ``content_hash`` in path order.

        ``results_for`` returns the ``(key, result)`` pairs of one occurrence.
        When the cursor points into this content at ``resume_path``, the walk continues
        after that path, so earlier occurrences are not read again.
        """
        after = (content_hash, resume_path) if resume_path is not None else None
        while not run.full:
            rows, has_more = await nts.visible_occurrences(
                namespace_id=run.namespace_id,
                scope=run.scope,
                content_hashes=[content_hash],
                parent_dir=run.parent_dir,
                read_rules=run.read_rules,
                after=after,
                limit=run.limit + 1,
            )
            for file, version in rows:
                if run.decided_non_match(version):
                    continue
                for key, result in results_for(path=file.path, version=version):
                    run.add(key, result=result)
                if run.full:
                    return
            if not has_more:
                return
            after = (content_hash, rows[-1][0].path)

    async def _reopen_occurrence(
        self,
        run: SearchRun,
        *,
        content_hash: str,
        results_for: _OccurrenceResults,
        path: str,
    ) -> None:
        """Add the results of the occurrence at ``path`` that follow the cursor.

        ``_emit_occurrences`` resumes after ``path``, so this call finishes the cursor's own
        occurrence, which can yield several results.  It adds nothing when ``path`` no longer
        holds ``content_hash`` or its version is a decided non-match.
        """
        resumed = await self._search_file_at(run, path=path)
        if resumed is not None and resumed[1].content_hash == content_hash and not run.decided_non_match(resumed[1]):
            for key, result in results_for(path=path, version=resumed[1]):
                run.add(key, result=result)

    async def _require_fresh_index(self, nts: NativeTextSearch, *, run: SearchRun) -> None:
        """Check that every file this page covers has an identity-current index artifact.

        A fresh native index is authoritative; a stale one is repaired by ``vfs.reindex()``
        over the search scope, never verified or approximated at query time.  The check is
        one aggregate query over the visible scope (only its direct files when the search
        is not recursive) and runs on every page, so a straggler that appears between
        pages fails the next one.

        Raises:
            ReindexRequiredError: One or more files in scope lack a fresh artifact.
        """
        straggler_count = await nts.count_search_stragglers(
            namespace_id=run.namespace_id,
            scope=run.scope,
            read_rules=run.read_rules,
            accepted_params_hashes=run.accepted_params_hashes,
            parent_dir=run.parent_dir,
        )
        if straggler_count:
            raise ReindexRequiredError(
                f"{straggler_count} file(s) in scope {run.scope!r} lack a fresh index "
                f"artifact. Run vfs.reindex({run.namespace_id!r}, scope={run.scope!r}) to "
                f"rebuild the index for that subtree."
            )

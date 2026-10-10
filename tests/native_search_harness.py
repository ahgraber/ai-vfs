"""Serve a ``SearchRequest`` through a store's native candidate queries, as the VFS does.

Store-level native-search tests describe files as ``SearchRequest.search_metas`` entries.
:func:`native_search` makes each entry a real file whose current version holds its content,
then returns the results the VFS would: candidates from ``regex_candidates`` (verified line
by line with RE2) or ``fulltext_candidates``, expanded to the entries that hold each content.
"""

from __future__ import annotations

from typing import Any

from tests.store_builders import create_file, make_version

from vfs.models import SearchResult, SearchType
from vfs.search._literal import mandatory_literal
from vfs.search._regex import RegexCompileError, compile_line_regex
from vfs.search._types import SearchRequest, SearchResponse

NAMESPACE = "ns1"

#: Larger than any candidate set these tests build, so one call returns every candidate.
_ALL = 100_000


async def ensure_files(store: Any, request: SearchRequest) -> None:
    """Create a file for each entry whose path no file owns yet, current version = the entry's content."""
    for entry in request.search_metas:
        if await store.get_file(NAMESPACE, entry.path) is not None:
            continue
        file_meta = await create_file(store, NAMESPACE, entry.path)
        await store.put_version(
            make_version(NAMESPACE, file_meta.id, 1, entry.content_hash, size=entry.size, created_by="test")
        )


async def native_search(target: Any, request: SearchRequest, *, create_files: bool = True) -> SearchResponse:
    """Return the results of ``request`` over a store's native capability.

    ``target`` is a metadata store or its ``NativeTextSearch`` capability.
    """
    store = target._store if hasattr(target, "index_text") else target
    if create_files:
        await ensure_files(store, request)
    nts = store.native_text_search()
    paths_by_hash: dict[str, list[Any]] = {}
    for entry in request.search_metas:
        paths_by_hash.setdefault(entry.content_hash, []).append(entry)
    results: list[SearchResult] = []
    if request.search_type == SearchType.FULLTEXT:
        candidates = await nts.fulltext_candidates(
            NAMESPACE, scope=request.scope, query=request.query, mode=request.match_mode, limit=_ALL
        )
        for content_hash, score in candidates:
            for entry in paths_by_hash.get(content_hash, []):
                results.append(SearchResult(path=entry.path, version_number=entry.version_number, score=score))
        return SearchResponse(results=results)
    try:
        compiled = compile_line_regex(request.query)
    except RegexCompileError:
        return SearchResponse()
    candidates = await nts.regex_candidates(
        NAMESPACE, scope=request.scope, literal=mandatory_literal(request.query), batch=_ALL
    )
    for content_hash, text in candidates:
        for entry in paths_by_hash.get(content_hash, []):
            for number, line in enumerate(text.splitlines(), start=1):
                if compiled.search(line):
                    results.append(
                        SearchResult(
                            path=entry.path,
                            version_number=entry.version_number,
                            line_number=number,
                            match_context=line.strip(),
                        )
                    )
    return SearchResponse(results=results)

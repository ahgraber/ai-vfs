"""Serve a ``SearchRequest`` through a store's native candidate queries, as the VFS does.

Store-level native-search tests describe files as ``SearchRequest.search_metas`` entries.
:func:`native_search` makes each entry a real file whose current version holds its content,
then returns the results the VFS would: candidates from ``regex_candidates`` (verified line
by line with RE2) or ``fulltext_candidates``, expanded to the entries that hold each content.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ulid import ULID

from vfs.models import FileMeta, SearchResult, SearchType, VersionMeta
from vfs.protocols.search import SearchRequest, SearchResponse
from vfs.search._literal import mandatory_literal
from vfs.search._regex import RegexCompileError, compile_line_regex

NAMESPACE = "ns1"

#: Larger than any candidate set these tests build, so one call returns every candidate.
_ALL = 100_000


async def ensure_files(store: Any, request: SearchRequest) -> None:
    """Create a file for each entry whose path no file owns yet, current version = the entry's content."""
    for entry in request.search_metas:
        if await store.get_file(NAMESPACE, entry.path) is not None:
            continue
        now = datetime.now(timezone.utc)
        file_meta = FileMeta(
            namespace_id=NAMESPACE,
            path=entry.path,
            current_version_id="",
            current_version_number=0,
            created_at=now,
            updated_at=now,
        )
        await store.put_file(file_meta)
        await store.put_version(
            VersionMeta(
                id=str(ULID()),
                file_id=file_meta.id,
                namespace_id=NAMESPACE,
                version_number=1,
                content_hash=entry.content_hash,
                size=entry.size,
                created_at=now,
                created_by="test",
            )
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
            NAMESPACE, request.scope, request.query, request.match_mode, limit=_ALL
        )
        for content_hash, score in candidates:
            for entry in paths_by_hash.get(content_hash, []):
                results.append(SearchResult(path=entry.path, version_number=entry.version_number, score=score))
        return SearchResponse(results=results)
    try:
        compiled = compile_line_regex(request.query)
    except RegexCompileError:
        return SearchResponse()
    candidates = await nts.regex_candidates(NAMESPACE, request.scope, mandatory_literal(request.query), batch=_ALL)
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

"""Serve a search through a store's native candidate queries, as the VFS does.

Store-level native-search tests describe files as :class:`SearchMetaEntry` entries.
:func:`native_search` makes each entry a real file whose current version holds its content,
then returns the results the VFS would: candidates from ``regex_candidates`` (verified line
by line with RE2) or ``fulltext_candidates``, expanded to the entries that hold each content.
"""

from __future__ import annotations

from typing import Any

from tests.store_builders import create_file, make_version

from vfs.models import FullTextMatchMode, SearchResult, SearchType
from vfs.search._literal import mandatory_literal
from vfs.search._regex import RegexCompileError, compile_line_regex
from vfs.search._types import SearchMetaEntry

NAMESPACE = "ns1"

#: Larger than any candidate set these tests build, so one call returns every candidate.
_ALL = 100_000


async def ensure_files(store: Any, *, entries: list[SearchMetaEntry]) -> None:
    """Create a file for each entry whose path no file owns yet, current version = the entry's content."""
    for entry in entries:
        if await store.get_file(namespace_id=NAMESPACE, path=entry.path) is not None:
            continue
        file_meta = await create_file(store, ns=NAMESPACE, path=entry.path)
        await store.put_version(
            version=make_version(
                NAMESPACE,
                file_id=file_meta.id,
                num=1,
                content_hash=entry.content_hash,
                size=entry.size,
                created_by="test",
            )
        )


async def native_search(
    target: Any,
    *,
    query: str,
    search_type: SearchType,
    entries: list[SearchMetaEntry],
    match_mode: FullTextMatchMode = FullTextMatchMode.ALL,
    create_files: bool = True,
) -> list[SearchResult]:
    """Return the results of a REGEX or FULLTEXT search of ``query`` over ``entries`` in scope ``/``.

    ``target`` is a metadata store or its ``NativeTextSearch`` capability; ``match_mode`` applies
    to FULLTEXT only.
    """
    store = target._store if hasattr(target, "index_text") else target
    if create_files:
        await ensure_files(store, entries=entries)
    nts = store.native_text_search()
    paths_by_hash: dict[str, list[SearchMetaEntry]] = {}
    for entry in entries:
        paths_by_hash.setdefault(entry.content_hash, []).append(entry)
    results: list[SearchResult] = []
    if search_type == SearchType.FULLTEXT:
        candidates = await nts.fulltext_candidates(
            namespace_id=NAMESPACE, scope="/", query=query, match_mode=match_mode, limit=_ALL
        )
        for content_hash, score in candidates:
            for entry in paths_by_hash.get(content_hash, []):
                results.append(SearchResult(path=entry.path, version_number=entry.version_number, score=score))
        return results
    try:
        compiled = compile_line_regex(query)
    except RegexCompileError:
        return []
    candidates = await nts.regex_candidates(
        namespace_id=NAMESPACE, scope="/", literal=mandatory_literal(query), limit=_ALL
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
    return results

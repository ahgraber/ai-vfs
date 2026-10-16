"""The VFS's built-in search: glob, find, and regex-line matching over files the pipeline enumerated.

Every entry passed in comes from the store's scoped, permission-filtered enumeration, so
these functions match without re-checking scope or access.
"""

from __future__ import annotations

import fnmatch
import functools
from pathlib import PurePosixPath

from vfs.models import FileStat, SearchResult
from vfs.protocols.search import FindPredicates
from vfs.search._regex import CompiledLineRegex, matching_lines
from vfs.search._types import SearchMetaEntry


def _glob_matches(segments: list[str], *, pattern: list[str]) -> bool:
    """Return whether path ``segments`` match glob ``pattern`` segments, the whole path.

    ``*``, ``?``, and ``[...]`` match within one segment; ``**`` matches zero or more
    whole segments.  Each (segment, pattern) position is decided once, so a pattern with
    many ``**`` costs time proportional to the two lengths' product, not exponential.
    """

    @functools.cache
    def match(index: int, *, position: int) -> bool:
        if position == len(pattern):
            return index == len(segments)
        if pattern[position] == "**":
            return match(index, position=position + 1) or (
                index < len(segments) and match(index + 1, position=position)
            )
        return (
            index < len(segments)
            and fnmatch.fnmatchcase(segments[index], pattern[position])
            and match(index + 1, position=position + 1)
        )

    return match(0, position=0)


def find_entry_matches(
    entry: SearchMetaEntry | FileStat, *, query: str, find_predicates: FindPredicates | None
) -> bool:
    """Return whether ``entry`` meets a FIND search: its name matches the ``query`` glob and every predicate."""
    name = PurePosixPath(entry.path).name
    if not fnmatch.fnmatch(name, query):
        return False
    if find_predicates is None:
        return True
    checks = (
        find_predicates.name is None or fnmatch.fnmatch(name, find_predicates.name),
        find_predicates.size_min is None or entry.size >= find_predicates.size_min,
        find_predicates.size_max is None or entry.size <= find_predicates.size_max,
        find_predicates.mtime_after is None or entry.updated_at > find_predicates.mtime_after,
        find_predicates.mtime_before is None or entry.updated_at < find_predicates.mtime_before,
        find_predicates.type != "file" or not entry.is_deleted,
        find_predicates.type != "tombstone" or entry.is_deleted,
    )
    return all(checks)


def glob_search(entries: list[SearchMetaEntry], *, pattern: str, scope: str) -> list[SearchResult]:
    """Return the entries whose path relative to ``scope`` matches the glob ``pattern``."""
    pattern_segments = pattern.split("/")
    return [
        SearchResult(path=entry.path, version_number=entry.version_number)
        for entry in entries
        if _glob_matches(entry.path[len(scope) :].split("/"), pattern=pattern_segments)
    ]


def find_search(
    entries: list[SearchMetaEntry], *, query: str, find_predicates: FindPredicates | None
) -> list[SearchResult]:
    """Return the entries whose name matches the ``query`` glob and every one of ``find_predicates``.

    The predicates (name, size range, modification-time bounds, live/tombstone type) combine
    conjunctively with each other and with the ``query`` name match.
    """
    return [
        SearchResult(path=entry.path, version_number=entry.version_number)
        for entry in entries
        if find_entry_matches(entry, query=query, find_predicates=find_predicates)
    ]


def regex_line_results(entry: SearchMetaEntry, *, text: str, compiled: CompiledLineRegex) -> list[SearchResult]:
    """Return one result per line of ``entry``'s ``text`` that ``compiled`` matches, in line order."""
    return [
        SearchResult(
            path=entry.path,
            version_number=entry.version_number,
            line_number=line_number,
            match_context=context,
        )
        for line_number, context in matching_lines(text, compiled=compiled)
    ]

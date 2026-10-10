"""Request and response types of the VFS's built-in search."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from vfs.models import FullTextMatchMode, SearchResult, SearchType
from vfs.protocols.search import FindPredicates

if TYPE_CHECKING:
    from vfs.search.reader import ContentReader


@dataclass(frozen=True)
class SearchMetaEntry:
    """Snapshot of one visible file version for a single search request.

    Carries the information the built-in search and the guarded reader need:
    ``content_hash`` for blob retrieval by immutable hash; ``size`` and
    ``updated_at`` for predicate evaluation.
    """

    version_id: str
    path: str
    content_hash: str
    size: int
    updated_at: datetime
    version_number: int
    is_deleted: bool = False


@dataclass(frozen=True)
class SearchLimits:
    """Operational limits for a single search request."""

    max_content_reads: int = 10


@dataclass
class SearchRequest:
    """Bundled inputs for one :class:`~vfs.search._builtin.BuiltinSearch` call.

    ``search_metas`` holds the current-version entries of one batch of visible files in
    scope, in path order; the pipeline never passes the whole scope in one call.
    ``read_content`` is the :class:`~vfs.search.reader.ContentReader` for those entries: it
    resolves each path to its enumerated ``content_hash`` and enforces the read budget.
    """

    query: str
    scope: str
    search_type: SearchType
    search_metas: list[SearchMetaEntry]
    read_content: ContentReader  # type: ignore[type-arg]
    find_predicates: FindPredicates | None = None
    # The built-in search serves no FULLTEXT and ignores it; the native search test harness reads it.
    match_mode: FullTextMatchMode = FullTextMatchMode.ALL


@dataclass
class SearchResponse:
    """Result of one :class:`~vfs.search._builtin.BuiltinSearch` call."""

    results: list[SearchResult] = field(default_factory=list)

"""SearchProvider protocol and supporting request/response types."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from vfs.models import (
    FileMeta,
    FullTextMatchMode,
    Permission,
    SearchArtifact,
    SearchResult,
    SearchType,
    VersionMeta,
)

if TYPE_CHECKING:
    from vfs.search.reader import ContentReader


@dataclass(frozen=True)
class FindPredicates:
    """Typed predicates for FIND searches; all fields optional, combined conjunctively.

    ``type`` accepts ``"file"`` (live, non-tombstone), ``"tombstone"``, or ``None``
    (any).  Conjunctive matching logic is applied by the search provider.
    """

    name: str | None = None
    size_min: int | None = None
    size_max: int | None = None
    mtime_after: datetime | None = None
    mtime_before: datetime | None = None
    type: str | None = None


@dataclass(frozen=True)
class SearchMetaEntry:
    """Snapshot of one visible file version for a single search request.

    Carries the information the search provider and the guarded reader need:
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
    """Bundled inputs for a :class:`SearchProvider` search call.

    ``search_metas`` holds the current-version entries of one batch of visible files in
    scope, in path order; the VFS never hands a provider the whole scope in one call.
    ``read_content`` is the :class:`~vfs.search.reader.ContentReader` for those entries: it
    resolves each path to its enumerated ``content_hash`` and enforces the read budget.
    """

    query: str
    scope: str
    search_type: SearchType
    search_metas: list[SearchMetaEntry]
    read_content: ContentReader  # type: ignore[type-arg]
    limits: SearchLimits = field(default_factory=SearchLimits)
    find_predicates: FindPredicates | None = None
    # Applies only to FULLTEXT searches; ignored for GLOB, FIND, and REGEX.
    match_mode: FullTextMatchMode = FullTextMatchMode.ALL


@dataclass
class SearchResponse:
    """Result of a :class:`SearchProvider` search call."""

    results: list[SearchResult] = field(default_factory=list)


@runtime_checkable
class NativeTextSearch(Protocol):
    """Optional metadata-store capability for accelerated text indexing and search.

    Stores that expose this capability return it from their ``native_text_search()``
    accessor; stores without it return ``None``.  The VFS dispatches regex/fulltext
    searches through this capability when present.

    Identity contract
    -----------------
    Searchable text is keyed by ``(provider_key, params_hash, content_hash)`` — mirroring
    how blobs key bytes by ``content_hash``:

    - ``content_hash``                                → bytes  (blob: document content)
    - ``(provider_key, params_hash, content_hash)``   → decoded text + status  (search: document text)
    - ``version_id``                                   → path, version_number, content_hash  (occurrence)

    A file *version* is an *occurrence* of content at a path; the searchable text is a
    property of the content, not the version.  ``params_hash`` in the key lets a
    tokenizer/extractor change produce a new record without clobbering the old, and lets a
    profile be retired by sweeping its ``params_hash``.

    Content→occurrence expansion
    ----------------------------
    ``regex_candidates`` and ``fulltext_candidates`` return matching *content*, a bounded
    batch at a time; the VFS expands each content to the visible current versions that hold
    it (:meth:`visible_occurrences`), one result per occurrence.  Result identity
    always comes from the visible version (path, version number); the text record's stored
    fields are never used as result identity.

    Confidentiality
    ---------------
    A store with this capability keeps decoded file content (raw text) in the metadata
    database, making that database content-bearing at the same sensitivity tier as the
    blob store.  Protect it accordingly: encryption at rest, least-privilege database
    roles, restricted backup, replica, and analytics access.  Text records are
    content-addressed, so one record is shared across namespaces at rest; namespace
    isolation is enforced at the query boundary only.  GC deletes a text record when its
    content hash has no remaining version references or its ``params_hash`` profile is
    retired.

    Attributes
    ----------
    provider_key : str
        Stable string identifying this capability implementation (e.g. ``"vfs.sqlite_fts5"``).
        Used as the key in the version ``search_meta`` manifest.
    params_hash : str
        Short hex digest covering the tokenizer/extractor configuration.  A change to the
        config produces a new ``params_hash``, allowing the old records to be GC'd via the
        retired-params_hash sweep without clobbering new ones.
    """

    provider_key: str
    params_hash: str

    async def accepted_params_hashes(self) -> set[str]:
        """Return every params hash currently accepted for serving."""
        ...

    async def index_text(
        self,
        version_id: str,
        content_hash: str,
        params_hash: str,
        text: str,
    ) -> "SearchArtifact":
        """Index decoded text for a file version; called inside the version's write transaction.

        Upserts a content-addressed text record keyed by
        ``(provider_key, params_hash, content_hash)`` and returns a ``ready``
        ``external`` ``SearchArtifact`` referencing that record.  Content-level errors
        (undecodable, oversized) produce a ``failed``/``unsupported`` artifact in the same
        transaction (the write still succeeds); infrastructure errors abort the transaction.
        """
        ...

    async def regex_candidates(
        self,
        namespace_id: str,
        scope: str,
        literal: str | None,
        *,
        read_rules: list[Permission] | None = None,
        parent_path: str | None = None,
        start_at: str | None = None,
        batch: int,
    ) -> list[tuple[str, str]]:
        """Return up to ``batch`` ``(content_hash, raw_text)`` REGEX candidates in ``content_hash`` order.

        A candidate is content the trigram representation admits for ``literal`` (every
        content when ``literal`` is ``None``) and that a visible, live, non-tombstone current
        version in ``scope`` holds.  ``start_at`` is inclusive: a caller resumes at the last
        content it did not finish, and drops what it already emitted.  Under several accepted
        profiles a content is returned once, with the serving profile's text when it has one.
        """
        ...

    async def fulltext_candidates(
        self,
        namespace_id: str,
        scope: str,
        query: str,
        mode: FullTextMatchMode,
        *,
        read_rules: list[Permission] | None = None,
        parent_path: str | None = None,
        start_at: tuple[float, str] | None = None,
        limit: int,
    ) -> list[tuple[str, float]]:
        """Return up to ``limit`` ``(content_hash, score)`` FULLTEXT candidates, best first.

        Candidates are ranked in the store and ordered by ``(score DESC, content_hash)``;
        ``start_at`` is an inclusive ``(score, content_hash)`` position in that order.  Scope,
        visibility, and profile rules match :meth:`regex_candidates`.  Ranking may examine
        every matching content on each call.
        """
        ...

    async def visible_occurrences(
        self,
        namespace_id: str,
        scope: str,
        content_hashes: list[str],
        *,
        parent_path: str | None = None,
        read_rules: list[Permission] | None = None,
        after: tuple[str, str] | None = None,
        limit: int,
    ) -> tuple[list[tuple[FileMeta, VersionMeta]], bool]:
        """Return the live files in ``scope`` whose current version has one of ``content_hashes``, and whether more follow.

        Ordered by ``(content_hash, path)``; the key is that pair.  ``after`` is the key of
        the last item of the previous page.  Scope, ``parent_path``, and trash rules match
        ``MetadataStore.list_search_files``, and ``read_rules`` prune inside the query, so
        ``limit`` counts visible entries.
        """
        ...

    async def count_search_stragglers(
        self,
        namespace_id: str,
        scope: str,
        *,
        read_rules: list[Permission],
        accepted_params_hashes: set[str],
        parent_path: str | None = None,
    ) -> int:
        """Count visible live files in ``scope`` whose current artifact under this capability is not fresh.

        A file counts when its current version lacks an identity-current artifact under an
        accepted profile.  The scope and visibility match search enumeration: tombstones are
        excluded, trash entries are counted only when ``scope`` is in the trash, and a trash
        entry is visible per its former path.  ``parent_path`` restricts the count to direct
        children of that directory.
        """
        ...

    async def delete_text_artifacts(
        self,
        content_hashes: list[str],
        retired_params_hashes: list[str],
    ) -> None:
        """Delete text artifacts for orphaned content hashes or retired params-hash profiles.

        Called by the GC sweep: ``content_hashes`` are hashes with no remaining version
        references; ``retired_params_hashes`` are profiles whose params have changed.
        """
        ...


@runtime_checkable
class SearchProvider(Protocol):
    """Pluggable search backend."""

    async def index(self, path: str, content: bytes, metadata: FileMeta) -> SearchArtifact | None:
        """Index content and metadata for a file version.

        Returns a :class:`~vfs.models.SearchArtifact` when the provider produced an
        index artifact (e.g. native full-text search), or ``None`` when the provider
        performs no indexing (the default provider).
        """
        ...

    async def search(self, request: SearchRequest) -> SearchResponse:
        """Execute a search query and return a :class:`SearchResponse`.

        ``request.search_metas`` is one path-ordered batch of visible files; return results
        for those files only.
        ``request.read_content`` provides content for providers that verify matches against
        file content (brute-force REGEX).
        Metadata-only providers (glob, find) never call ``read_content``.
        """
        ...

    def capabilities(self) -> set[SearchType]:
        """Return the set of search types this provider supports."""
        ...

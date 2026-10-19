"""Search types: the FIND predicates a caller passes, and the optional text-search capability a store offers.

``FindPredicates`` narrows a ``SearchType.FIND`` search in :meth:`VFS.search`.
``NativeTextSearch`` is a capability a metadata store may offer.
A store that does not offer it returns ``None`` from ``native_text_search()``.
A store author reads this page to decide whether to offer the capability and what it must hold.

With the capability, REGEX and FULLTEXT searches run against an index inside the store.
Without it, REGEX reads file content within a read budget and FULLTEXT raises ``SearchTypeUnsupportedError``.
GLOB and FIND never use the capability: they read metadata only.

Start with :class:`NativeTextSearch`.
The VFS calls ``index_text`` when it writes a version and when it reindexes.
It calls the candidate methods to answer a search.
It calls ``delete_text_artifacts`` when garbage collection or a profile change retires text.

See Also:
    MetadataStore: the protocol whose ``native_text_search()`` returns the capability.
    VFS.search: the search a caller runs.
    VFS.reindex: index files written before the capability, or under an older profile.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from vfs._timestamps import require_utc
from vfs.models import FileMeta, FullTextMatchMode, Permission, SearchArtifact, VersionMeta


@dataclass(frozen=True, kw_only=True)
class FindPredicates:
    """Narrow a FIND search by file name, size, modification time, or deleted state.

    Pass an instance as ``find_predicates`` to :meth:`VFS.search` with ``SearchType.FIND``.
    Every field is optional.
    A file must meet the search query, a glob on the file name, and every field that is set.
    An instance with no field set accepts every file.
    A search cursor works only with the same predicates.

    ``name`` is a glob (``fnmatch``) on the file name, the last path component.
    ``size_min`` and ``size_max`` are inclusive bounds on the size in bytes.
    ``mtime_after`` and ``mtime_before`` are exclusive bounds on the time the file was last updated.
    A bound in any timezone is held as the same instant in UTC.
    ``type`` is ``"file"`` for live files, ``"tombstone"`` for deleted files, or ``None`` for either.

    Raises:
        ValueError: ``mtime_after`` or ``mtime_before`` has no timezone.

    Notes:
        ``VFS.search`` lists only live files, so ``type="tombstone"`` returns no results.
        FIND reads metadata only, never file content.

    See Also:
        VFS.search: run a FIND search.
    """

    name: str | None = None
    size_min: int | None = None
    size_max: int | None = None
    mtime_after: datetime | None = None
    mtime_before: datetime | None = None
    type: str | None = None

    def __post_init__(self) -> None:
        for bound in ("mtime_after", "mtime_before"):
            value = getattr(self, bound)
            if value is not None:
                object.__setattr__(self, bound, require_utc(value))


@runtime_checkable
class NativeTextSearch(Protocol):
    """A text index inside a metadata store, which serves REGEX and FULLTEXT searches.

    A store offers the capability by returning an instance from ``native_text_search()``.
    With it, a REGEX search reads candidate text from the index instead of reading blobs, and
    FULLTEXT is available.  Without it, REGEX reads file content within a read budget and
    FULLTEXT is unavailable.

    The index holds decoded text per content, not per version.  A text record is keyed by
    ``(provider_key, params_hash, content_hash)``.  Files with the same content share one
    record.  A candidate method returns contents, and ``visible_occurrences`` expands each
    content to the files that hold it.  The VFS takes a result's path and version number from
    the file, never from the text record.

    A candidate method returns only contents that the current version of a live file holds, in
    namespace ``namespace_id``, under ``scope``, and visible under ``read_rules``.  ``read_rules=None``
    applies no read filtering.  A ``parent_dir`` restricts the scope to the files directly under
    that directory.

    A params profile is one tokenizer and extractor configuration, named by ``params_hash``.
    A store accepts the serving profile and any profile kept for a migration.  When a content has
    text under more than one accepted profile, a candidate method returns it once, with the serving
    profile's text when present.

    Notes:
        The index stores decoded file content in the metadata database, so that database is as
        sensitive as the blob store.  A deployment must protect it with encryption at rest, least-privilege
        roles, and restricted backup, replica, and analytics access.  One record serves every namespace
        that holds the content; the query methods enforce namespace isolation.
        The VFS deletes a record when garbage collection finds its content unreferenced, or when
        its profile is retired.

    See Also:
        MetadataStore: the protocol that offers the capability.
        VFS.search: the search that uses it.
    """

    provider_key: str
    """Stable name of this implementation, such as ``"vfs.sqlite_fts5"``.

    It is the key of this capability's artifact in a version's ``search_meta``.
    """
    params_hash: str
    """Short hex digest of the tokenizer and extractor configuration this instance indexes with.

    A configuration change yields a new digest, so new text does not overwrite old records.
    """

    async def accepted_params_hashes(self) -> set[str]:
        """Return the params hashes the store accepts: the serving profile and any kept for a migration."""
        ...

    async def index_text(
        self,
        *,
        version_id: str,
        content_hash: str,
        params_hash: str,
        text: str,
    ) -> "SearchArtifact":
        """Store ``text`` as the searchable text of ``content_hash`` and return its artifact.

        Upsert the record keyed by ``(provider_key, params_hash, content_hash)``: a second call for the
        same key replaces the text.  The returned ``SearchArtifact`` has status ``ready`` and storage
        ``external``, and the VFS records it in the ``search_meta`` of the version ``version_id``.

        The VFS calls this inside the write's transaction, so the record rolls back with a failed
        write.  It passes only valid UTF-8 text.
        The VFS records content that does not decode as an ``unsupported`` artifact itself and does
        not call this method.  An infrastructure error
        propagates and aborts the write.
        """
        ...

    async def regex_candidates(
        self,
        *,
        namespace_id: str,
        scope: str,
        literal: str | None,
        read_rules: list[Permission] | None = None,
        parent_dir: str | None = None,
        start_at: str | None = None,
        limit: int,
    ) -> list[tuple[str, str]]:
        """Return up to ``limit`` ``(content_hash, text)`` pairs that may hold a REGEX match.

        The pairs are in ``content_hash`` order.
        ``literal`` is a string every match must contain, or ``None`` when the pattern has none.
        The result holds every visible content that contains ``literal``, including a content whose
        match is on a later line of its text.  It may hold other contents that the index cannot rule
        out, because the VFS runs the regular expression on each ``text``.  With ``literal=None`` it
        holds every visible content in scope.

        ``start_at`` is an inclusive lower bound on ``content_hash``.  A caller resumes a walk by
        passing the last ``content_hash`` it received, and ignores that candidate when it has
        already handled it.

        Notes:
            Each call returns the full text of up to ``limit`` contents.
        """
        ...

    async def fulltext_candidates(
        self,
        *,
        namespace_id: str,
        scope: str,
        query: str,
        match_mode: FullTextMatchMode,
        read_rules: list[Permission] | None = None,
        parent_dir: str | None = None,
        start_at: tuple[float, str] | None = None,
        limit: int,
    ) -> list[tuple[str, float]]:
        """Return up to ``limit`` ``(content_hash, score)`` pairs for FULLTEXT matches, best score first.

        Order is by descending ``score``, then ascending ``content_hash``.
        ``query`` is a sequence of whitespace-separated words.  With ``match_mode`` ``ALL`` a content
        must contain every word.  With ``ANY`` it must contain at least one, and the store's relevance
        score ranks the matches.  A query with no word returns an empty list.  Text in ``query`` never
        acts as an operator of the store's query language.  Scope and visibility rules are those of
        :meth:`regex_candidates`.

        ``start_at`` is an inclusive ``(score, content_hash)`` position in the return order.  A caller
        resumes a walk by passing the last pair it received.

        Notes:
            The store ranks every matching content on each call, so the cost follows the number of
            matches, not ``limit``.
        """
        ...

    async def visible_occurrences(
        self,
        *,
        namespace_id: str,
        scope: str,
        content_hashes: list[str],
        parent_dir: str | None = None,
        read_rules: list[Permission] | None = None,
        after: tuple[str, str] | None = None,
        limit: int,
    ) -> tuple[list[tuple[FileMeta, VersionMeta]], bool]:
        """Return the files that hold any of ``content_hashes``, one page at a time, and whether more follow.

        Each item is a ``(FileMeta, VersionMeta)`` pair for a live file in ``scope`` whose current
        version has one of ``content_hashes``.  The second return value is true when a further page
        exists.

        Items are ordered by ``(content_hash, path)``, with paths in byte order.  ``after`` is that
        pair for the last item of the previous page, and the next page starts after it.  The scope,
        ``parent_dir``, and trash rules are those of ``MetadataStore.list_search_files``.
        ``read_rules`` filters inside the query, so ``limit`` counts only visible files.
        """
        ...

    async def count_search_stragglers(
        self,
        *,
        namespace_id: str,
        scope: str,
        read_rules: list[Permission],
        accepted_params_hashes: set[str],
        parent_dir: str | None = None,
    ) -> int:
        """Count the visible live files in ``scope`` that are not indexed under an accepted profile.

        A file counts when the artifact of this capability in its current version's ``search_meta``
        lacks at least one of these:

        - the version's own ``content_hash``;
        - a ``params_hash`` in ``accepted_params_hashes``;
        - a status of ``ready``, ``failed``, or ``unsupported``.

        A file with no artifact counts.  This method does not raise for a stale file; a search that
        gets a count above zero raises ``ReindexRequiredError``.

        The scope and visibility rules are those of the candidate methods.  Files in the trash count
        only when ``scope`` is in the trash.  The store answers with one aggregate query and reads no
        file content.
        """
        ...

    async def delete_text_artifacts(
        self,
        *,
        content_hashes: list[str],
        retired_params_hashes: list[str],
    ) -> None:
        """Delete the text records of ``content_hashes`` under every profile, and of the ``retired_params_hashes``.

        Either list may be empty.  The VFS passes ``content_hashes`` that no version references.
        Deleting a record that does not exist is not an error.
        """
        ...

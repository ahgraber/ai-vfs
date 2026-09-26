"""SQLite-backed metadata store, expressed on the shared SQLAlchemy Core schema."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
from typing import TYPE_CHECKING, Any, Callable

import sqlalchemy as sa
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool
from ulid import ULID

from vfs.models import FullTextMatchMode, Permission, SearchArtifact, SearchResult, SearchType
from vfs.protocols.search import SearchResponse
from vfs.search._literal import MIN_LITERAL_LENGTH, mandatory_literal
from vfs.search._regex import RegexCompileError, compile_line_regex
from vfs.stores.schema import search_text_artifacts
from vfs.stores.sql_metadata import BaseSqlMetadataStore

if TYPE_CHECKING:
    from vfs.protocols.search import SearchRequest

_log = logging.getLogger(__name__)

#: Content hashes per statement when a regex scans the visible scope without a literal
#: prune; keeps each statement under SQLite's bound-parameter limit.
_CANDIDATE_CHUNK_SIZE = 500

# ---------------------------------------------------------------------------
# SQLite FTS5 NativeTextSearch constants
# ---------------------------------------------------------------------------

#: Stable provider key stored in ``search_meta`` manifests and ``search_text_artifacts``.
_FTS5_PROVIDER_KEY: str = "vfs.sqlite_fts5"

#: Short hex digest of the tokenizer/index configuration — bump when config changes.
_FTS5_PARAMS_HASH: str = hashlib.sha256(b"sqlite:fts5:tokenize=trigram:v1").hexdigest()[:16]


def _fts_table(name: str) -> sa.TableClause:
    """Return a Core handle on an FTS5 table; ``rank`` is FTS5's hidden BM25 column."""
    return sa.table(
        name,
        sa.column("provider_key"),
        sa.column("params_hash"),
        sa.column("content_hash"),
        sa.column("raw_text"),
        sa.column("rank", sa.Float),
    )


#: Trigram FTS5 table (REGEX) and word FTS5 table (FULLTEXT), both derived from ``raw_text``.
_SEARCH_FTS = _fts_table("search_fts")
_SEARCH_FTS_WORDS = _fts_table("search_fts_words")


def _serving_first(source: Any, serving: str) -> sa.ColumnElement:
    """Rank a content's rows so the serving profile's row, when present, is ``profile_rank`` 1."""
    return (
        sa.func.row_number()
        .over(partition_by=source.c.content_hash, order_by=sa.case((source.c.params_hash == serving, 0), else_=1))
        .label("profile_rank")
    )


class _SQLiteNativeTextSearch:
    """NativeTextSearch capability backed by two SQLite FTS5 indexes.

    REGEX prunes candidates via the ``trigram`` table (``search_fts``); FULLTEXT matches
    whole-word tokens via the ``unicode61`` table (``search_fts_words``).  Both derive from
    the same content-addressed ``raw_text``.

    CONFIDENTIALITY: ``search_text_artifacts`` stores decoded file content (raw text),
    making the metadata database content-bearing at the same sensitivity tier as the blob
    store.  Protect accordingly: encryption at rest, least-privilege DB roles, restricted
    backups/replicas/analytics access.  Text artifacts are content-addressed (shared across
    namespaces at rest); namespace isolation is enforced at the query boundary only.
    GC deletes text artifacts when their content hash is orphaned (no remaining version
    references) or when a params_hash profile is retired.

    All methods re-use the store's ``_operation()`` context so they compose correctly
    inside a ``transaction()`` block (the task-bound connection makes ``_operation()``
    a no-op when a transaction is already held, avoiding re-lock / re-commit).
    """

    provider_key: str = _FTS5_PROVIDER_KEY
    params_hash: str = _FTS5_PARAMS_HASH

    def __init__(self, store: "SQLiteMetadataStore") -> None:
        self._store = store

    async def accepted_params_hashes(self) -> set[str]:
        """Return serving and transition profiles from durable metadata."""
        profile = await self._store.get_index_profile(self.provider_key)
        if profile is None:
            return {self.params_hash}
        serving, accepted = profile
        return {serving, *accepted}

    # --- NativeTextSearch protocol ---

    async def index_text(
        self,
        version_id: str,
        content_hash: str,
        params_hash: str,
        text: str,
    ) -> SearchArtifact:
        """Upsert a content-addressed text record inside the caller's version transaction.

        Called from within ``VFS.write``'s ``transaction()`` block so that a rollback of
        the version write also rolls back the text artifact.  The upsert is idempotent:
        re-indexing the same ``(provider_key, params_hash, content_hash)`` with identical
        text is a no-op at the DB level.

        Returns a ``ready`` ``external`` ``SearchArtifact`` referencing the text record.
        Infrastructure failures propagate as exceptions and abort the enclosing transaction.
        """
        now = datetime.now(timezone.utc).isoformat()
        async with self._store._operation():
            # Upsert into the canonical text store (raw_text is the verification substrate).
            await self._store._db.exec_driver_sql(
                """
                INSERT INTO search_text_artifacts
                    (provider_key, params_hash, content_hash, raw_text, status, created_at)
                VALUES (?, ?, ?, ?, 'ready', ?)
                ON CONFLICT(provider_key, params_hash, content_hash)
                DO UPDATE SET raw_text = excluded.raw_text,
                              status   = excluded.status,
                              created_at = excluded.created_at
                """,
                (self.provider_key, params_hash, content_hash, text, now),
            )
            # Sync both derived indexes (trigram → REGEX, word → FULLTEXT): delete any
            # stale entry then insert fresh, keeping each consistent with raw_text.
            for table in ("search_fts", "search_fts_words"):
                await self._store._db.exec_driver_sql(
                    f"DELETE FROM {table} WHERE provider_key=? AND params_hash=? AND content_hash=?",  # noqa: S608 — table name is a module literal, not user input
                    (self.provider_key, params_hash, content_hash),
                )
                await self._store._db.exec_driver_sql(
                    f"INSERT INTO {table}(provider_key, params_hash, content_hash, raw_text) VALUES(?,?,?,?)",  # noqa: S608 — table name is a module literal, not user input
                    (self.provider_key, params_hash, content_hash, text),
                )

        artifact_ref = f"{self.provider_key}:{params_hash}:{content_hash}"
        return SearchArtifact(
            status="ready",
            schema_version=1,
            provider_key=self.provider_key,
            provider_version="2",
            params_hash=params_hash,
            content_hash=content_hash,
            created_at=datetime.now(timezone.utc),
            storage="external",
            artifact_ref=artifact_ref,
        )

    async def search_text(
        self,
        request: "SearchRequest",
        visible_version_ids: list[str],
    ) -> SearchResponse:
        """Match content against stored raw text and expand to visible occurrences.

        No blob reads are issued for fresh (ready) records — all verification is
        performed against the text stored in ``search_text_artifacts`` (for regex) or the
        ``unicode61`` word FTS5 index (for fulltext).

        Regex path:
          - If the pattern contains a literal sequence of ≥ 3 chars, the FTS5 trigram
            index is used to prune candidates.  Trigram-unfriendly patterns (e.g.
            ``[0-9]+``) skip the FTS5 prune and scan ``search_text_artifacts`` directly.
          - Pruned candidates are verified in-process with linear-time (RE2) matching.

        Fulltext path:
          - FTS5 BM25 ranking via the ``rank`` auxiliary column (lower = more relevant).
          - Results ordered by relevance; score = ``abs(rank)`` (≥ 0, higher = better).
        """
        # Build content_hash → [SearchMetaEntry] map from the visible entries.
        from vfs.protocols.search import SearchMetaEntry  # avoid circular at module level

        ch_to_entries: dict[str, list[SearchMetaEntry]] = {}
        for e in request.search_metas:
            ch_to_entries.setdefault(e.content_hash, []).append(e)

        if not ch_to_entries:
            return SearchResponse()

        if request.search_type == SearchType.FULLTEXT:
            return await self._fulltext_search(request.query, ch_to_entries, request.match_mode)
        else:
            return await self._regex_search(request.query, ch_to_entries)

    async def _regex_search(self, pattern: str, ch_to_entries: dict[str, list[Any]]) -> SearchResponse:
        """In-process regex verification against DB-resident text (zero blob reads).

        For each matched document, per-occurrence SearchResults are emitted — one per
        matching line — with line_number and match_context populated.  Semantics mirror
        DefaultSearchProvider._regex_search exactly (GrepMatchesContent spec contract).
        """
        try:
            compiled = compile_line_regex(pattern)
        except RegexCompileError:
            return SearchResponse()

        literal = mandatory_literal(pattern)
        results: list[SearchResult] = []
        accepted = sorted(await self.accepted_params_hashes())
        params_placeholders = ",".join("?" * len(accepted))
        processed_hashes: set[str] = set()

        async with self._store._operation():
            if literal and '"' not in literal:
                # FTS5 trigram prune: phrase-query the literal, then verify with RE2.
                fts_query = f'"{literal}"'
                rows = await self._store._execute_fetchall(
                    "SELECT content_hash, raw_text FROM search_fts "  # noqa: S608 — placeholder list is generated internally
                    f"WHERE raw_text MATCH ? AND provider_key=? AND params_hash IN ({params_placeholders})",  # noqa: S608 — placeholders contain only '?' characters
                    (fts_query, self.provider_key, *accepted),
                )
                # Filter to visible hashes, re-verify (FTS5 prune may over-select),
                # then emit one result per matching line with line_number + match_context.
                for row in rows:
                    ch, raw_text = row[0], row[1]
                    if ch not in ch_to_entries or ch in processed_hashes:
                        continue
                    processed_hashes.add(ch)
                    for line_num, line in enumerate(raw_text.splitlines(), start=1):
                        if compiled.search(line):
                            for entry in ch_to_entries[ch]:
                                results.append(
                                    SearchResult(
                                        path=entry.path,
                                        version_number=entry.version_number,
                                        line_number=line_num,
                                        match_context=line.strip(),
                                    )
                                )
            else:
                # No extractable literal (or literal contains '"') — scan the main table.
                # Chunked so a large visible scope stays under SQLite's bound-parameter limit.
                visible_hashes = list(ch_to_entries.keys())
                rows = []
                for start in range(0, len(visible_hashes), _CANDIDATE_CHUNK_SIZE):
                    chunk = visible_hashes[start : start + _CANDIDATE_CHUNK_SIZE]
                    placeholders = ",".join("?" * len(chunk))
                    rows.extend(
                        await self._store._execute_fetchall(
                            f"SELECT content_hash, raw_text FROM search_text_artifacts "  # noqa: S608 — {placeholders} is "?,?,?" only; table/column names are module constants
                            f"WHERE provider_key=? AND params_hash IN ({params_placeholders}) "
                            f"AND content_hash IN ({placeholders})",
                            (self.provider_key, *accepted, *chunk),
                        )
                    )
                for row in rows:
                    ch, raw_text = row[0], row[1]
                    if ch in processed_hashes:
                        continue
                    processed_hashes.add(ch)
                    for line_num, line in enumerate(raw_text.splitlines(), start=1):
                        if compiled.search(line):
                            for entry in ch_to_entries[ch]:
                                results.append(
                                    SearchResult(
                                        path=entry.path,
                                        version_number=entry.version_number,
                                        line_number=line_num,
                                        match_context=line.strip(),
                                    )
                                )

        return SearchResponse(results=results)

    async def _fulltext_search(
        self,
        query: str,
        ch_to_entries: dict[str, list[Any]],
        mode: FullTextMatchMode = FullTextMatchMode.ALL,
    ) -> SearchResponse:
        """FTS5 BM25 ranked fulltext search over the ``unicode61`` word index.

        Queries ``search_fts_words`` (whole-word tokens, no minimum length) rather than the
        trigram table, so per-term presence is exact and a sub-trigram term such as ``s3``
        matches the document that contains it.
        The user query is tokenized on whitespace and each token is quoted as an FTS5
        phrase (double-quoted, with internal double-quotes doubled).  Tokens are treated as
        literal words rather than FTS5 operators, so ``c++`` does not raise a syntax error
        and a token like ``OR`` does not become boolean OR.

        ``mode`` selects how the token phrases are combined:

        - ``ALL`` (default, strict-AND): phrases are space-joined (``"tok1" "tok2"``),
          matching ``plainto_tsquery`` semantics — a document must contain every term.
        - ``ANY`` (ranked-OR): phrases are OR-joined (``"tok1" OR "tok2"``) — a document
          matching at least one term is returned.

        Injection safety is identical across modes: each token is double-quoted with the
        same internal ``"`` → ``""`` escaping, so user input is always a literal phrase.
        The only difference is the join string — a bare ASCII ``" "`` (ALL) or ``" OR "``
        (ANY) inserted by this method, never derived from user input.  BM25 ranking
        (``ORDER BY rank``) already scores documents matching more and rarer terms higher,
        satisfying the ranked-OR contract without extra scoring machinery.
        """
        tokens = query.split()
        if not tokens:
            return SearchResponse()
        # Quote each token as an FTS5 phrase: "token" — internal '"' → '""'
        phrases = ['"' + tok.replace('"', '""') + '"' for tok in tokens]
        # Join with a bare ASCII operator literal (not user-derived): " OR " for ANY,
        # " " (implicit AND) for ALL.
        join = " OR " if mode == FullTextMatchMode.ANY else " "
        fts_query = join.join(phrases)

        results: list[SearchResult] = []
        accepted = sorted(await self.accepted_params_hashes())
        params_placeholders = ",".join("?" * len(accepted))
        async with self._store._operation():
            rows = await self._store._execute_fetchall(
                "SELECT content_hash, MIN(rank) AS best_rank FROM search_fts_words "  # noqa: S608 — placeholder list is generated internally
                f"WHERE raw_text MATCH ? AND provider_key=? AND params_hash IN ({params_placeholders}) "  # noqa: S608 — placeholders contain only '?' characters
                "GROUP BY content_hash ORDER BY best_rank",
                (fts_query, self.provider_key, *accepted),
            )
            for row in rows:
                ch = row[0]
                score = abs(float(row[1])) if row[1] is not None else 0.0
                if ch not in ch_to_entries:
                    continue
                for entry in ch_to_entries[ch]:
                    results.append(SearchResult(path=entry.path, version_number=entry.version_number, score=score))
        return SearchResponse(results=results)

    async def _profiles(self) -> tuple[list[str], str]:
        """Return the accepted params hashes (sorted) and the serving one."""
        profile = await self._store.get_index_profile(self.provider_key)
        serving = self.params_hash if profile is None else profile[0]
        return sorted(await self.accepted_params_hashes()), serving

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
        """Return REGEX candidates admitted by the trigram index, in ``content_hash`` order.

        A literal the trigram phrase query cannot express (shorter than three characters,
        or holding ``"``) admits every content, read from ``search_text_artifacts``.
        """
        accepted, serving = await self._profiles()
        if literal is not None and len(literal) >= MIN_LITERAL_LENGTH and '"' not in literal:
            source = _SEARCH_FTS
            predicates: list[Any] = [source.c.raw_text.op("MATCH")(f'"{literal}"')]
        else:
            source = search_text_artifacts
            predicates = []
        predicates += [
            source.c.provider_key == self.provider_key,
            source.c.params_hash.in_(accepted),
            source.c.content_hash.in_(
                self._store._visible_content_hashes(namespace_id, scope, parent_path, read_rules)
            ),
        ]
        if start_at is not None:
            predicates.append(source.c.content_hash >= start_at)
        ranked = (
            sa.select(source.c.content_hash, source.c.raw_text, _serving_first(source, serving))
            .where(*predicates)
            .cte("regex_candidates")
        )
        statement = (
            sa.select(ranked.c.content_hash, ranked.c.raw_text)
            .where(ranked.c.profile_rank == 1)
            .order_by(ranked.c.content_hash)
            .limit(batch)
        )
        async with self._store._operation():
            rows = (await self._store._db.execute(statement)).fetchall()
        return [(row.content_hash, row.raw_text) for row in rows]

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
        """Return FULLTEXT candidates ranked by FTS5 BM25 over the ``unicode61`` word index.

        The score is ``-rank`` (higher is better).  Each token is quoted as an FTS5 phrase,
        so user input never acts as an FTS5 operator; see :meth:`_fulltext_search`.
        """
        tokens = query.split()
        if not tokens:
            return []
        phrases = ['"' + token.replace('"', '""') + '"' for token in tokens]
        fts_query = (" OR " if mode == FullTextMatchMode.ANY else " ").join(phrases)
        accepted, serving = await self._profiles()
        source = _SEARCH_FTS_WORDS
        ranked = (
            sa.select(source.c.content_hash, (-source.c.rank).label("score"), _serving_first(source, serving))
            .where(
                source.c.raw_text.op("MATCH")(fts_query),
                source.c.provider_key == self.provider_key,
                source.c.params_hash.in_(accepted),
                source.c.content_hash.in_(
                    self._store._visible_content_hashes(namespace_id, scope, parent_path, read_rules)
                ),
            )
            .cte("fulltext_candidates")
        )
        predicates: list[Any] = [ranked.c.profile_rank == 1]
        if start_at is not None:
            start_score, start_hash = start_at
            predicates.append(
                sa.or_(
                    ranked.c.score < start_score,
                    sa.and_(ranked.c.score == start_score, ranked.c.content_hash >= start_hash),
                )
            )
        statement = (
            sa.select(ranked.c.content_hash, ranked.c.score)
            .where(*predicates)
            .order_by(ranked.c.score.desc(), ranked.c.content_hash)
            .limit(limit)
        )
        async with self._store._operation():
            rows = (await self._store._db.execute(statement)).fetchall()
        return [(row.content_hash, float(row.score)) for row in rows]

    async def delete_text_artifacts(
        self,
        content_hashes: list[str],
        retired_params_hashes: list[str],
    ) -> None:
        """Delete text artifacts for orphaned content hashes or retired params profiles.

        Called by the GC sweep.  The raw-text store (``search_text_artifacts``) and both
        derived FTS5 indexes (``search_fts`` trigram, ``search_fts_words`` word) are pruned
        together to keep all three consistent.
        """
        async with self._store._operation():
            if content_hashes:
                ph = ",".join("?" * len(content_hashes))
                for table in ("search_text_artifacts", "search_fts", "search_fts_words"):
                    await self._store._db.exec_driver_sql(
                        f"DELETE FROM {table} WHERE provider_key=? AND content_hash IN ({ph})",  # noqa: S608 — {ph} is "?,?,?" only; table name is a module literal
                        (self.provider_key,) + tuple(content_hashes),
                    )
            if retired_params_hashes:
                ph = ",".join("?" * len(retired_params_hashes))
                for table in ("search_text_artifacts", "search_fts", "search_fts_words"):
                    await self._store._db.exec_driver_sql(
                        f"DELETE FROM {table} WHERE provider_key=? AND params_hash IN ({ph})",  # noqa: S608 — {ph} is "?,?,?" only; table name is a module literal
                        (self.provider_key,) + tuple(retired_params_hashes),
                    )


# ---------------------------------------------------------------------------
# SQLite metadata store
# ---------------------------------------------------------------------------


class SQLiteMetadataStore(BaseSqlMetadataStore):
    """MetadataStore implementation backed by SQLite via SQLAlchemy Core + aiosqlite.

    A thin dialect adapter over :class:`BaseSqlMetadataStore`: it supplies the aiosqlite
    engine (including the ``:memory:`` ``StaticPool`` handling), the SQLite ``insert``
    construct for ``ON CONFLICT`` upserts, and a post-connect step enabling WAL mode.
    All file/version/permission/audit CRUD and CAS live in the shared base.

    After base initialization this store also attempts to create two FTS5 virtual tables —
    ``search_fts`` (``tokenize='trigram'``, requires SQLite ≥ 3.34) for REGEX and
    ``search_fts_words`` (``tokenize='unicode61'``) for FULLTEXT — and backfill the word
    table from stored ``raw_text``.  When the trigram tokenizer is available,
    :meth:`native_text_search` returns a live :class:`_SQLiteNativeTextSearch` capability;
    otherwise it returns ``None`` and regex falls back to brute-force via the guarded reader.
    """

    def __init__(self, db_path: str, *, pool_size: int = 1) -> None:
        super().__init__()
        self._db_path = db_path
        self._pool_size = pool_size
        self._memory_name = f"aivfs-{ULID()}"
        self._nts: _SQLiteNativeTextSearch | None = None

    def _create_engine(self) -> AsyncEngine:
        if self._db_path == ":memory:":
            # A named shared-cache database survives pooled checkouts while the size-one pool
            # keeps SQLite's development profile serial and transaction-safe.
            return create_async_engine(
                f"sqlite+aiosqlite:///file:{self._memory_name}?mode=memory&cache=shared&uri=true",
                poolclass=AsyncAdaptedQueuePool,
                pool_size=1,
                max_overflow=0,
            )
        return create_async_engine(
            f"sqlite+aiosqlite:///{self._db_path}",
            pool_size=self._pool_size,
            max_overflow=0,
        )

    @property
    def _dialect_insert(self) -> Callable[..., Any]:
        return sqlite_insert

    async def _post_connect(self, conn: AsyncConnection) -> None:
        """Enable write-ahead logging for better concurrency on file-backed databases."""
        await conn.exec_driver_sql("PRAGMA journal_mode=WAL")

    async def initialize(self) -> None:
        """Initialize the base schema, then attempt to set up the FTS5 derived index.

        The FTS5 virtual table ``search_fts`` requires SQLite ≥ 3.34 for the ``trigram``
        tokenizer.  If creation fails (older SQLite build), a warning is logged and
        :meth:`native_text_search` returns ``None`` — regex searches fall back to
        brute-force via the guarded reader; fulltext remains unsupported.
        """
        await super().initialize()
        await self._setup_fts5()

    async def _setup_fts5(self) -> None:
        """Create the FTS5 derived tables; set ``_nts`` on success, log and skip on failure.

        Two derived representations are built over the same ``raw_text``: ``search_fts``
        (``tokenize='trigram'``) backs REGEX substring pruning, and ``search_fts_words``
        (``tokenize='unicode61'``) backs whole-word FULLTEXT.  ``unicode61`` is the default
        FTS5 tokenizer (available wherever FTS5 is), has no minimum token length, and
        case-folds — so sub-trigram terms such as ``s3`` are first-class word tokens.
        After the tables exist, :meth:`_backfill_word_index` rebuilds the word table from
        ``raw_text`` for content indexed before the word representation existed.
        """
        try:
            async with self._operation():
                await self._db.exec_driver_sql(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5("
                    "provider_key UNINDEXED, "
                    "params_hash UNINDEXED, "
                    "content_hash UNINDEXED, "
                    "raw_text, "
                    "tokenize='trigram'"
                    ")"
                )
                await self._db.exec_driver_sql(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS search_fts_words USING fts5("
                    "provider_key UNINDEXED, "
                    "params_hash UNINDEXED, "
                    "content_hash UNINDEXED, "
                    "raw_text, "
                    "tokenize='unicode61'"
                    ")"
                )
                # Rebuild the word index BEFORE exposing native search, so FULLTEXT never serves
                # from an incomplete word table (fail closed, not silent false negatives — the
                # straggler classifier cannot see a missing word-table row).  An interrupted
                # rebuild is completed by the resumable anti-join on the next init.
                await self._backfill_word_index()
                self._nts = _SQLiteNativeTextSearch(self)
        except Exception as exc:  # noqa: BLE001 — graceful degradation, log + continue
            _log.warning(
                "SQLite FTS5 native search unavailable (the trigram tokenizer requires "
                "SQLite ≥ 3.34.0, or the word-index rebuild failed); native_text_search() "
                "returns None — regex falls back to brute-force and fulltext is unsupported. "
                "Error: %s",
                exc,
            )

    async def _backfill_word_index(self) -> None:
        """Rebuild the ``unicode61`` word index from stored ``raw_text`` (idempotent, resumable).

        On every init, insert into ``search_fts_words`` each ``search_text_artifacts`` row
        for the active provider that is absent from the word table, matched on the full
        identity ``(provider_key, params_hash, content_hash)``.  This anti-join inserts only
        the missing rows, so a re-run after an interrupted build completes it without
        duplicating rows — FTS5 has no unique constraint on the identity, so a "run once if
        empty" guard would double-insert and produce duplicate ``SearchResult``s.

        Reads only the content-addressed text already resident in the metadata store: no blob
        reads, no content re-decode, and ``params_hash`` is unchanged (it keys the
        tokenizer-independent ``raw_text`` and is shared with the trigram representation).
        Keying on the full identity — not ``content_hash`` alone — is required so an old or
        partial row under a different key cannot mask a missing current row.

        Runs under the ``_setup_fts5`` lock on the live connection; commits so an interrupted
        init self-heals on the next initialization.
        """
        async with self._operation():
            await self._db.exec_driver_sql(
                """
                INSERT INTO search_fts_words(provider_key, params_hash, content_hash, raw_text)
                SELECT sta.provider_key, sta.params_hash, sta.content_hash, sta.raw_text
                FROM search_text_artifacts sta
                WHERE sta.provider_key = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM search_fts_words w
                      WHERE w.provider_key = sta.provider_key
                        AND w.params_hash  = sta.params_hash
                        AND w.content_hash = sta.content_hash
                  )
                """,
                (_FTS5_PROVIDER_KEY,),
            )

    def native_text_search(self) -> _SQLiteNativeTextSearch | None:
        """Return the FTS5-backed NativeTextSearch capability, or None if unavailable.

        ``None`` is returned when the SQLite build does not support the trigram tokenizer
        (SQLite < 3.34.0).  In that case the VFS falls back to brute-force regex via the
        guarded reader, and fulltext search is unsupported.
        """
        return self._nts

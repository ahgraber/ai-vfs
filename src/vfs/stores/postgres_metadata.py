"""PostgreSQL-backed metadata store, expressed on the shared SQLAlchemy Core schema.

Importable only when the ``postgres`` extra (``asyncpg``) is installed; the URI resolver
guards the import and raises an actionable error otherwise.
"""

from __future__ import annotations

from datetime import datetime, timezone
import functools
import hashlib
from typing import TYPE_CHECKING, Any, Callable

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from vfs.models import FullTextMatchMode, Permission, SearchArtifact, SearchResult, SearchType
from vfs.protocols.search import SearchResponse
from vfs.search._literal import mandatory_literal
from vfs.search._regex import RegexCompileError, compile_line_regex
from vfs.stores.schema import like_escape, search_text_artifacts
from vfs.stores.sql_metadata import BaseSqlMetadataStore

if TYPE_CHECKING:
    from vfs.protocols.search import SearchRequest

# ---------------------------------------------------------------------------
# PostgreSQL NativeTextSearch constants
# ---------------------------------------------------------------------------

#: Stable provider key stored in ``search_meta`` manifests and ``search_text_artifacts``.
_PG_PROVIDER_KEY: str = "vfs.postgres_fts"

#: The Alembic revision the schema must be at before the store starts: the head of the
#: packaged scripts (``vfs:migrations``), named here so startup need not load them;
#: ``tests/unit/test_migrations.py`` fails when a new migration lands without updating it.
REQUIRED_SCHEMA_REVISION: str = "0006_byte_order_path_indexes"

#: Short hex digest of the tokenizer/index configuration — bump when config changes.
#: Deliberately frozen across the FULLTEXT ``'english'``→``'simple'`` switch: ``params_hash``
#: keys the tokenizer-independent ``raw_text`` and is shared with the trigram REGEX
#: representation, so the seed string is left as-is to avoid re-keying stored records (the
#: tsvector is computed inline, so the config change needs no stored-state migration).
_PG_PARAMS_HASH: str = hashlib.sha256(b"postgres:tsvector+trgm:english:v1").hexdigest()[:16]

#: Candidate hashes bound per query, so a wide scope never builds an unbounded array.
_CANDIDATE_CHUNK_SIZE: int = 500


def _build_fulltext_tsquery(query: str, mode: FullTextMatchMode) -> tuple[str, dict[str, str]] | None:
    """Build the tsquery SQL fragment and its bound params for a fulltext query.

    Returns ``(fragment, bindparams)`` where ``fragment`` is a SQL expression containing
    only ``plainto_tsquery('simple', :tN)`` calls referencing named placeholders, and
    ``bindparams`` maps each placeholder to the user term it binds.  Returns ``None`` when
    the query has no terms (empty or whitespace-only), so callers can short-circuit to an
    empty response rather than emit invalid SQL.

    The ``'simple'`` config is non-stemming and removes no stop-words — the Postgres analog
    of SQLite's ``unicode61`` word tokenizer — so per-term presence is exact and a sub-trigram
    term such as ``s3`` is representable.

    - ``ALL`` (default): a single ``plainto_tsquery('simple', :query)`` over the whole
      query string — every term must appear (``plainto_tsquery`` AND-combines its lexemes).
    - ``ANY``: the query is split on whitespace and each term gets its own
      ``plainto_tsquery('simple', :tN)`` call, OR-combined with the tsquery ``||``
      operator.  A single-term query reduces to exactly one ``plainto_tsquery`` call,
      identical to ``ALL``.

    User terms are carried only as **separate bound parameters** (``:t0``, ``:t1``, …),
    never string-interpolated into SQL.  ``plainto_tsquery`` (unlike ``to_tsquery``) never
    raises on malformed input — it normalizes input to a safe lexeme sequence — so no term
    can produce a syntax error.
    """
    terms = query.split()
    if not terms:
        return None
    if mode == FullTextMatchMode.ANY:
        fragment = " || ".join(f"plainto_tsquery('simple', :t{i})" for i in range(len(terms)))
        return fragment, {f"t{i}": term for i, term in enumerate(terms)}
    return "plainto_tsquery('simple', :query)", {"query": query}


class _PostgresNativeTextSearch:
    """NativeTextSearch capability backed by PostgreSQL ``pg_trgm`` (regex) and ``to_tsvector`` / ``ts_rank`` (fulltext).

    CONFIDENTIALITY: ``search_text_artifacts`` stores decoded file content (raw text),
    making the metadata database content-bearing at the same sensitivity tier as the blob
    store.  Protect accordingly: encryption at rest, least-privilege DB roles, restricted
    backups/replicas/analytics access.  Text artifacts are content-addressed (shared across
    namespaces at rest); namespace isolation is enforced at the query boundary only.
    GC deletes text artifacts when their content hash is orphaned (no remaining version
    references) or when a params_hash profile is retired.

    Regex path: ``WHERE raw_text ~ :pattern`` evaluated in-engine; the ``gin_trgm_ops``
    GIN index on ``raw_text`` (created in the migration) lets Postgres prune candidate rows
    using extracted trigrams.  Trigram-unfriendly patterns (e.g. ``[0-9]+``) fall back to
    a sequential scan of ``search_text_artifacts`` — correctness and zero-blob-read
    invariant hold; the sub-millisecond latency claim does not.

    Fulltext path: ``plainto_tsquery`` matched against ``to_tsvector('simple', raw_text)``,
    ranked by ``ts_rank``.  The non-stemming ``'simple'`` config (the Postgres analog of
    SQLite ``unicode61``) gives whole-word, multilingual-neutral matching with no trigram
    floor.  In ``ALL`` mode a single ``plainto_tsquery('simple', :query)`` is used; in ``ANY``
    mode per-term ``plainto_tsquery`` calls are OR-combined with ``||``.
    """

    provider_key: str = _PG_PROVIDER_KEY
    params_hash: str = _PG_PARAMS_HASH

    def __init__(self, store: "PostgresMetadataStore") -> None:
        self._store = store

    async def accepted_params_hashes(self) -> set[str]:
        """Return serving and transition profiles from durable metadata."""
        profile = await self._store.get_index_profile(self.provider_key)
        if profile is None:
            return {self.params_hash}
        serving, accepted = profile
        return {serving, *accepted}

    async def index_text(
        self,
        version_id: str,
        content_hash: str,
        params_hash: str,
        text: str,
    ) -> SearchArtifact:
        """Upsert a content-addressed text record inside the caller's version transaction.

        Returns a ``ready`` ``external`` ``SearchArtifact`` referencing the text record.
        Infrastructure failures propagate as exceptions and abort the enclosing transaction.
        """
        now = datetime.now(timezone.utc).isoformat()
        async with self._store._operation():
            await self._store._db.execute(
                sa.text(
                    """
                    INSERT INTO search_text_artifacts
                        (provider_key, params_hash, content_hash, raw_text, status, created_at)
                    VALUES (:pk, :ph, :ch, :rt, 'ready', :ca)
                    ON CONFLICT (provider_key, params_hash, content_hash)
                    DO UPDATE SET raw_text   = EXCLUDED.raw_text,
                                  status     = EXCLUDED.status,
                                  created_at = EXCLUDED.created_at
                    """
                ).bindparams(pk=self.provider_key, ph=params_hash, ch=content_hash, rt=text, ca=now)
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
        """Match content and expand results to visible occurrences.

        Regex: ``text ~ :pattern`` evaluated in-engine (trigram-pruned when extractable
        literals exist); no blob reads for fresh records.
        Fulltext: ``plainto_tsquery`` match ranked by ``ts_rank``.
        """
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
        """Line-oriented regex verification over DB-resident text (zero blob reads).

        raw_text for the visible candidate rows is fetched and each is verified
        line-by-line with the linear-time RE2 engine, emitting one SearchResult per
        matching line (line_number + match_context).  Semantics mirror
        DefaultSearchProvider._regex_search exactly (GrepMatchesContent spec contract).

        No server-side ``raw_text ~ :pattern`` prune is used: PostgreSQL's ``~``
        anchors ``^``/``$`` to the whole document, so an anchored pattern (e.g.
        ``^import``) would prune out rows whose match is on a non-first line —
        a false negative versus the per-line brute-force contract.

        The prune is instead a newline-insensitive ``raw_text LIKE '%literal%'`` on the
        longest mandatory literal (`vfs.search._literal`), served by the ``gin_trgm_ops``
        index on ``raw_text``.  ``LIKE`` has no line semantics, so it cannot drop a row
        whose match sits on a later line, and the literal is mandatory for every match, so
        a pruned row could not have matched.  Patterns with no such literal fall back to
        fetching every visible row, as before.  Candidates are fetched in bounded chunks
        so one query never carries an unbounded hash array.
        """
        try:
            compiled = compile_line_regex(pattern)
        except RegexCompileError:
            return SearchResponse()

        visible_hashes = list(ch_to_entries.keys())
        accepted = sorted(await self.accepted_params_hashes())
        profile = await self._store.get_index_profile(self.provider_key)
        serving = self.params_hash if profile is None else profile[0]
        results: list[SearchResult] = []

        literal = mandatory_literal(pattern)
        literal_clause = "AND raw_text LIKE :literal ESCAPE '\\'" if literal is not None else ""
        # Mid-migration a content hash can hold one text row per accepted profile, and the
        # profiles' extractors may disagree; read one row per hash, preferring the serving
        # profile's, so each matching line is reported once.
        statement = sa.text(
            f"""
            SELECT DISTINCT ON (content_hash) content_hash, raw_text
            FROM search_text_artifacts
            WHERE provider_key = :pk
              AND params_hash  = ANY(:profiles)
              AND content_hash = ANY(:hashes)
              {literal_clause}
            ORDER BY content_hash, (params_hash = :serving) DESC
            """  # noqa: S608 — literal_clause is a fixed string, the literal itself is bound
        )

        rows: list[Any] = []
        async with self._store._operation():
            for start in range(0, len(visible_hashes), _CANDIDATE_CHUNK_SIZE):
                chunk = visible_hashes[start : start + _CANDIDATE_CHUNK_SIZE]
                bindings: dict[str, Any] = {
                    "pk": self.provider_key,
                    "profiles": accepted,
                    "hashes": chunk,
                    "serving": serving,
                }
                if literal is not None:
                    bindings["literal"] = f"%{like_escape(literal)}%"
                rows.extend((await self._store._db.execute(statement.bindparams(**bindings))).fetchall())

        for row in rows:
            ch, raw_text = row[0], row[1]
            if ch in ch_to_entries:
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
        """``ts_rank`` ranked fulltext search via ``plainto_tsquery`` over the ``'simple'`` config.

        ``'simple'`` is non-stemming and keeps stop-words — the Postgres analog of SQLite's
        ``unicode61`` word tokenizer — matched against ``to_tsvector('simple', raw_text)`` in
        both the ``@@`` predicate and the ``ts_rank`` score.

        ``mode`` selects how the query terms are combined:

        - ``ALL`` (default, strict-AND): a single ``plainto_tsquery('simple', :query)`` is
          used in both the ``@@`` match predicate and the ``ts_rank`` score — a document
          must contain every term.
        - ``ANY`` (ranked-OR): the query is split on whitespace and each term gets its own
          ``plainto_tsquery('simple', :tN)`` call, OR-combined with the tsquery ``||``
          operator (``plainto_tsquery(:t0) || plainto_tsquery(:t1) || …``).  The same
          OR-combined tsquery is used in both the ``@@`` predicate and the ``ts_rank``
          score, so ``ts_rank`` scores documents matching more or rarer terms higher,
          satisfying the ranked-OR contract.  A single-term query reduces to exactly one
          ``plainto_tsquery`` call — identical to ``ALL``.

        User terms are passed only as **separate bound parameters** (``:t0``, ``:t1``, …),
        never string-interpolated into SQL.  ``plainto_tsquery`` (unlike ``to_tsquery``)
        never raises on malformed input — it normalizes input to a safe lexeme sequence — so
        no term can produce a syntax error.

        An empty or whitespace-only query has no terms and returns an empty
        :class:`SearchResponse` (matching the SQLite backend), rather than emitting an
        invalid empty ``||`` expression.
        """
        built = _build_fulltext_tsquery(query, mode)
        if built is None:
            return SearchResponse()
        tsquery_fragment, term_binds = built

        visible_hashes = list(ch_to_entries.keys())
        accepted = sorted(await self.accepted_params_hashes())
        results: list[SearchResult] = []

        async with self._store._operation():
            rows = (
                await self._store._db.execute(
                    sa.text(
                        # tsquery_fragment contains only literal plainto_tsquery() calls
                        # referencing :tN / :query placeholders — never user text.
                        f"""
                        SELECT content_hash,
                               MAX(ts_rank(to_tsvector('simple', raw_text),
                                           {tsquery_fragment})) AS score
                        FROM search_text_artifacts
                        WHERE provider_key = :pk
                          AND params_hash  = ANY(:profiles)
                          AND content_hash = ANY(:hashes)
                          AND to_tsvector('simple', raw_text)
                              @@ ({tsquery_fragment})
                        GROUP BY content_hash
                        ORDER BY score DESC
                        """  # noqa: S608 — fragment is module-built placeholders only; terms are bound params
                    ).bindparams(
                        pk=self.provider_key,
                        profiles=accepted,
                        hashes=visible_hashes,
                        **term_binds,
                    )
                )
            ).fetchall()

        for row in rows:
            ch, score = row[0], float(row[1]) if row[1] is not None else 0.0
            if ch in ch_to_entries:
                for entry in ch_to_entries[ch]:
                    results.append(SearchResult(path=entry.path, version_number=entry.version_number, score=score))

        return SearchResponse(results=results)

    async def _profiles(self) -> tuple[list[str], str]:
        """Return the accepted params hashes (sorted) and the serving one."""
        profile = await self._store.get_index_profile(self.provider_key)
        serving = self.params_hash if profile is None else profile[0]
        return sorted(await self.accepted_params_hashes()), serving

    def _candidate_predicates(
        self,
        namespace_id: str,
        scope: str,
        parent_path: str | None,
        read_rules: list[Permission] | None,
        accepted: list[str],
    ) -> list[Any]:
        """Return the profile and visible-scope predicates every candidate query applies."""
        return [
            search_text_artifacts.c.provider_key == self.provider_key,
            search_text_artifacts.c.params_hash.in_(accepted),
            search_text_artifacts.c.content_hash.in_(
                self._store._visible_content_hashes(namespace_id, scope, parent_path, read_rules)
            ),
        ]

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
        """Return REGEX candidates in ``content_hash`` order, pruned by ``raw_text LIKE '%literal%'``.

        ``LIKE`` is served by the ``gin_trgm_ops`` index and has no line semantics, so it
        never drops a content whose match sits on a later line (see :meth:`_regex_search`).
        """
        accepted, serving = await self._profiles()
        sta = search_text_artifacts
        predicates = self._candidate_predicates(namespace_id, scope, parent_path, read_rules, accepted)
        if literal is not None:
            predicates.append(sta.c.raw_text.like(f"%{like_escape(literal)}%", escape="\\"))
        if start_at is not None:
            predicates.append(sta.c.content_hash >= start_at)
        statement = (
            sa.select(sta.c.content_hash, sta.c.raw_text)
            .where(*predicates)
            .distinct(sta.c.content_hash)
            .order_by(sta.c.content_hash, (sta.c.params_hash == serving).desc())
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
        """Return FULLTEXT candidates ranked by ``ts_rank`` over the ``'simple'`` config.

        Terms are bound parameters of ``plainto_tsquery``, combined as in
        :func:`_build_fulltext_tsquery`.  The score is cast to double precision, so a
        ``start_at`` score read from one page compares equal to the same score on the next.
        """
        terms = query.split()
        if not terms:
            return []
        simple = sa.literal_column("'simple'")
        if mode == FullTextMatchMode.ANY:
            tsquery = functools.reduce(
                lambda left, right: left.op("||")(right), [sa.func.plainto_tsquery(simple, term) for term in terms]
            )
        else:
            tsquery = sa.func.plainto_tsquery(simple, query)
        accepted, serving = await self._profiles()
        sta = search_text_artifacts
        tsvector = sa.func.to_tsvector(simple, sta.c.raw_text)
        ranked = (
            sa.select(sta.c.content_hash, sa.cast(sa.func.ts_rank(tsvector, tsquery), sa.Double).label("score"))
            .where(
                *self._candidate_predicates(namespace_id, scope, parent_path, read_rules, accepted),
                tsvector.op("@@")(tsquery),
            )
            .distinct(sta.c.content_hash)
            .order_by(sta.c.content_hash, (sta.c.params_hash == serving).desc())
            .subquery("fulltext_candidates")
        )
        predicates: list[Any] = []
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
        """Delete text artifacts for orphaned content hashes or retired params profiles."""
        async with self._store._operation():
            if content_hashes:
                await self._store._db.execute(
                    sa.text(
                        "DELETE FROM search_text_artifacts WHERE provider_key = :pk AND content_hash = ANY(:hashes)"
                    ).bindparams(pk=self.provider_key, hashes=content_hashes)
                )
            if retired_params_hashes:
                await self._store._db.execute(
                    sa.text(
                        "DELETE FROM search_text_artifacts WHERE provider_key = :pk AND params_hash = ANY(:hashes)"
                    ).bindparams(pk=self.provider_key, hashes=retired_params_hashes)
                )


# ---------------------------------------------------------------------------
# PostgreSQL metadata store
# ---------------------------------------------------------------------------


class PostgresMetadataStore(BaseSqlMetadataStore):
    """MetadataStore implementation backed by PostgreSQL via SQLAlchemy Core + asyncpg.

    A thin dialect adapter over :class:`BaseSqlMetadataStore`: it supplies the asyncpg
    engine and the PostgreSQL ``insert`` construct for ``ON CONFLICT`` upserts. All
    file/version/permission/audit CRUD, the ``WHERE current_version_number = ?``
    compare-and-swap, and the ``BEGIN``/``COMMIT``/``ROLLBACK`` ``transaction()`` are
    inherited unchanged from the shared base, so SQLite and PostgreSQL share one schema
    and one concurrency-control path. The shared schema renders the ``search_meta`` and
    ``detail`` columns as native ``JSONB`` on PostgreSQL, so those fields round-trip as
    structured JSON automatically.

    Connection model: like the SQLite adapter, a single long-lived
    :class:`~sqlalchemy.ext.asyncio.AsyncConnection` is held for the store's lifetime.
    Every operation runs under the base store's ``asyncio.Lock`` and commits (or rolls
    back) at its own boundary unless wrapped in :meth:`transaction`. This keeps the CAS and
    transaction semantics identical across both SQL backends. The lock serializes
    operations on one store instance; connection pooling for concurrency is a deliberate
    future optimization, not built now.

    Schema creation uses ``metadata.create_all`` (inherited :meth:`initialize`) so the
    store is self-contained for tests; production schema evolution is owned by the Alembic
    migrations.

    :meth:`native_text_search` exposes the :class:`_PostgresNativeTextSearch` capability
    (``pg_trgm`` GIN + ``to_tsvector`` fulltext) when asyncpg is present (always, since
    this class is only importable when ``asyncpg`` is installed).
    """

    def __init__(self, uri: str, *, pool_size: int = 10) -> None:
        """Store the connection URI, translating it to the asyncpg driver for SQLAlchemy.

        The resolver passes the full URI (e.g. ``postgresql://user:pass@host:5432/db``);
        SQLAlchemy needs the ``postgresql+asyncpg`` driver name. No connection is opened
        here — that happens in :meth:`initialize`.

        TLS note: SQLAlchemy's asyncpg dialect expects ``ssl=`` (not libpq's ``sslmode=``)
        in the URL query string, so a ``?sslmode=...`` copied from a psycopg DSN will not
        take effect here. Connection tuning (TLS, pooling) is deferred by design.
        """
        super().__init__()
        self._url = make_url(uri).set(drivername="postgresql+asyncpg")
        self._pool_size = pool_size
        self._nts = _PostgresNativeTextSearch(self)

    def _create_engine(self) -> AsyncEngine:
        return create_async_engine(
            self._url,
            pool_size=self._pool_size,
            max_overflow=self._pool_size,
        )

    @property
    def _dialect_insert(self) -> Callable[..., Any]:
        return postgresql_insert

    async def initialize(self) -> None:
        """Create the pool and fail closed unless the schema is at ``REQUIRED_SCHEMA_REVISION``.

        Startup creates and alters nothing: schema changes are Alembic's.  A database that was
        never migrated (no ``alembic_version`` table) is refused the same way as one at an
        older revision.
        """
        self._engine = self._create_engine()
        try:
            async with self._engine.connect() as conn:
                has_version_table = await conn.scalar(sa.text("SELECT to_regclass('alembic_version') IS NOT NULL"))
                revision = (
                    await conn.scalar(sa.text("SELECT version_num FROM alembic_version"))
                    if has_version_table
                    else None
                )
        except Exception:
            await self._engine.dispose()
            self._engine = None
            raise
        if revision != REQUIRED_SCHEMA_REVISION:
            await self._engine.dispose()
            self._engine = None
            raise RuntimeError(
                "PostgreSQL metadata schema is not at the revision this package requires "
                f"({REQUIRED_SCHEMA_REVISION!r}; found {revision!r}); run `ai-vfs-migrate`"
            )

    def native_text_search(self) -> _PostgresNativeTextSearch:
        """Return the PostgreSQL NativeTextSearch capability (always available)."""
        return self._nts

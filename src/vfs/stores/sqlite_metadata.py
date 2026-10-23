"""SQLite-backed metadata store, expressed on the shared SQLAlchemy Core schema.

Transactions include their reads.  Two engine hooks take transaction control from the driver: the
connect hook turns off the driver's own ``BEGIN`` and sets ``busy_timeout`` to 5 seconds, and the
begin hook opens each transaction.  A store call marked read-only opens with a deferred ``BEGIN``
and reads a WAL snapshot without waiting for writers.  Every other call, and every
``transaction()`` block, opens with ``BEGIN IMMEDIATE``: it takes the write lock before its first
read, so a second writer on the same database file waits for it to commit and then reads its result.

A writer that waits past ``busy_timeout`` gets the driver's ``SQLITE_BUSY`` error, which is not
retryable: a new attempt waits for the same lock again.  ``SQLITE_BUSY_SNAPSHOT``, a write in a
deferred transaction over a snapshot that another connection changed, becomes
``RetryableTransactionError``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
import sqlite3
from typing import Any, Callable

import sqlalchemy as sa
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool
from ulid import ULID

from vfs.models import FullTextMatchMode, Permission, SearchArtifact
from vfs.search._literal import MIN_LITERAL_LENGTH
from vfs.stores.schema import search_text_artifacts, versions
from vfs.stores.sql_metadata import READ_ONLY_OPTION, BaseSqlMetadataStore, BaseSqlNativeTextSearch

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# SQLite FTS5 NativeTextSearch constants
# ---------------------------------------------------------------------------

#: Stable provider key stored in ``search_meta`` manifests and ``search_text_artifacts``.
_FTS5_PROVIDER_KEY: str = "vfs.sqlite_fts5"

#: The oldest SQLite whose JSON path syntax reads a quoted label as a JSON string, with escapes.
_MIN_SQLITE_VERSION: tuple[int, int, int] = (3, 45, 0)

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


#: Milliseconds a writer waits for another connection's write lock before SQLite raises ``SQLITE_BUSY``.
_BUSY_TIMEOUT_MS = 5000


def _on_connect(dbapi_connection: Any, connection_record: Any) -> None:
    """Hand transaction control to the begin hook, and set the busy timeout and write-ahead logging.

    With ``isolation_level`` ``None`` the driver sends no ``BEGIN`` of its own.  WAL mode is set
    here, outside any transaction, because SQLite refuses to change the journal mode inside one.
    """
    dbapi_connection.isolation_level = None
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA journal_mode=WAL")
    finally:
        cursor.close()


def _on_begin(conn: sa.Connection) -> None:
    """Open each transaction: deferred for a read-only call, ``IMMEDIATE`` for every other call."""
    read_only = conn.get_execution_options().get(READ_ONLY_OPTION, False)
    conn.exec_driver_sql("BEGIN" if read_only else "BEGIN IMMEDIATE")


def _serving_first(source: Any, *, serving: str) -> sa.ColumnElement:
    """Rank a content's rows so the serving profile's row, when present, is ``profile_rank`` 1."""
    return (
        sa.func.row_number()
        .over(partition_by=source.c.content_hash, order_by=sa.case((source.c.params_hash == serving, 0), else_=1))
        .label("profile_rank")
    )


class _SQLiteNativeTextSearch(BaseSqlNativeTextSearch):
    """NativeTextSearch for SQLite, over two FTS5 tables that mirror ``search_text_artifacts.raw_text``.

    REGEX candidates come from the trigram table ``search_fts``.  FULLTEXT candidates come from the
    ``unicode61`` word table ``search_fts_words``.  ``index_text`` and ``delete_text_artifacts`` change
    ``search_text_artifacts`` and both FTS5 tables together.

    Each protocol method joins the caller's open ``transaction()``, so its changes commit or roll back
    with that transaction.  With no transaction open, each call runs in its own.

    Notes:
        ``search_text_artifacts`` and both FTS5 tables store decoded file content.
    """

    provider_key: str = _FTS5_PROVIDER_KEY
    params_hash: str = _FTS5_PARAMS_HASH

    _store: "SQLiteMetadataStore"

    def _artifact_field(self, field: str) -> sa.ColumnElement:
        return sa.func.json_extract(versions.c.search_meta, f'$."{self.provider_key}".{field}')

    def _candidate_predicates(
        self,
        source: sa.TableClause,
        *,
        scope: str,
        namespace_id: str,
        parent_dir: str | None,
        read_rules: list[Permission] | None,
        accepted: list[str],
    ) -> list[Any]:
        """Return the predicates both candidate queries share on ``source``: provider, accepted profiles, visible contents."""
        return [
            source.c.provider_key == self.provider_key,
            source.c.params_hash.in_(accepted),
            source.c.content_hash.in_(
                self._store._visible_content_hashes(
                    scope, namespace_id=namespace_id, parent_dir=parent_dir, read_rules=read_rules
                )
            ),
        ]

    # --- NativeTextSearch protocol ---

    async def index_text(
        self,
        *,
        version_id: str,
        content_hash: str,
        params_hash: str,
        text: str,
    ) -> SearchArtifact:
        """Implement ``NativeTextSearch.index_text``, and replace the content's row in both FTS5 tables.

        FTS5 tables have no unique constraint, so the method deletes the row for the key and inserts a new one.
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

        return self._ready_artifact(params_hash, content_hash=content_hash)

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
        """Implement ``NativeTextSearch.regex_candidates`` with a ``MATCH`` phrase query on ``search_fts``.

        A literal the phrase query cannot express admits every visible content, read from
        ``search_text_artifacts``.  Such a literal is shorter than ``MIN_LITERAL_LENGTH`` or holds ``"``.
        """
        serving, accepted = await self._profiles()
        if literal is not None and len(literal) >= MIN_LITERAL_LENGTH and '"' not in literal:
            source = _SEARCH_FTS
            predicates: list[Any] = [source.c.raw_text.op("MATCH")(f'"{literal}"')]
        else:
            source = search_text_artifacts
            predicates = []
        predicates += self._candidate_predicates(
            source,
            scope=scope,
            namespace_id=namespace_id,
            parent_dir=parent_dir,
            read_rules=read_rules,
            accepted=accepted,
        )
        if start_at is not None:
            predicates.append(source.c.content_hash >= start_at)
        ranked = (
            sa.select(source.c.content_hash, source.c.raw_text, _serving_first(source, serving=serving))
            .where(*predicates)
            .cte("regex_candidates")
        )
        statement = (
            sa.select(ranked.c.content_hash, ranked.c.raw_text)
            .where(ranked.c.profile_rank == 1)
            .order_by(ranked.c.content_hash)
            .limit(limit)
        )
        async with self._store._operation(read_only=True):
            rows = (await self._store._db.execute(statement)).fetchall()
        return [(row.content_hash, row.raw_text) for row in rows]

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
        """Implement ``NativeTextSearch.fulltext_candidates`` with FTS5 BM25 over ``search_fts_words``.

        The score is ``-rank``, so a higher score is a better match.  The method quotes each word as an
        FTS5 phrase, so ``c++`` raises no syntax error and ``OR`` is a word, not an operator.
        """
        tokens = query.split()
        if not tokens:
            return []
        # Each token becomes an FTS5 phrase with internal ``"`` doubled. ALL joins the phrases
        # with a space (every term must appear); ANY joins them with OR. BM25 already ranks
        # documents matching more and rarer terms higher.
        phrases = ['"' + token.replace('"', '""') + '"' for token in tokens]
        fts_query = (" OR " if match_mode == FullTextMatchMode.ANY else " ").join(phrases)
        serving, accepted = await self._profiles()
        source = _SEARCH_FTS_WORDS
        ranked = (
            sa.select(source.c.content_hash, (-source.c.rank).label("score"), _serving_first(source, serving=serving))
            .where(
                source.c.raw_text.op("MATCH")(fts_query),
                *self._candidate_predicates(
                    source,
                    scope=scope,
                    namespace_id=namespace_id,
                    parent_dir=parent_dir,
                    read_rules=read_rules,
                    accepted=accepted,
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
        async with self._store._operation(read_only=True):
            rows = (await self._store._db.execute(statement)).fetchall()
        return [(row.content_hash, float(row.score)) for row in rows]

    async def delete_text_artifacts(
        self,
        *,
        content_hashes: list[str],
        retired_params_hashes: list[str],
    ) -> None:
        """Implement ``NativeTextSearch.delete_text_artifacts``, and delete the rows from both FTS5 tables."""
        # The raw-text store and both derived FTS5 indexes are pruned together to stay consistent.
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
    """MetadataStore on SQLite through aiosqlite.

    This class supplies the aiosqlite engine, the SQLite ``insert`` for ``ON CONFLICT`` upserts, and
    WAL mode.  The shared SQL store provides everything else.  A ``:memory:`` database is a named
    shared-cache database behind a pool of one connection, so every checkout sees the same data.

    ``initialize`` creates the schema with ``create_all``, then tries to create the FTS5 tables.
    ``search_fts`` uses the trigram tokenizer, which needs SQLite 3.34 or later.  ``search_fts_words``
    uses ``unicode61``.  When setup fails, ``native_text_search`` returns ``None``.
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
            engine = create_async_engine(
                f"sqlite+aiosqlite:///file:{self._memory_name}?mode=memory&cache=shared&uri=true",
                poolclass=AsyncAdaptedQueuePool,
                pool_size=1,
                max_overflow=0,
            )
        else:
            engine = create_async_engine(
                f"sqlite+aiosqlite:///{self._db_path}",
                pool_size=self._pool_size,
                max_overflow=0,
            )
        sa.event.listen(engine.sync_engine, "connect", _on_connect)
        sa.event.listen(engine.sync_engine, "begin", _on_begin)
        return engine

    def _is_retryable(self, exc: sa.exc.DBAPIError) -> bool:
        """Accept only ``SQLITE_BUSY_SNAPSHOT``: a write over a read snapshot that another connection changed.

        ``SQLITE_BUSY`` after ``busy_timeout`` is not retryable: a new attempt waits for the same lock again.
        """
        return getattr(exc.orig, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY_SNAPSHOT

    @property
    def _dialect_insert(self) -> Callable[..., Any]:
        return sqlite_insert

    def _search_meta_with_key(self, *, provider_key: str, value: dict[str, Any]) -> sa.ColumnElement:
        # The key goes in as a JSON string so a quote or backslash in it is escaped, not read as path syntax.
        return sa.func.json_set(
            versions.c.search_meta,
            f"$.{json.dumps(provider_key)}",
            sa.func.json(sa.literal(json.dumps(value), sa.Text)),
        )

    async def initialize(self) -> None:
        """Implement ``MetadataStore.initialize``, then set up the FTS5 tables.

        A failure of the FTS5 setup logs a warning and does not raise.

        Raises:
            RuntimeError: the SQLite library is older than 3.45.  Older releases end a quoted
                JSON path label at the first ``"`` and ignore backslash escapes, so a search
                artifact's provider key holding either character would fail or be stored under
                another key.
        """
        if sqlite3.sqlite_version_info < _MIN_SQLITE_VERSION:
            minimum = ".".join(map(str, _MIN_SQLITE_VERSION))
            raise RuntimeError(
                f"SQLite {sqlite3.sqlite_version} is too old: the SQLite metadata store needs SQLite {minimum} "
                "or later; use a Python whose sqlite3 module links a newer SQLite, such as one that uv installs"
            )
        await super().initialize()
        await self._setup_fts5()

    async def _setup_fts5(self) -> None:
        """Create the FTS5 tables and backfill the word table; set ``_nts`` on success, log and skip on failure.

        ``unicode61`` has no minimum token length, so a term shorter than a trigram, such as ``s3``,
        is a word token.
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
        """Insert into ``search_fts_words`` each of this provider's text rows that the table lacks.

        The method is idempotent and resumable.  It reads no blob and decodes nothing; its source is
        ``search_text_artifacts``.

        Rows match on the full key ``(provider_key, params_hash, content_hash)``.  A "run once if
        empty" guard would be a wrong fix: FTS5 has no unique constraint, so a re-run after an
        interrupted build would insert duplicate rows.  Matching on ``content_hash`` alone would also be
        wrong: a row under another key would hide a missing current row.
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
        """Implement ``MetadataStore.native_text_search``; ``None`` when the FTS5 setup failed."""
        return self._nts

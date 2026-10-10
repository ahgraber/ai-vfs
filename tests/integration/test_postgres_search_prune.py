"""PostgreSQL native-search pruning: rows read stay bounded by the candidates.

``StoredTextReadsBoundedByCandidates`` on PostgreSQL.  The evidence is the database's own
account of the statements the store actually ran: each one is captured from the engine and
re-run under ``EXPLAIN (ANALYZE, FORMAT JSON)``, so the test reads the true row counts and
plans rather than re-deriving the SQL.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timezone
import hashlib
import json

import pytest
import pytest_asyncio
import sqlalchemy as sa
from tests.integration._postgres import migrated_database
from tests.native_search_harness import NAMESPACE, native_search
from ulid import ULID

from vfs.models import SearchType
from vfs.search._types import SearchMetaEntry, SearchRequest
from vfs.stores.schema import files, search_text_artifacts, versions

_FILLER_ROWS = 10_000
_MATCHING_ROWS = 5


@pytest_asyncio.fixture
async def pg_store() -> AsyncIterator:
    from vfs.stores.postgres_metadata import PostgresMetadataStore

    async with migrated_database("search_prune") as dsn:
        store = PostgresMetadataStore(dsn)
        await store.initialize()
        try:
            yield store
        finally:
            await store.close()


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


async def _seed(store, texts: list[str]) -> list[SearchMetaEntry]:
    """Bulk-insert one ready artifact per text and return the matching search entries."""
    nts = store.native_text_search()
    now = datetime.now(timezone.utc)
    rows = [
        {
            "provider_key": nts.provider_key,
            "params_hash": nts.params_hash,
            "content_hash": _hash(text),
            "raw_text": text,
            "status": "ready",
            "created_at": now.isoformat(),
        }
        for text in texts
    ]
    entries = [
        SearchMetaEntry(
            version_id=str(ULID()),
            path=f"/file-{index:05}.txt",
            content_hash=_hash(text),
            size=len(text),
            updated_at=now,
            version_number=1,
        )
        for index, text in enumerate(texts)
    ]
    file_rows = [
        {
            "id": f"file-{entry.version_id}",
            "namespace_id": NAMESPACE,
            "path": entry.path,
            "parent_path": "/",
            "current_version_id": entry.version_id,
            "current_version_number": 1,
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
            "is_deleted": False,
        }
        for entry in entries
    ]
    version_rows = [
        {
            "id": entry.version_id,
            "file_id": f"file-{entry.version_id}",
            "namespace_id": NAMESPACE,
            "version_number": 1,
            "content_hash": entry.content_hash,
            "size": entry.size,
            "created_at": now.isoformat(),
            "created_by": "test",
            "is_tombstone": False,
            "search_meta": {},
        }
        for entry in entries
    ]
    async with store._operation():
        await store._db.execute(sa.insert(search_text_artifacts), rows)
        await store._db.execute(sa.insert(files), file_rows)
        await store._db.execute(sa.insert(versions), version_rows)
        await store._db.execute(sa.text("ANALYZE"))
    return entries


def _capture_artifact_statements(store) -> list[tuple[str, object]]:
    """Record every statement against ``search_text_artifacts`` the store's engine runs."""
    captured: list[tuple[str, object]] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "search_text_artifacts" in statement and statement.lstrip().upper().startswith("SELECT"):
            captured.append((statement, parameters))

    sa.event.listen(store._engine.sync_engine, "before_cursor_execute", record)
    return captured


async def _explain(store, statement: str, parameters) -> dict:
    async with store._engine.connect() as conn:
        raw = await conn.exec_driver_sql(f"EXPLAIN (ANALYZE, FORMAT JSON) {statement}", parameters)
        plan = raw.scalar()
    return (json.loads(plan) if isinstance(plan, str) else plan)[0]["Plan"]


def _request(query: str, search_type: SearchType, entries: list[SearchMetaEntry]) -> SearchRequest:
    return SearchRequest(query=query, scope="/", search_type=search_type, search_metas=entries, read_content=None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_regex_prune_reads_only_candidates(pg_store):
    """10 000 rows, 5 contain the pattern's literal: the prune reads about 5 rows, not 10 000."""
    texts = [f"filler line {index}" for index in range(_FILLER_ROWS)]
    texts += [f"needle-{index} xyzzy marker" for index in range(_MATCHING_ROWS)]
    entries = await _seed(pg_store, texts)
    captured = _capture_artifact_statements(pg_store)

    response = await native_search(
        pg_store.native_text_search(), _request(r"xyzzy \w+", SearchType.REGEX, entries), create_files=False
    )

    rows_read = 0
    for statement, parameters in captured:
        rows_read += (await _explain(pg_store, statement, parameters))["Actual Rows"]
    assert len({result.path for result in response.results}) == _MATCHING_ROWS
    assert rows_read == _MATCHING_ROWS


@pytest.mark.asyncio
async def test_fulltext_uses_tsvector_index(pg_store):
    """The FULLTEXT match is served by the ``to_tsvector('simple', raw_text)`` expression index."""
    texts = [f"filler line {index}" for index in range(_FILLER_ROWS)]
    texts += [f"quokka sighting {index}" for index in range(_MATCHING_ROWS)]
    entries = await _seed(pg_store, texts)
    captured = _capture_artifact_statements(pg_store)

    response = await native_search(
        pg_store.native_text_search(), _request("quokka", SearchType.FULLTEXT, entries), create_files=False
    )

    [(statement, parameters)] = captured
    plan = await _explain(pg_store, statement, parameters)
    assert len(response.results) == _MATCHING_ROWS
    assert "idx_sta_fulltext_simple" in json.dumps(plan)


@pytest.mark.asyncio
async def test_regex_reads_one_text_per_content_during_profile_migration(pg_store):
    """SearchResultPaging exactly-once while two profiles are accepted.

    Mid-migration the same content can hold one text row per accepted profile, and the two
    extractors may produce different text.  Search must read one of them, the serving
    profile's, so each matching line is reported once.
    """
    nts = pg_store.native_text_search()
    old_profile, new_profile = nts.params_hash, "profile-v2"
    await pg_store.set_index_profile(nts.provider_key, new_profile, {old_profile, new_profile})
    content_hash = _hash("migrating content")
    await nts.index_text(
        str(ULID()), content_hash=content_hash, params_hash=old_profile, text="needle from the old extractor"
    )
    await nts.index_text(
        str(ULID()), content_hash=content_hash, params_hash=new_profile, text="needle from the new extractor"
    )
    entry = SearchMetaEntry(
        version_id=str(ULID()),
        path="/migrating.txt",
        content_hash=content_hash,
        size=1,
        updated_at=datetime.now(timezone.utc),
        version_number=1,
    )

    response = await native_search(nts, _request("needle", SearchType.REGEX, [entry]))

    assert [(result.path, result.match_context) for result in response.results] == [
        ("/migrating.txt", "needle from the new extractor")
    ]

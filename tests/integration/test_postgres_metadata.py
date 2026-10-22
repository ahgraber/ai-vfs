"""Integration tests for PostgresMetadataStore against a real PostgreSQL server.

These tests require a reachable PostgreSQL server. Provide its DSN via the
``AIVFS_TEST_POSTGRES_DSN`` environment variable, e.g.::

    AIVFS_TEST_POSTGRES_DSN=postgresql://aivfs:aivfs@localhost:5432/aivfs

Start a local server with the Docker Compose fixture::

    docker compose -f tests/integration/docker-compose.yaml up -d postgres

The whole module is skipped when ``asyncpg`` is not installed, the DSN is unset, or the
server is unreachable, so the default test run stays green without a database.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import os
import re

from hypothesis import HealthCheck, given, settings, strategies as st
import pytest
import pytest_asyncio
from tests import native_candidate_contract, store_collection_contract, transaction_contract
from tests.integration._postgres import migrated_database
from tests.native_search_harness import native_search
from tests.store_builders import create_file, make_version, utc_now
from tests.store_probes import set_search_meta
from ulid import ULID

from vfs.errors import ConflictError
from vfs.models import AuditEvent, FileMeta, FullTextMatchMode, Permission, SearchType, VersionMeta

_DSN = os.environ.get("AIVFS_TEST_POSTGRES_DSN")

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("asyncpg") is None or not _DSN,
    reason="requires asyncpg and AIVFS_TEST_POSTGRES_DSN pointing at a reachable PostgreSQL server",
)


@pytest_asyncio.fixture(scope="session")
async def worker_dsn():
    """Yield a DSN for this xdist worker's own migrated PostgreSQL database.

    The database lives for the whole worker session; ``pg_store`` empties its tables before
    each test.  The configured role must have ``CREATEDB`` (the default superuser does).
    """
    async with migrated_database("metadata") as dsn:
        yield dsn


@pytest_asyncio.fixture
async def pg_store(worker_dsn):
    """A connected PostgresMetadataStore over emptied tables in the worker's migrated DB.

    The schema comes from ``alembic upgrade head`` once per worker database (see
    ``worker_dsn``), so the PostgreSQL-only indexes exist; truncating every table before each
    test isolates reruns. This is safe because each worker owns its own
    ``aivfs_metadata_<worker>`` database; we never touch the tables of the original DSN's database.
    """
    from sqlalchemy import text

    from vfs.stores.postgres_metadata import PostgresMetadataStore
    from vfs.stores.schema import metadata

    store = PostgresMetadataStore(worker_dsn)
    await store.initialize()
    table_names = ", ".join(f'"{table.name}"' for table in metadata.sorted_tables)
    async with store._engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {table_names} CASCADE"))

    yield store
    await store.close()


@pytest_asyncio.fixture
async def sqlite_nts():
    """An in-memory SQLite ``NativeTextSearch`` alongside ``pg_store`` for cross-backend tests.

    Mirrors the construction in ``tests/unit/test_native_text_search.py``: build a
    ``SQLiteMetadataStore(":memory:")``, initialize it, and yield its ``native_text_search()``
    capability.  Skips cleanly when the SQLite build lacks the FTS5 trigram tokenizer.
    """
    from vfs.stores.sqlite_metadata import SQLiteMetadataStore

    store = SQLiteMetadataStore(":memory:")
    await store.initialize()
    nts = store.native_text_search()
    if nts is None:
        await store.close()
        pytest.skip("FTS5 trigram tokenizer not available (SQLite < 3.34)")
    yield nts
    await store.close()


@pytest.mark.asyncio
async def test_round_trip_jsonb(pg_store):
    """PostgresAdapterRoundTrip: file + version with non-empty search_meta, an audit event
    with non-empty detail, and a permission with operations all round-trip via JSONB."""
    now = utc_now()
    search_meta = {"lang": "python", "tags": ["a", "b"], "nested": {"score": 0.5}}
    file_meta = await create_file(pg_store, ns="ns1", path="/src/a.py")
    version = VersionMeta(
        id=str(ULID()),
        file_id=file_meta.id,
        namespace_id="ns1",
        version_number=1,
        content_hash="hash1",
        size=42,
        created_at=now,
        created_by="principal1",
        search_meta=search_meta,
    )
    await pg_store.put_version(version=version, expected_version=None)

    file_meta = await pg_store.get_file(namespace_id="ns1", path="/src/a.py")
    assert file_meta is not None
    assert file_meta.path == "/src/a.py"
    assert file_meta.current_version_number == 1

    fetched_version = await pg_store.get_version(file_id=file_meta.id, version_number=1)
    assert fetched_version is not None
    assert fetched_version.search_meta == search_meta

    detail = {"reason": "manual", "fields": [1, 2, 3], "meta": {"k": "v"}}
    event = AuditEvent(
        event_id=str(ULID()),
        timestamp=now,
        namespace_id="ns1",
        principal_id="principal1",
        operation="write",
        path="/src/a.py",
        version_id=version.id,
        detail=detail,
    )
    await pg_store.append_audit_event(event=event)

    # Read the audit detail back through SQLAlchemy Core for a typed JSONB round-trip.
    from sqlalchemy import select

    from vfs.stores.schema import audit_events

    async with pg_store._operation():
        detail_row = (
            await pg_store._db.execute(select(audit_events.c.detail).where(audit_events.c.event_id == event.event_id))
        ).first()
    assert detail_row is not None
    assert detail_row[0] == detail

    permission = Permission(
        id=str(ULID()),
        principal_id="principal1",
        namespace_id="ns1",
        path_prefix="/src/",
        operations={"read", "write"},
        created_at=now,
    )
    await pg_store.set_permission(permission=permission)
    assert (
        await pg_store.check_permission(
            principal_id="principal1", namespace_id="ns1", path="/src/a.py", operation="read"
        )
        is True
    )
    assert (
        await pg_store.check_permission(
            principal_id="principal1", namespace_id="ns1", path="/src/a.py", operation="write"
        )
        is True
    )
    assert (
        await pg_store.check_permission(
            principal_id="principal1", namespace_id="ns1", path="/src/a.py", operation="delete"
        )
        is False
    )


@pytest.mark.asyncio
async def test_read_leaves_no_open_transaction(pg_store):
    await store_collection_contract.check_sql_read_leaves_no_open_transaction(pg_store)


@pytest.mark.asyncio
async def test_cas_conflict_at_write_site(pg_store):
    """CASConflictDetected: a file advanced to version 5 rejects put_version(expected=3),
    leaves the pointer at 5, and inserts no orphan version row."""
    file_meta = await create_file(pg_store, ns="ns1", path="/a.py")
    for i in range(1, 6):
        version = VersionMeta(
            id=str(ULID()),
            file_id=file_meta.id,
            namespace_id="ns1",
            version_number=i,
            content_hash=f"h{i}",
            size=10,
            created_at=utc_now(),
            created_by="principal1",
        )
        await pg_store.put_version(version=version, expected_version=None if i == 1 else i - 1)

    stale = VersionMeta(
        id=str(ULID()),
        file_id=file_meta.id,
        namespace_id="ns1",
        version_number=6,
        content_hash="h6",
        size=10,
        created_at=utc_now(),
        created_by="principal1",
    )
    with pytest.raises(ConflictError):
        await pg_store.put_version(version=stale, expected_version=3)

    refreshed_file = await pg_store.get_file(namespace_id="ns1", path="/a.py")
    assert refreshed_file.current_version_number == 5
    versions = (await pg_store.list_versions(file_id=file_meta.id, limit=100))[0]
    assert len(versions) == 5
    assert stale.id not in {v.id for v in versions}


@pytest.mark.asyncio
async def test_transaction_rollback_on_error(pg_store):
    """TransactionRollbackOnError: a write inside a block that raises is not visible afterward."""
    await transaction_contract.check_transaction_atomicity(pg_store)


@pytest_asyncio.fixture
async def other_pg_store(worker_dsn, pg_store):
    """A second PostgresMetadataStore over ``pg_store``'s database, as a second process would hold it."""
    from vfs.stores.postgres_metadata import PostgresMetadataStore

    store = PostgresMetadataStore(worker_dsn)
    await store.initialize()
    yield store
    await store.close()


@pytest.mark.asyncio
async def test_contract_no_lost_update_on_locked_record(pg_store, other_pg_store):
    await transaction_contract.check_no_lost_update_on_locked_record(pg_store, other_store=other_pg_store)


@pytest.mark.asyncio
async def test_locked_record_makes_other_writer_wait(pg_store, other_pg_store):
    """LockedPostgresRecordWaits: another writer's change to a locked file waits until the transaction ends."""
    from pyleak import no_task_leaks
    import sqlalchemy as sa

    created = await create_file(pg_store, ns="ns1", path="/locked.md")
    await pg_store.put_version(version=make_version("ns1", file_id=created.id, num=1), expected_version=0)
    block_has_locked = asyncio.Event()
    release_block = asyncio.Event()
    other_updating = asyncio.Event()

    def note_update(_conn, _cursor, statement, *_args) -> None:
        # Fires before the statement runs, so the event is set before the UPDATE waits on the row lock.
        if statement.lstrip().upper().startswith("UPDATE FILES"):
            other_updating.set()

    sa.event.listen(other_pg_store._engine.sync_engine, "before_cursor_execute", note_update)

    async def block() -> None:
        async with pg_store.transaction():
            await pg_store.lock_files_for_update(file_ids=[created.id])
            block_has_locked.set()
            await release_block.wait()

    async def other_writer() -> None:
        await block_has_locked.wait()
        await other_pg_store.put_version(
            version=make_version("ns1", file_id=created.id, num=2, content_hash="other"), expected_version=1
        )

    async with no_task_leaks(action="raise"):
        block_task = asyncio.create_task(block())
        other_task = asyncio.create_task(other_writer())
        await asyncio.wait_for(other_updating.wait(), timeout=10)
        await asyncio.sleep(0.2)
        other_waited = not other_task.done()
        release_block.set()
        await asyncio.wait_for(asyncio.gather(block_task, other_task), timeout=10)

    assert other_waited
    assert (await pg_store.get_file_by_id(file_id=created.id)).current_version_number == 2


@pytest.mark.asyncio
async def test_set_name_duplicate_raises_conflict_and_store_stays_usable(pg_store):
    """A different entity claiming an existing display name raises ConflictError and the
    store stays usable afterward against a live asyncpg connection. This exercises the
    real-IntegrityError recovery path: the failed INSERT aborts the asyncpg transaction,
    so set_name must roll back before the store can serve further requests."""
    await store_collection_contract.check_set_name_duplicate_raises_conflict_and_store_stays_usable(pg_store)


@pytest.mark.asyncio
async def test_set_permission_rejects_a_non_canonical_prefix(pg_store):
    await store_collection_contract.check_set_permission_rejects_a_non_canonical_prefix(pg_store)


# ---------------------------------------------------------------------------
# NativeTextSearch (pg_trgm + tsvector) tests
# ---------------------------------------------------------------------------


def _ch(text: str) -> str:
    """Deterministic content-hash for test text (SHA-256 hex)."""
    return hashlib.sha256(text.encode()).hexdigest()


def _search_meta_entry(path: str, *, content_hash: str):
    """Build a minimal SearchMetaEntry for the native-search harness."""
    from vfs.search._types import SearchMetaEntry

    return SearchMetaEntry(
        path=path,
        content_hash=content_hash,
        size=len(content_hash),
        updated_at=utc_now(),
        version_number=1,
    )


class TestPostgresNativeTextSearch:
    """NativeTextSearch capability integration tests for PostgreSQL.

    Covers regex (pg_trgm), fulltext (tsvector + ts_rank), delete_text_artifacts,
    and the brute-force equivalence contract (including trigram-unfriendly ``[0-9]+``
    and alternation patterns).

    All tests skip cleanly when ``asyncpg`` is missing, ``AIVFS_TEST_POSTGRES_DSN`` is
    unset, or the server is unreachable (inherited from the module-level ``pytestmark``).
    """

    @pytest.mark.asyncio
    async def test_index_produces_ready_external_artifact(self, pg_store):
        """IndexOnWriteProducesExternalArtifact (Postgres): index_text returns a ready external artifact."""
        nts = pg_store.native_text_search()
        ch = _ch("hello postgres world")
        artifact = await nts.index_text(
            version_id=str(ULID()), content_hash=ch, params_hash=nts.params_hash, text="hello postgres world"
        )

        assert artifact.status == "ready"
        assert artifact.storage == "external"
        assert artifact.provider_key == nts.provider_key
        assert artifact.content_hash == ch
        assert artifact.artifact_ref is not None
        assert artifact.provider_version == "2", "index_text must stamp provider_version '2'"

    @pytest.mark.asyncio
    async def test_short_term_fulltext_is_representable(self, pg_store):
        """ShortTermFulltextIsRepresentable (Postgres): the 2-char term ``s3`` matches exactly.

        The non-stemming ``'simple'`` config has no trigram floor, so ``s3`` is a first-class
        token rather than degenerating to an empty constraint.
        """
        nts = pg_store.native_text_search()
        ch_s3 = _ch("deploy to s3")
        ch_archive = _ch("deploy to archive")
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch_s3, params_hash=nts.params_hash, text="deploy to s3"
        )
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch_archive, params_hash=nts.params_hash, text="deploy to archive"
        )

        entries = [
            _search_meta_entry("/deploy.txt", content_hash=ch_s3),
            _search_meta_entry("/archive.txt", content_hash=ch_archive),
        ]
        for mode in (FullTextMatchMode.ALL, FullTextMatchMode.ANY):
            response = await native_search(
                nts, query="s3", search_type=SearchType.FULLTEXT, entries=entries, match_mode=mode
            )
            assert {r.path for r in response} == {"/deploy.txt"}, (
                f"mode={mode}: 's3' must match only the document containing it"
            )

    @pytest.mark.asyncio
    async def test_fulltext_matches_whole_words_not_substrings(self, pg_store):
        """FulltextMatchesWholeWordsNotSubstrings (Postgres): FULLTEXT 'cat' does NOT match 'category'."""
        nts = pg_store.native_text_search()
        ch = _ch("this is a category of things")
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch, params_hash=nts.params_hash, text="this is a category of things"
        )

        entries = [_search_meta_entry("/cat.txt", content_hash=ch)]
        response = await native_search(nts, query="cat", search_type=SearchType.FULLTEXT, entries=entries)
        assert response == [], "non-stemming 'simple' matches whole words — 'cat' must not match 'category'"

    @pytest.mark.asyncio
    async def test_two_derived_representations_single_write(self, pg_store):
        """TwoDerivedRepresentationsPerBackend (Postgres): one index_text serves both modalities.

        A single `index_text` makes the content matchable by REGEX (pg_trgm substring) AND by
        FULLTEXT (`'simple'` tsvector), including the sub-trigram term `s3` — no second write.
        """
        nts = pg_store.native_text_search()
        ch = _ch("deploy to s3 bucket")
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch, params_hash=nts.params_hash, text="deploy to s3 bucket"
        )
        entries = [_search_meta_entry("/deploy.txt", content_hash=ch)]

        regex = await native_search(nts, query="deploy", search_type=SearchType.REGEX, entries=entries)
        fulltext = await native_search(nts, query="s3", search_type=SearchType.FULLTEXT, entries=entries)
        assert {r.path for r in regex} == {"/deploy.txt"}, "REGEX must match after a single index_text"
        assert {r.path for r in fulltext} == {"/deploy.txt"}, "FULLTEXT must match after the same index_text"

    @pytest.mark.asyncio
    async def test_index_text_in_version_transaction(self, pg_store):
        """IndexTextInVersionTransaction (Postgres): index_text rolls back with its enclosing txn."""
        nts = pg_store.native_text_search()
        ch = _ch("rolled back postgres text")
        entries = [_search_meta_entry("/rb.txt", content_hash=ch)]

        with pytest.raises(RuntimeError):
            async with pg_store.transaction():
                await nts.index_text(
                    version_id=str(ULID()),
                    content_hash=ch,
                    params_hash=nts.params_hash,
                    text="rolled back postgres text",
                )
                raise RuntimeError("force rollback")

        after = await native_search(nts, query="rolled", search_type=SearchType.REGEX, entries=entries)
        assert after == [], "text artifact must not persist after the enclosing transaction rolls back"

    @pytest.mark.asyncio
    async def test_regex_round_trip(self, pg_store):
        """AcceleratedRegexAvoidsBlobReads (Postgres): native regex returns the matching paths from the index."""
        nts = pg_store.native_text_search()
        ch_a = _ch("foo bar baz unique")
        ch_b = _ch("hello world test")
        ch_c = _ch("no numbers here at all")

        await nts.index_text(
            version_id=str(ULID()), content_hash=ch_a, params_hash=nts.params_hash, text="foo bar baz unique"
        )
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch_b, params_hash=nts.params_hash, text="hello world test"
        )
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch_c, params_hash=nts.params_hash, text="no numbers here at all"
        )

        entries = [
            _search_meta_entry("/a.txt", content_hash=ch_a),
            _search_meta_entry("/b.txt", content_hash=ch_b),
            _search_meta_entry("/c.txt", content_hash=ch_c),
        ]
        response = await native_search(nts, query="foo", search_type=SearchType.REGEX, entries=entries)

        assert {r.path for r in response} == {"/a.txt"}

    @pytest.mark.asyncio
    async def test_fulltext_ranked_results(self, pg_store):
        """RankedFulltext (Postgres): ts_rank orders higher-frequency matches above lower-frequency ones."""
        nts = pg_store.native_text_search()
        ch_high = _ch("python python python python high frequency")
        ch_low = _ch("python appears once only here low")
        # Must not contain the query token at all.
        ch_none = _ch("java scala kotlin rust go")

        await nts.index_text(
            version_id=str(ULID()),
            content_hash=ch_high,
            params_hash=nts.params_hash,
            text="python python python python high frequency",
        )
        await nts.index_text(
            version_id=str(ULID()),
            content_hash=ch_low,
            params_hash=nts.params_hash,
            text="python appears once only here low",
        )
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch_none, params_hash=nts.params_hash, text="java scala kotlin rust go"
        )

        entries = [
            _search_meta_entry("/high.txt", content_hash=ch_high),
            _search_meta_entry("/low.txt", content_hash=ch_low),
            _search_meta_entry("/none.txt", content_hash=ch_none),
        ]
        response = await native_search(nts, query="python", search_type=SearchType.FULLTEXT, entries=entries)

        paths = {r.path for r in response}
        assert "/none.txt" not in paths, "document without the term 'python' must be excluded"
        assert {"/high.txt", "/low.txt"} <= paths

        scores = {r.path: r.score for r in response}
        if "/high.txt" in scores and "/low.txt" in scores:
            assert scores["/high.txt"] >= scores["/low.txt"], (
                f"high-frequency doc score {scores['/high.txt']:.4f} must be >= "
                f"low-frequency doc score {scores['/low.txt']:.4f}"
            )

    @pytest.mark.asyncio
    async def test_fulltext_match_any_ranks_union(self, pg_store):
        """FulltextMatchAnyRanksUnion (Postgres): mode=ANY returns the union, both-terms doc ranks first.

        Corpus: "hello world" (matches one term) and "hello s3 bucket" (matches both).
        Query "hello s3" in mode=ANY returns both; the both-terms doc ranks above the
        one-term doc.  The ``'simple'`` config makes the two-character term ``s3`` a
        first-class token — no trigram floor.
        """
        nts = pg_store.native_text_search()
        ch_one = _ch("hello world")
        ch_both = _ch("hello s3 bucket")
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch_one, params_hash=nts.params_hash, text="hello world"
        )
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch_both, params_hash=nts.params_hash, text="hello s3 bucket"
        )

        entries = [
            _search_meta_entry("/one.txt", content_hash=ch_one),
            _search_meta_entry("/both.txt", content_hash=ch_both),
        ]
        response = await native_search(
            nts, query="hello s3", search_type=SearchType.FULLTEXT, entries=entries, match_mode=FullTextMatchMode.ANY
        )

        paths = [r.path for r in response]
        assert set(paths) == {"/one.txt", "/both.txt"}, "ANY mode must return the union of per-term matches"
        assert paths.index("/both.txt") < paths.index("/one.txt"), (
            f"both-terms doc must rank above one-term doc; got order {paths}"
        )

    @pytest.mark.asyncio
    async def test_fulltext_match_all_requires_every_term(self, pg_store):
        """FulltextMatchAllRequiresEveryTerm (Postgres): mode=ALL returns only docs with every term.

        Same ``s3`` corpus as the ANY test; query "hello s3" in mode=ALL returns only the
        both-terms doc ("hello world" lacks "s3").
        """
        nts = pg_store.native_text_search()
        ch_one = _ch("hello world")
        ch_both = _ch("hello s3 bucket")
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch_one, params_hash=nts.params_hash, text="hello world"
        )
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch_both, params_hash=nts.params_hash, text="hello s3 bucket"
        )

        entries = [
            _search_meta_entry("/one.txt", content_hash=ch_one),
            _search_meta_entry("/both.txt", content_hash=ch_both),
        ]
        response = await native_search(
            nts, query="hello s3", search_type=SearchType.FULLTEXT, entries=entries, match_mode=FullTextMatchMode.ALL
        )

        assert {r.path for r in response} == {"/both.txt"}, "ALL mode must require every query term"

    @pytest.mark.asyncio
    async def test_ranked_fulltext_any_mode(self, pg_store):
        """RankedFulltextAnyMode (Postgres): a both-terms doc ranks above a one-term doc in ANY mode."""
        nts = pg_store.native_text_search()
        ch_both = _ch("hello s3 bucket")
        ch_one = _ch("hello world")
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch_both, params_hash=nts.params_hash, text="hello s3 bucket"
        )
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch_one, params_hash=nts.params_hash, text="hello world"
        )

        entries = [
            _search_meta_entry("/both.txt", content_hash=ch_both),
            _search_meta_entry("/one.txt", content_hash=ch_one),
        ]
        response = await native_search(
            nts, query="hello s3", search_type=SearchType.FULLTEXT, entries=entries, match_mode=FullTextMatchMode.ANY
        )

        paths = [r.path for r in response]
        assert set(paths) == {"/both.txt", "/one.txt"}
        assert paths.index("/both.txt") < paths.index("/one.txt"), (
            f"doc matching both terms must rank above doc matching one term; got {paths}"
        )
        scores = {r.path: r.score for r in response}
        assert scores["/both.txt"] >= scores["/one.txt"], (
            f"both-terms ts_rank {scores['/both.txt']:.4f} must be >= one-term {scores['/one.txt']:.4f}"
        )

    @pytest.mark.asyncio
    async def test_fulltext_single_term_any_equals_all(self, pg_store):
        """Single-term degenerate case (Postgres): one-term ANY == one-term ALL result set.

        With a single term the ANY construction reduces to one plainto_tsquery call —
        identical to ALL — so both modes return the same documents.
        """
        nts = pg_store.native_text_search()
        ch_hit = _ch("hello s3 bucket")
        ch_miss = _ch("java scala kotlin")
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch_hit, params_hash=nts.params_hash, text="hello s3 bucket"
        )
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch_miss, params_hash=nts.params_hash, text="java scala kotlin"
        )

        entries = [
            _search_meta_entry("/hit.txt", content_hash=ch_hit),
            _search_meta_entry("/miss.txt", content_hash=ch_miss),
        ]

        any_resp = await native_search(
            nts, query="hello", search_type=SearchType.FULLTEXT, entries=entries, match_mode=FullTextMatchMode.ANY
        )
        all_resp = await native_search(
            nts, query="hello", search_type=SearchType.FULLTEXT, entries=entries, match_mode=FullTextMatchMode.ALL
        )

        assert {r.path for r in any_resp} == {"/hit.txt"}
        assert {r.path for r in any_resp} == {r.path for r in all_resp}, (
            "single-term ANY must match single-term ALL result set"
        )

    @pytest.mark.asyncio
    async def test_delete_text_artifacts_by_content_hash(self, pg_store):
        """delete_text_artifacts(content_hashes) removes indexed content so subsequent search returns nothing."""
        nts = pg_store.native_text_search()
        ch = _ch("delete me postgres content")
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch, params_hash=nts.params_hash, text="delete me postgres content"
        )

        entries = [_search_meta_entry("/del.txt", content_hash=ch)]

        before = await native_search(nts, query="delete", search_type=SearchType.REGEX, entries=entries)
        assert {r.path for r in before} == {"/del.txt"}, "must match before deletion"

        await nts.delete_text_artifacts(content_hashes=[ch], retired_params_hashes=[])

        after = await native_search(nts, query="delete", search_type=SearchType.REGEX, entries=entries)
        assert after == [], "must return nothing after content-hash deletion"

    @pytest.mark.asyncio
    async def test_delete_text_artifacts_retired_params_hash(self, pg_store):
        """delete_text_artifacts(retired_params_hashes=[...]) sweeps all records with that params_hash."""
        nts = pg_store.native_text_search()
        old_params = "oldparamshash1234"
        ch = _ch("retiring this profile content")

        # Index under a synthetic old params_hash.
        await nts.index_text(
            version_id=str(ULID()), content_hash=ch, params_hash=old_params, text="retiring this profile content"
        )

        # The entry was indexed under old_params — visible when queried with old_params manually.
        # Retire the old params_hash.
        await nts.delete_text_artifacts(content_hashes=[], retired_params_hashes=[old_params])

        # After retirement, querying the NTS (which uses nts.params_hash) returns nothing for this ch.
        entries = [_search_meta_entry("/retired.txt", content_hash=ch)]
        after = await native_search(nts, query="retiring", search_type=SearchType.REGEX, entries=entries)
        assert after == [], "retired-params records must be deleted"

    @pytest.mark.asyncio
    async def test_live_referenced_content_never_swept(self, pg_store, tmp_path):
        """LiveReferencedContentNeverSwept (Postgres): GC honors a live reference under a real transaction.

        The reference check and the text-artifact deletion run in one BaseSqlMetadataStore
        transaction (the same path SQLite uses), so a live-referenced content_hash keeps both its
        blob and its text artifacts.
        """
        from vfs.config import VFSConfig
        from vfs.gc import GarbageCollector
        from vfs.stores.local_blob import LocalFSBlobStore

        nts = pg_store.native_text_search()
        blob_store = LocalFSBlobStore(tmp_path / "blobs")

        content = b"keep me alive"
        content_hash = _ch("keep me alive")
        await blob_store.put(content_hash=content_hash, data=content)
        await nts.index_text(
            version_id=str(ULID()), content_hash=content_hash, params_hash=nts.params_hash, text=content.decode()
        )

        # A live (non-tombstone) version references the content.
        file_meta = await create_file(pg_store, ns="ns", path="/live.txt")
        v = VersionMeta(
            id=str(ULID()),
            file_id=file_meta.id,
            namespace_id="ns",
            version_number=1,
            content_hash=content_hash,
            size=len(content),
            created_at=utc_now(),
            created_by="tester",
        )
        await pg_store.put_version(version=v, expected_version=None)
        assert await pg_store.has_version_references(content_hash=content_hash)

        gc = GarbageCollector(pg_store, blob_store=blob_store, config=VFSConfig(audit_log_enabled=False))
        result = await gc.run()

        assert result.blobs_reclaimed == 0, "a live-referenced hash must not be swept"
        assert await blob_store.get(content_hash=content_hash) == content, (
            "blob for a live-referenced hash must survive"
        )
        # The text artifact must survive too — search still finds the content.
        entry = _search_meta_entry("/live.txt", content_hash=content_hash)
        resp = await native_search(nts, query="keep", search_type=SearchType.REGEX, entries=[entry])
        assert {r.path for r in resp} == {"/live.txt"}, "text artifact must survive GC"

    @pytest.mark.asyncio
    async def test_result_set_equivalent_to_brute_force(self, pg_store):
        """ResultSetEquivalentToBruteForce (Postgres leg): regex NTS and Python brute-force agree.

        Depends only on ``pg_store``: it is independent
        of the SQLite word-index fixture, so it runs even if cross-backend FULLTEXT setup
        skips.  Patterns include:
        - ``[0-9]+``: trigram-unfriendly — exercises sequential-scan fallback.
        - ``foo|barbaz``: alternation — GIN trigram index must not prune one branch.
        - ``cat|dogs``: two-branch alternation.
        - ``\\|``: escaped pipe matches literal ``|`` character.
        - ``order``: ordinary literal.
        """
        nts = pg_store.native_text_search()

        documents = {
            "/digits.txt": "order 42 received on day 7",
            "/nodigits.txt": "no numbers here",
            "/mixed.txt": "version 3 of the spec has 12 items",
            "/alpha.txt": "only alphabetic content here",
            "/has_foo.txt": "this document contains foo only",
            "/has_barbaz.txt": "this document contains barbaz only",
            "/has_cat.txt": "the cat sat on the mat",
            "/has_dogs.txt": "dogs are friendly animals",
            "/has_pipe.txt": "a|b pipe character present",
        }

        entries = []
        for path, text in documents.items():
            ch = _ch(text)
            await nts.index_text(version_id=str(ULID()), content_hash=ch, params_hash=nts.params_hash, text=text)
            entries.append(_search_meta_entry(path, content_hash=ch))

        patterns = [
            r"[0-9]+",  # trigram-unfriendly: no extractable literal trigrams
            r"order",  # plain literal
            r"foo|barbaz",  # alternation: must not false-negative foo-only documents
            r"cat|dogs",  # alternation: two branches
            r"\|",  # escaped pipe: literal '|', not alternation
        ]

        for pattern in patterns:
            response = await native_search(nts, query=pattern, search_type=SearchType.REGEX, entries=entries)
            pg_paths = {r.path for r in response}

            brute_paths = {p for p, text in documents.items() if re.search(pattern, text)}

            assert pg_paths == brute_paths, f"pattern {pattern!r}: Postgres={pg_paths} != brute-force={brute_paths}"

    @pytest.mark.asyncio
    async def test_all_mode_coherent_across_backends(self, pg_store, sqlite_nts):
        """AllModeCoherentAcrossBackends: SQLite and Postgres agree on the ALL path set.

        Over a portable-term corpus (whole words ``unicode61`` and ``'simple'`` segment
        identically, including the sub-trigram term ``s3``) the same ``mode=ALL`` query
        returns the same path set on both native backends.  Asserted as a sanity check on
        the portable corpus, not as a guaranteed-identical contract for arbitrary input.
        """
        from pyleak import no_task_leaks

        pg_nts = pg_store.native_text_search()

        documents = {
            "/world.txt": "hello world",  # matches "hello" only → excluded by ALL
            "/s3.txt": "hello s3 bucket",  # matches both "hello" and "s3"
            "/other.txt": "random python content",  # matches neither
        }
        entries = []
        for path, text in documents.items():
            ch = _ch(text)
            await pg_nts.index_text(version_id=str(ULID()), content_hash=ch, params_hash=pg_nts.params_hash, text=text)
            await sqlite_nts.index_text(
                version_id=str(ULID()), content_hash=ch, params_hash=sqlite_nts.params_hash, text=text
            )
            entries.append(_search_meta_entry(path, content_hash=ch))

        async with no_task_leaks(action="raise"):
            pg_ft = await native_search(
                pg_nts,
                query="hello s3",
                search_type=SearchType.FULLTEXT,
                entries=entries,
                match_mode=FullTextMatchMode.ALL,
            )
            sqlite_ft = await native_search(
                sqlite_nts,
                query="hello s3",
                search_type=SearchType.FULLTEXT,
                entries=entries,
                match_mode=FullTextMatchMode.ALL,
            )

        assert {r.path for r in pg_ft} == {r.path for r in sqlite_ft} == {"/s3.txt"}, (
            f"ALL-mode FULLTEXT path set must match across backends; "
            f"pg={ {r.path for r in pg_ft} } sqlite={ {r.path for r in sqlite_ft} }"
        )

    @pytest.mark.asyncio
    async def test_any_mode_coherent_across_backends(self, pg_store, sqlite_nts):
        """AnyModeCoherentAcrossBackends: SQLite and Postgres agree on the ANY path set.

        Brute-force does NOT participate (there is no single-pass ranked-OR baseline); this
        compares the two native backends only.  Over a portable-term corpus (including the
        sub-trigram term ``s3``) one doc matches both query terms, one matches each single
        term, and one matches neither, so the ANY union is non-trivial.  Asserts an identical
        path set across backends (sanity check on the portable corpus) and that the
        both-terms doc outranks each one-term doc on each backend independently — scores are
        NOT compared across backends (BM25 vs ts_rank differ).
        """
        from pyleak import no_task_leaks

        pg_nts = pg_store.native_text_search()

        documents = {
            "/both.txt": "hello s3 bucket",  # matches both "hello" and "s3"
            "/hello.txt": "hello world",  # matches "hello" only
            "/s3.txt": "s3 storage system",  # matches "s3" only
            "/none.txt": "random python content",  # matches neither
        }

        entries = []
        for path, text in documents.items():
            ch = _ch(text)
            await pg_nts.index_text(version_id=str(ULID()), content_hash=ch, params_hash=pg_nts.params_hash, text=text)
            await sqlite_nts.index_text(
                version_id=str(ULID()), content_hash=ch, params_hash=sqlite_nts.params_hash, text=text
            )
            entries.append(_search_meta_entry(path, content_hash=ch))

        # Act: run the same ANY-mode FULLTEXT query against both native backends.
        async with no_task_leaks(action="raise"):
            pg_resp = await native_search(
                pg_nts,
                query="hello s3",
                search_type=SearchType.FULLTEXT,
                entries=entries,
                match_mode=FullTextMatchMode.ANY,
            )
            sqlite_resp = await native_search(
                sqlite_nts,
                query="hello s3",
                search_type=SearchType.FULLTEXT,
                entries=entries,
                match_mode=FullTextMatchMode.ANY,
            )

        pg_paths = [r.path for r in pg_resp]
        sqlite_paths = [r.path for r in sqlite_resp]
        expected_union = {"/both.txt", "/hello.txt", "/s3.txt"}

        assert set(pg_paths) == set(sqlite_paths) == expected_union, (
            f"ANY-mode path set must be identical across backends; pg={set(pg_paths)} sqlite={set(sqlite_paths)}"
        )

        # Monotonic ordering, asserted per backend (scores not compared across backends).
        for label, paths in (("postgres", pg_paths), ("sqlite", sqlite_paths)):
            assert paths.index("/both.txt") < paths.index("/hello.txt"), (
                f"{label}: both-terms doc must rank above the hello-only doc; got {paths}"
            )
            assert paths.index("/both.txt") < paths.index("/s3.txt"), (
                f"{label}: both-terms doc must rank above the s3-only doc; got {paths}"
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "pattern",
        ["abcd{0,3}", "abcd{,3}", r"\x61bcd", "a{1,3}bcd", "abc|zzz", "[0-9]+ apples", r"[\]x]abc"],
    )
    async def test_regex_result_set_equals_brute_force_after_prune(self, pg_store, pattern):
        """ResultSetEquivalentToBruteForce with the literal prune, on patterns the prune must not mishandle."""
        from vfs.search._regex import compile_line_regex

        nts = pg_store.native_text_search()
        documents = {
            "/abc.txt": "abc",
            "/abcd.txt": "abcddd",
            "/aaabcd.txt": "aaabcd",
            "/zzz.txt": "zzz",
            "/apples.txt": "12 apples",
            "/bracket.txt": "]abc",
            "/other.txt": "unrelated",
        }
        entries = []
        for path, text in documents.items():
            ch = _ch(text)
            await nts.index_text(version_id=str(ULID()), content_hash=ch, params_hash=nts.params_hash, text=text)
            entries.append(_search_meta_entry(path, content_hash=ch))
        compiled = compile_line_regex(pattern)
        brute_force = {
            path for path, text in documents.items() if any(compiled.search(line) for line in text.splitlines())
        }

        response = await native_search(nts, query=pattern, search_type=SearchType.REGEX, entries=entries)

        assert {result.path for result in response} == brute_force


# --- pooling, fail-closed startup, rename CAS, blob fence, indexes, moves ---


def _file_meta(path: str) -> FileMeta:
    return FileMeta(
        namespace_id="ns1",
        path=path,
        current_version_id="",
        current_version_number=0,
        created_at=utc_now(),
        updated_at=utc_now(),
    )


@pytest.mark.asyncio
async def test_concurrent_creators_of_one_path_cannot_overwrite_the_winner(pg_store):
    """PathOwnedByOneFile under concurrency: B's ownership read runs before A commits, and
    B's insert then meets A's row; B must be refused, not update A's row with its values."""
    import asyncio

    from vfs.errors import DestinationExistsError

    winner = _file_meta("/x.md")
    loser = _file_meta("/x.md").model_copy(update={"current_version_id": "loser-version"})
    outcome: list[BaseException | None] = []

    async def second_creator():
        try:
            await pg_store.put_file(file=loser)
            outcome.append(None)
        except BaseException as exc:  # noqa: BLE001 — the test inspects the exception type
            outcome.append(exc)

    async with pg_store.transaction():
        await pg_store.put_file(file=winner)
        racer = asyncio.create_task(second_creator())
        await asyncio.sleep(0.5)  # B reads no owner, then waits on A's uncommitted row
    await racer

    assert isinstance(outcome[0], DestinationExistsError)
    stored = await pg_store.get_file(namespace_id="ns1", path="/x.md")
    assert (stored.id, stored.current_version_id) == (winner.id, "")


@pytest.mark.asyncio
async def test_concurrent_operations_use_multiple_connections(pg_store):
    """PooledConnections: one open transaction does not serialize other operations."""
    import asyncio

    await pg_store.put_file(file=_file_meta("/a.md"))
    transaction_open, release = asyncio.Event(), asyncio.Event()

    async def hold_transaction():
        async with pg_store.transaction():
            await pg_store.get_file(namespace_id="ns1", path="/a.md")
            transaction_open.set()
            await release.wait()

    holder = asyncio.create_task(hold_transaction())
    await transaction_open.wait()
    async with asyncio.timeout(10):
        stats = await asyncio.gather(*(pg_store.get_file(namespace_id="ns1", path="/a.md") for _ in range(20)))
    release.set()
    await holder

    assert all(stat is not None for stat in stats)


@pytest.mark.asyncio
async def test_initialize_does_not_run_ddl_on_postgres():
    """MetadataStoreProtocol: PostgreSQL startup verifies the migrated schema and creates nothing."""
    from sqlalchemy import text
    from tests.integration._postgres import migrated_database

    from vfs.stores.postgres_metadata import PostgresMetadataStore

    async with migrated_database("no_ddl") as dsn:
        setup = PostgresMetadataStore(dsn)
        await setup.initialize()
        async with setup._engine.begin() as conn:
            await conn.execute(text("DROP TABLE index_profiles"))
        await setup.close()

        store = PostgresMetadataStore(dsn)
        await store.initialize()
        async with store._engine.connect() as conn:
            recreated = await conn.scalar(text("SELECT to_regclass('index_profiles')"))
        await store.close()

    assert recreated is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "downgrade_sql",
    ["UPDATE alembic_version SET version_num = '0004_gc_and_index_tables'", "DROP TABLE alembic_version"],
    ids=["older-revision", "never-migrated"],
)
async def test_initialize_refuses_an_unmigrated_database(downgrade_sql):
    """MigratedSchemaRequired: PostgreSQL startup fails closed, with the migration command,
    when the schema is behind the required revision or was never migrated."""
    from sqlalchemy import text
    from tests.integration._postgres import migrated_database

    from vfs.stores.postgres_metadata import PostgresMetadataStore

    async with migrated_database("unmigrated") as dsn:
        setup = PostgresMetadataStore(dsn)
        await setup.initialize()
        async with setup._engine.begin() as conn:
            await conn.execute(text(downgrade_sql))
        await setup.close()

        store = PostgresMetadataStore(dsn)
        with pytest.raises(RuntimeError, match="ai-vfs-migrate"):
            await store.initialize()
        await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("start_revision", [None, "0004_gc_and_index_tables"], ids=["empty", "earlier-revision"])
async def test_ai_vfs_migrate_brings_postgres_to_the_required_revision(monkeypatch, start_revision):
    """PackagedMigrationsUpgradeDatabase: the migrate command upgrades an empty or older
    PostgreSQL database named by ``AIFS_METADATA_STORE_URI``, and the store then starts."""
    import asyncio

    from alembic import command
    from alembic.config import Config
    from sqlalchemy.engine import make_url
    from tests.integration._postgres import migrated_database

    from vfs.migrate import main
    from vfs.stores.postgres_metadata import PostgresMetadataStore

    async with migrated_database("migrate_cmd", migrate=False) as dsn:
        if start_revision is not None:
            older = Config()
            older.set_main_option("script_location", "vfs:migrations")
            older.attributes["database_url"] = (
                make_url(dsn).set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)
            )
            await asyncio.to_thread(command.upgrade, older, start_revision)
        monkeypatch.setenv("AIFS_METADATA_STORE_URI", dsn)
        monkeypatch.delenv("ALEMBIC_DB_URL", raising=False)

        with pytest.raises(SystemExit) as exit_info:
            await asyncio.to_thread(main, [])

        store = PostgresMetadataStore(dsn)
        await store.initialize()
        await store.close()

    assert exit_info.value.code == 0


@pytest.mark.asyncio
async def test_ai_vfs_migrate_refuses_an_unversioned_postgres_schema(monkeypatch, capsys):
    """UnversionedSchemaRefused: tables built without Alembic are left unchanged."""
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine
    from tests.integration._postgres import migrated_database

    from vfs.migrate import main
    from vfs.stores.schema import metadata

    async with migrated_database("migrate_unversioned", migrate=False) as dsn:
        engine = create_async_engine(make_url(dsn).set(drivername="postgresql+asyncpg"))
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
        monkeypatch.setenv("AIFS_METADATA_STORE_URI", dsn)
        monkeypatch.delenv("ALEMBIC_DB_URL", raising=False)

        with pytest.raises(SystemExit) as exit_info:
            await asyncio.to_thread(main, [])

        async with engine.connect() as conn:
            stamped = await conn.scalar(text("SELECT to_regclass('alembic_version')"))
        await engine.dispose()

    assert exit_info.value.code == 1
    assert stamped is None
    assert "alembic stamp 0002_search_text_artifacts" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_rename_cas_and_destination_exists(pg_store):
    """RenameCASOnSourcePath and RenameOntoOwnedPathIsDistinctError on PostgreSQL."""
    from vfs.errors import DestinationExistsError

    moving = _file_meta("/a.md")
    await pg_store.put_file(file=moving)
    await pg_store.put_file(file=_file_meta("/b.md"))

    with pytest.raises(ConflictError):
        async with pg_store.transaction():
            await pg_store.rename_file(file_id=moving.id, src="/not-its-path.md", dst="/c.md")
    with pytest.raises(DestinationExistsError):
        async with pg_store.transaction():
            await pg_store.rename_file(file_id=moving.id, src="/a.md", dst="/b.md")

    assert (await pg_store.get_file_by_id(file_id=moving.id)).path == "/a.md"


@pytest.mark.asyncio
async def test_retouch_fails_under_live_fence_and_succeeds_after_expiry(pg_store, worker_dsn):
    """ReviveDuringSweepNeverLoses write-sites: a fence owned by another store instance."""
    from datetime import timedelta

    from vfs.stores.postgres_metadata import PostgresMetadataStore

    collector = PostgresMetadataStore(worker_dsn)
    await collector.initialize()
    try:
        assert await pg_store.touch_blob(content_hash="hash") is True
        assert await collector.claim_blob_for_reclaim(
            content_hash="hash", owner="gc", ttl=timedelta(minutes=5), grace=timedelta(seconds=-1)
        )
        async with pg_store.transaction():
            assert await pg_store.retouch_blob_in_txn(content_hash="hash") is False

        # The owner's renewal with a negative ttl stands in for the fence running out.
        assert await collector.verify_and_renew_reclaim(content_hash="hash", owner="gc", ttl=timedelta(seconds=-1))
        async with pg_store.transaction():
            assert await pg_store.retouch_blob_in_txn(content_hash="hash") is True
        assert (
            await collector.verify_and_renew_reclaim(content_hash="hash", owner="gc", ttl=timedelta(minutes=5))
            is False
        )
    finally:
        await collector.close()


@pytest.mark.asyncio
async def test_fence_survives_gc_transaction_abort(pg_store):
    """BlobClaimFence: the fence is durable, so an aborted GC transaction leaves it in place."""
    from datetime import timedelta

    assert await pg_store.touch_blob(content_hash="hash") is True
    assert await pg_store.claim_blob_for_reclaim(
        content_hash="hash", owner="gc", ttl=timedelta(minutes=5), grace=timedelta(seconds=-1)
    )

    with pytest.raises(RuntimeError, match="abort"):
        async with pg_store.transaction():
            await pg_store.native_text_search().delete_text_artifacts(
                content_hashes=["hash"], retired_params_hashes=[]
            )
            raise RuntimeError("abort the GC transaction")

    assert await pg_store.touch_blob(content_hash="hash") is False


@pytest.mark.asyncio
async def test_claim_cas_rejects_recently_touched_hash(pg_store):
    """BlobClaimFence: the claim re-checks the grace window atomically."""
    from datetime import timedelta

    assert await pg_store.touch_blob(content_hash="hash") is True

    claimed = await pg_store.claim_blob_for_reclaim(
        content_hash="hash", owner="gc", ttl=timedelta(minutes=5), grace=timedelta(hours=1)
    )

    assert claimed is False
    assert await pg_store.touch_blob(content_hash="hash") is True


@pytest.mark.asyncio
async def test_list_dir_prefix_page_uses_byte_order_path_index(pg_store):
    """ParentPathColumnAndPaging: the byte-order path index serves the prefix range, the order, and the keyset."""
    import json

    from sqlalchemy import text

    async with pg_store._operation():
        await pg_store._db.execute(
            text(
                "INSERT INTO files (id, namespace_id, path, parent_path, current_version_id, "
                "current_version_number, created_at, updated_at, is_deleted) "
                "SELECT 'f' || n, 'ns1', '/dir-' || (n % 100) || '/file-' || n, '/dir-' || (n % 100), "
                "'', 0, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', false "
                "FROM generate_series(1, 20000) AS n"
            )
        )
        await pg_store._db.execute(text("ANALYZE files"))
    captured: list[tuple[str, object]] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "FROM files" in statement:
            captured.append((statement, parameters))

    from sqlalchemy import event

    event.listen(pg_store._engine.sync_engine, "before_cursor_execute", record)
    entries, _cursor = await pg_store.list_dir(namespace_id="ns1", directory="/dir-7/", recursive=True, limit=50)
    event.remove(pg_store._engine.sync_engine, "before_cursor_execute", record)

    [(statement, parameters)] = captured
    async with pg_store._engine.connect() as conn:
        raw = await conn.exec_driver_sql(f"EXPLAIN (FORMAT JSON) {statement}", parameters)
        plan = raw.scalar()
    assert len(entries) == 50
    assert "idx_files_ns_path_c" in json.dumps(plan)


@pytest.mark.asyncio
async def test_opposite_replace_moves_do_not_deadlock(tmp_path):
    """RenameIsPathCAS: concurrent ``/a -> /b`` and ``/b -> /a`` replace moves both finish.

    The identity-ordered pre-lock removes the lock cycle; a serialization failure is retried.
    Afterwards every file owns exactly one path.
    """
    import asyncio

    from tests.integration._postgres import migrated_database

    from vfs.config import VFSConfig
    from vfs.vfs import VFS

    async with migrated_database("opposite_moves") as dsn:
        vfs = VFS(
            VFSConfig(metadata_store_uri=dsn, blob_store_uri=f"file://{tmp_path / 'blobs'}/", otel_enabled=False)
        )
        await vfs.initialize()
        try:
            admin = await vfs.create_principal("mover")
            namespace = await vfs.create_namespace("moves", principal_id=admin.id)
            await vfs.bootstrap_admin(principal_id=admin.id, namespace_id=namespace.id)
            await vfs.grant(
                grantor_id=admin.id,
                grantee_id=admin.id,
                namespace_id=namespace.id,
                path_prefix="/",
                operations={"read", "write", "delete"},
            )
            for round_index in range(10):
                a, b = f"/r{round_index}/a.md", f"/r{round_index}/b.md"
                await vfs.write(a, namespace_id=namespace.id, data=b"a", principal_id=admin.id)
                await vfs.write(b, namespace_id=namespace.id, data=b"b", principal_id=admin.id)
                async with asyncio.timeout(30):
                    outcomes = await asyncio.gather(
                        vfs.move(namespace_id=namespace.id, src=a, dst=b, principal_id=admin.id, replace=True),
                        vfs.move(namespace_id=namespace.id, src=b, dst=a, principal_id=admin.id, replace=True),
                        return_exceptions=True,
                    )
                assert not [outcome for outcome in outcomes if isinstance(outcome, Exception)], outcomes
            listed, _ = await vfs._meta.list_dir(
                namespace_id=namespace.id, directory="/", recursive=True, include_trash=True, limit=10_000
            )
        finally:
            await vfs.close()

    paths_by_id: dict[str, list[str]] = {}
    for file in listed:
        paths_by_id.setdefault(file.id, []).append(file.path)
    assert all(len(paths) == 1 for paths in paths_by_id.values())
    assert len(listed) == 20


@pytest.mark.asyncio
async def test_postgres_straggler_fails_loud_and_accepted_profile_is_served(tmp_path):
    """AnyStragglerFailsLoud, MigrationInProgressServesBothProfiles, RetiredProfileIsStale on PostgreSQL.

    Drives ``vfs.search`` so the PostgreSQL branch of ``count_search_stragglers`` (JSONB
    extraction) decides freshness: a version indexed under an accepted previous profile is
    served, retiring that profile makes it a straggler, and a version with no artifact fails loud.
    """
    from tests.integration._postgres import migrated_database

    from vfs.config import VFSConfig
    from vfs.errors import ReindexRequiredError
    from vfs.vfs import VFS

    async with migrated_database("straggler_fails_loud") as dsn:
        vfs = VFS(
            VFSConfig(metadata_store_uri=dsn, blob_store_uri=f"file://{tmp_path / 'blobs'}/", otel_enabled=False)
        )
        await vfs.initialize()
        try:
            admin = await vfs.create_principal("searcher")
            namespace = await vfs.create_namespace("stragglers", principal_id=admin.id)
            await vfs.bootstrap_admin(principal_id=admin.id, namespace_id=namespace.id)
            await vfs.grant(
                grantor_id=admin.id,
                grantee_id=admin.id,
                namespace_id=namespace.id,
                path_prefix="/",
                operations={"read", "write"},
            )
            nts = vfs._meta.native_text_search()

            await vfs.write("/old.txt", namespace_id=namespace.id, data=b"shared phrase old", principal_id=admin.id)
            await vfs.index_profile_migrate(nts.provider_key, new_params_hash="profile-v2")
            during = (
                await vfs.search(
                    "shared phrase",
                    namespace_id=namespace.id,
                    scope="/",
                    search_type=SearchType.REGEX,
                    principal_id=admin.id,
                )
            ).items
            assert [result.path for result in during] == ["/old.txt"]

            await vfs.index_profile_retire(nts.provider_key, params_hash=nts.params_hash)
            with pytest.raises(ReindexRequiredError, match="reindex"):
                await vfs.search(
                    "shared phrase",
                    namespace_id=namespace.id,
                    scope="/",
                    search_type=SearchType.REGEX,
                    principal_id=admin.id,
                )

            await vfs.reindex(namespace.id)
            await vfs.write(
                "/straggler.txt", namespace_id=namespace.id, data=b"shared phrase new", principal_id=admin.id
            )
            straggler = await vfs._meta.get_file(namespace_id=namespace.id, path="/straggler.txt")
            await set_search_meta(vfs._meta, version_id=straggler.current_version_id, search_meta={})
            with pytest.raises(ReindexRequiredError, match="reindex"):
                await vfs.search(
                    "shared phrase",
                    namespace_id=namespace.id,
                    scope="/",
                    search_type=SearchType.REGEX,
                    principal_id=admin.id,
                )
        finally:
            await vfs.close()


@pytest.mark.asyncio
async def test_path_order_is_byte_order_under_non_c_locale():
    """PathOrderIsByteOrder, ChildrenUnicodeByteOrder: an ICU-collated database pages paths in byte order.

    The default collation of the test image (musl ``en_US.utf8``) already compares bytes, so
    the database is created with an ICU locale, which orders ``_x`` before ``a`` before ``B``.
    Each collection query that orders by path is checked one entry per page, so its keyset
    comparison is exercised as well as its ``ORDER BY``.
    """
    from tests.integration._postgres import ICU_COLLATION, migrated_database

    from vfs.stores.postgres_metadata import PostgresMetadataStore

    async with migrated_database("byte_order", create_options=ICU_COLLATION) as dsn:
        store = PostgresMetadataStore(dsn)
        await store.initialize()
        try:
            await store_collection_contract.check_path_order_is_byte_order(store)
            await store_collection_contract.check_list_children_order(store)
            await store_collection_contract.check_search_files_byte_order(store)
            await native_candidate_contract.check_visible_occurrences_byte_order(store)
        finally:
            await store.close()


# --- Collection-query contract (shared with the other store suites) ---


@pytest.mark.asyncio
async def test_list_dir_paged(pg_store):
    await store_collection_contract.check_list_dir_paged(pg_store)


@pytest.mark.asyncio
async def test_list_versions_paged(pg_store):
    await store_collection_contract.check_list_versions_paged(pg_store)


@pytest.mark.asyncio
async def test_list_versions_resumes_after_position(pg_store):
    await store_collection_contract.check_list_versions_resumes_after_position(pg_store)


@pytest.mark.asyncio
async def test_page_bound_counts_visible_entries(pg_store):
    await store_collection_contract.check_page_bound_counts_visible_entries(pg_store)


@pytest.mark.asyncio
async def test_children_page_bound_counts_visible_entries(pg_store):
    await store_collection_contract.check_children_page_bound_counts_visible_entries(pg_store)


@pytest.mark.asyncio
async def test_search_selection_paged(pg_store):
    await store_collection_contract.check_search_selection_paged(pg_store)


@pytest.mark.asyncio
async def test_list_search_files_excludes_tombstoned_current_version(pg_store):
    await store_collection_contract.check_list_search_files_excludes_tombstoned_current_version(pg_store)


@pytest.mark.asyncio
async def test_search_files_respect_parent_dir(pg_store):
    await store_collection_contract.check_search_files_respect_parent_dir(pg_store)


@pytest.mark.asyncio
async def test_list_children_paged(pg_store):
    await store_collection_contract.check_list_children_paged(pg_store)


@pytest.mark.asyncio
async def test_list_children_order(pg_store):
    await store_collection_contract.check_list_children_order(pg_store)


@pytest.mark.asyncio
async def test_search_files_byte_order(pg_store):
    await store_collection_contract.check_search_files_byte_order(pg_store)


# --- Native candidate contract (shared with the other relational store suite) ---


@pytest.mark.asyncio
async def test_regex_candidates_batched_in_stable_order(pg_store):
    await native_candidate_contract.check_regex_candidates_batched_in_stable_order(pg_store)


@pytest.mark.asyncio
async def test_regex_candidates_without_literal_admit_every_content(pg_store):
    await native_candidate_contract.check_regex_candidates_without_literal_admit_every_content(pg_store)


@pytest.mark.asyncio
async def test_fulltext_candidates_paged_in_rank_order(pg_store):
    await native_candidate_contract.check_fulltext_candidates_paged_in_rank_order(pg_store)


@pytest.mark.asyncio
async def test_candidates_limited_to_visible_scope(pg_store):
    await native_candidate_contract.check_candidates_limited_to_visible_scope(pg_store)


@pytest.mark.asyncio
async def test_candidates_limited_to_parent_dir(pg_store):
    await native_candidate_contract.check_candidates_limited_to_parent_dir(pg_store)


@pytest.mark.asyncio
async def test_candidates_prefer_serving_profile_and_accept_previous(pg_store):
    await native_candidate_contract.check_candidates_prefer_serving_profile_and_accept_previous(pg_store)


@pytest.mark.asyncio
async def test_accepted_params_hashes_follow_the_profile(pg_store):
    await native_candidate_contract.check_accepted_params_hashes_follow_the_profile(pg_store)


@settings(
    max_examples=15, deadline=None, suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture]
)
@given(
    texts=native_candidate_contract.FULLTEXT_TIE_TEXTS,
    mode=st.sampled_from(FullTextMatchMode),
    bound=st.integers(min_value=2, max_value=6),
)
@pytest.mark.asyncio
async def test_fulltext_walk_matches_one_shot(pg_store, texts, mode, bound):
    await native_candidate_contract.check_fulltext_walk_matches_one_shot(pg_store, texts=texts, mode=mode, bound=bound)


@pytest_asyncio.fixture
async def pg_vfs(tmp_path):
    """A VFS over a fresh, migrated Postgres metadata database."""
    from tests.integration._postgres import migrated_database

    from vfs.config import VFSConfig
    from vfs.vfs import VFS

    async with migrated_database("search_paging") as dsn:
        vfs = VFS(
            VFSConfig(metadata_store_uri=dsn, blob_store_uri=f"file://{tmp_path / 'blobs'}/", otel_enabled=False)
        )
        await vfs.initialize()
        try:
            yield vfs
        finally:
            await vfs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("search_type", [SearchType.REGEX, SearchType.FULLTEXT])
async def test_page_work_bounded_by_candidates(pg_vfs, monkeypatch, search_type):
    await native_candidate_contract.check_page_work_bounded_by_candidates(
        pg_vfs, monkeypatch=monkeypatch, search_type=search_type
    )


@pytest.mark.asyncio
async def test_literal_free_regex_pages_across_candidate_batches(pg_vfs):
    await native_candidate_contract.check_literal_free_regex_pages_across_candidate_batches(pg_vfs)


@pytest.mark.asyncio
@pytest.mark.parametrize("search_type", [SearchType.REGEX, SearchType.FULLTEXT])
async def test_straggler_between_pages_fails_loud(pg_vfs, search_type):
    """StragglerBetweenPagesFailsLoud on Postgres."""
    await native_candidate_contract.check_straggler_between_pages_fails_loud(pg_vfs, search_type=search_type)


@pytest.mark.asyncio
async def test_get_current_versions(pg_store):
    await store_collection_contract.check_get_current_versions(pg_store)


@pytest.mark.asyncio
async def test_list_reclaimable_versions_bounds_a_page_within_one_long_history(pg_store):
    await store_collection_contract.check_list_reclaimable_versions_bounds_a_page_within_one_long_history(pg_store)


@pytest.mark.asyncio
async def test_delete_versions_keeps_current_and_newest_content(pg_store):
    await store_collection_contract.check_delete_versions_keeps_current_and_newest_content(pg_store)


@pytest.mark.asyncio
async def test_get_version_latest(pg_store):
    await store_collection_contract.check_get_version_latest(pg_store)


@pytest.mark.asyncio
async def test_list_dir_excludes_deleted(pg_store):
    await store_collection_contract.check_list_dir_excludes_deleted(pg_store)


@pytest.mark.asyncio
async def test_rename_dir_refuses_an_occupied_destination_and_moves_nothing(pg_store):
    await store_collection_contract.check_rename_dir_refuses_an_occupied_destination_and_moves_nothing(pg_store)


@pytest.mark.asyncio
async def test_restore_from_trash_refuses_a_source_moved_concurrently(pg_store):
    await store_collection_contract.check_restore_from_trash_refuses_a_source_moved_concurrently(pg_store)


@pytest.mark.asyncio
async def test_displacement_cas_on_path_and_state(pg_store):
    await store_collection_contract.check_displacement_cas_on_path_and_state(pg_store)


@pytest.mark.asyncio
async def test_rename_refuses_a_deleted_file(pg_store):
    await store_collection_contract.check_rename_refuses_a_deleted_file(pg_store)


@pytest.mark.asyncio
async def test_rename_dir_into_an_ancestor_with_a_shadowed_name(pg_store):
    await store_collection_contract.check_rename_dir_into_an_ancestor_with_a_shadowed_name(pg_store)


@pytest.mark.asyncio
async def test_publish_conditioned_on_path_ownership(pg_store):
    await store_collection_contract.check_publish_conditioned_on_path_ownership(pg_store)


@pytest.mark.asyncio
async def test_every_argument_by_name(pg_store):
    await store_collection_contract.check_every_argument_by_name(pg_store)


@pytest.mark.asyncio
async def test_optional_argument_is_keyword_only(pg_store):
    await store_collection_contract.check_optional_argument_is_keyword_only(pg_store)


@pytest.mark.asyncio
async def test_child_listing_issues_one_statement_per_page(pg_vfs, monkeypatch):
    await store_collection_contract.check_child_listing_issues_one_statement_per_page(pg_vfs, monkeypatch=monkeypatch)


@pytest.mark.asyncio
async def test_vfs_close_closes_metadata_store(pg_vfs):
    """StoreClosedWithVfs (PostgreSQL): the store's ``close()`` ran once and the engine is disposed."""
    await store_collection_contract.check_vfs_close_closes_metadata_store(
        pg_vfs, released=lambda store: store._engine is None
    )


@pytest.mark.asyncio
async def test_visible_occurrences_paged(pg_store):
    await native_candidate_contract.check_visible_occurrences_paged(pg_store)


@pytest.mark.asyncio
async def test_count_stragglers_respects_parent_dir(pg_store):
    await native_candidate_contract.check_count_stragglers_respects_parent_dir(pg_store)


@pytest.mark.asyncio
async def test_count_stragglers_ignores_hidden_files(pg_store):
    await native_candidate_contract.check_count_stragglers_ignores_hidden_files(pg_store)


@pytest.mark.asyncio
async def test_straggler_count_matches_freshness(pg_store):
    await native_candidate_contract.check_count_stragglers_matches_freshness(pg_store)


@pytest.mark.asyncio
async def test_artifact_update_keeps_other_provider_keys(pg_store):
    await store_collection_contract.check_artifact_update_keeps_other_provider_keys(pg_store)


@pytest.mark.asyncio
async def test_artifact_key_kept_exactly(pg_store):
    await store_collection_contract.check_artifact_key_kept_exactly(pg_store)


@pytest.mark.asyncio
async def test_offset_timestamp_stored_as_utc(pg_store):
    await store_collection_contract.check_offset_timestamp_stored_as_utc(pg_store)


@pytest.mark.asyncio
async def test_returned_timestamps_are_utc(pg_vfs):
    await store_collection_contract.check_returned_timestamps_are_utc(pg_vfs)


async def _cancel(*tasks) -> None:
    """Cancel ``tasks`` and wait for them, so a timed-out test leaves no open transaction behind."""
    import asyncio

    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _isolation(store, *, level: str) -> None:
    """Set the isolation level of the transaction ``store`` has bound to the current task."""
    async with store._operation():
        await store._db.exec_driver_sql(f"SET TRANSACTION ISOLATION LEVEL {level}")


@pytest.mark.asyncio
async def test_serialization_failure_in_statement_translated(pg_store):
    """SerializationFailureTranslated (statement): the REPEATABLE READ update that loses raises the protocol error."""
    import asyncio

    import sqlalchemy as sa

    from vfs.errors import RetryableTransactionError

    file_meta = await create_file(pg_store, ns="ns1", path="/a.md")
    snapshot_taken, other_committed = asyncio.Event(), asyncio.Event()
    raised_at_statement = False

    async def stale_writer() -> None:
        nonlocal raised_at_statement
        async with pg_store.transaction():
            await _isolation(pg_store, level="REPEATABLE READ")
            await pg_store.get_file_by_id(file_id=file_meta.id)
            snapshot_taken.set()
            await other_committed.wait()
            try:
                await pg_store.rename_file(file_id=file_meta.id, src="/a.md", dst="/c.md")
            except RetryableTransactionError:
                raised_at_statement = True
                raise

    stale = asyncio.create_task(stale_writer())
    try:
        async with asyncio.timeout(10):
            await snapshot_taken.wait()
            async with pg_store.transaction():
                await _isolation(pg_store, level="REPEATABLE READ")
                await pg_store.rename_file(file_id=file_meta.id, src="/a.md", dst="/b.md")
            other_committed.set()
            with pytest.raises(RetryableTransactionError) as raised:
                await stale
    finally:
        await _cancel(stale)

    assert raised_at_statement
    assert isinstance(raised.value.__cause__, sa.exc.DBAPIError)
    assert (await pg_store.get_file_by_id(file_id=file_meta.id)).path == "/b.md"


@pytest.mark.asyncio
async def test_serialization_failure_at_commit_translated(pg_store):
    """SerializationFailureTranslated (commit): a SERIALIZABLE write skew fails the second commit."""
    import asyncio

    import sqlalchemy as sa

    from vfs.errors import RetryableTransactionError

    first = await create_file(pg_store, ns="ns1", path="/x.md")
    second = await create_file(pg_store, ns="ns1", path="/y.md")
    both_read, first_wrote, second_wrote, first_committed = (asyncio.Event() for _ in range(4))
    reads = 0

    async def read_both_then_write(own, *, own_dst, goes_first: bool) -> None:
        # Each transaction writes the file the other read; neither commits before both wrote,
        # so every statement succeeds and the conflict surfaces at the second commit.
        nonlocal reads
        async with pg_store.transaction():
            await _isolation(pg_store, level="SERIALIZABLE")
            await pg_store.get_file_by_id(file_id=first.id)
            await pg_store.get_file_by_id(file_id=second.id)
            reads += 1
            if reads == 2:
                both_read.set()
            await both_read.wait()
            if goes_first:
                await pg_store.rename_file(file_id=own.id, src=own.path, dst=own_dst)
                first_wrote.set()
                await second_wrote.wait()
            else:
                await first_wrote.wait()
                await pg_store.rename_file(file_id=own.id, src=own.path, dst=own_dst)
                second_wrote.set()
                await first_committed.wait()
        if goes_first:
            first_committed.set()

    winner = asyncio.create_task(read_both_then_write(first, own_dst="/x2.md", goes_first=True))
    loser = asyncio.create_task(read_both_then_write(second, own_dst="/y2.md", goes_first=False))
    try:
        async with asyncio.timeout(10):
            await winner
            with pytest.raises(RetryableTransactionError) as raised:
                await loser
    finally:
        await _cancel(winner, loser)

    assert isinstance(raised.value.__cause__, sa.exc.DBAPIError)
    assert second_wrote.is_set(), "the failure happened at commit, after every statement succeeded"
    assert (await pg_store.get_file_by_id(file_id=first.id)).path == "/x2.md"
    assert (await pg_store.get_file_by_id(file_id=second.id)).path == "/y.md"


@pytest.mark.asyncio
async def test_deadlock_in_lock_files_for_update_translated(pg_store):
    """DeadlockTranslated: two transactions lock two files in opposite order; the aborted one raises the protocol error."""
    import asyncio

    from vfs.errors import RetryableTransactionError

    first = await create_file(pg_store, ns="ns1", path="/p.md")
    second = await create_file(pg_store, ns="ns1", path="/q.md")
    both_hold_one = asyncio.Event()
    holders = 0

    async def lock_in_order(*, first, second) -> None:
        nonlocal holders
        async with pg_store.transaction():
            await pg_store.lock_files_for_update(file_ids=[first.id])
            holders += 1
            if holders == 2:
                both_hold_one.set()
            await both_hold_one.wait()
            await pg_store.lock_files_for_update(file_ids=[second.id])

    async with asyncio.timeout(15):
        outcomes = await asyncio.gather(
            lock_in_order(first=first, second=second),
            lock_in_order(first=second, second=first),
            return_exceptions=True,
        )

    failures = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert len(failures) == 1, outcomes
    assert isinstance(failures[0], RetryableTransactionError)


@pytest.mark.asyncio
async def test_other_driver_error_not_translated(pg_store):
    """MetadataTransactions: a driver error other than a serialization failure or deadlock reaches the caller unchanged."""
    import sqlalchemy as sa

    with pytest.raises(sa.exc.DBAPIError) as raised:
        async with pg_store.transaction(), pg_store._operation():
            await pg_store._db.exec_driver_sql("SELECT * FROM no_such_table")

    assert raised.value.orig.sqlstate == "42P01"  # undefined_table, the driver's own error


@pytest.mark.asyncio
async def test_rename_conflict_in_transaction_not_retryable(pg_store):
    await store_collection_contract.check_rename_conflict_in_transaction_not_retryable(pg_store)


@pytest.mark.asyncio
async def test_stored_timestamp_without_offset_reads_as_utc(pg_store):
    await store_collection_contract.check_stored_timestamp_without_offset_reads_as_utc(pg_store)


@pytest.mark.asyncio
async def test_gc_position_timestamp_held_to_utc(pg_store):
    await store_collection_contract.check_gc_position_timestamp_held_to_utc(pg_store)


@pytest.mark.asyncio
async def test_concurrent_artifact_updates_keep_every_key(pg_store):
    await store_collection_contract.check_concurrent_artifact_updates_keep_every_key(pg_store)


@pytest.mark.asyncio
async def test_contract_path_owned_by_one_file(pg_store):
    await store_collection_contract.check_path_owned_by_one_file(pg_store)


@pytest.mark.asyncio
async def test_contract_concurrent_creates_of_one_path_refused(pg_store):
    await store_collection_contract.check_concurrent_creates_of_one_path_refused(pg_store)


@pytest.mark.asyncio
async def test_contract_file_record_cannot_change_path(pg_store):
    await store_collection_contract.check_file_record_cannot_change_path(pg_store)


@pytest.mark.asyncio
async def test_contract_file_record_cannot_take_another_files_path(pg_store):
    await store_collection_contract.check_file_record_cannot_take_another_files_path(pg_store)


@pytest.mark.asyncio
async def test_contract_grant_identity_not_reused(pg_store):
    await store_collection_contract.check_grant_identity_not_reused(pg_store)


@pytest.mark.asyncio
async def test_contract_regrant_replaces_grant(pg_store):
    await store_collection_contract.check_regrant_replaces_grant(pg_store)


@pytest.mark.asyncio
async def test_contract_recursive_list_matches_whole_segments(pg_vfs):
    await store_collection_contract.check_recursive_list_matches_whole_segments(pg_vfs)


@pytest.mark.asyncio
async def test_contract_non_recursive_list_slash_forms_equal(pg_vfs):
    await store_collection_contract.check_non_recursive_list_slash_forms_equal(pg_vfs)


@pytest.mark.asyncio
async def test_contract_recursive_trash_list_excludes_lookalike_directory(pg_vfs):
    await store_collection_contract.check_recursive_trash_list_excludes_lookalike_directory(pg_vfs)

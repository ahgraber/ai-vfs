"""Integration tests for MongoMetadataStore against a real MongoDB server.

These tests require a reachable MongoDB server. Provide its URI via the
``AIVFS_TEST_MONGO_URI`` environment variable, e.g.::

    AIVFS_TEST_MONGO_URI=mongodb://localhost:27017/aivfs

Start a local server with the Docker Compose fixture::

    docker compose -f tests/integration/docker-compose.yaml up -d mongo

The whole module is skipped when ``motor`` is not installed, the URI is unset, or the
server is unreachable, so the default test run stays green without a database.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import os

import pytest
import pytest_asyncio
from tests import store_collection_contract
from ulid import ULID

from vfs.errors import ConflictError, DestinationExistsError, VersionCollisionError
from vfs.models import AuditEvent, FileMeta, Permission, RetentionPolicy, VersionMeta

_URI = os.environ.get("AIVFS_TEST_MONGO_URI")

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("motor") is None or not _URI,
    reason="requires motor and AIVFS_TEST_MONGO_URI pointing at a reachable MongoDB server",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


@pytest_asyncio.fixture
async def mongo_store():
    """A connected MongoMetadataStore against this xdist worker's own database.

    Each worker owns a database named ``aivfs_test_<worker>`` derived from the base URI, so
    parallel xdist workers never clobber each other. The worker database is dropped up front
    with a short-lived dedicated client (closed in ``finally``) for a clean slate, then the
    store is constructed and ``initialize()``-d exactly once. ``initialize()`` reassigns
    ``self._client`` without closing the prior one, so it must run only once per store
    instance to avoid leaking a Motor client/connection pool. Skips cleanly if the server is
    unreachable.
    """
    from motor.motor_asyncio import AsyncIOMotorClient
    from pymongo.errors import PyMongoError

    from vfs.stores.mongo_metadata import MongoMetadataStore

    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    test_db = f"aivfs_test_{worker}"

    # Swap the database segment of the base URI to the per-worker database.
    base = _URI.rstrip("/")
    # Strip any existing trailing /<db> path before appending the worker db.
    scheme, _, remainder = base.partition("://")
    host_part = remainder.split("/", 1)[0]
    worker_uri = f"{scheme}://{host_part}/{test_db}"

    # Drop the worker database for a clean slate with a dedicated short-lived client.
    cleanup_client = AsyncIOMotorClient(worker_uri)
    try:
        await cleanup_client.drop_database(test_db)
    except (PyMongoError, OSError) as exc:  # unreachable server / auth failure
        pytest.skip(f"MongoDB worker database unreachable at AIVFS_TEST_MONGO_URI: {exc}")
    finally:
        cleanup_client.close()

    store = MongoMetadataStore(worker_uri)
    try:
        await store.initialize()
    except (PyMongoError, OSError) as exc:  # unreachable server / auth failure
        await store.close()
        pytest.skip(f"MongoDB worker database unreachable at AIVFS_TEST_MONGO_URI: {exc}")

    yield store

    try:
        if store._client is not None:
            await store._client.drop_database(test_db)
    except (PyMongoError, OSError):
        pass  # best-effort teardown; the next run drops it anyway
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_round_trip_subdocuments(mongo_store):
    """MongoAdapterRoundTrip: file + version with non-empty search_meta, an audit event with
    non-empty detail, and a permission with operations all round-trip, with search_meta and
    detail stored as native dict subdocuments (not JSON strings)."""
    now = _now()
    search_meta = {"lang": "python", "tags": ["a", "b"], "nested": {"score": 0.5}}
    created = await _create_file(mongo_store, "ns1", "/src/a.py")
    version = VersionMeta(
        id=str(ULID()),
        file_id=created.id,
        namespace_id="ns1",
        version_number=1,
        content_hash="hash1",
        size=42,
        created_at=now,
        created_by="principal1",
        search_meta=search_meta,
    )
    await mongo_store.put_version(version, expected_version=None)

    file_meta = await mongo_store.get_file("ns1", "/src/a.py")
    assert file_meta is not None
    assert file_meta.path == "/src/a.py"
    assert file_meta.current_version_number == 1

    fetched_version = await mongo_store.get_version(created.id, 1)
    assert fetched_version is not None
    assert fetched_version == version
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
    await mongo_store.append_audit_event(event)

    # Read the raw documents back through the underlying collections to assert search_meta
    # and detail are stored as native dict subdocuments, not serialized JSON strings.
    version_doc = await mongo_store._db.versions.find_one({"id": version.id})
    assert version_doc is not None
    assert isinstance(version_doc["search_meta"], dict)
    assert version_doc["search_meta"] == search_meta

    detail_doc = await mongo_store._db.audit_events.find_one({"event_id": event.event_id})
    assert detail_doc is not None
    assert isinstance(detail_doc["detail"], dict)
    assert detail_doc["detail"] == detail

    permission = Permission(
        id=str(ULID()),
        principal_id="principal1",
        namespace_id="ns1",
        path_prefix="/src/",
        operations={"read", "write"},
        created_at=now,
    )
    await mongo_store.set_permission(permission)
    assert await mongo_store.check_permission("principal1", "ns1", "/src/a.py", "read") is True
    assert await mongo_store.check_permission("principal1", "ns1", "/src/a.py", "write") is True
    assert await mongo_store.check_permission("principal1", "ns1", "/src/a.py", "delete") is False


@pytest.mark.asyncio
async def test_cas_conflict_at_write_site(mongo_store):
    """MongoCASConflict: a file advanced to version 5 rejects put_version(expected=3) via
    find_one_and_update returning no document, leaves the pointer at 5, and inserts no orphan
    version document."""
    created = await _create_file(mongo_store, "ns1", "/a.py")
    for i in range(1, 6):
        version = VersionMeta(
            id=str(ULID()),
            file_id=created.id,
            namespace_id="ns1",
            version_number=i,
            content_hash=f"h{i}",
            size=10,
            created_at=_now(),
            created_by="principal1",
        )
        await mongo_store.put_version(version, expected_version=None if i == 1 else i - 1)

    stale = VersionMeta(
        id=str(ULID()),
        file_id=created.id,
        namespace_id="ns1",
        version_number=6,
        content_hash="h6",
        size=10,
        created_at=_now(),
        created_by="principal1",
    )
    with pytest.raises(ConflictError):
        await mongo_store.put_version(stale, expected_version=3)

    file_meta = await mongo_store.get_file("ns1", "/a.py")
    assert file_meta.current_version_number == 5
    versions = (await mongo_store.list_versions(file_meta.id, limit=100))[0]
    assert len(versions) == 5
    assert stale.id not in {v.id for v in versions}


@pytest.mark.asyncio
async def test_put_version_insert_failure_leaves_pointer_unadvanced(mongo_store):
    """A version-insert failure on the CAS branch must NOT advance the pointer (insert-first
    ordering). Pre-insert a version doc colliding on the unique
    (namespace_id, file_path, version_number) index so the next real insert raises before
    any pointer move; the file must remain at version 1.

    # boundary-hardening (archived change): DuplicateKeyError is now translated to
    # VersionCollisionError at the store boundary; callers must not catch the raw driver error.
    """
    # Establish version 1.
    created = await _create_file(mongo_store, "ns1", "/a.py")
    await mongo_store.put_version(_version("ns1", created.id, 1, content_hash="h1"), expected_version=None)

    # Pre-insert a version doc with the SAME (namespace_id, file_path, version_number=2) so the
    # next put_version insert collides on the unique index.
    decoy = _version("ns1", created.id, 2, content_hash="decoy")
    await mongo_store._db.versions.insert_one(mongo_store._version_to_doc(decoy))

    conflicting = _version("ns1", created.id, 2, content_hash="h2")
    # boundary-hardening translates DuplicateKeyError → VersionCollisionError
    with pytest.raises(VersionCollisionError):
        await mongo_store.put_version(conflicting, expected_version=1)

    # The pointer never advanced: insert-first means the failed insert ran before the CAS.
    file_meta = await mongo_store.get_file("ns1", "/a.py")
    assert file_meta.current_version_number == 1


@pytest.mark.asyncio
async def test_audit_event_unique_event_id_enforced(mongo_store):
    """Appending two AuditEvents with the same event_id raises DuplicateKeyError — the unique
    index on audit_events.event_id (a domain primary key) is enforced."""
    import pymongo.errors

    event_id = str(ULID())
    event = AuditEvent(
        event_id=event_id,
        timestamp=_now(),
        namespace_id="ns1",
        principal_id="principal1",
        operation="write",
        path="/a.py",
        version_id="v1",
        detail={},
    )
    await mongo_store.append_audit_event(event)

    duplicate = AuditEvent(
        event_id=event_id,
        timestamp=_now(),
        namespace_id="ns1",
        principal_id="principal1",
        operation="delete",
        path="/a.py",
        version_id="v2",
        detail={},
    )
    with pytest.raises(pymongo.errors.DuplicateKeyError):
        await mongo_store.append_audit_event(duplicate)


@pytest.mark.asyncio
async def test_set_name_duplicate_raises_conflict_and_store_stays_usable(mongo_store):
    """A different entity claiming an existing display name raises ConflictError and the
    store stays usable afterward: the original mapping holds, new non-conflicting names are
    accepted, and same-entity renames still work."""
    await mongo_store.set_name("namespace", "id_A", "shared")

    with pytest.raises(ConflictError):
        await mongo_store.set_name("namespace", "id_B", "shared")

    # The store is still usable after the rejected write (no transaction to poison).
    assert await mongo_store.resolve_name("namespace", "shared") == "id_A"
    await mongo_store.set_name("namespace", "id_C", "other")
    assert await mongo_store.resolve_name("namespace", "other") == "id_C"

    # The legitimate same-entity rename still works.
    await mongo_store.set_name("namespace", "id_A", "renamed")
    assert await mongo_store.resolve_name("namespace", "renamed") == "id_A"


def _file(ns: str, path: str, *, is_deleted: bool = False) -> FileMeta:
    now = _now()
    return FileMeta(
        namespace_id=ns,
        path=path,
        current_version_id="v1",
        current_version_number=1,
        created_at=now,
        updated_at=now,
        is_deleted=is_deleted,
    )


async def _create_file(store, ns: str, path: str) -> FileMeta:
    """Create the file row that versions attach to, before its first version."""
    now = _now()
    file_meta = FileMeta(
        namespace_id=ns,
        path=path,
        current_version_id="",
        current_version_number=0,
        created_at=now,
        updated_at=now,
    )
    await store.put_file(file_meta)
    return file_meta


def _version(
    ns: str, file_id: str, num: int, *, content_hash: str = "hash1", is_tombstone: bool = False
) -> VersionMeta:
    return VersionMeta(
        id=str(ULID()),
        file_id=file_id,
        namespace_id=ns,
        version_number=num,
        content_hash=content_hash,
        size=42,
        created_at=_now(),
        created_by="principal1",
        is_tombstone=is_tombstone,
    )


@pytest.mark.asyncio
async def test_list_dir_non_recursive_and_recursive(mongo_store):
    """list_dir uses a Mongo regex prefix scan plus a Python remainder check: non-recursive
    excludes deeper paths (remainder containing '/') and includes only direct children;
    recursive=True includes nested paths. Mirrors the SQLite list_dir semantics."""
    for p in ["/src/a.py", "/src/b.py", "/src/sub/c.py"]:
        await mongo_store.put_file(_file("ns1", p))

    non_recursive, _ = await mongo_store.list_dir("ns1", "/src/", recursive=False, limit=10_000)
    assert {r.path for r in non_recursive} == {"/src/a.py", "/src/b.py"}

    recursive, _ = await mongo_store.list_dir("ns1", "/src/", recursive=True, limit=10_000)
    assert {r.path for r in recursive} == {"/src/a.py", "/src/b.py", "/src/sub/c.py"}


@pytest.mark.asyncio
async def test_list_dir_excludes_deleted(mongo_store):
    """list_dir must not return files with is_deleted=True (the regex query filters them)."""
    await mongo_store.put_file(_file("ns1", "/src/live.py"))
    await mongo_store.put_file(_file("ns1", "/src/gone.py", is_deleted=True))

    results, _ = await mongo_store.list_dir("ns1", "/src/", limit=10_000)
    assert {r.path for r in results} == {"/src/live.py"}


@pytest.mark.asyncio
async def test_check_permission_most_specific_prefix_wins(mongo_store):
    """check_permission sorts overlapping prefixes by length and the longest match wins.
    With '/' granting read and '/src/' granting read+write, a path under '/src/' resolves to
    the '/src/' rule (write allowed); a path outside '/src/' falls back to '/' (write
    denied). Mirrors the SQLite most-specific semantics."""
    await mongo_store.set_permission(
        Permission(
            id=str(ULID()),
            principal_id="p1",
            namespace_id="ns1",
            path_prefix="/",
            operations={"read"},
            created_at=_now(),
        )
    )
    await mongo_store.set_permission(
        Permission(
            id=str(ULID()),
            principal_id="p1",
            namespace_id="ns1",
            path_prefix="/src/",
            operations={"read", "write"},
            created_at=_now(),
        )
    )

    # Under /src/: the longer (most-specific) prefix wins, so write is allowed.
    assert await mongo_store.check_permission("p1", "ns1", "/src/file.py", "write") is True
    assert await mongo_store.check_permission("p1", "ns1", "/src/file.py", "read") is True
    # Outside /src/: only the broad "/" rule (read-only) matches, so write is denied.
    assert await mongo_store.check_permission("p1", "ns1", "/other/file.py", "write") is False
    assert await mongo_store.check_permission("p1", "ns1", "/other/file.py", "read") is True


@pytest.mark.asyncio
async def test_list_reclaimable_versions(mongo_store):
    """list_reclaimable_versions sorts non-tombstone versions newest-first and returns the
    excess beyond max_recent_versions, except version 1 is retained when
    keep_first_version is true. With 4 versions and N=1: keep v4 (most recent), keep v1
    (first), reclaim v2 and v3. Mirrors the SQLite logic."""
    created = await _create_file(mongo_store, "ns1", "/a.py")
    for i in range(1, 5):
        await mongo_store.put_version(
            _version("ns1", created.id, i, content_hash=f"h{i}"),
            expected_version=None if i == 1 else i - 1,
        )

    policy = RetentionPolicy(max_recent_versions=1, keep_first_version=True)
    reclaimable = await mongo_store.list_reclaimable_versions(policy, "ns1")
    assert {v.version_number for v in reclaimable} == {2, 3}


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", [False, True], ids=["live-file", "deleted-file"])
async def test_zero_recent_versions_still_keeps_the_current_version(mongo_store, deleted):
    """RetentionPolicyModel on the document family: first and current versions survive
    ``max_recent_versions=0``; for a deleted file the last content version stands in."""
    created = await _create_file(mongo_store, "ns1", "/a.md")
    for number in (1, 2, 3):
        await mongo_store.put_version(
            _version("ns1", created.id, number, content_hash=f"a-{number}"),
            expected_version=None if number == 1 else number - 1,
        )
    if deleted:
        await mongo_store.put_version(
            _version("ns1", created.id, 4, content_hash="tombstone", is_tombstone=True), expected_version=3
        )

    reclaimable = await mongo_store.list_reclaimable_versions(RetentionPolicy(max_recent_versions=0), "ns1")

    assert [version.version_number for version in reclaimable] == [2]


@pytest.mark.asyncio
async def test_list_reclaimable_versions_bounds_a_page_within_one_long_history(mongo_store):
    """VersionGarbageCollection on the document family: a page holds at most ``limit``
    versions even when one file's history alone exceeds it."""
    created = await _create_file(mongo_store, "ns1", "/log.txt")
    for number in range(1, 10):
        await mongo_store.put_version(
            _version("ns1", created.id, number, content_hash=f"log-{number}"),
            expected_version=None if number == 1 else number - 1,
        )
    policy = RetentionPolicy(max_recent_versions=2)

    pages = []
    cursor = None
    while True:
        page, cursor = await mongo_store.list_reclaimable_versions(policy, "ns1", after=cursor, limit=3)
        pages.append([version.version_number for version in page])
        if cursor is None:
            break

    assert all(len(page) <= 3 for page in pages)
    assert sorted(number for page in pages for number in page) == [2, 3, 4, 5, 6, 7]


@pytest.mark.asyncio
async def test_iter_versions_for_gc_resumes_after_a_position(mongo_store):
    created = await _create_file(mongo_store, "ns1", "/log.txt")
    for number in range(1, 5):
        await mongo_store.put_version(
            _version("ns1", created.id, number, content_hash=f"log-{number}"),
            expected_version=None if number == 1 else number - 1,
        )
    everything = [version async for version in mongo_store.iter_versions_for_gc("ns1", created.id)]
    position = (everything[1].created_at, everything[1].version_number)

    rest = [
        version.version_number async for version in mongo_store.iter_versions_for_gc("ns1", created.id, after=position)
    ]

    assert rest == [3, 4]


@pytest.mark.asyncio
async def test_list_files_for_gc_pages_in_identity_order(mongo_store):
    created = [await _create_file(mongo_store, "ns1", f"/{name}.md") for name in "abc"]
    expected = sorted(file.id for file in created)

    first, cursor = await mongo_store.list_files_for_gc("ns1", after=None, limit=2)
    second, final = await mongo_store.list_files_for_gc("ns1", after=cursor, limit=2)

    assert [file.id for file in first + second] == expected
    assert final is None


@pytest.mark.asyncio
async def test_get_version_latest(mongo_store):
    """get_version(version_number=None) returns the newest version via sort on version_number
    descending. Mirrors the SQLite latest-version semantics."""
    created = await _create_file(mongo_store, "ns1", "/a.py")
    await mongo_store.put_version(_version("ns1", created.id, 1, content_hash="h1"), expected_version=None)
    await mongo_store.put_version(_version("ns1", created.id, 2, content_hash="h2"), expected_version=1)

    latest = await mongo_store.get_version(created.id)
    assert latest is not None
    assert latest.version_number == 2
    assert latest.content_hash == "h2"


# --- scale-hardening: identity moves, trash, blob fences, GC lease, pruned listing ---


@pytest.mark.asyncio
async def test_rename_cas_destination_exists_and_prefix_rename_order(mongo_store, monkeypatch):
    """RenameCASOnSourcePath, RenameOntoOwnedPathIsDistinctError, SubtreeMovePartialOnBestEffortStore."""
    moving = await _create_file(mongo_store, "ns1", "/a.md")
    await _create_file(mongo_store, "ns1", "/b.md")

    with pytest.raises(ConflictError):
        await mongo_store.rename_file(moving.id, "/not-its-path.md", "/c.md")
    with pytest.raises(DestinationExistsError):
        await mongo_store.rename_file(moving.id, "/a.md", "/b.md")

    first = await _create_file(mongo_store, "ns1", "/src/1.md")
    second = await _create_file(mongo_store, "ns1", "/src/2.md")
    original_rename = mongo_store.rename_file

    async def fail_on_second(file_id, src_path, dst_path):
        if file_id == second.id:
            raise RuntimeError("store failed mid-move")
        await original_rename(file_id, src_path, dst_path)

    monkeypatch.setattr(mongo_store, "rename_file", fail_on_second)
    with pytest.raises(RuntimeError, match="mid-move"):
        await mongo_store.rename_prefix("ns1", "/src/", "/dst/")

    assert (await mongo_store.get_file_by_id(first.id)).path == "/dst/1.md"
    assert (await mongo_store.get_file_by_id(second.id)).path == "/src/2.md"


@pytest.mark.asyncio
async def test_fence_blocks_touch_and_claim_respects_grace(mongo_store):
    """The document-family fence path: a live fence refuses touches until it expires, and a
    hash touched inside the grace window cannot be claimed."""
    assert await mongo_store.touch_blob("hash") is True
    assert (
        await mongo_store.claim_blob_for_reclaim("hash", "gc", timedelta(minutes=5), grace=timedelta(hours=1)) is False
    )

    assert await mongo_store.claim_blob_for_reclaim("hash", "gc", timedelta(minutes=5), grace=timedelta(seconds=-1))
    assert await mongo_store.touch_blob("hash") is False
    assert await mongo_store.retouch_blob_in_txn("hash") is False

    # The owner's renewal with a negative ttl stands in for the fence running out.
    assert await mongo_store.verify_and_renew_reclaim("hash", "gc", timedelta(seconds=-1))
    assert await mongo_store.touch_blob("hash") is True
    assert await mongo_store.verify_and_renew_reclaim("hash", "gc", timedelta(minutes=5)) is False
    assert await mongo_store.list_reclaimable_blobs(timedelta(hours=1), after=None, limit=10) == []


@pytest.mark.asyncio
async def test_gc_lease_conditional_update(mongo_store):
    """SecondSweepRefusedWhileLeaseHeld and ExpiredLeaseIsAcquirable on the document family."""
    assert await mongo_store.acquire_gc_lease("gc:*", "replica-a", timedelta(minutes=5)) is True
    assert await mongo_store.acquire_gc_lease("gc:*", "replica-b", timedelta(minutes=5)) is False
    assert await mongo_store.renew_gc_lease("gc:*", "replica-a", timedelta(minutes=5)) is True

    await mongo_store.release_gc_lease("gc:*", "replica-a")
    assert await mongo_store.acquire_gc_lease("gc:*", "replica-a", timedelta(seconds=-1)) is True
    assert await mongo_store.acquire_gc_lease("gc:*", "replica-b", timedelta(minutes=5)) is True


@pytest.mark.asyncio
async def test_skewed_replica_clock_cannot_take_a_live_lease_or_fence(mongo_store, monkeypatch):
    """design.md Risks: expiry and grace are judged on the server clock, not the caller's."""
    from vfs.stores import mongo_metadata

    assert await mongo_store.acquire_gc_lease("gc:*", "replica-a", timedelta(minutes=5)) is True
    assert await mongo_store.touch_blob("fresh") is True

    class _SkewedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=2)

    monkeypatch.setattr(mongo_metadata, "datetime", _SkewedDatetime)

    assert await mongo_store.acquire_gc_lease("gc:*", "replica-b", timedelta(minutes=5)) is False
    assert (
        await mongo_store.claim_blob_for_reclaim("fresh", "gc", timedelta(minutes=5), grace=timedelta(hours=24))
        is False
    )


@pytest.mark.asyncio
async def test_predicate_compiler_matches_evaluator_on_mongo(mongo_store):
    """AggregatePruningMatchesPerPathCheck with the compiled predicate run by the server."""
    from tests.unit.test_permission_aggregate import _COMPILER_CORPUS, _COMPILER_RULE_SETS, _rules_from

    from vfs.access.evaluate import visible
    from vfs.access.predicate import mongo_visible_predicate

    for path in _COMPILER_CORPUS:
        await mongo_store.put_file(_file("ns1", path))

    for rule_values in _COMPILER_RULE_SETS:
        rules = _rules_from(rule_values)
        query = {"namespace_id": "ns1", **mongo_visible_predicate(rules)}
        matched = {doc["path"] async for doc in mongo_store._db.files.find(query)}

        assert matched == visible(rules, _COMPILER_CORPUS), rule_values


@pytest.mark.asyncio
async def test_paged_list_prunes_in_store_so_the_cursor_names_a_visible_path(mongo_store):
    """ListDirectoryContents + InvisiblePruning: hidden rows never become a page's last key."""
    for path in ["/a.md", "/hidden-1.md", "/hidden-2.md", "/pub/b.md", "/pub/c.md"]:
        await mongo_store.put_file(_file("ns1", path))
    rules = [
        Permission(
            id="pub",
            principal_id="reader",
            namespace_id="ns1",
            path_prefix="/pub/",
            operations={"read"},
            created_at=_now(),
        )
    ]

    first, first_has_more = await mongo_store.list_dir("ns1", "/", recursive=True, limit=1, read_rules=rules)
    second, second_has_more = await mongo_store.list_dir(
        "ns1", "/", recursive=True, after=first[-1].path, limit=1, read_rules=rules
    )

    assert [file.path for file in first] == ["/pub/b.md"]
    assert first_has_more is True
    assert [file.path for file in second] == ["/pub/c.md"]
    assert second_has_more is False


@pytest.mark.asyncio
async def test_displace_to_trash_and_restore(mongo_store):
    """TrashPrefix on the document family: identity-scoped trash path, former path, restore."""
    occupant = await _create_file(mongo_store, "ns1", "/b.md")

    trashed = await mongo_store.displace_to_trash(occupant.id)
    await mongo_store.restore_from_trash(occupant.id, trashed.path, "/restored/b.md")
    restored = await mongo_store.get_file_by_id(occupant.id)

    assert (trashed.path, trashed.former_path) == (f"/.trash/{occupant.id}/b.md", "/b.md")
    assert (restored.path, restored.former_path) == ("/restored/b.md", None)


def _read_rules(*prefixes: str) -> list[Permission]:
    return [
        Permission(
            id=str(ULID()),
            principal_id="p1",
            namespace_id="ns1",
            path_prefix=prefix,
            operations={"read"},
            created_at=_now(),
        )
        for prefix in prefixes
    ]


@pytest.mark.asyncio
async def test_put_file_refuses_a_path_owned_by_another_live_file(mongo_store):
    """PathOwnedByOneFile on the document family, with a live owner."""
    owner = await _create_file(mongo_store, "ns1", "/a.md")
    intruder = _file("ns1", "/a.md")

    with pytest.raises(DestinationExistsError):
        await mongo_store.put_file(intruder)

    assert (await mongo_store.get_file("ns1", "/a.md")).id == owner.id
    assert await mongo_store.get_file_by_id(intruder.id) is None


@pytest.mark.asyncio
async def test_rename_prefix_refuses_an_occupied_destination_and_moves_nothing(mongo_store):
    """The occupancy check runs before any rename, so a free destination that sorts first
    is not taken before the occupied one fails."""
    free = await _create_file(mongo_store, "ns1", "/a/w.md")
    moving = await _create_file(mongo_store, "ns1", "/a/x.md")
    occupant = await _create_file(mongo_store, "ns1", "/b/x.md")

    with pytest.raises(DestinationExistsError):
        await mongo_store.rename_prefix("ns1", "/a/", "/b/")

    assert (await mongo_store.get_file_by_id(free.id)).path == "/a/w.md"
    assert (await mongo_store.get_file_by_id(moving.id)).path == "/a/x.md"
    assert (await mongo_store.get_file_by_id(occupant.id)).path == "/b/x.md"


@pytest.mark.asyncio
async def test_child_listing_prunes_by_read_rules_and_hides_the_trash(mongo_store):
    """ListDirectoryChildren on the document family: a child prefix appears only for a
    visible descendant, and a root listing never shows the trash prefix."""
    await _create_file(mongo_store, "ns1", "/c.md")
    await _create_file(mongo_store, "ns1", "/pub/a.md")
    await _create_file(mongo_store, "ns1", "/priv/b.md")
    displaced = await _create_file(mongo_store, "ns1", "/pub/d.md")
    await mongo_store.displace_to_trash(displaced.id)

    children, _ = await mongo_store.list_children("ns1", "/", limit=100, read_rules=_read_rules("/c.md", "/pub/"))

    assert [child.path for child in children] == ["/c.md", "/pub/"]


@pytest.mark.asyncio
async def test_trash_child_listing_follows_the_former_path(mongo_store):
    readable = await _create_file(mongo_store, "ns1", "/pub/d.md")
    hidden = await _create_file(mongo_store, "ns1", "/priv/e.md")
    await mongo_store.displace_to_trash(readable.id)
    await mongo_store.displace_to_trash(hidden.id)

    children, _ = await mongo_store.list_children(
        "ns1", "/.trash/", limit=100, read_rules=_read_rules("/pub/", "/.trash/")
    )

    assert [child.path for child in children] == [f"/.trash/{readable.id}/"]


@pytest.mark.asyncio
async def test_listing_hides_trash_outside_a_trash_scope_and_follows_the_former_path_inside(mongo_store):
    live = await _create_file(mongo_store, "ns1", "/pub/a.md")
    readable = await _create_file(mongo_store, "ns1", "/pub/d.md")
    hidden = await _create_file(mongo_store, "ns1", "/priv/e.md")
    readable_trash = await mongo_store.displace_to_trash(readable.id)
    await mongo_store.displace_to_trash(hidden.id)
    rules = _read_rules("/pub/", "/.trash/")

    at_root, _ = await mongo_store.list_dir("ns1", "/", recursive=True, limit=10, read_rules=rules)
    in_trash, _ = await mongo_store.list_dir("ns1", "/.trash/", recursive=True, limit=10, read_rules=rules)

    assert [file.id for file in at_root] == [live.id]
    assert [file.path for file in in_trash] == [readable_trash.path]


@pytest.mark.asyncio
async def test_listing_the_bare_trash_scope_returns_visible_entries(mongo_store):
    """TrashPrefix: `/.trash` and `/.trash/` are the same trash scope, as on the SQL stores."""
    readable = await _create_file(mongo_store, "ns1", "/pub/d.md")
    trashed = await mongo_store.displace_to_trash(readable.id)

    listed, _ = await mongo_store.list_dir(
        "ns1", "/.trash", recursive=True, limit=10, read_rules=_read_rules("/pub/", "/.trash/")
    )

    assert [file.path for file in listed] == [trashed.path]


@pytest.mark.asyncio
async def test_reindex_cursor_round_trip(mongo_store):
    await mongo_store.set_reindex_cursor("ns1:/:default:p1", "file-100")
    saved = await mongo_store.get_reindex_cursor("ns1:/:default:p1")
    await mongo_store.set_reindex_cursor("ns1:/:default:p1", "file-200")
    advanced = await mongo_store.get_reindex_cursor("ns1:/:default:p1")
    await mongo_store.clear_reindex_cursor("ns1:/:default:p1")

    assert (saved, advanced) == ("file-100", "file-200")
    assert await mongo_store.get_reindex_cursor("ns1:/:default:p1") is None


@pytest.mark.asyncio
async def test_reindex_enumerates_trash_entries_only_for_a_trash_scope(mongo_store):
    """Reindex covers the set the straggler count checks: trash entries only in a trash scope."""
    occupant = await _create_file(mongo_store, "ns1", "/b.md")
    live = await _create_file(mongo_store, "ns1", "/c.md")
    trashed = await mongo_store.displace_to_trash(occupant.id)

    in_trash = await mongo_store.list_files_for_reindex("ns1", "/.trash/", after=None, limit=10)
    at_root = await mongo_store.list_files_for_reindex("ns1", "/", after=None, limit=10)

    assert [file.path for file in in_trash] == [trashed.path]
    assert [file.id for file in at_root] == [live.id]


@pytest.mark.asyncio
async def test_restore_from_trash_refuses_a_source_moved_concurrently(mongo_store):
    """The restore compares against the trash path the caller observed, so a move that ran
    in between raises ConflictError instead of being overridden."""
    occupant = await _create_file(mongo_store, "ns1", "/b.md")
    trashed = await mongo_store.displace_to_trash(occupant.id)
    await mongo_store.rename_file(occupant.id, trashed.path, "/elsewhere/b.md")

    with pytest.raises(ConflictError):
        await mongo_store.restore_from_trash(occupant.id, trashed.path, "/restored/b.md")

    current = await mongo_store.get_file_by_id(occupant.id)
    assert (current.path, current.former_path) == ("/elsewhere/b.md", "/b.md")


@pytest.mark.asyncio
async def test_straggler_count_covers_the_visible_scope(mongo_store):
    """The document-family straggler count: visible, live, in-scope files whose current
    artifact is absent or not identity-current under an accepted profile."""
    provider = "provider"

    async def file_with_artifact(path: str, artifact_params_hash: str | None) -> FileMeta:
        created = await _create_file(mongo_store, "ns1", path)
        version = _version("ns1", created.id, 1, content_hash=f"hash-{path}")
        if artifact_params_hash is not None:
            version = version.model_copy(
                update={
                    "search_meta": {
                        provider: {
                            "status": "ready",
                            "content_hash": version.content_hash,
                            "params_hash": artifact_params_hash,
                        }
                    }
                }
            )
        await mongo_store.put_version(version, expected_version=None)
        return created

    await file_with_artifact("/pub/fresh.md", "accepted")
    await file_with_artifact("/pub/stale.md", "retired")
    await file_with_artifact("/pub/missing.md", None)
    await file_with_artifact("/secret/stale.md", "retired")
    rules = [
        Permission(
            id="pub",
            principal_id="reader",
            namespace_id="ns1",
            path_prefix="/pub/",
            operations={"read"},
            created_at=_now(),
        )
    ]

    count = await mongo_store.count_search_stragglers("ns1", "/", rules, provider, {"accepted"})

    assert count == 2


async def _page_through_list_dir(store, ns: str, prefix: str) -> list[str]:
    """Follow ``list_dir`` one entry per page, so every page after the first uses the keyset."""
    paths: list[str] = []
    after = None
    while True:
        entries, has_more = await store.list_dir(ns, prefix, after=after, limit=1)
        paths.extend(entry.path for entry in entries)
        if not has_more:
            return paths
        after = entries[-1].path


@pytest.mark.asyncio
async def test_path_order_is_byte_order(mongo_store):
    """ListDirectoryContents/PathOrderIsByteOrder: paths page in byte (code-point) order."""
    for path in ("/d/a.txt", "/d/B.txt", "/d/_x.txt", "/p/é.txt", "/p/z.txt", "/p/Z.txt"):
        await _create_file(mongo_store, "ns1", path)

    assert await _page_through_list_dir(mongo_store, "ns1", "/d/") == ["/d/B.txt", "/d/_x.txt", "/d/a.txt"]
    assert await _page_through_list_dir(mongo_store, "ns1", "/p/") == ["/p/Z.txt", "/p/z.txt", "/p/é.txt"]


# --- Collection-query contract (shared with the other store suites) ---


@pytest.mark.asyncio
async def test_list_dir_paged(mongo_store):
    await store_collection_contract.check_list_dir_paged(mongo_store)


@pytest.mark.asyncio
async def test_list_versions_paged(mongo_store):
    await store_collection_contract.check_list_versions_paged(mongo_store)


@pytest.mark.asyncio
async def test_page_bound_counts_visible_entries(mongo_store):
    await store_collection_contract.check_page_bound_counts_visible_entries(mongo_store)


@pytest.mark.asyncio
async def test_search_selection_paged(mongo_store):
    await store_collection_contract.check_search_selection_paged(mongo_store)


@pytest.mark.asyncio
async def test_list_search_files_excludes_tombstoned_current_version(mongo_store):
    await store_collection_contract.check_list_search_files_excludes_tombstoned_current_version(mongo_store)


@pytest.mark.asyncio
async def test_search_files_respect_parent_path(mongo_store):
    await store_collection_contract.check_search_files_respect_parent_path(mongo_store)


@pytest.mark.asyncio
async def test_visible_occurrences_paged(mongo_store):
    await store_collection_contract.check_visible_occurrences_paged(mongo_store)


@pytest.mark.asyncio
async def test_list_children_paged_and_ordered(mongo_store):
    await store_collection_contract.check_list_children_paged_and_ordered(mongo_store)


@pytest.mark.asyncio
async def test_count_stragglers_respects_parent_path(mongo_store):
    await store_collection_contract.check_count_stragglers_respects_parent_path(mongo_store)


@pytest.mark.asyncio
async def test_search_files_byte_order(mongo_store):
    await store_collection_contract.check_search_files_byte_order(mongo_store)


@pytest.mark.asyncio
async def test_get_current_versions(mongo_store):
    await store_collection_contract.check_get_current_versions(mongo_store)

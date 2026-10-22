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

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timedelta
import importlib.util
import os
from typing import Any

import pytest
import pytest_asyncio
from tests import store_collection_contract
from tests.access_search_contract import COMPILER_CORPUS, COMPILER_RULE_SETS, rules_from
from tests.integration._mongo import mongo_database
from tests.store_builders import create_file, make_version, utc_now
from ulid import ULID

from vfs.errors import ConflictError, DestinationExistsError, VersionCollisionError
from vfs.models import AuditEvent, FileMeta, Permission, RetentionPolicy, VersionMeta

_URI = os.environ.get("AIVFS_TEST_MONGO_URI")

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("motor") is None or not _URI,
    reason="requires motor and AIVFS_TEST_MONGO_URI pointing at a reachable MongoDB server",
)


@pytest_asyncio.fixture
async def mongo_store():
    """A connected MongoMetadataStore over this xdist worker's own empty database.

    ``initialize()`` reassigns ``self._client`` without closing the prior one, so it runs
    exactly once per store instance to avoid leaking a Motor client/connection pool.  The
    store closes before ``mongo_database`` drops the database.
    """
    async with mongo_database("metadata") as uri:
        from vfs.stores.mongo_metadata import MongoMetadataStore

        store = MongoMetadataStore(uri)
        try:
            await store.initialize()
            yield store
        finally:
            await store.close()


@pytest.mark.asyncio
async def test_round_trip_subdocuments(mongo_store):
    """MongoAdapterRoundTrip: file + version with non-empty search_meta, an audit event with
    non-empty detail, and a permission with operations all round-trip, with search_meta and
    detail stored as native dict subdocuments (not JSON strings)."""
    now = utc_now()
    search_meta = {"lang": "python", "tags": ["a", "b"], "nested": {"score": 0.5}}
    created = await create_file(mongo_store, ns="ns1", path="/src/a.py")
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
    await mongo_store.put_version(version=version, expected_version=None)

    file_meta = await mongo_store.get_file(namespace_id="ns1", path="/src/a.py")
    assert file_meta is not None
    assert file_meta.path == "/src/a.py"
    assert file_meta.current_version_number == 1

    fetched_version = await mongo_store.get_version(file_id=created.id, version_number=1)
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
    await mongo_store.append_audit_event(event=event)

    # Read the raw documents back through the underlying collections to assert search_meta
    # and detail are stored as native dict subdocuments, not serialized JSON strings.  A
    # search_meta field name is its provider key encoded.
    from vfs.stores.mongo_metadata import decode_provider_key

    version_doc = await mongo_store._db.versions.find_one({"id": version.id})
    assert version_doc is not None
    assert isinstance(version_doc["search_meta"], dict)
    assert {decode_provider_key(field): value for field, value in version_doc["search_meta"].items()} == search_meta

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
    await mongo_store.set_permission(permission=permission)
    assert (
        await mongo_store.check_permission(
            principal_id="principal1", namespace_id="ns1", path="/src/a.py", operation="read"
        )
        is True
    )
    assert (
        await mongo_store.check_permission(
            principal_id="principal1", namespace_id="ns1", path="/src/a.py", operation="write"
        )
        is True
    )
    assert (
        await mongo_store.check_permission(
            principal_id="principal1", namespace_id="ns1", path="/src/a.py", operation="delete"
        )
        is False
    )


@pytest.mark.asyncio
async def test_cas_conflict_at_write_site(mongo_store):
    """MongoCASConflict: a file advanced to version 5 rejects put_version(expected=3) with
    ConflictError, stays at version 5, and keeps no orphan version document."""
    created = await create_file(mongo_store, ns="ns1", path="/a.py")
    for i in range(1, 6):
        version = VersionMeta(
            id=str(ULID()),
            file_id=created.id,
            namespace_id="ns1",
            version_number=i,
            content_hash=f"h{i}",
            size=10,
            created_at=utc_now(),
            created_by="principal1",
        )
        await mongo_store.put_version(version=version, expected_version=None if i == 1 else i - 1)

    stale = VersionMeta(
        id=str(ULID()),
        file_id=created.id,
        namespace_id="ns1",
        version_number=6,
        content_hash="h6",
        size=10,
        created_at=utc_now(),
        created_by="principal1",
    )
    with pytest.raises(ConflictError):
        await mongo_store.put_version(version=stale, expected_version=3)

    file_meta = await mongo_store.get_file(namespace_id="ns1", path="/a.py")
    assert file_meta.current_version_number == 5
    versions = (await mongo_store.list_versions(file_id=file_meta.id, limit=100))[0]
    assert len(versions) == 5
    assert stale.id not in {v.id for v in versions}


@pytest.mark.asyncio
async def test_put_version_insert_failure_leaves_pointer_unadvanced(mongo_store):
    """A version-insert failure on the CAS branch must NOT advance the pointer (insert-first
    ordering). Pre-insert a version doc colliding on the unique
    (file_id, version_number) index so the next real insert raises before
    any pointer move; the file must remain at version 1.
    """
    # Establish version 1.
    created = await create_file(mongo_store, ns="ns1", path="/a.py")
    await mongo_store.put_version(
        version=_version("ns1", file_id=created.id, num=1, content_hash="h1"), expected_version=None
    )

    decoy = _version("ns1", file_id=created.id, num=2, content_hash="decoy")
    await mongo_store._db.versions.insert_one(mongo_store._version_to_doc(decoy))

    conflicting = _version("ns1", file_id=created.id, num=2, content_hash="h2")
    with pytest.raises(VersionCollisionError):
        await mongo_store.put_version(version=conflicting, expected_version=1)

    # The pointer never advanced: insert-first means the failed insert ran before the CAS.
    file_meta = await mongo_store.get_file(namespace_id="ns1", path="/a.py")
    assert file_meta.current_version_number == 1


@pytest.mark.asyncio
async def test_audit_event_unique_event_id_enforced(mongo_store):
    """Appending two AuditEvents with the same event_id raises DuplicateKeyError — the unique
    index on audit_events.event_id (a domain primary key) is enforced."""
    import pymongo.errors

    event_id = str(ULID())
    event = AuditEvent(
        event_id=event_id,
        timestamp=utc_now(),
        namespace_id="ns1",
        principal_id="principal1",
        operation="write",
        path="/a.py",
        version_id="v1",
        detail={},
    )
    await mongo_store.append_audit_event(event=event)

    duplicate = AuditEvent(
        event_id=event_id,
        timestamp=utc_now(),
        namespace_id="ns1",
        principal_id="principal1",
        operation="delete",
        path="/a.py",
        version_id="v2",
        detail={},
    )
    with pytest.raises(pymongo.errors.DuplicateKeyError):
        await mongo_store.append_audit_event(event=duplicate)


@pytest.mark.asyncio
async def test_set_name_duplicate_raises_conflict_and_store_stays_usable(mongo_store):
    await store_collection_contract.check_set_name_duplicate_raises_conflict_and_store_stays_usable(mongo_store)


@pytest.mark.asyncio
async def test_set_permission_rejects_a_non_canonical_prefix(mongo_store):
    await store_collection_contract.check_set_permission_rejects_a_non_canonical_prefix(mongo_store)


def _file(ns: str, *, path: str, is_deleted: bool = False) -> FileMeta:
    now = utc_now()
    return FileMeta(
        namespace_id=ns,
        path=path,
        current_version_id="v1",
        current_version_number=1,
        created_at=now,
        updated_at=now,
        is_deleted=is_deleted,
    )


def _version(
    ns: str, *, file_id: str, num: int, content_hash: str = "hash1", is_tombstone: bool = False
) -> VersionMeta:
    return make_version(
        ns,
        file_id=file_id,
        num=num,
        content_hash=content_hash,
        is_tombstone=is_tombstone,
        size=42,
        created_by="principal1",
    )


@pytest.mark.asyncio
async def test_list_dir_non_recursive_and_recursive(mongo_store):
    """list_dir uses a Mongo regex prefix scan plus a Python remainder check: non-recursive
    excludes deeper paths (remainder containing '/') and includes only direct children;
    recursive=True includes nested paths. Mirrors the SQLite list_dir semantics."""
    for p in ["/src/a.py", "/src/b.py", "/src/sub/c.py"]:
        await mongo_store.put_file(file=_file("ns1", path=p))

    non_recursive, _ = await mongo_store.list_dir(namespace_id="ns1", directory="/src/", recursive=False, limit=10_000)
    assert {r.path for r in non_recursive} == {"/src/a.py", "/src/b.py"}

    recursive, _ = await mongo_store.list_dir(namespace_id="ns1", directory="/src/", recursive=True, limit=10_000)
    assert {r.path for r in recursive} == {"/src/a.py", "/src/b.py", "/src/sub/c.py"}


@pytest.mark.asyncio
async def test_list_dir_excludes_deleted(mongo_store):
    """list_dir must not return files with is_deleted=True (the regex query filters them)."""
    await store_collection_contract.check_list_dir_excludes_deleted(mongo_store)


@pytest.mark.asyncio
async def test_check_permission_most_specific_prefix_wins(mongo_store):
    """check_permission sorts overlapping prefixes by length and the longest match wins.
    With '/' granting read and '/src/' granting read+write, a path under '/src/' resolves to
    the '/src/' rule (write allowed); a path outside '/src/' falls back to '/' (write
    denied). Mirrors the SQLite most-specific semantics."""
    await mongo_store.set_permission(
        permission=Permission(
            id=str(ULID()),
            principal_id="p1",
            namespace_id="ns1",
            path_prefix="/",
            operations={"read"},
            created_at=utc_now(),
        )
    )
    await mongo_store.set_permission(
        permission=Permission(
            id=str(ULID()),
            principal_id="p1",
            namespace_id="ns1",
            path_prefix="/src/",
            operations={"read", "write"},
            created_at=utc_now(),
        )
    )

    # Under /src/: the longer (most-specific) prefix wins, so write is allowed.
    assert (
        await mongo_store.check_permission(
            principal_id="p1", namespace_id="ns1", path="/src/file.py", operation="write"
        )
        is True
    )
    assert (
        await mongo_store.check_permission(
            principal_id="p1", namespace_id="ns1", path="/src/file.py", operation="read"
        )
        is True
    )
    # Outside /src/: only the broad "/" rule (read-only) matches, so write is denied.
    assert (
        await mongo_store.check_permission(
            principal_id="p1", namespace_id="ns1", path="/other/file.py", operation="write"
        )
        is False
    )
    assert (
        await mongo_store.check_permission(
            principal_id="p1", namespace_id="ns1", path="/other/file.py", operation="read"
        )
        is True
    )


@pytest.mark.asyncio
async def test_list_reclaimable_versions(mongo_store):
    """list_reclaimable_versions sorts non-tombstone versions newest-first and returns the
    excess beyond max_recent_versions, except version 1 is retained when
    keep_first_version is true. With 4 versions and N=1: keep v4 (most recent), keep v1
    (first), reclaim v2 and v3. Mirrors the SQLite logic."""
    created = await create_file(mongo_store, ns="ns1", path="/a.py")
    for i in range(1, 5):
        await mongo_store.put_version(
            version=_version("ns1", file_id=created.id, num=i, content_hash=f"h{i}"),
            expected_version=None if i == 1 else i - 1,
        )

    policy = RetentionPolicy(max_recent_versions=1, keep_first_version=True)
    reclaimable, cursor = await mongo_store.list_reclaimable_versions(policy=policy, namespace_id="ns1", limit=10)
    assert cursor is None
    assert {v.version_number for v in reclaimable} == {2, 3}


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", [False, True], ids=["live-file", "deleted-file"])
async def test_zero_recent_versions_still_keeps_the_current_version(mongo_store, deleted):
    """RetentionPolicyModel on the document family: first and current versions survive
    ``max_recent_versions=0``; for a deleted file the last content version stands in."""
    created = await create_file(mongo_store, ns="ns1", path="/a.md")
    for number in (1, 2, 3):
        await mongo_store.put_version(
            version=_version("ns1", file_id=created.id, num=number, content_hash=f"a-{number}"),
            expected_version=None if number == 1 else number - 1,
        )
    if deleted:
        await mongo_store.put_version(
            version=_version("ns1", file_id=created.id, num=4, content_hash="tombstone", is_tombstone=True),
            expected_version=3,
        )

    reclaimable, cursor = await mongo_store.list_reclaimable_versions(
        policy=RetentionPolicy(max_recent_versions=0), namespace_id="ns1", limit=10
    )
    assert cursor is None

    assert [version.version_number for version in reclaimable] == [2]


@pytest.mark.asyncio
async def test_list_reclaimable_versions_bounds_a_page_within_one_long_history(mongo_store):
    await store_collection_contract.check_list_reclaimable_versions_bounds_a_page_within_one_long_history(mongo_store)


@pytest.mark.asyncio
async def test_delete_versions_keeps_current_and_newest_content(mongo_store):
    await store_collection_contract.check_delete_versions_keeps_current_and_newest_content(mongo_store)


class _ReadsInterleaved:
    """A view of a Motor database that runs ``interleave`` before the second of two reads.

    The two reads are a ``find`` on ``files`` and an ``aggregate`` on ``versions``, in either order.
    """

    _READS = {"files": "find", "versions": "aggregate"}

    def __init__(self, db: Any, *, interleave: Callable[[], Awaitable[None]]) -> None:
        self._db, self._interleave, self._reads = db, interleave, 0

    def __getattr__(self, name: str) -> Any:
        collection = getattr(self._db, name)
        return _CollectionView(collection, method=self._READS[name], db=self) if name in self._READS else collection

    def read(self, cursor: Callable[[], Any]) -> Any:
        self._reads += 1
        return self._after_interleave(cursor) if self._reads == 2 else cursor()

    async def _after_interleave(self, cursor: Callable[[], Any]) -> AsyncIterator[Any]:
        await self._interleave()
        async for doc in cursor():
            yield doc


class _CollectionView:
    """A Motor collection whose ``method`` reads go through ``_ReadsInterleaved.read``."""

    def __init__(self, collection: Any, *, method: str, db: _ReadsInterleaved) -> None:
        self._collection, self._method, self._db = collection, method, db

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._collection, name)
        if name != self._method:
            return attribute
        return lambda *args, **kwargs: self._db.read(lambda: attribute(*args, **kwargs))


@pytest.mark.asyncio
async def test_delete_versions_keeps_a_version_that_became_current_between_its_reads(mongo_store):
    """VersionPublishedDuringSweepKept on MongoDB, with publishes landing between the reads ``delete_versions`` makes.

    v2 is stored but its pointer move is pending.  Between the two reads, the pointer moves to v2 and
    another writer stores v3 with its pointer move pending; that writer's publish may still fail and
    remove v3, so v2 must survive.
    """
    published = await store_collection_contract._publish_versions(mongo_store, path="/a.md", count=2)
    file_id = published[0].file_id
    db = mongo_store._db
    await db.files.update_one({"id": file_id}, {"$set": {"current_version_id": published[0].id}})

    async def publish_v2_and_store_v3() -> None:
        await db.files.update_one({"id": file_id}, {"$set": {"current_version_id": published[1].id}})
        pending = await db.versions.find_one({"id": published[1].id}, {"_id": 0})
        await db.versions.insert_one({**pending, "id": str(ULID()), "version_number": 3, "content_hash": "v3"})

    mongo_store._database = _ReadsInterleaved(db, interleave=publish_v2_and_store_v3)
    try:
        await mongo_store.delete_versions(version_ids=[published[1].id])
    finally:
        mongo_store._database = db

    assert (await mongo_store.get_file_by_id(file_id=file_id)).current_version_id == published[1].id
    assert await mongo_store.get_version(file_id=file_id, version_number=2) is not None


@pytest.mark.asyncio
async def test_iter_versions_for_gc_resumes_after_a_position(mongo_store):
    created = await create_file(mongo_store, ns="ns1", path="/log.txt")
    for number in range(1, 5):
        await mongo_store.put_version(
            version=_version("ns1", file_id=created.id, num=number, content_hash=f"log-{number}"),
            expected_version=None if number == 1 else number - 1,
        )
    everything = [
        version async for version in mongo_store.iter_versions_for_gc(namespace_id="ns1", file_id=created.id)
    ]
    position = (everything[1].created_at, everything[1].version_number)

    rest = [
        version.version_number
        async for version in mongo_store.iter_versions_for_gc(namespace_id="ns1", file_id=created.id, after=position)
    ]

    assert rest == [3, 4]


@pytest.mark.asyncio
async def test_list_files_for_gc_pages_in_identity_order(mongo_store):
    created = [await create_file(mongo_store, ns="ns1", path=f"/{name}.md") for name in "abc"]
    expected = sorted(file.id for file in created)

    first, cursor = await mongo_store.list_files_for_gc(namespace_id="ns1", after=None, limit=2)
    second, final = await mongo_store.list_files_for_gc(namespace_id="ns1", after=cursor, limit=2)

    assert [file.id for file in first + second] == expected
    assert final is None


@pytest.mark.asyncio
async def test_get_version_latest(mongo_store):
    """get_version(version_number=None) returns the newest version via sort on version_number
    descending. Mirrors the SQLite latest-version semantics."""
    await store_collection_contract.check_get_version_latest(mongo_store)


# --- identity moves, trash, blob fences, GC lease, pruned listing ---


@pytest.mark.asyncio
async def test_rename_cas_destination_exists_and_prefix_rename_order(mongo_store, monkeypatch):
    """RenameCASOnSourcePath, RenameOntoOwnedPathIsDistinctError, SubtreeMovePartialOnBestEffortStore."""
    moving = await create_file(mongo_store, ns="ns1", path="/a.md")
    occupant = await create_file(mongo_store, ns="ns1", path="/b.md")

    with pytest.raises(ConflictError):
        await mongo_store.rename_file(file_id=moving.id, src="/not-its-path.md", dst="/c.md")
    with pytest.raises(DestinationExistsError):
        await mongo_store.rename_file(file_id=moving.id, src="/a.md", dst="/b.md")
    assert (await mongo_store.get_file(namespace_id="ns1", path="/a.md")).id == moving.id
    assert (await mongo_store.get_file(namespace_id="ns1", path="/b.md")).id == occupant.id

    first = await create_file(mongo_store, ns="ns1", path="/src/1.md")
    second = await create_file(mongo_store, ns="ns1", path="/src/2.md")
    original_rename = mongo_store.rename_file

    async def fail_on_second(*, file_id, src, dst):
        if file_id == second.id:
            raise RuntimeError("store failed mid-move")
        await original_rename(file_id=file_id, src=src, dst=dst)

    monkeypatch.setattr(mongo_store, "rename_file", fail_on_second)
    with pytest.raises(RuntimeError, match="mid-move"):
        await mongo_store.rename_dir(namespace_id="ns1", src="/src/", dst="/dst/")

    assert (await mongo_store.get_file_by_id(file_id=first.id)).path == "/dst/1.md"
    assert (await mongo_store.get_file_by_id(file_id=second.id)).path == "/src/2.md"


@pytest.mark.asyncio
async def test_fence_blocks_touch_and_claim_respects_grace(mongo_store):
    """The document-family fence path: a live fence refuses touches until it expires, and a
    hash touched inside the grace window cannot be claimed."""
    assert await mongo_store.touch_blob(content_hash="hash") is True
    assert (
        await mongo_store.claim_blob_for_reclaim(
            content_hash="hash", owner="gc", ttl=timedelta(minutes=5), grace=timedelta(hours=1)
        )
        is False
    )

    assert await mongo_store.claim_blob_for_reclaim(
        content_hash="hash", owner="gc", ttl=timedelta(minutes=5), grace=timedelta(seconds=-1)
    )
    assert await mongo_store.touch_blob(content_hash="hash") is False
    assert await mongo_store.retouch_blob_in_txn(content_hash="hash") is False

    # The owner's renewal with a negative ttl stands in for the fence running out.
    assert await mongo_store.verify_and_renew_reclaim(content_hash="hash", owner="gc", ttl=timedelta(seconds=-1))
    assert await mongo_store.touch_blob(content_hash="hash") is True
    assert (
        await mongo_store.verify_and_renew_reclaim(content_hash="hash", owner="gc", ttl=timedelta(minutes=5)) is False
    )
    assert await mongo_store.list_reclaimable_blobs(grace=timedelta(hours=1), after=None, limit=10) == []


@pytest.mark.asyncio
async def test_gc_lease_conditional_update(mongo_store):
    """SecondSweepRefusedWhileLeaseHeld and ExpiredLeaseIsAcquirable on the document family."""
    assert await mongo_store.acquire_gc_lease(key="gc:*", owner="replica-a", ttl=timedelta(minutes=5)) is True
    assert await mongo_store.acquire_gc_lease(key="gc:*", owner="replica-b", ttl=timedelta(minutes=5)) is False
    assert await mongo_store.renew_gc_lease(key="gc:*", owner="replica-a", ttl=timedelta(minutes=5)) is True

    await mongo_store.release_gc_lease(key="gc:*", owner="replica-a")
    assert await mongo_store.acquire_gc_lease(key="gc:*", owner="replica-a", ttl=timedelta(seconds=-1)) is True
    assert await mongo_store.acquire_gc_lease(key="gc:*", owner="replica-b", ttl=timedelta(minutes=5)) is True


@pytest.mark.asyncio
async def test_skewed_replica_clock_cannot_take_a_live_lease_or_fence(mongo_store, monkeypatch):
    """Expiry and grace are judged on the server clock, not the caller's."""
    from vfs.stores import mongo_metadata

    assert await mongo_store.acquire_gc_lease(key="gc:*", owner="replica-a", ttl=timedelta(minutes=5)) is True
    assert await mongo_store.touch_blob(content_hash="fresh") is True

    class _SkewedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=2)

    monkeypatch.setattr(mongo_metadata, "datetime", _SkewedDatetime)

    assert await mongo_store.acquire_gc_lease(key="gc:*", owner="replica-b", ttl=timedelta(minutes=5)) is False
    assert (
        await mongo_store.claim_blob_for_reclaim(
            content_hash="fresh", owner="gc", ttl=timedelta(minutes=5), grace=timedelta(hours=24)
        )
        is False
    )


@pytest.mark.asyncio
async def test_predicate_compiler_matches_evaluator_on_mongo(mongo_store):
    """AggregatePruningMatchesPerPathCheck with the compiled predicate run by the server."""
    from vfs.access.evaluate import visible
    from vfs.access.predicate import mongo_visible_predicate

    for path in COMPILER_CORPUS:
        await mongo_store.put_file(file=_file("ns1", path=path))

    for rule_values in COMPILER_RULE_SETS:
        rules = rules_from(rule_values)
        query = {"namespace_id": "ns1", **mongo_visible_predicate(rules)}
        matched = {doc["path"] async for doc in mongo_store._db.files.find(query)}

        assert matched == visible(rules, paths=COMPILER_CORPUS), rule_values


@pytest.mark.asyncio
async def test_paged_list_prunes_in_store_so_the_cursor_names_a_visible_path(mongo_store):
    """ListDirectoryContents + InvisiblePruning: hidden rows never become a page's last key."""
    for path in ["/a.md", "/hidden-1.md", "/hidden-2.md", "/pub/b.md", "/pub/c.md"]:
        await mongo_store.put_file(file=_file("ns1", path=path))
    rules = [
        Permission(
            id="pub",
            principal_id="reader",
            namespace_id="ns1",
            path_prefix="/pub/",
            operations={"read"},
            created_at=utc_now(),
        )
    ]

    first, first_has_more = await mongo_store.list_dir(
        namespace_id="ns1", directory="/", recursive=True, limit=1, read_rules=rules
    )
    second, second_has_more = await mongo_store.list_dir(
        namespace_id="ns1", directory="/", recursive=True, after=first[-1].path, limit=1, read_rules=rules
    )

    assert [file.path for file in first] == ["/pub/b.md"]
    assert first_has_more is True
    assert [file.path for file in second] == ["/pub/c.md"]
    assert second_has_more is False


@pytest.mark.asyncio
async def test_displace_to_trash_and_restore(mongo_store):
    """TrashPrefix on the document family: identity-scoped trash path, former path, restore."""
    occupant = await create_file(mongo_store, ns="ns1", path="/b.md")

    trashed = await mongo_store.displace_to_trash(
        file_id=occupant.id, src=occupant.path, is_deleted=occupant.is_deleted
    )
    await mongo_store.restore_from_trash(file_id=occupant.id, src=trashed.path, dst="/restored/b.md")
    restored = await mongo_store.get_file_by_id(file_id=occupant.id)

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
            created_at=utc_now(),
        )
        for prefix in prefixes
    ]


@pytest.mark.asyncio
async def test_put_file_refuses_a_path_owned_by_another_live_file(mongo_store):
    """PathOwnedByOneFile on the document family, with a live owner."""
    owner = await create_file(mongo_store, ns="ns1", path="/a.md")
    intruder = _file("ns1", path="/a.md")

    with pytest.raises(DestinationExistsError):
        await mongo_store.put_file(file=intruder)

    assert (await mongo_store.get_file(namespace_id="ns1", path="/a.md")).id == owner.id
    assert await mongo_store.get_file_by_id(file_id=intruder.id) is None


@pytest.mark.asyncio
async def test_rename_dir_refuses_an_occupied_destination_and_moves_nothing(mongo_store):
    await store_collection_contract.check_rename_dir_refuses_an_occupied_destination_and_moves_nothing(mongo_store)


@pytest.mark.asyncio
async def test_child_listing_prunes_by_read_rules_and_hides_the_trash(mongo_store):
    """ListDirectoryChildren on the document family: a child prefix appears only for a
    visible descendant, and a root listing never shows the trash prefix."""
    await create_file(mongo_store, ns="ns1", path="/c.md")
    await create_file(mongo_store, ns="ns1", path="/pub/a.md")
    await create_file(mongo_store, ns="ns1", path="/priv/b.md")
    displaced = await create_file(mongo_store, ns="ns1", path="/pub/d.md")
    await mongo_store.displace_to_trash(file_id=displaced.id, src=displaced.path, is_deleted=displaced.is_deleted)

    children, _ = await mongo_store.list_children(
        namespace_id="ns1", directory="/", limit=100, read_rules=_read_rules("/c.md", "/pub/")
    )

    assert [child.path for child in children] == ["/c.md", "/pub/"]


@pytest.mark.asyncio
async def test_trash_child_listing_follows_the_former_path(mongo_store):
    readable = await create_file(mongo_store, ns="ns1", path="/pub/d.md")
    hidden = await create_file(mongo_store, ns="ns1", path="/priv/e.md")
    await mongo_store.displace_to_trash(file_id=readable.id, src=readable.path, is_deleted=readable.is_deleted)
    await mongo_store.displace_to_trash(file_id=hidden.id, src=hidden.path, is_deleted=hidden.is_deleted)

    children, _ = await mongo_store.list_children(
        namespace_id="ns1", directory="/.trash/", limit=100, read_rules=_read_rules("/pub/", "/.trash/")
    )

    assert [child.path for child in children] == [f"/.trash/{readable.id}/"]


@pytest.mark.asyncio
async def test_listing_hides_trash_outside_a_trash_scope_and_follows_the_former_path_inside(mongo_store):
    live = await create_file(mongo_store, ns="ns1", path="/pub/a.md")
    readable = await create_file(mongo_store, ns="ns1", path="/pub/d.md")
    hidden = await create_file(mongo_store, ns="ns1", path="/priv/e.md")
    readable_trash = await mongo_store.displace_to_trash(
        file_id=readable.id, src=readable.path, is_deleted=readable.is_deleted
    )
    await mongo_store.displace_to_trash(file_id=hidden.id, src=hidden.path, is_deleted=hidden.is_deleted)
    rules = _read_rules("/pub/", "/.trash/")

    at_root, _ = await mongo_store.list_dir(
        namespace_id="ns1", directory="/", recursive=True, limit=10, read_rules=rules
    )
    in_trash, _ = await mongo_store.list_dir(
        namespace_id="ns1", directory="/.trash/", recursive=True, limit=10, read_rules=rules
    )

    assert [file.id for file in at_root] == [live.id]
    assert [file.path for file in in_trash] == [readable_trash.path]


@pytest.mark.asyncio
async def test_listing_the_bare_trash_scope_returns_visible_entries(mongo_store):
    """TrashPrefix: `/.trash` and `/.trash/` are the same trash scope, as on the SQL stores."""
    readable = await create_file(mongo_store, ns="ns1", path="/pub/d.md")
    trashed = await mongo_store.displace_to_trash(
        file_id=readable.id, src=readable.path, is_deleted=readable.is_deleted
    )

    listed, _ = await mongo_store.list_dir(
        namespace_id="ns1", directory="/.trash", recursive=True, limit=10, read_rules=_read_rules("/pub/", "/.trash/")
    )

    assert [file.path for file in listed] == [trashed.path]


@pytest.mark.asyncio
async def test_reindex_cursor_round_trip(mongo_store):
    await mongo_store.set_reindex_cursor(key="ns1:/:p1", cursor="file-100")
    saved = await mongo_store.get_reindex_cursor(key="ns1:/:p1")
    await mongo_store.set_reindex_cursor(key="ns1:/:p1", cursor="file-200")
    advanced = await mongo_store.get_reindex_cursor(key="ns1:/:p1")
    await mongo_store.clear_reindex_cursor(key="ns1:/:p1")

    assert (saved, advanced) == ("file-100", "file-200")
    assert await mongo_store.get_reindex_cursor(key="ns1:/:p1") is None


@pytest.mark.asyncio
async def test_reindex_enumerates_trash_entries_only_for_a_trash_scope(mongo_store):
    """Reindex covers the set the straggler count checks: trash entries only in a trash scope."""
    occupant = await create_file(mongo_store, ns="ns1", path="/b.md")
    live = await create_file(mongo_store, ns="ns1", path="/c.md")
    trashed = await mongo_store.displace_to_trash(
        file_id=occupant.id, src=occupant.path, is_deleted=occupant.is_deleted
    )

    in_trash = await mongo_store.list_files_for_reindex(namespace_id="ns1", scope="/.trash/", after=None, limit=10)
    at_root = await mongo_store.list_files_for_reindex(namespace_id="ns1", scope="/", after=None, limit=10)

    assert [file.path for file in in_trash] == [trashed.path]
    assert [file.id for file in at_root] == [live.id]


@pytest.mark.asyncio
async def test_restore_from_trash_refuses_a_source_moved_concurrently(mongo_store):
    await store_collection_contract.check_restore_from_trash_refuses_a_source_moved_concurrently(mongo_store)


@pytest.mark.asyncio
async def test_displacement_cas_on_path_and_state(mongo_store):
    await store_collection_contract.check_displacement_cas_on_path_and_state(mongo_store)


@pytest.mark.asyncio
async def test_rename_refuses_a_deleted_file(mongo_store):
    await store_collection_contract.check_rename_refuses_a_deleted_file(mongo_store)


@pytest.mark.asyncio
async def test_rename_dir_into_an_ancestor_with_a_shadowed_name(mongo_store):
    await store_collection_contract.check_rename_dir_into_an_ancestor_with_a_shadowed_name(mongo_store)


@pytest.mark.asyncio
async def test_publish_conditioned_on_path_ownership(mongo_store):
    await store_collection_contract.check_publish_conditioned_on_path_ownership(mongo_store)


@pytest.mark.asyncio
async def test_every_argument_by_name(mongo_store):
    await store_collection_contract.check_every_argument_by_name(mongo_store)


@pytest.mark.asyncio
async def test_optional_argument_is_keyword_only(mongo_store):
    await store_collection_contract.check_optional_argument_is_keyword_only(mongo_store)


@pytest.mark.asyncio
async def test_path_order_is_byte_order(mongo_store):
    await store_collection_contract.check_path_order_is_byte_order(mongo_store)


# --- Collection-query contract (shared with the other store suites) ---


@pytest.mark.asyncio
async def test_list_dir_paged(mongo_store):
    await store_collection_contract.check_list_dir_paged(mongo_store)


@pytest.mark.asyncio
async def test_list_versions_paged(mongo_store):
    await store_collection_contract.check_list_versions_paged(mongo_store)


@pytest.mark.asyncio
async def test_list_versions_resumes_after_position(mongo_store):
    await store_collection_contract.check_list_versions_resumes_after_position(mongo_store)


@pytest.mark.asyncio
async def test_page_bound_counts_visible_entries(mongo_store):
    await store_collection_contract.check_page_bound_counts_visible_entries(mongo_store)


@pytest.mark.asyncio
async def test_children_page_bound_counts_visible_entries(mongo_store):
    await store_collection_contract.check_children_page_bound_counts_visible_entries(mongo_store)


@pytest.mark.asyncio
async def test_search_selection_paged(mongo_store):
    await store_collection_contract.check_search_selection_paged(mongo_store)


@pytest.mark.asyncio
async def test_list_search_files_excludes_tombstoned_current_version(mongo_store):
    await store_collection_contract.check_list_search_files_excludes_tombstoned_current_version(mongo_store)


@pytest.mark.asyncio
async def test_search_files_respect_parent_dir(mongo_store):
    await store_collection_contract.check_search_files_respect_parent_dir(mongo_store)


@pytest.mark.asyncio
async def test_list_children_paged(mongo_store):
    await store_collection_contract.check_list_children_paged(mongo_store)


@pytest.mark.asyncio
async def test_list_children_order(mongo_store):
    await store_collection_contract.check_list_children_order(mongo_store)


@pytest.mark.asyncio
async def test_search_files_byte_order(mongo_store):
    await store_collection_contract.check_search_files_byte_order(mongo_store)


@pytest.mark.asyncio
async def test_get_current_versions(mongo_store):
    await store_collection_contract.check_get_current_versions(mongo_store)


class _UpsertRaceDatabase:
    """The store's database, where the next upserts to one collection lose to a concurrent writer.

    Each lost upsert first lets the rival write its record, as a server that does not retry an
    upsert's duplicate-key error would leave it, then raises the duplicate-key error.
    ``rival(filter, update)`` writes the rival's record.
    """

    def __init__(self, database, *, collection: str, losses: int, rival) -> None:
        self._database = database
        self._collection = collection
        self._rival = rival
        self.losses = losses

    def __getattr__(self, name):
        target = getattr(self._database, name)
        if name != self._collection:
            return target
        race = self

        class _Collection:
            def __getattr__(self, attr):
                return getattr(target, attr)

            async def update_one(self, filter, update, **kwargs):  # noqa: A002 — mirrors the driver's name
                if race.losses:
                    race.losses -= 1
                    await race._rival(target, filter, update)
                    from pymongo.errors import DuplicateKeyError

                    raise DuplicateKeyError("E11000 duplicate key error")
                return await target.update_one(filter, update, **kwargs)

        return _Collection()


async def _rival_grant(collection, filter, update):  # noqa: A002 — mirrors the driver's name
    """Insert the same grant under another identity, as a concurrent regrant would."""
    await collection.update_one(filter, {"$set": {**update["$set"], "id": str(ULID())}}, upsert=True)


async def _rival_same_file(collection, filter, update):  # noqa: A002 — mirrors the driver's name
    """Insert the same file record, as a concurrent write of the same new file would."""
    await collection.update_one(filter, update, upsert=True)


def _grant_race(database, *, losses: int) -> _UpsertRaceDatabase:
    return _UpsertRaceDatabase(database, collection="permissions", losses=losses, rival=_rival_grant)


@pytest.mark.asyncio
async def test_grant_that_loses_to_a_concurrent_regrant_retries(mongo_store):
    """A grant whose upsert loses to a concurrent write of the same grant retries and replaces it."""
    mongo_store._database = _grant_race(mongo_store._database, losses=1)
    grant = Permission(
        id="g-mine",
        principal_id="p1",
        namespace_id="ns1",
        path_prefix="/a/",
        operations={"read"},
        created_at=utc_now(),
    )

    await mongo_store.set_permission(permission=grant)

    stored = await mongo_store.get_permissions(principal_id="p1", namespace_id="ns1")
    assert [(g.id, g.path_prefix, g.operations) for g in stored] == [("g-mine", "/a/", {"read"})]


@pytest.mark.asyncio
async def test_grant_that_keeps_losing_raises_conflict(mongo_store):
    """A grant whose retry loses again raises ConflictError, not the driver's duplicate-key error."""
    mongo_store._database = _grant_race(mongo_store._database, losses=2)
    grant = Permission(
        id="g-mine",
        principal_id="p1",
        namespace_id="ns1",
        path_prefix="/a/",
        operations={"read"},
        created_at=utc_now(),
    )

    with pytest.raises(ConflictError):
        await mongo_store.set_permission(permission=grant)


def _new_file_record(path: str) -> FileMeta:
    now = utc_now()
    return FileMeta(
        namespace_id="ns1",
        path=path,
        current_version_id="v1",
        current_version_number=1,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.asyncio
async def test_file_write_that_loses_to_the_same_new_file_retries(mongo_store):
    """A write that loses to a concurrent insert of the same file record updates it, not ``ConflictError``.

    The record has the same identity and path, so the write breaks neither store rule.
    """
    mongo_store._database = _UpsertRaceDatabase(
        mongo_store._database, collection="files", losses=1, rival=_rival_same_file
    )
    file_meta = _new_file_record("/x.md")

    await mongo_store.put_file(file=file_meta)

    assert (await mongo_store.get_file(namespace_id="ns1", path="/x.md")).id == file_meta.id


@pytest.mark.asyncio
async def test_file_write_that_keeps_losing_raises_conflict(mongo_store):
    """A file write whose retry loses again raises ConflictError, not the driver's duplicate-key error."""
    mongo_store._database = _UpsertRaceDatabase(
        mongo_store._database, collection="files", losses=2, rival=_rival_same_file
    )

    with pytest.raises(ConflictError):
        await mongo_store.put_file(file=_new_file_record("/x.md"))


@pytest_asyncio.fixture
async def mongo_vfs(tmp_path):
    """A VFS over this xdist worker's own empty MongoDB database, closed before the database is dropped."""
    from vfs.config import VFSConfig
    from vfs.vfs import VFS

    async with mongo_database("vfs") as uri:
        vfs = VFS(
            VFSConfig(metadata_store_uri=uri, blob_store_uri=f"file://{tmp_path / 'blobs'}/", otel_enabled=False)
        )
        await vfs.initialize()
        try:
            yield vfs
        finally:
            await vfs.close()


@pytest.mark.asyncio
async def test_vfs_close_closes_metadata_store(mongo_vfs):
    """StoreClosedWithVfs (MongoDB): the store's ``close()`` ran once and the client is released."""
    await store_collection_contract.check_vfs_close_closes_metadata_store(
        mongo_vfs, released=lambda store: store._client is None
    )


@pytest.mark.asyncio
async def test_artifact_update_keeps_other_provider_keys(mongo_store):
    await store_collection_contract.check_artifact_update_keeps_other_provider_keys(mongo_store)


@pytest.mark.asyncio
async def test_artifact_key_kept_exactly(mongo_store):
    await store_collection_contract.check_artifact_key_kept_exactly(mongo_store)


@pytest.mark.asyncio
async def test_offset_timestamp_stored_as_utc(mongo_store):
    await store_collection_contract.check_offset_timestamp_stored_as_utc(mongo_store)


@pytest.mark.asyncio
async def test_returned_timestamps_are_utc(mongo_vfs):
    await store_collection_contract.check_returned_timestamps_are_utc(mongo_vfs)


@pytest.mark.asyncio
async def test_rename_conflict_in_transaction_not_retryable(mongo_store):
    await store_collection_contract.check_rename_conflict_in_transaction_not_retryable(mongo_store)


@pytest.mark.asyncio
async def test_fulltext_unsupported_names_capability(mongo_vfs):
    """FulltextUnsupportedWithoutNativeCapability on a real MongoDB store: the error names the capability only."""
    from tests.access_search_contract import assert_names_capability_only
    from tests.vfs_world import admin_and_agent

    from vfs.errors import SearchTypeUnsupportedError
    from vfs.models import SearchType

    ns, _, agent = await admin_and_agent(mongo_vfs, operations={"read", "write"})
    with pytest.raises(SearchTypeUnsupportedError) as raised:
        await mongo_vfs.search(
            "hello", namespace_id=ns.id, scope="/", search_type=SearchType.FULLTEXT, principal_id=agent.id
        )

    assert_names_capability_only(str(raised.value))


@pytest.mark.asyncio
async def test_stat_reports_sizes_on_mongo(mongo_vfs):
    """StatTombstonedFileSizeZero and BatchedStatIncludesTombstonedFile on a real MongoDB store."""
    from tests.vfs_world import admin_and_agent

    vfs = mongo_vfs
    ns, _, agent = await admin_and_agent(vfs, operations={"read", "write", "delete"})
    await vfs.write("/a.md", namespace_id=ns.id, data=b"x" * 1234, principal_id=agent.id)
    await vfs.write("/gone.md", namespace_id=ns.id, data=b"soon gone", principal_id=agent.id)
    await vfs.delete("/gone.md", namespace_id=ns.id, principal_id=agent.id)

    single = await vfs.stat("/gone.md", namespace_id=ns.id, principal_id=agent.id)
    batched = await vfs.stat_many(["/a.md", "/gone.md"], namespace_id=ns.id, principal_id=agent.id)

    assert (single.is_deleted, single.size) == (True, 0)
    assert {path: (stat.is_deleted, stat.size) for path, stat in batched.items()} == {
        "/a.md": (False, 1234),
        "/gone.md": (True, 0),
    }


@pytest.mark.asyncio
async def test_trash_prefix_dot_matches_literally(mongo_store):
    """PrefixQueryLiteralMatching: the "." in the trash prefix matches only itself, so "/xtrash/" is not trash."""
    await create_file(mongo_store, ns="ns1", path="/xtrash/a.md")

    listed, _ = await mongo_store.list_dir(namespace_id="ns1", directory="/", recursive=True, limit=100)

    assert [item.path for item in listed] == ["/xtrash/a.md"]


@pytest.mark.asyncio
async def test_stored_timestamp_without_offset_reads_as_utc(mongo_store):
    await store_collection_contract.check_stored_timestamp_without_offset_reads_as_utc(mongo_store)


@pytest.mark.asyncio
async def test_gc_position_timestamp_held_to_utc(mongo_store):
    await store_collection_contract.check_gc_position_timestamp_held_to_utc(mongo_store)


@pytest.mark.asyncio
async def test_concurrent_artifact_updates_keep_every_key(mongo_store):
    await store_collection_contract.check_concurrent_artifact_updates_keep_every_key(mongo_store)


@pytest.mark.asyncio
async def test_contract_path_owned_by_one_file(mongo_store):
    await store_collection_contract.check_path_owned_by_one_file(mongo_store)


@pytest.mark.asyncio
async def test_contract_concurrent_creates_of_one_path_refused(mongo_store):
    await store_collection_contract.check_concurrent_creates_of_one_path_refused(mongo_store)


@pytest.mark.asyncio
async def test_contract_file_record_cannot_change_path(mongo_store):
    await store_collection_contract.check_file_record_cannot_change_path(mongo_store)


@pytest.mark.asyncio
async def test_contract_file_record_cannot_take_another_files_path(mongo_store):
    await store_collection_contract.check_file_record_cannot_take_another_files_path(mongo_store)


@pytest.mark.asyncio
async def test_contract_grant_identity_not_reused(mongo_store):
    await store_collection_contract.check_grant_identity_not_reused(mongo_store)


@pytest.mark.asyncio
async def test_contract_regrant_replaces_grant(mongo_store):
    await store_collection_contract.check_regrant_replaces_grant(mongo_store)


@pytest.mark.asyncio
async def test_contract_recursive_list_matches_whole_segments(mongo_vfs):
    await store_collection_contract.check_recursive_list_matches_whole_segments(mongo_vfs)


@pytest.mark.asyncio
async def test_contract_non_recursive_list_slash_forms_equal(mongo_vfs):
    await store_collection_contract.check_non_recursive_list_slash_forms_equal(mongo_vfs)


@pytest.mark.asyncio
async def test_contract_recursive_trash_list_excludes_lookalike_directory(mongo_vfs):
    await store_collection_contract.check_recursive_trash_list_excludes_lookalike_directory(mongo_vfs)

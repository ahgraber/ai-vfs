# Tasks: Scale hardening

Groups are in build-dependency order.
Unit tests live in `tests/unit/`; Postgres/Mongo/S3 legs live in `tests/integration/` and run via `podman compose`.
Every task that names a test is the evidence for the scenario(s) listed after it.

## 1. Schema, models, errors (contract)

- [x] Add `DestinationExistsError(VFSError)` to `src/vfs/errors.py`; add it to the `vfs.execute` error-translation table with `error_type="destination_exists"` (`src/vfs/vfs.py`).
- [x] Add `FileMeta.id: str` and `FileMeta.former_path: str | None` to `src/vfs/models.py`; add `VersionMeta.file_id` and remove `VersionMeta.file_path`.
- [x] Add `VFSConfig.gc_blob_grace_seconds` (default 86400), `VFSConfig.gc_batch_size` (default 1000), `VFSConfig.metadata_pool_size` (default 10), `VFSConfig.list_page_size` (default 1000), `VFSConfig.list_page_max` (default 10000) to `src/vfs/config.py`.
- [x] Update `src/vfs/stores/schema.py`: `files.id` PK (ULID), unique `(namespace_id, path)`, `files.parent_path`, `files.former_path`, index `(namespace_id, parent_path)`; `versions.file_id` replacing `file_path`, unique `(file_id, version_number)`, index `(file_id, version_number DESC)`; new tables `blobs`, `gc_leases`, `gc_progress`, `reindex_progress`, `index_profiles`.
- [x] Write Alembic migration `migrations/versions/0003_file_identity.py`: add `files.id` + backfill ULIDs; add `versions.file_id` + backfill by `(namespace_id, file_path)` join; swap constraints; drop `versions.file_path`; add `parent_path` + backfill; add `former_path`.
- [x] Write Alembic migration `migrations/versions/0004_gc_and_index_tables.py`: `blobs` (backfilled from distinct `versions.content_hash` with `last_touched_at = now()`), `gc_leases`, `gc_progress`, `reindex_progress`, `index_profiles` (seeded with each provider's current `params_hash` as serving).
- [x] Write Alembic migration `migrations/versions/0005_postgres_indexes.py` (Postgres-only branch): `(namespace_id, path text_pattern_ops)` on `files`; `gin(to_tsvector('simple', raw_text))` on `search_text_artifacts`.
- [x] Test `tests/unit/test_migrations.py::test_0003_backfills_file_identity_and_parent_path` — upgrade a 0002-shaped SQLite DB with files/versions; every version's `file_id` resolves to the file at its former `file_path`; `parent_path` equals `posixpath.dirname(path)` — evidence for `VersionsKeyedByFileIdentity`, `FileEntityIdIsULID`.
- [x] Test `tests/unit/test_migrations.py::test_0004_seeds_blobs_and_index_profiles` — every referenced hash has a `blobs` row; `index_profiles` serving hash equals the provider's `params_hash`.
- [x] Test `tests/unit/test_models.py::test_file_meta_carries_id_and_former_path`.
- [x] Bump `pyproject.toml` version `MINOR`; add the migration plan to the change (this file + `design.md` Risks).

## 2. SQL base adapter: pooled connections

- [x] Replace the held connection + `asyncio.Lock` in `src/vfs/stores/sql_metadata.py` with engine-pool usage: `_operation()` opens `engine.begin()` unless a task-bound connection exists; `transaction()` opens `engine.begin()` and binds the connection in the `ContextVar`.

- [x] Postgres: `create_async_engine(pool_size=config.metadata_pool_size, max_overflow=config.metadata_pool_size)`; SQLite: `pool_size=1`.

- [x] Move `create_all` behind `VFSConfig.metadata_store_uri` scheme `sqlite` only; Postgres `initialize()` verifies the Alembic head instead of running DDL (`_setup_trgm` moves into migration 0002/0005).

- [x] Test `tests/unit/test_sqlite_metadata.py::test_transaction_binds_connection_to_task` — two concurrent tasks each open `transaction()`; writes inside one are invisible to the other until commit; no deadlock — evidence for `TransactionRollbackOnError` under pooling.

- [x] Test `tests/unit/test_sqlite_metadata.py::test_child_task_does_not_inherit_parent_transaction` — a task spawned inside `transaction()` runs `_operation()` on its own connection (spy on the engine), not the parent's bound one — Astra design review, `PooledConnections` limit.

- [x] Test `tests/integration/test_postgres_metadata.py::test_concurrent_operations_use_multiple_connections` — 20 concurrent `stat` calls while one task holds a long `transaction()`; the stats complete before the transaction commits (no process-wide serialization).

- [x] Test `tests/integration/test_postgres_metadata.py::test_initialize_does_not_run_ddl_on_postgres` — captured `pg_stat_statements`/log shows no `CREATE` from `initialize()`.
  Written as a behavioral check (a dropped table is not recreated by `initialize()`) rather than a statement log.

## 3. Storage adapters: identity, rename CAS, paging, registry, lease, profiles

- [x] `put_file` / `get_file`: resolve by `(namespace_id, path)` including tombstoned rows; new `get_file_by_id(file_id)`.

- [x] `put_version(version, expected_version)`: key by `file_id`; keep CAS on `files.current_version_number`; keep `VersionCollisionError` translation on the `(file_id, version_number)` unique violation.

- [x] `get_version` / `list_versions` / `iter_versions_for_gc` / `list_reclaimable_versions`: key by `file_id`; the last two become keyset-paged by `(namespace_id, file_id)` with `after` and `limit`. `iter_versions_for_gc` pages one file's history by `(created_at, version_number)`; the tier evaluator still holds one file's full history in memory, because choosing survivors needs all of it.

- [x] New `rename_file(file_id, src_path, dst_path)`: the path CAS `UPDATE`; zero rows → `ConflictError`; unique violation → `DestinationExistsError`; maintains `parent_path`.

- [x] New `rename_prefix(namespace_id, src_prefix, dst_prefix)`: per-row CAS over live rows under the prefix inside the caller's transaction; occupancy pre-check per destination; returns the list of `(file_id, src, dst)`.

- [x] New `displace_to_trash(file_id)`: sets `path = /.trash/<id>/<basename>`, `former_path = old path`, `parent_path`; new `restore_from_trash(file_id, dst_path)` clears `former_path` through `rename_file`.

- [x] `list_dir(namespace_id, prefix, recursive, *, after, limit, include_trash)`: non-recursive = `parent_path` equality; recursive = escaped prefix `LIKE`; excludes `/.trash/%` unless `include_trash`; keyset on `path`; returns `(entries, next_cursor)`.

- [x] New `get_current_versions(namespace_id, file_ids)` set-based fetch (join `files.current_version_id`), chunked at 500.

- [x] Blob registry (`BlobClaimFence`): `touch_blob(hash) -> bool` (autocommit conditional upsert using DB `now()`; false when a live fence exists; clears an expired fence), `retouch_blob_in_txn(hash) -> bool` (same condition inside the caller's transaction; takes the row lock on relational stores), `list_reclaimable_blobs(grace, after, limit)` (anti-join `versions`, `last_touched_at < now() - grace`, no live fence), `claim_blob_for_reclaim(hash, owner, ttl) -> bool` (CAS on grace + no live fence), `verify_and_renew_reclaim(hash, owner, ttl) -> bool`, `clear_reclaim(hash, owner)`, `delete_blob_row_if_owner(hash, owner) -> bool`.

- [x] GC lease: `acquire_gc_lease(name, owner, ttl) -> bool`, `renew_gc_lease`, `release_gc_lease`; progress: `get_gc_cursor(name)`, `set_gc_cursor(name, cursor)`; reindex progress: `get_reindex_cursor(key)`, `set_reindex_cursor`, `clear_reindex_cursor`.

- [x] Index profiles: `get_index_profile(provider_key) -> (serving, accepted)`, `set_index_profile(provider_key, serving, accepted)`.

- [x] Mongo adapter (`src/vfs/stores/mongo_metadata.py`): the same methods; `rename_file` via `find_one_and_update` with `path == src` filter and unique-index violation → `DestinationExistsError`; `rename_prefix` per-document in destination order; blob registry with `gc_claim` token (`lock_and_touch_blob` retries with backoff while claimed); lease via conditional `find_one_and_update`.

- [x] Extend `src/vfs/protocols/metadata.py` with every method above.

- [x] Test `tests/unit/test_sqlite_metadata.py::test_versions_keyed_by_file_identity` — evidence for `VersionsKeyedByFileIdentity`.

- [x] Test `tests/unit/test_sqlite_metadata.py::test_path_owned_by_one_file` — second `put_file` with the same path (owner tombstoned) is rejected — `PathOwnedByOneFile`.

- [x] Test `tests/unit/test_sqlite_metadata.py::test_list_dir_paged_250_by_100` — `ListDirPaged`.

- [x] Test `tests/unit/test_sqlite_metadata.py::test_list_dir_non_recursive_uses_parent_path` — captured `EXPLAIN QUERY PLAN` shows the `(namespace_id, parent_path)` index.

- [x] Test `tests/unit/test_sqlite_metadata.py::test_rename_cas_on_source_path` — `RenameCASOnSourcePath`.

- [x] Test `tests/unit/test_sqlite_metadata.py::test_rename_onto_owned_path_raises_destination_exists` — `RenameOntoOwnedPathIsDistinctError`.

- [x] Test `tests/unit/test_sqlite_metadata.py::test_blob_registered_before_bytes_stored` — `HashRegisteredBeforeBytesStored` (fake blob store asserts the row exists at `put` time).

- [x] Test `tests/unit/test_sqlite_metadata.py::test_reclaimable_blobs_without_blob_enumeration` — `OrphanEnumerationDoesNotListBlobStore`, `ReferencedHashIsNotReclaimable`.

- [x] Test `tests/unit/test_sqlite_metadata.py::test_gc_lease_refused_while_held_and_acquirable_after_expiry` — `SecondSweepRefusedWhileLeaseHeld`, `ExpiredLeaseIsAcquirable`.

- [x] Test `tests/unit/test_sqlite_metadata.py::test_index_profile_serving_and_accepted_round_trip` — `ServingAndAcceptedPersisted`, `RetireRemovesFromAccepted`.

- [x] Test `tests/integration/test_postgres_metadata.py::test_rename_cas_and_destination_exists` — same two rename scenarios on Postgres.

- [x] Test `tests/integration/test_postgres_metadata.py::test_retouch_fails_under_live_fence_and_succeeds_after_expiry` — a second store instance claims the fence; the writer's `retouch_blob_in_txn` returns false while the fence is live and true (with the fence cleared) after expiry — the **fence-wait and takeover write-sites** (`ReviveDuringSweepNeverLoses`).

- [x] Test `tests/integration/test_postgres_metadata.py::test_fence_survives_gc_transaction_abort` — claim, delete text, abort the transaction; the fence is still present and a writer's re-touch still fails (Astra design review §1).

- [x] Test `tests/integration/test_postgres_metadata.py::test_claim_cas_rejects_recently_touched_hash` — a touch inside the grace window before the claim makes `claim_blob_for_reclaim` return false (Astra design review §2).

- [x] Test `tests/integration/test_postgres_metadata.py::test_list_dir_prefix_like_uses_text_pattern_ops_index` — captured `EXPLAIN` shows an index scan on `(namespace_id, path text_pattern_ops)`.

- [x] Test `tests/integration/test_mongo_metadata.py::test_rename_cas_destination_exists_and_prefix_rename_order` — `RenameCASOnSourcePath`, `RenameOntoOwnedPathIsDistinctError`, and `SubtreeMovePartialOnBestEffortStore` at the adapter level (inject a failure after the first document).

- [x] Test `tests/integration/test_mongo_metadata.py::test_fence_blocks_touch_and_claim_respects_grace` — the **document-family fence path**: `touch_blob` returns false while a live fence exists and true after expiry; `claim_blob_for_reclaim` returns false for a hash touched inside the grace window (Astra design review §2/§4).

- [x] Test `tests/integration/test_mongo_metadata.py::test_gc_lease_conditional_update` — `SecondSweepRefusedWhileLeaseHeld` on Mongo.

## 4. VFS file operations: identity, revive, move, trash, paging

- [x] `_require_canonical`: add the reserved-prefix check (`/.trash/` or below) for `write`, `copy` destination, and `move` destination → `ValueError`; `read`/`stat`/`versions`/`list`/`search`/`move` source under `/.trash/` remain allowed.

- [x] `write`: resolve owner including tombstoned; revive branch clears `is_deleted`; new-file branch mints `File.id`; the blob protocol from `design.md` (`touch_blob` → `blob.put` → in-transaction `lock_and_touch_blob` → re-put when `first_seen_at > touched_at` → `index_text` → `put_version`).

- [x] `read`, `stat`, `versions`, `rollback`, `delete`: resolve path → file once at the boundary; key everything after by `file_id`.

- [x] `copy`: new identity; `search_meta` propagation rule from group 6.

- [x] `move(src, dst, *, replace=False)`: single file — resolve source, check destination owner (live → refuse unless `replace`; tombstoned → displace), displace via `displace_to_trash`, `rename_file`, single audit event; directory-style source — `rename_prefix` inside one `transaction()` with the same per-destination rule; source under `/.trash/` → `restore_from_trash`.

- [x] Relational move pre-lock: `lock_files_for_update(file_ids)` in `id` order before any path update, re-validate under the lock; wrap the whole move transaction in a bounded retry (3) on serialization/deadlock errors, then `ConflictError`.

- [x] Test `tests/integration/test_postgres_metadata.py::test_opposite_replace_moves_do_not_deadlock` — two concurrent `move(/a,/b,replace)` and `move(/b,/a,replace)`; both complete (one may retry); each file owns exactly one path — Astra design review §3.

- [x] `list(namespace, prefix, *, principal, recursive, limit, cursor)` → always `(entries, next_cursor)`, page-bounded by `list_page_size` when the caller supplies no `limit`; `Session.list` passes paging through and `Session.list_all` pages to exhaustion for the callers that need the whole scope; `ls` stops synthesizing directories from a full recursive scan — it lists `parent_path` children plus distinct child prefixes from one query.

- [x] Test `tests/unit/test_file_identity.py::test_write_new_path_mints_identity` — `FirstWrite`, `FileEntityIdIsULID`.

- [x] Test `tests/unit/test_file_identity.py::test_write_revives_tombstoned_file` — `WriteRevivesTombstonedFile` (the **revive write-site**).

- [x] Test `tests/unit/test_file_identity.py::test_delete_keeps_identity_and_path` — `DeletedFileKeepsIdentity`.

- [x] Test `tests/unit/test_file_identity.py::test_copy_creates_new_identity` — `CopyToNewPath`.

- [x] Test `tests/unit/test_blob_registry.py::test_write_restarts_from_touch_when_retouch_fails` — fake store makes `retouch_blob_in_txn` return false once; the write aborts the transaction, touches again, re-puts the blob, and publishes — the **restart write-site** (`InProgressWriteContentNeverReclaimed`).

- [x] Test `tests/unit/test_blob_registry.py::test_write_waits_on_live_fence_then_takes_over_after_expiry` — the **fence-wait and takeover write-sites** at the VFS level.

- [x] Test `tests/unit/test_move.py::test_move_keeps_identity_history_and_version_numbers` — `MoveToNewPath`, `MoveCreatesNoVersion`, `FileIdentityStableAcrossRename`, `HistoryVisibleUnderNewPath`.

- [x] Test `tests/unit/test_move.py::test_move_onto_live_occupant_refused` — `MoveOntoLiveOccupantRefused`.

- [x] Test `tests/unit/test_move.py::test_move_replace_displaces_live_occupant_to_trash` — `MoveWithReplaceDisplacesLiveOccupant` (the **replace write-site**).

- [x] Test `tests/unit/test_move.py::test_move_onto_tombstoned_path_displaces_without_replace` — `MoveOntoTombstonedPathDisplaces` (the **tombstoned-occupant write-site**).

- [x] Test `tests/unit/test_move.py::test_subtree_move` — `SubtreeMove`.

- [x] Test `tests/unit/test_move.py::test_subtree_move_refused_by_one_occupant_changes_nothing` — `SubtreeMoveRefusedByOneOccupant`.

- [x] Test `tests/unit/test_move.py::test_move_atomic_on_failure` — inject a failure mid-`rename_prefix` on SQLite; no path changed, no trash entry — `MoveAtomicOnTransactionalStore`.

- [x] Test `tests/unit/test_move.py::test_move_source_concurrently_renamed` — `MoveSourceConcurrentlyRenamed`.

- [x] Test `tests/unit/test_move.py::test_move_nonexistent_source` — `MoveNonexistentSource`.

- [x] Test `tests/unit/test_trash.py::test_direct_write_and_move_into_trash_rejected` — `DirectWriteIntoTrashRejected`, `MoveIntoTrashRejected`.

- [x] Test `tests/unit/test_trash.py::test_trash_excluded_from_root_listing_and_search` — `TrashExcludedFromRootListing` plus the search-scope counterpart.

- [x] Test `tests/unit/test_trash.py::test_trash_listed_when_scoped_with_former_path` — `TrashListedWhenScoped`.

- [x] Test `tests/unit/test_trash.py::test_trash_entry_readable_and_versions_queryable` — `TrashEntryReadable`.

- [x] Test `tests/unit/test_trash.py::test_restore_from_trash_clears_former_path` — `RestoreFromTrash` (the **restore write-site**).

- [x] Test `tests/unit/test_pagination.py::test_list_paged_exactly_once` — `ListPaged`.

- [x] Test `tests/unit/test_fs_ops.py::test_ls_does_not_recursively_scan` — `ls` on a 3-level tree issues one `list_dir` call at depth 1 (spy on the store) — `ChildListingDoesNotScanSubtree`.

- [x] Test `tests/unit/test_permission_aggregate.py::test_child_prefix_listing_uses_visible_descendants` — `ChildPrefixesFollowVisibility`.

- [x] Test `tests/unit/test_pagination.py::test_list_cursor_is_opaque` — the `list` cursor is opaque and never returns a raw path.

- [x] Test `tests/unit/test_permission_aggregate.py::test_sql_predicate_matches_evaluator_on_metacharacter_paths` and `::test_mongo_predicate_matches_evaluator_on_metacharacter_paths` — `AggregatePruningMatchesPerPathCheck` for both compiled predicates over `LIKE`/regex metacharacters.

- [x] Test `tests/integration/test_session_operations.py::test_subtree_move_partial_on_mongo_is_never_lossy` — `SubtreeMovePartialOnBestEffortStore` end to end (the **best-effort partial write-site**).

## 5. GC: lease, batches, checkpoints, no-loss blob sweep

- [x] `GarbageCollector.run`: acquire lease or return `GCResult(skipped=True, reason="lease held")`; renew during the run; release at the end.
- [x] `_version_gc` / `_tier_version_gc`: keyset-paged enumeration from `gc_progress` cursor; `delete_versions` in batches of `gc_batch_size`; cursor advanced per batch.
- [x] `_blob_gc`: `list_reclaimable_blobs(grace, after, limit)` in batches; per hash the `BlobClaimFence` protocol (claim CAS → [txn] lock, re-check refs, delete text, commit → verify/renew fence → `blob.delete` with `gc_blob_delete_timeout_seconds` → `delete_blob_row_if_owner`); cursor per batch.
- [x] Add `VFSConfig.gc_claim_ttl_seconds` (default 300) and `VFSConfig.gc_blob_delete_timeout_seconds` (default 10).
- [x] Test `tests/unit/test_gc.py::test_blob_gc_skips_hash_when_claim_cas_fails` — a touch between candidate selection and claim makes the claim return false; nothing is deleted.
- [x] Test `tests/unit/test_gc.py::test_blob_gc_does_not_delete_blob_after_fence_expired` — fence verification fails before the delete; `blob.delete` is not called and the row is left for the next sweep (the **fence-verify write-site**).
- [x] Test `tests/unit/test_gc.py::test_blob_gc_row_delete_is_owner_conditional` — `delete_blob_row_if_owner` returns false after a writer takeover; GC stops for that hash.
- [x] Add `vfs.repair_blob_registry()` (consistency job) using `BlobStore.list_hashes`: reports unregistered blobs and registry rows with no blob; deletes nothing.
- [x] Test `tests/unit/test_gc.py::test_gc_skips_when_lease_held` — `OnlyOneSweepAtATime`.
- [x] Test `tests/unit/test_gc.py::test_interrupted_sweep_resumes_from_cursor` — `InterruptedSweepResumes`.
- [x] Test `tests/unit/test_gc.py::test_blob_gc_respects_grace_window` — `InProgressWriteContentNeverReclaimed` (hash touched inside the window is not a candidate).
- [x] Test `tests/unit/test_gc.py::test_blob_gc_deletes_blob_before_row_and_commit` — ordered spy on store/blob calls (the **GC ordering write-site**).
- [x] Test `tests/unit/test_gc.py::test_delete_versions_batched_under_bind_limit` — 5000 reclaimable ids → statements of ≤ `gc_batch_size` ids.
- [x] Test `tests/unit/test_gc.py::test_repair_finds_unregistered_blob_and_deletes_nothing` — `RepairFindsUnregisteredBlob`.
- [x] Test `tests/integration/test_gc_cross_replica.py::test_publish_during_sweep_never_loses` — two `VFS` instances on one Postgres + local blob store; GC held open after the row lock while the other instance writes the same hash; assert readable afterward — `PublishDuringSweepNeverLoses`, `ReviveDuringSweepNeverLoses`, `TextArtifactGcFollowsContentOrphan`, `LiveReferencedContentNeverSwept`.
  Parametrized over a shared SQLite file, PostgreSQL, and MongoDB.
- [x] Test `tests/integration/test_gc_cross_replica.py::test_second_replica_sweep_refused` — `SecondSweepRefusedWhileLeaseHeld` end to end.
  Parametrized over a shared SQLite file, PostgreSQL, and MongoDB.
- [x] Test `tests/integration/test_gc_cross_replica.py::test_mongo_gc_claim_path_never_loses` — the **document-family claim write-site** end to end.
  Covered by the `mongo` parameter of every test in `test_gc_cross_replica.py`.
- [x] Wrap the GC act phases in the tests above with `no_task_leaks(action="raise")`.

## 6. Search: dual-profile freshness, set-based straggler check, paging, Postgres prune

- [x] `SearchArtifact.is_usable(current_content_hash, accepted_params_hashes: set)`; `NativeTextSearch.accepted_params_hashes()` reads `index_profiles`.

- [x] `vfs.index_profile_migrate(provider_key, new_params_hash)` and `vfs.index_profile_retire(provider_key, params_hash)` (the latter deletes the retired profile's text artifacts).

- [x] `reindex`: keyset by `file_id` in batches of 200; `reindex_progress` cursor per `(namespace_id, scope)`; skip versions whose artifact is already accepted; clear cursor on completion.

- [x] Propagation on `rollback`/`copy`: if the source artifact's `params_hash` ∉ accepted, read the blob and `index_text` under serving inside the version transaction; otherwise copy the manifest.

- [x] `_native_search`: replace the app-side loop with one set-based straggler count over the visible scope (predicate compiler from group 7) and an artifact-identity predicate on `search_meta` (SQLite `json_extract`, Postgres `->>`); `ReindexRequiredError` when the count is non-zero.

- [x] Postgres `_regex_search`: literal prune via shared `vfs/search/_literal.py`; candidate fetch chunked at 500 hashes; keep RE2 verification. (Implemented; the prune's effect on rows fetched still needs the Postgres leg — see the `test_postgres_search_prune.py` tasks below.)

- [x] Test `tests/unit/test_search_literal.py` — the shared extractor prunes only on literals mandatory for every match, so the accelerated result set cannot lose a brute-force match.

- [x] Postgres `_fulltext_search`: use the `gin(to_tsvector('simple', raw_text))` index (query unchanged; verify plan).
  Plan evidence is `test_postgres_search_prune.py::test_fulltext_uses_tsvector_index`.

- [x] `vfs.search(..., limit, cursor)` → `(results, next_cursor)` as a response bound over the full result (path order for GLOB/FIND/REGEX; `(score DESC, path)` for FULLTEXT); `Session.search` passes `limit`/`cursor` through.
  The work-bound pipeline is out of scope here (proposal Open Questions).

- Moved to `2026-09-19-unified-paging`: paging arguments on `fs_ops.grep/find/glob` (they land there as the `Page` dict with the sandbox ceiling; see design `SearchReturnShapeDeferred`).

- [x] Test `tests/unit/test_search_envelope.py::test_accepted_previous_profile_is_fresh` — `AcceptedPreviousProfileIsFresh`.

- [x] Test `tests/unit/test_search_envelope.py::test_retired_profile_is_stale` — `RetiredProfileIsStale`.

- [x] Test `tests/unit/test_cold_index_reindex.py::test_migration_in_progress_serves_both_profiles` — `MigrationInProgressServesBothProfiles`.

- [x] Test `tests/unit/test_cold_index_reindex.py::test_reindex_resumes_from_cursor_without_rereading` — `ReindexResumesAfterInterruption` (spy on `blob.get`).

- [x] Test `tests/unit/test_cold_index_reindex.py::test_rollback_to_stale_profile_version_derives_fresh_artifact` — `RollbackToStaleProfileVersionDerivesFreshArtifact` (the **derive-on-propagate write-site**, rollback).

- [x] Test `tests/unit/test_cold_index_reindex.py::test_copy_from_stale_profile_version_derives_fresh_artifact` — same write-site through `copy`.

- [x] Test `tests/unit/test_cold_index_reindex.py::test_rollback_copies_manifest_when_fresh` — `RollbackCopiesSearchMeta` (the **propagate write-site**).

- [x] Test `tests/unit/test_cold_index_reindex.py::test_moved_file_searchable_without_reindex` — `MoveDestinationPropagatesSearchMeta`.
  Exists as `tests/unit/test_native_text_search.py::...::test_move_destination_propagates_search_meta`.

- [x] Test `tests/unit/test_native_text_search.py::test_straggler_check_is_one_query` — spy: one store query regardless of file count; result equals the per-entry classification (`AnyStragglerFailsLoud`, `DecidedNonMatchExcluded` preserved).

- [x] Test `tests/unit/test_native_text_search.py::test_sqlite_stored_text_reads_bounded_by_candidates` — `StoredTextReadsBoundedByCandidates` on SQLite (spy on rows fetched).

- [x] Test `tests/unit/test_pagination.py::test_regex_results_paged_exactly_once` — `RegexResultsPaged`.

- [x] Test `tests/unit/test_pagination.py::test_fulltext_any_pages_in_rank_order` — `RankedResultsPageInRankOrder`.

- [x] Test `tests/integration/test_postgres_search_prune.py::test_regex_prune_reads_only_candidates` — 10 000 rows, 5 matches; rows fetched ≈ candidates — `StoredTextReadsBoundedByCandidates` on Postgres; captured `EXPLAIN` shows the trigram index.

- [x] Test `tests/integration/test_postgres_search_prune.py::test_fulltext_uses_tsvector_index` — captured `EXPLAIN`.

- [x] Test `tests/integration/test_postgres_metadata.py::test_regex_result_set_equals_brute_force_after_prune` — `ResultSetEquivalentToBruteForce` preserved with pruning.
  Parametrized over the literal-extractor regressions.

## 7. Access control: aggregate evaluation and trash visibility

- [x] Extract `_prefix_matches` + longest-prefix selection into a pure `vfs/access/evaluate.py` with `allowed(rules, path, op) -> bool` and `visible(rules, paths) -> set[str]`; `check_permission` and the VFS pruning both call it.

- [x] `list` and `search`: fetch the principal's rules once; prune in memory; evaluate `former_path` for trash entries.

- [x] Predicate compiler `vfs/access/predicate.py`: rules → SQL `WHERE` fragment (and Mongo `$or`/`$regex` document) for read-visibility; used by the straggler count.

- [x] Test `tests/unit/test_permission_aggregate.py::test_visible_matches_per_path_check_property` — Hypothesis over random rule sets and candidate paths: `visible(rules, paths) == {p for p in paths if allowed(rules, p, "read")}` — `AggregatePruningMatchesPerPathCheck`.

- [x] Test `tests/unit/test_permission_aggregate.py::test_predicate_compiler_matches_evaluator_on_sqlite` — compiled predicate over a seeded `files` table returns the same set as the evaluator (the **compiled-predicate write-site**).

- [x] Test `tests/integration/test_mongo_metadata.py::test_predicate_compiler_matches_evaluator_on_mongo` — same on the document family.

- [x] Test `tests/unit/test_trash.py::test_trash_visibility_follows_former_path` — `TrashVisibilityFollowsFormerPath`.

- [x] Test `tests/unit/test_permission_aggregate.py::test_list_and_search_fetch_rules_once` — spy: one `permissions` fetch per operation.

## 8. Observability: move audit

- [x] `audit_move(meta, namespace_id, principal_id, moved: list[(file_id, src, dst)], displaced: list[(file_id, former_path, trash_path)], replace: bool)`; single event, `path = dst` (single) or `dst_prefix` (subtree), no `version_id`.
- [x] Test `tests/unit/test_observability.py::test_single_file_move_audited` — `SingleFileMoveAudited`.
- [x] Test `tests/unit/test_observability.py::test_replace_move_audits_displaced_occupant` — `ReplaceMoveAuditsDisplacedOccupant`.
- [x] Test `tests/unit/test_observability.py::test_subtree_move_single_event_lists_all_files` — `SubtreeMoveAudited`.
- [x] Test `tests/unit/test_observability.py::test_move_span_attributes_unchanged` — `MoveSpan` still passes.
  Exists as `tests/unit/test_observability.py::TestSpanAttributes::test_all_vfs_operations_carry_principal_id_on_spans`.

## 9. Execution: rename through the sandbox

- [x] `FsPort.move(src, dst, replace=False)` in `src/vfs/protocols/fs_port.py`; `SessionFsPort.move` charges the counter and delegates to `session.move`.
- [x] `MontyVfsOS.path_rename` → `move(replace=False)`; no replacing verb, because the interpreter's only rename verb is `Path.rename` (it provides no `Path.replace`, `os.rename` or `os.replace`); ensure `DestinationExistsError` survives the downcast (add to the sentinel list in `monty_provider.py`).
- [x] just-bash: replace the `mv` builtin: `mv SRC DST` → `move(replace=False)`; `mv -f SRC DST` → `move(replace=True)`; `DestinationExistsError` → non-zero exit with message on stderr.
- [x] `Session.move(src, dst, replace=False)` passthrough.
- [x] Test `tests/unit/test_fs_port.py::test_fs_port_move_keeps_history_and_charges_budget` — `FsPortMoveKeepsHistory`.
- [x] Test `tests/unit/test_fs_port.py::test_fs_port_move_refuses_occupied` — `FsPortMoveRefusesOccupiedDestination`.
- [x] Test `tests/unit/test_monty_mount.py::test_native_rename_refuses_occupied_and_translates` — `NativeRenameRefusesOccupiedDestination` (`error_type="destination_exists"`).
- [x] Test `tests/unit/test_monty_mount.py::test_native_replace_is_not_available_in_sandbox` — `NativeReplaceIsNotAvailableInSandbox`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_mv_refuses_occupied` — `BashMvRefusesOccupiedDestination`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_mv_force_replaces` — `BashMvForceReplaces`.
- [x] Test `tests/unit/test_execute.py::test_destination_exists_translated` — the error-translation table row.

## 10. Docs and closeout

- [x] Update `.specs/changes/2026-07-18-posix-filesystem-semantics/proposal.md`: the `move`/`rename` row now reads "supported via `FsPort.move`; every sandbox rename verb refuses occupied, `mv -f` replaces" and points here.
- [x] Update `README`/docs: paging on `list`/`search`, `move(replace=)`, `/.trash/`, GC lease and grace config, index-profile migration runbook.
- [x] Run `uv run pytest -n auto`, then `uv run pytest -m isolate`, then the Postgres/Mongo/S3 integration legs via `podman compose`; record results in the PR.
  Done 2026-09-25 with PostgreSQL, MongoDB, and RustFS up: 968 passed, 5 skipped (environment checks only); no test carries the `isolate` marker.
  Record these results in the commit or PR description.
- [x] Run the format/lint hooks; run `sdd-verify` on this change.
  Done 2026-09-25: `prek run --files` over every changed and new file passes and modifies nothing (`--all-files` cannot run in the sandbox, which denies reading `.claude/settings.json`); `sdd-verify` round 4 leaves no blocker (group 18).

## 11. Verify remediation (2026-09-22)

Fixes for the `sdd-verify` report in `.verify/report.md`, each with a test that failed first.

- [x] Trash entries are governed by their former path for every operation, not only `list`: `_check_perm` resolves a `/.trash/` path to the entry's `former_path` (`tests/unit/test_trash.py::test_trash_prefix_grant_cannot_stat_read_or_list_versions_of_entry`, `::test_trash_prefix_grant_cannot_move_entry_out`, `::test_former_path_reader_can_stat_and_read_trash_entry`).
- [x] The `list` cursor names only a path the principal was shown: the store applies the compiled visibility predicate inside the paged query (SQL and Mongo), so the keyset key is always visible (`tests/unit/test_pagination.py::test_list_pages_yield_visible_entries_exactly_once_and_cursor_names_only_visible_paths`, Hypothesis).
- [x] `mandatory_literal` is sound: `{0}`, `{0,n}`, `{,n}` and multi-character escapes (`\x61`, octal, `\p`, `\Q`) refuse to prune; a counted quantifier's digits are not literal text; an escaped `]` does not close a class (`tests/unit/test_search_literal.py::test_every_line_the_regex_matches_contains_the_literal`, Hypothesis, plus parametrized regressions).
- [x] SQLite prefix matching is case-sensitive and wildcard-free: `schema.path_startswith` compiles to `GLOB` on SQLite and escaped `LIKE` on Postgres, used by `list_dir`, `rename_prefix`, the trash exclusion, reindex enumeration, and the permission predicate compiler (`tests/unit/test_move.py::test_subtree_move_relocates_exactly_the_files_under_the_source_prefix`, `tests/unit/test_permission_aggregate.py::test_sql_predicate_equals_evaluator_for_arbitrary_rules_and_paths`, Hypothesis).
- [x] One GC lease for every sweep regardless of namespace scope (`tests/unit/test_gc.py::TestGarbageCollector::test_second_sweep_refused_while_any_sweep_runs`).
- [x] Registry, fence, and lease timestamps use the database clock (`schema.database_utc_iso` on SQL, `$$NOW` on Mongo) (`tests/unit/test_sqlite_metadata.py::TestBlobRegistryAndCoordination::test_skewed_*`, `tests/integration/test_mongo_metadata.py::test_skewed_replica_clock_cannot_take_a_live_lease_or_fence`).
  MongoDB rejects `$expr` in an upsert filter, so `touch_blob` and `acquire_gc_lease` on Mongo are a server-clock conditional update followed by an insert-if-absent that leaves an existing row unchanged.
- [x] A writer waits up to `_FENCE_WAIT_BUDGET_SECONDS` (5 s) on a live fence before `ConflictError`; `copy` and `rollback` restart from the touch on a fence conflict and raise `ConflictError`, never the internal signal (`tests/unit/test_blob_registry.py`).
- [x] A move that fails after some writes persisted (best-effort store) writes one audit event marked `"partial": true` listing what completed (`tests/unit/test_observability.py::TestCopyMoveAuditRegression::test_partially_applied_replace_move_audits_what_completed`, `::test_failed_transactional_move_writes_no_audit_event`).
- [x] A tombstoned trash entry is movable out and revives on write (`tests/unit/test_trash.py::test_tombstoned_trash_entry_moves_out_and_revives_with_history`).
- [x] just-bash `mv` resolves relative operands against the shell's current directory and reports refused moves as exit 1 (`tests/unit/test_just_bash_provider.py::TestBashMove`).
- [x] `alembic upgrade head` runs through async driver URLs (`postgresql+asyncpg://`), the only PostgreSQL driver the `postgres` extra installs (`tests/unit/test_migrations.py::test_migrations_run_through_an_async_driver_url`); Postgres fixtures migrate to head instead of skipping.
- [x] Mongo adapter tests ported to file identities; they previously relied on path-keyed versions that only the SQL store still accepts.
- [x] Run the Postgres and Mongo legs: `uv run pytest tests/integration` → 166 passed, 6 skipped (S3), serially and with `-n auto` (2026-09-23).

## 12. Second remediation round (2026-09-23)

- [x] The GC lease is renewed after every version batch; a sweep that loses it stops (`tests/unit/test_gc.py::TestGarbageCollector::test_version_sweep_stops_when_lease_renewal_fails`).
- [x] `iter_versions_for_gc` reads a file's history in keyset pages (`tests/unit/test_gc.py::TestTierEvaluator::test_iter_versions_for_gc_reads_history_in_bounded_pages`).
- [x] The straggler count is one query over the visible scope (scope + compiled permission predicate), with no per-file bind parameters, on SQL and Mongo; the SQLite no-literal regex scan runs in chunks (`tests/unit/test_native_text_search.py::TestNativeTextSearchCapability::test_straggler_count_covers_the_visible_scope_without_listing_ids`, `::test_sqlite_regex_without_literal_handles_scopes_past_the_bind_limit`, `tests/integration/test_mongo_metadata.py::test_straggler_count_covers_the_visible_scope`).
- [x] Postgres regex reads one text row per content hash, preferring the serving profile (`tests/integration/test_postgres_search_prune.py::test_regex_reads_one_text_per_content_during_profile_migration`).
- [x] `move` rejects a file source with a directory destination and the reverse (`tests/unit/test_move.py::test_move_rejects_mismatched_source_and_destination_forms`).
- [x] Restoring a trash directory as a subtree clears `former_path` (superseded in group 14: directory-form trash sources are rejected).
- [x] The reindex cursor is keyed by the serving profile (`tests/unit/test_cold_index_reindex.py::test_reindex_under_a_new_serving_profile_ignores_the_old_profiles_cursor`).
- [x] `SessionListAll` requirement added (`specs/session/spec.md`) with tests (`tests/unit/test_session.py::TestSessionListAll`).
- [x] The SQL store's path-keyed shims (`put_version`, `get_version`, `list_versions`, `iter_versions_for_gc`) are removed, so SQL and Mongo accept the same identity-keyed calls; 43 tests ported.
- [x] Removed the uncalled `GarbageCollector.sweep_retired_text_params`; `index_profile_retire` deletes retired text directly.
- [x] `design.md` corrected: GC step 2 takes no row lock (the fence already excludes writers).
- [x] `MetadataStoreProtocol` states the migrated-schema startup rule (`MigratedSchemaRequired`).
  PostgreSQL startup compares against `REQUIRED_SCHEMA_REVISION`, which a unit test pins to the migration scripts' head (the scripts are not packaged), and refuses a never-migrated database with the same message (`tests/unit/test_migrations.py::test_postgres_store_expects_the_latest_migration`, `tests/integration/test_postgres_metadata.py::test_initialize_refuses_an_unmigrated_database`).
  README documents `alembic upgrade head` with an `asyncpg` URL.
- [x] The index-profile accepted set holds only previously serving profiles (`tests/unit/test_cold_index_reindex.py::test_accepted_set_holds_only_previous_profiles`).

## 13. Third remediation round (2026-09-23)

- [x] A subtree move is rejected when any mapped destination lands in the trash prefix, such as a nested `.trash` moved to `/` `TrashPrefix` amended with scenario `SubtreeMoveLandingMemberInTrashRejected` (`tests/unit/test_trash.py::test_subtree_move_that_would_land_a_member_in_trash_rejected`).
- [x] `rollback` and `copy` check the blob store after the touch and raise `NotFoundError` when GC deleted the bytes (`tests/unit/test_blob_registry.py::test_copy_and_rollback_refuse_to_publish_content_gc_deleted_before_the_touch`).
- [x] `restore_from_trash` compares against the trash path the caller observed, on SQL and Mongo (`tests/unit/test_sqlite_metadata.py::test_restore_from_trash_refuses_a_source_moved_concurrently`, `tests/integration/test_mongo_metadata.py::test_restore_from_trash_refuses_a_source_moved_concurrently`).
- [x] `reindex` rewrites artifacts under an accepted previous profile, so migrate, reindex, retire keeps search up; `SearchMetaReindex` amended with scenario `MigrationReindexThenRetireKeepsSearchUp` (`tests/unit/test_cold_index_reindex.py::test_migrate_reindex_retire_runbook_keeps_search_up`).
- [x] Reindex enumerates trash entries exactly when the scope is in the trash, matching the straggler count (`tests/unit/test_cold_index_reindex.py::test_trash_scoped_reindex_clears_trash_stragglers`, `tests/integration/test_mongo_metadata.py::test_reindex_enumerates_trash_entries_only_for_a_trash_scope`).
- [x] The write audit event carries `content_hash` and `size` (`tests/unit/test_observability.py::test_write_audit_event_records_content_hash_and_size`).
- [x] `SearchResult.version_number` reports the visible version on every search path (`tests/unit/test_native_text_search.py::test_search_result_reports_the_visible_version_number`).
- [x] MongoDB removed from the atomic-move stores in `MoveFile`; replica-set transactions are out of scope in `proposal.md`.
- [x] A directory move whose destination is its source or lies under it is rejected before any permission check or storage access, so `move("/", "/x/")` can no longer carry trash entries out of `/.trash/`; `MoveFile` amended with scenario `MoveIntoOwnSubtreeRejected` (`tests/unit/test_move.py::test_move_rejects_a_destination_inside_its_own_source`).

## 14. Fourth remediation round (2026-09-24)

- [x] A directory move is authorized as copy plus delete for every file: read and delete across the whole source subtree and write across the whole destination subtree, decided from the principal's grants alone, refusing the whole move otherwise; `MoveFile` amended with scenarios `SubtreeMoveRefusedByNarrowerGrant` and `SubtreeMoveRefusedByUnwritableDestination`; design decision `MoveAuthorizedAsCopyAndDelete` (`tests/unit/test_move.py::test_subtree_move_refused_unless_grants_are_uniform_over_both_subtrees`, `::test_subtree_move_allowed_when_narrower_grants_keep_the_needed_operations`).
- [x] Trash entries are restored one file at a time; a directory-form source under `/.trash/` is rejected before any permission check, which closes the reported former-path bypass; scenario `DirectoryFormTrashSourceRejected` (`tests/unit/test_trash.py::test_directory_form_move_out_of_trash_rejected`).
  The stores' `rename_prefix` no longer clears `former_path`, since no trash source reaches it.
- [x] Undecodable content logs a warning on write and on reindex (`tests/unit/test_native_text_search.py::test_undecodable_content_logs_a_warning`).
- [x] GC releases a hash that gained a reference after the claim (`tests/unit/test_gc.py::TestGarbageCollector::test_blob_gc_releases_a_hash_that_gained_a_reference_after_the_claim`).
- [x] Mongo write sites: `put_file` one owner per path, `rename_prefix` occupancy, child listing with `read_rules` and the former-path arm, trash exclusion in both listings, reindex cursor (`tests/integration/test_mongo_metadata.py`); SQL `rename_prefix` occupancy and child-listing trash exclusion (`tests/unit/test_sqlite_metadata.py`).
- [x] `ls` truncation and restricted-principal pruning (`tests/unit/test_fs_ops.py::TestLsSynthesizesDirectories`).
- [x] Revive on the non-native write path, on Mongo and on SQLite without the capability (`tests/integration/test_revive_without_native_search.py`).
- [x] A trash path the principal may not use and one that does not exist both raise `NotFoundError` with the same message shape, for stat, read, versions, and move; `InvisiblePruning` amended with scenario `HiddenTrashEntryIndistinguishableFromMissing`; the two trash-denial tests now expect `NotFoundError` (`tests/unit/test_trash.py::test_hidden_trash_entry_is_indistinguishable_from_a_missing_one`).
- [x] A search cursor is a position in the result order: the next page starts at the first key after it, so a cursor row that stopped matching or changed score never ends paging early (`tests/unit/test_pagination.py::test_regex_paging_continues_after_the_cursor_row_stops_matching`, `::test_fulltext_paging_continues_after_the_cursor_rows_score_changes`).
- [x] Blob GC deletes a hash's text only after its bytes, re-verifying the fence first, so a hash abandoned by a lost fence or a blob-delete timeout keeps its text; `design.md` BlobClaimFence steps updated (`tests/unit/test_gc.py::TestGarbageCollector::test_blob_gc_keeps_text_while_the_bytes_may_remain`).
- [x] `migrations/env.py` keeps existing loggers when it configures logging, so running migrations in-process no longer silences the library's loggers (found as an order-dependent failure of the undecodable-warning test) (`tests/unit/test_migrations.py::test_running_migrations_in_process_leaves_the_library_loggers_enabled`).

## 15. Codex review remediation (2026-09-24)

- [x] A SQL connection binding names its store as well as its task, so a call to one store inside another store's transaction runs on its own database (`tests/unit/test_sqlite_metadata.py::test_a_transaction_on_one_store_does_not_capture_another_stores_operations`).
- [x] Blob GC renews its fence and deletes the hash's text in one transaction, so a stalled worker cannot delete text a writer published; the document-family residual is stated in Risks (`tests/unit/test_gc.py::TestGarbageCollector::test_blob_gc_text_delete_is_atomic_with_its_fence_check`).
- [x] SQL `put_file` updates on a path conflict only when the owner is the same file, in one statement, so a concurrent creator is refused instead of overwriting the winner (`tests/integration/test_postgres_metadata.py::test_concurrent_creators_of_one_path_cannot_overwrite_the_winner`).
- [x] The GC lease is renewed before any unit once a third of its lifetime has passed (`tests/unit/test_gc.py::TestGarbageCollector::test_sweep_keeps_its_lease_through_a_page_longer_than_the_lease`).
- [x] Mongo treats `/.trash` and `/.trash/` as the same trash scope (`tests/integration/test_mongo_metadata.py::test_listing_the_bare_trash_scope_returns_visible_entries`).
- [x] Version GC work is bounded per unit inside one long history: `list_reclaimable_versions` pages by versions (SQL and Mongo); the tier path streams each history, deletes and checkpoints every `gc_batch_size` versions read, and resumes inside a file; new store method `list_files_for_gc` and an `after` position on `iter_versions_for_gc`; GC cursors are JSON so they store on PostgreSQL (`tests/unit/test_sqlite_metadata.py::TestAuditSearchNamesGC::test_list_reclaimable_versions_bounds_a_page_within_one_long_history`, `tests/unit/test_gc.py::TestTierEvaluator::test_tier_gc_checkpoints_every_batch_of_versions_read_within_one_file`, `::test_interrupted_tier_gc_resumes_inside_the_file_and_never_over_reclaims`, Mongo equivalents in `tests/integration/test_mongo_metadata.py`).
- [x] The simple retention path honors `keep_current_version`: it keeps at least the newest content version (the current version, or a deleted file's last content), so `retention_max_recent=0` keeps only the first and current versions, on SQL and Mongo; a negative `retention_max_recent` is rejected at config load.
  The defect predates this change; Codex found it (`tests/unit/test_sqlite_metadata.py::TestAuditSearchNamesGC::test_zero_recent_versions_still_keeps_the_current_version`, the Mongo equivalent, `tests/unit/test_config.py::TestVFSConfigDefaults::test_negative_retention_max_recent_rejected`).

## 16. Packaged migrations and migrate command (2026-09-25)

- [x] The Alembic scripts ship in the package at `vfs/migrations` (`vfs:migrations`); the root `alembic.ini` points there for developer use; `MetadataStoreProtocol` requires the packaged migrations and command, with scenarios `PackagedMigrationsUpgradeDatabase` and `UnversionedSchemaRefused`; design decision `PackagedMigrationsCommand` (`tests/unit/test_migrations.py::test_installed_wheel__ai_vfs_migrate_outside_the_checkout__reaches_the_required_revision`).
- [x] `ai-vfs-migrate` upgrades the database named by `AIFS_METADATA_STORE_URI` in-process, requires that variable, rejects `mongodb://`, passes its URL to `env.py` as a config attribute that wins over `ALEMBIC_DB_URL`, refuses unstamped store tables unchanged, and sets the process title `ai-vfs: migrate` (`tests/unit/test_migrate_command.py`; PostgreSQL in `tests/integration/test_postgres_metadata.py::test_ai_vfs_migrate_brings_postgres_to_the_required_revision`, `::test_ai_vfs_migrate_refuses_an_unversioned_postgres_schema`).
- [x] PostgreSQL startup refusal names `ai-vfs-migrate` (`MigratedSchemaRequired` amended; `tests/integration/test_postgres_metadata.py::test_initialize_refuses_an_unmigrated_database`); README migration section rewritten.

## 17. S3 leg (2026-09-25)

- [x] The integration S3 server is RustFS (`rustfs/rustfs:1.0.0`), because MinIO deleted `minio/minio` from Docker Hub on 2026-09-11; `tests/integration/test_s3_blob.py` passes against it.
- [x] The ephemeral test bucket comes from a session-scoped `s3_bucket` fixture in `tests/integration/conftest.py` instead of `pytest_sessionstart`, which pytest calls in that conftest only when `tests/integration` is named on the command line; a bare `uv run pytest` had been skipping every S3 test.
  Checked: a bare run, serial and under xdist, runs the 6 S3 tests; an unreachable endpoint skips them; no bucket remains afterward.

## 18. Fifth verify round (2026-09-25)

- [x] `FsPortContract`: `SessionFsPort.delete` is tested through the FS-port — it tombstones the file, records one delete audit event, charges the operation budget, and is refused without the delete grant (`tests/unit/test_fs_port.py::TestFsPortContract::test_fs_port_delete_tombstones_audits_and_charges_budget`, `::test_fs_port_delete_requires_delete_permission`).
  Checked: removing the budget charge from `delete` fails the first test.
- [x] `ColdIndexFailsLoud` / `SearchArtifactEnvelope` on PostgreSQL: `vfs.search` serves a version indexed under an accepted previous profile, fails loud after that profile is retired, and fails loud on a version with no artifact (`tests/integration/test_postgres_metadata.py::test_postgres_straggler_fails_loud_and_accepted_profile_is_served`).
  Checked: forcing the PostgreSQL straggler count to 0 fails the test.
- [x] `AuditLogStateChanges`: a subtree `replace` move that displaces a live and a tombstoned occupant records one event listing both moved files and both displaced occupants with their trash paths (`tests/unit/test_observability.py::TestCopyMoveAuditRegression::test_subtree_replace_move_audits_every_displaced_occupant`).
  Checked: dropping live occupants from the subtree branch's displaced list fails the test.
- [x] `SessionListAll`: a relative prefix resolves through a non-root `cwd` across pages, excluding root-level and sibling-prefix files (`tests/unit/test_session.py::TestSessionListAll::test_list_all_resolves_a_relative_prefix_through_cwd`).
  Checked: resolving against `/` instead of `cwd` in `Session.list` fails the test.
- [x] `InvisiblePruning`: `test_visible_matches_per_path_check_property` compares `visible` and `allowed` with an independent most-specific-prefix reference in the test, over paths that differ only at a segment boundary, instead of with `visible`'s own definition.
  Checked: dropping the segment boundary from `prefix_matches` fails the test.
- [x] `FsPortContract`: `FsPortMoveKeepsHistory`'s "one move audit event" clause is asserted through the FS-port (`tests/unit/test_fs_port.py::TestFsPortContract::test_fs_port_move_keeps_history_and_charges_budget`).
  Checked: disabling the move audit in `vfs.move` fails the test.
- Not done, by decision: a round-trip test for MongoDB `set_index_profile`/`get_index_profile`/`update_search_artifact`; the VFS cannot reach them while MongoDB exposes no native text search.

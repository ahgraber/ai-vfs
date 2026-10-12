# Tasks: Protocol surface cleanup

Prerequisites:

- This change is applied and synced before the operation-journal change is implemented (design `LandBeforeOperationJournal`).

Group order follows build dependency: storage, search, file-operations, access-control, session, execution, versioning, observability.
It differs from the proposal's Scope order: file-operations precedes execution because `ls -l` and the FS-port use `Session.stat_many`, and access-control precedes session because `Session.cd` uses `VFS.require_permission`.
`Session.stat` and `Session.stat_many` are built in group 3 because `BatchedStat` requires them.
Span tests for a new operation are written in the group that adds it, before the implementation; group 8 holds the remaining span scenarios.
A test task marked "passes on arrival" pins behavior that already exists.
Each test task names the test as `file::name` and the requirement or scenario it evidences.

## 1. Storage

- [x] 1.1 Add `tests/protocol_only_stores.py` with `ProtocolOnlyMetadataStore` and `ProtocolOnlyBlobStore`: each class is built from the member names of `MetadataStore` / `BlobStore`, delegates exactly those members to a wrapped `SQLiteMetadataStore` / `LocalFSBlobStore`, defines no `__getattr__`, returns `None` from `native_text_search()`, and counts `close()` calls (design `ProtocolSurfaceEvidence`).
- [x] 1.2 Add `record_store_calls(vfs, monkeypatch) -> list[tuple[str, bool]]` and `record_store_calls_outside_operations(vfs, monkeypatch) -> list[str]` to `tests/store_probes.py`: they wrap each `MetadataStore` and `BlobStore` protocol method on the VFS's stores and record each call with whether a `vfs.*` operation span allowing child spans was open (`vfs.observability.tracing._child_spans`); the second returns only the calls made outside an operation (design `SandboxSizesThroughSession`).
- [x] 1.3 Test: `tests/unit/test_protocol_surface.py::test_metadata_protocol_members` — `MetadataStore` declares `close` and does not declare `update_search_meta`, `visible_occurrences`, or `count_search_stragglers`; `NativeTextSearch` declares `visible_occurrences` and `count_search_stragglers`.
  Evidences `MetadataStoreProtocol` (lifecycle; native-only methods belong to the capability) and search `NativeTextSearchCapability` (operations belong to the capability only).
- [x] 1.4 Test: `tests/unit/test_protocol_surface.py::test_blob_protocol_declares_close` — `BlobStore` declares `async close`.
  Evidences `BlobStoreProtocol`.
- [x] 1.5 Test: `tests/unit/test_protocol_surface.py::test_minimal_metadata_adapter_runs_end_to_end` — a VFS over `ProtocolOnlyMetadataStore` initializes, writes, reads, lists, lists children, moves, deletes, runs GC and reindex, and closes with no `AttributeError` or `TypeError`; `close()` ran once.
  Evidences `MetadataStoreProtocol` / `MinimalAdapterRunsEndToEnd` (declares every method the VFS calls).
- [x] 1.6 Test: `tests/unit/test_protocol_surface.py::test_protocol_only_blob_store_closed_with_vfs` — `close()` of a `ProtocolOnlyBlobStore` ran once after `VFS.close()`.
  Evidences `BlobStoreProtocol` / `ThirdPartyBlobStoreClosed`.
- [x] 1.7 Test: `tests/unit/test_protocol_surface.py::test_every_metadata_protocol_method_has_a_vfs_caller` — every `MetadataStore` member name is called as `.<name>(` in `src/vfs` outside `stores/` and `protocols/` (fails until `update_search_meta` is removed).
  `BlobStore` is excluded: its streaming placeholders are specified without a caller (`StreamingProvisions`, out of scope).
  Evidences `MetadataStoreProtocol` ("declare no method that no VFS operation calls").
- [x] 1.8 Test: `tests/unit/test_vfs_uri_resolution.py::test_vfs_close_closes_metadata_store` (SQLite), `tests/integration/test_postgres_metadata.py::test_vfs_close_closes_metadata_store`, `tests/integration/test_mongo_metadata.py::test_vfs_close_closes_metadata_store` — after `VFS.close()`, the store's `close()` ran once and its connection resources are released (SQL engine disposed; Mongo client `None`).
  Evidences `MetadataStoreProtocol` / `StoreClosedWithVfs`.
- [x] 1.9 Test: `tests/unit/test_local_blob.py::test_close_has_no_effect` — no error, blobs under the base path unchanged.
  Evidences `BlobStoreProtocol` / `LocalStoreCloseHasNoEffect`.
- [x] 1.10 Test: `tests/unit/test_cached_blob.py::test_close_closes_wrapped_store_and_cache` — `await CachedBlobStore.close()` closes the wrapped store and the disk cache; `::test_vfs_close_closes_cached_local_store_and_cache` — the same through `VFS.close()`.
  `VFS.close` reaching a protocol-only blob store is `tests/unit/test_protocol_surface.py::test_protocol_only_blob_store_closed_with_vfs`; delete `test_close_calls_sync_inner_close` (a synchronous `close` no longer satisfies the protocol; design `TestsRemovedWithTheirBehavior`).
  Evidences `BlobStoreProtocol` (closing a wrapping store closes the wrapped store).
- [x] 1.11 Test: `tests/integration/test_s3_blob.py::test_vfs_close_closes_cached_s3_store` — a VFS over the compose S3 endpoint with the cache enabled; after `VFS.close()` the cache layer and the `S3BlobStore` are closed.
  Evidences `BlobStoreProtocol` / `CacheLayerClosesWrappedStore`.
- [x] 1.12 Test (passes on arrival; guards the new instrumentation of `close`): `tests/unit/test_observability.py::test_close_creates_no_span` — `VFS.close()` with OTel configured creates no span.
  Evidences observability `OTelSpansOnAllOperations` ("A store or capability call made outside any operation ...
  SHALL create no span").
- [x] 1.13 Add `async close()` to `MetadataStore` and `BlobStore` in `src/vfs/protocols/`; add a no-op `close()` to `LocalFSBlobStore`; make `CachedBlobStore.close` async and close the wrapped store first; reduce `VFS.close` to `await self._meta.close()` then `await self._blob.close()` and remove the `isinstance`, `._inner`, `getattr`, and `inspect.isawaitable` code (design `StoreCloseOnProtocol`).
- [x] 1.14 Add `set_search_meta(store, version_id, search_meta)` to `tests/store_probes.py` (update `versions.search_meta` through the store's connection).
  Change `native_candidate_contract.check_straggler_between_pages_fails_loud` to import `set_search_meta` from `tests/store_probes.py`.
  Replace the other `update_search_meta` test sites with the helper: `tests/unit/test_native_text_search.py` (~1166), `tests/unit/test_cold_index_reindex.py` (58, 284), `tests/integration/test_vfs_versioning.py` (125-126), `tests/integration/test_postgres_metadata.py` (~1191).
  Run those tests before the next task; they must pass unchanged in outcome (design `RemoveUpdateSearchMetaWithTestHelper`).
- [x] 1.15 Remove `update_search_meta` from `MetadataStore`, `BaseSqlMetadataStore`, and `MongoMetadataStore`; delete `tests/unit/test_sqlite_metadata.py::test_update_search_meta`.
  Evidence: 1.3, 1.7.
  The Postgres suite had no `update_search_meta` round-trip test, so only the SQLite test was deleted.
- [x] 1.16 Test (passes on arrival): `store_collection_contract.check_artifact_update_keeps_other_provider_keys`, run by `tests/unit/test_sqlite_metadata.py::test_artifact_update_keeps_other_provider_keys`, `tests/integration/test_postgres_metadata.py::test_artifact_update_keeps_other_provider_keys`, and `tests/integration/test_mongo_metadata.py::test_artifact_update_keeps_other_provider_keys` — a version holding artifacts under keys A and B keeps B unchanged after A is updated.
  Evidences `MetadataStoreProtocol` / `ArtifactUpdateKeepsOtherProviderKeys`.
- [x] 1.17 Test: move `check_visible_occurrences_paged` from `tests/store_collection_contract.py` to `tests/native_candidate_contract.py`, call it on the capability, and set its corpus to the scenario's (identical content at 250 visible paths and 50 hidden paths, bound 100: pages 100, 100, 50, no hidden path, last page alone reports no more).
  Run it from `tests/unit/test_native_text_search.py::test_visible_occurrences_paged` and `tests/integration/test_postgres_metadata.py::test_visible_occurrences_paged`; delete the MongoDB wrapper.
  The SQLite wrapper runs in `test_native_text_search.py` with the other native contract checks, whose `nts_store` fixture skips when FTS5 trigram is unavailable.
  `check_visible_occurrences_byte_order` moves with it and runs from the same SQLite module and the Postgres ICU-collation test.
  Evidences search `NativeTextSearchCapability` / `VisibleOccurrencesPaged`.
- [x] 1.18 Test: move `check_count_stragglers_respects_parent_path` to `tests/native_candidate_contract.py` on the capability (no `provider_key` argument); add `check_count_stragglers_matches_freshness` (two fresh `ready`, one missing, one drifted `content_hash`, one non-accepted profile, one identity-current `unsupported`: count 3).
  Run both from `tests/unit/test_native_text_search.py` and `tests/integration/test_postgres_metadata.py`; delete the MongoDB wrapper.
  `check_count_stragglers_ignores_hidden_files` moves with it; `tests/integration/test_mongo_metadata.py::test_straggler_count_covers_the_visible_scope` is deleted with the MongoDB implementation it tested.
  Evidences search `NativeTextSearchCapability` / `StragglerCountMatchesFreshness`.
- [x] 1.19 Test: `tests/unit/test_observability.py::test_native_search_queries_are_search_spans` — a native REGEX search produces `search.visible_occurrences` and `search.count_search_stragglers` child spans of `vfs.search`, and no `metadata.visible_occurrences` or `metadata.count_search_stragglers` span.
  Evidences observability `OTelSpansOnAllOperations` ("`search.<method>`" for capability calls).
- [x] 1.20 Move `visible_occurrences` and `count_search_stragglers` from `MetadataStore` to `NativeTextSearch`; move the SQL implementations to `BaseSqlNativeTextSearch` (via `self._store`), dropping `provider_key` from `count_search_stragglers`; delete both MongoDB implementations; call both through `nts` in `SearchPipeline` (design `NativeOnlyQueriesMoveToCapability`).
- [x] 1.21 Test: `tests/unit/test_move.py::test_retryable_transaction_error_is_a_conflict_error` — `RetryableTransactionError` subclasses `ConflictError` and is exported from `vfs`.
  Evidences `MetadataTransactions`.
- [x] 1.22 Test: `tests/integration/test_postgres_metadata.py::test_serialization_failure_in_statement_translated` — two `REPEATABLE READ` transactions update the same row; the aborted one raises `RetryableTransactionError` from the statement and no `DBAPIError` reaches the caller.
  Evidences `MetadataTransactions` / `SerializationFailureTranslated` (statement write-site).
- [x] 1.23 Test: `tests/integration/test_postgres_metadata.py::test_serialization_failure_at_commit_translated` — two `SERIALIZABLE` transactions with a write-skew conflict; the aborted one raises `RetryableTransactionError` when `transaction()` exits.
  Evidences `MetadataTransactions` / `SerializationFailureTranslated` (commit write-site).
- [x] 1.24 Test: `tests/integration/test_postgres_metadata.py::test_deadlock_in_lock_files_for_update_translated` — two transactions call `lock_files_for_update` on two files in opposite order; the aborted one raises `RetryableTransactionError`.
  Evidences `MetadataTransactions` / `DeadlockTranslated` (lock write-site).
- [x] 1.25 Test: `store_collection_contract.check_rename_conflict_in_transaction_not_retryable`, run from `tests/unit/test_sqlite_metadata.py`, `tests/integration/test_postgres_metadata.py`, and `tests/integration/test_mongo_metadata.py` — a rename onto a path another file owns, inside `transaction()`, raises `DestinationExistsError`, not `RetryableTransactionError`.
  Evidences `MetadataTransactions` / `OtherFailureNotRetryable`.
- [x] 1.26 Add `RetryableTransactionError(ConflictError)` to `src/vfs/errors.py` and `vfs.__all__`; wrap the body of `BaseSqlMetadataStore._operation()` (nested branch and commit included) to translate `sa.exc.DBAPIError` through a `_is_retryable(exc)` hook; implement the hook in `PostgresMetadataStore` for SQLSTATE `40001` and `40P01` (design `RetryableTransactionErrorAtTheStoreBoundary`).
- [x] 1.26a Make `VFS._publish` re-raise `RetryableTransactionError` unchanged instead of turning it, as a `ConflictError`, into `VersionCollisionError`.
  Test: `tests/unit/test_write_failure_paths.py::test_write_passes_a_retryable_transaction_error_through` — a `put_version` that raises `RetryableTransactionError` fails the write with that error after one attempt, and the file keeps its content.
  Also: `tests/integration/test_postgres_metadata.py::test_other_driver_error_not_translated` — a missing-table error inside a transaction reaches the caller as the driver's `DBAPIError`.
  Evidences `MetadataTransactions` (publish write-site; "SHALL NOT raise `RetryableTransactionError` for any other failure").
- [x] 1.27 Test: `tests/unit/test_protocol_surface.py::test_store_signatures_match_protocol` parametrized over `SQLiteMetadataStore`, `PostgresMetadataStore`, `MongoMetadataStore`, `LocalFSBlobStore`, `S3BlobStore`, `CachedBlobStore` (skip a class whose extra is missing) — each protocol member exists on the class with the same parameter names and kinds.
  Evidences `MetadataStoreProtocol` / `BlobStoreProtocol` ("All adapters SHALL implement this protocol"; keyword-only rule).
- [x] 1.28 Test: `tests/unit/test_protocol_surface.py::test_protocol_keyword_only_parameters` — the protocol parameters match the table in design `KeywordOnlyStoreSignatures`.
  Evidences `MetadataStoreProtocol` / `BlobStoreProtocol` (keyword-only rule).
- [x] 1.29 Test: `tests/unit/test_protocol_surface.py::test_protocol_keyword_only_parameters` and `test_store_signatures_match_protocol` — `get_version` is `file_id, *, version_number` on the protocol and on the SQLite, Postgres, and MongoDB store classes; the keyword form is exercised by the publish and read paths.
  Evidences `MetadataStoreProtocol` / `OptionalArgumentIsKeywordOnly`.
- [x] 1.30 Make `version_number` keyword-only in `get_version` (protocol, SQL, MongoDB) and update every call site and fake in `src/`, `tests/`, `demo/`, `notebooks/`.
- [x] 1.31 Make `operation` keyword-only in `check_permission` (protocol, SQL, MongoDB) and update every call site.
- [x] 1.32 Make `display_name` keyword-only in `set_name` and `resolve_name` and update every call site.
- [x] 1.33 Make `namespace_id` and `after` keyword-only in `list_reclaimable_versions` and update every call site and the fake in `tests/unit/test_gc.py`.
  The parameter-kinds test in 1.28 evidences versioning `TierBasedRetention`.
- [x] 1.34 Make `owner`, `ttl`, and `grace` keyword-only in `claim_blob_for_reclaim`, `verify_and_renew_reclaim`, `clear_reclaim`, and `delete_blob_row_if_owner` and update every call site.
- [x] 1.35 Make `owner` and `ttl` keyword-only in `acquire_gc_lease`, `renew_gc_lease`, and `release_gc_lease` and update every call site.
- [x] 1.36 Make `cursor` keyword-only in `set_gc_cursor` and `set_reindex_cursor` and update every call site and the fake in `tests/unit/test_gc.py`.
- [x] 1.37 Test: `tests/unit/test_config.py::test_removed_provider_variable_fails_construction` parametrized over `AIFS_SEARCH_PROVIDERS` and `AIFS_EXECUTION_PROVIDERS` — construction fails with an error naming `search_providers` / `execution_providers`.
  Evidences `PydanticSettingsConfig` / `RemovedProviderVariableFailsConstruction`.
- [x] 1.38 Test: `tests/unit/test_config.py::test_removed_provider_argument_fails_construction` parametrized over `search_providers=["default"]` and `execution_providers=["monty"]` — construction fails with an error naming the removed setting.
  Evidences `PydanticSettingsConfig` / `RemovedProviderArgumentFailsConstruction`.
- [x] 1.39 Test: `tests/unit/test_config.py::test_every_setting_is_read` — every `VFSConfig` field name is read as `config.<name>` or `_config.<name>` in `src/vfs`.
  Evidences `PydanticSettingsConfig` ("Every setting ...
  SHALL change the behavior").
- [x] 1.40 Remove `search_providers` and `execution_providers` from `VFSConfig`; add `_REMOVED_SETTINGS` and the `model_validator(mode="before")` that checks constructor input and `os.environ`; delete `tests/unit/test_config.py::test_search_providers_default` (design `RemovedSettingsFailLoud`).
- [x] 1.41 Run the carried-over storage evidence and record the result: `tests/unit/test_sqlite_metadata.py`, `tests/integration/test_postgres_metadata.py` (round trip, `MigratedSchemaRequired`, `TransactionRollbackOnError`), `tests/integration/test_mongo_metadata.py`, `tests/unit/test_migrate_command.py`, `tests/unit/test_migrations.py`, `tests/unit/test_local_blob.py`, `tests/integration/test_s3_blob.py`, `tests/unit/test_config.py` (`EnvironmentOverride`, `SensibleDefaults`), `tests/unit/test_file_identity.py`.
  Result (2026-10-09): 269 passed, none skipped; the PostgreSQL, MongoDB, and S3 legs ran against the compose stack.

## 2. Search

- [x] 2.1 Test: `tests/unit/test_search_dispatch.py::test_builtin_search_is_not_a_public_seam` — `vfs.protocols.search` has no `SearchProvider`; importing `vfs.search.default` fails; neither `VFS.search` nor `VFS.reindex` has a provider parameter; `VFSConfig` has no `search_providers` field.
  Evidences `SearchDispatchByCapability` (built-in search internal; no setting or argument selects it).
  The `VFS.reindex` clause was added with 7.1, which removes its provider argument.
- [x] 2.2 Test: extend `tests/unit/test_search_dispatch.py::TestMongoRegexDeferred::test_fulltext_without_capability_raises_unsupported` to assert the message names `NativeTextSearch` and names none of `MongoMetadataStore`, `SQLiteMetadataStore`, `PostgresMetadataStore`, `SQLite`, `PostgreSQL`, `MongoDB`; add `tests/integration/test_mongo_metadata.py::test_fulltext_unsupported_names_capability` with the same assertions on a real MongoDB store.
  Evidences `SearchDispatchByCapability` / `FulltextUnsupportedWithoutNativeCapability`.
- [x] 2.3 Test: extend `tests/unit/test_search_dispatch.py::TestMongoRegexDeferred::test_semantic_always_rejected` to assert the `ValueError` message lists `find`, `fulltext`, `glob`, and `regex`.
  Evidences `SearchDispatchByCapability` / `UnknownCapabilityRejected`.
- [x] 2.4 Test: `tests/unit/test_search_dispatch.py::test_store_without_capability_needs_no_native_operations` — over `ProtocolOnlyMetadataStore`, GLOB, FIND, and REGEX searches page to their last page; the REGEX search reads blobs through the guarded reader.
  Evidences `NativeTextSearchCapability` / `StoreWithoutCapabilityNeedsNoNativeOperations`.
- [x] 2.5 Test: `tests/unit/test_search_envelope.py::test_write_publishes_empty_search_meta_without_capability` — on a store whose `native_text_search()` returns `None`, the written version's `search_meta` is `{}`.
  Evidences `SearchMetadataExtensible` / `EmptySearchMetaByDefault` (write write-site).
- [x] 2.6 Test: `tests/unit/test_search_envelope.py::test_copy_and_rollback_publish_empty_search_meta_without_capability[copy]` — the source version carries a non-empty manifest (`set_search_meta`); the copy's `search_meta` is `{}`.
  Evidences `SearchMetadataExtensible` / `EmptySearchMetaByDefault` (copy write-site).
- [x] 2.7 Test: `tests/unit/test_search_envelope.py::test_copy_and_rollback_publish_empty_search_meta_without_capability[rollback]` — the target version carries a non-empty manifest; the rolled-back version's `search_meta` is `{}`.
  Evidences `SearchMetadataExtensible` / `EmptySearchMetaByDefault` (rollback write-site).
- [x] 2.8 Test: change `tests/unit/test_search_dispatch.py::test_glob_page_work_bounded` to measure the rows `list_search_files` returns instead of patching `vfs._search.search`; keep the bound `<= DEFAULT_PAGE_SIZE` and the zero-blob-read assertion.
- [x] 2.9 Test: change `tests/unit/test_observability.py::test_write_child_spans` to expect `{"metadata.get_file", "blob.put", "search.index_text"}` under `vfs.write` on a store with the capability, and to assert that no `search.index` span exists.
  Evidences observability `OTelSpansOnAllOperations` / `ChildSpans`.
- [x] 2.10 Test: change `tests/integration/test_observability_backends.py::test_write_child_spans_on_backend` to expect `metadata.get_file` and `blob.put` under `vfs.write` on SQLite, PostgreSQL, and MongoDB, plus `search.index_text` where the store has the capability, and no `search.index`.
  Evidences observability `OTelSpansOnAllOperations` / `ChildSpansSameOnEveryBackend`.
- [x] 2.11 Test: `tests/unit/test_observability.py::test_write_without_capability_has_no_search_span` — on a store without `NativeTextSearch`, no child of `vfs.write` has a name starting with `search.`.
  Evidences observability `OTelSpansOnAllOperations` / `WriteWithoutCapabilityHasNoSearchSpan`.
- [x] 2.12 Delete the tests listed for the search seam in design `TestsRemovedWithTheirBehavior` (`test_default_search.py::test_conforms_to_protocol`, `::test_capabilities`, `::test_index_returns_none`; `test_write_failure_paths.py::test_write_rejects_a_provider_that_returns_the_wrong_type`; `test_vfs_file_operations.py::test_write_updates_search_meta`; the provider-artifact reindex test in `test_cold_index_reindex.py`); replace `PluggableSearchProviders` with `SearchDispatchByCapability` in test docstrings.
- [x] 2.13 Move `SearchRequest`, `SearchResponse`, `SearchMetaEntry`, and `SearchLimits` to `src/vfs/search/_types.py`; move `DefaultSearchProvider` to `src/vfs/search/_builtin.py` as `BuiltinSearch` without `index()` and `capabilities()`; delete `src/vfs/search/default.py` and the `SearchProvider` protocol; keep `FindPredicates` and `NativeTextSearch` in `vfs.protocols.search`; update imports in `src/` and in `tests/unit/test_default_search.py` (renamed `test_builtin_search.py`), `test_search_envelope.py`, `test_search_reader.py`, `test_search_dispatch.py`, `test_models.py`, `test_cold_index_reindex.py`, `tests/native_search_harness.py`, `tests/integration/test_postgres_search_prune.py`, `tests/integration/test_postgres_metadata.py` (design `BuiltinSearchBecomesPrivate`).
- [x] 2.14 Remove `VFS._search`, `VFS._provider_search_meta`, and `instrument_calls(self._search, "search", SearchProvider)`; start `write` from `search_meta = {}`; make `SearchPipeline(meta, blob)` construct `BuiltinSearch`; remove the provider parameter of `IndexMaintenance` and delete `_index_with_provider`.
- [x] 2.15 Make `IndexMaintenance.propagate_search_meta` return `{}` when the store has no `NativeTextSearch` (design `NoArtifactsWithoutCapability`).
- [x] 2.16 Reword the FULLTEXT-unsupported message and the unknown-search-type `ValueError` in `VFS._native_search_for` (design `CapabilityNamedErrors`).
- [x] 2.17 Test: `tests/unit/test_protocol_surface.py::test_native_text_search_protocol_keyword_only_parameters`, `::test_sqlite_native_text_search_keyword_only_parameters`, and `::test_postgres_native_text_search_keyword_only_parameters` — the parameter kinds of `NativeTextSearch` and of the SQLite and Postgres capability classes match the table in design `KeywordOnlyStoreSignatures`, whose `index_text` row is `version_id, *, content_hash, params_hash, text`.
  Evidences `NativeTextSearchCapability` (keyword-only rule).
- [x] 2.18 Make every `NativeTextSearch` argument after the leading identity argument keyword-only (protocol, SQLite, Postgres, test fakes) and update every call site in `src/` and `tests/` (about 48 `index_text` test calls).
- [x] 2.19 Run the carried-over search evidence and record the result: `tests/unit/test_search_dispatch.py` (`TestNativeCapabilityServesRegex`, `TestGlobFindAlwaysAvailable`, `TestMongoRegexDeferred::test_regex_without_capability_uses_brute_force`), `tests/unit/test_native_text_search.py`, `tests/unit/test_cold_index_reindex.py`, `tests/unit/test_builtin_search.py`, `tests/unit/test_search_reader.py`, `tests/integration/test_vfs_search.py`.
  Result (2026-10-09): 261 passed, none skipped.
- [x] 2.20 Replace `SearchLimits` with the constant `MAX_CONTENT_READS = 10` in `src/vfs/search/_pipeline.py`; name the budget `max_content_reads` in the `GuardedContentReader`, `SearchResultPaging`, and `ShellOperationsLayer` text (design `BuiltinSearchBecomesPrivate`, decided with the user on 2026-10-11).
  Evidence (the budget is unchanged): the `BruteForceRegexPageWithinBudget` and `BruteForceRegexBudgetExceeded` (`BudgetCeilingEnforced`) tests in `tests/unit/test_builtin_search.py`, and `tests/unit/test_cold_index_reindex.py::test_binary_files_beyond_budget_do_not_raise_after_reindex`.

## 3. File operations

- [x] 3.1 Test: `tests/unit/test_stat.py::test_stat_reports_live_file_size` — `size` 1,234, every other field equals the file record, zero blob reads (`count_blob_reads`).
  Evidences `StatReportsCurrentSize` / `StatReportsLiveFileSize`.
- [x] 3.2 Test: `tests/unit/test_stat.py::test_stat_size_follows_current_version` — 10 after writing version 2, 1,234 after a rollback to version 1.
  Evidences `StatReportsCurrentSize` / `StatSizeFollowsCurrentVersion`.
- [x] 3.3 Test: `tests/unit/test_stat.py::test_stat_size_unchanged_by_move`.
  Evidences `StatReportsCurrentSize` / `StatSizeUnchangedByMove`.
- [x] 3.4 Test: `tests/unit/test_stat.py::test_stat_tombstoned_file_size_zero`.
  Evidences `StatReportsCurrentSize` / `StatTombstonedFileSizeZero`.
- [x] 3.5 Test: `tests/unit/test_stat.py::test_stat_result_is_a_file_record` — `isinstance(result, FileMeta)` and a function typed for `FileMeta` accepts it.
  Evidences `StatReportsCurrentSize` / `StatResultIsAFileRecord`.
- [x] 3.6 Test: `tests/unit/test_session.py::test_session_stat_reports_size` — `session.stat("a.txt")` and `session.stat_many(["a.txt"])` with `cwd` `/w/` both report `size` 5 for `/w/a.txt`.
  Evidences session `SessionProxiesVFS` / `SessionStatReportsSize`.
- [x] 3.7 Add `FileStat(FileMeta)` with `size: int` to `src/vfs/models.py`; make `VFS.stat` read the size through `get_current_versions` and return `FileStat`; annotate `Session.stat` as returning `FileStat` (design `FileStatSubtypeFromCurrentVersion`).
- [x] 3.15a Pair each `stat` and `stat_many` record with its own current version: read the path again when they disagree, and raise `ConflictError` after `_MAX_PUBLISH_ATTEMPTS` reads.
  Tests in `tests/unit/test_stat.py`: `test_stat_pairs_the_record_with_its_own_current_version` (both operations; a write between the two reads) and `test_stat_of_a_file_that_keeps_changing_raises_conflict`.
  Also `test_batched_stat_adds_at_most_one_store_call_per_path`, `test_batched_stat_refuses_a_non_canonical_path`, `test_batched_stat_collapses_duplicate_paths`, and `tests/integration/test_mongo_metadata.py::test_stat_reports_sizes_on_mongo`.
  Evidences `StatReportsCurrentSize` ("every other field equals the file record") and `BatchedStat` (consistency write-site).
- [x] 3.8 Test: `tests/unit/test_stat.py::test_batched_stat_matches_stat` — three readable files; each entry equals `stat`; zero blob reads.
  Evidences `BatchedStat` / `BatchedStatMatchesStat`.
- [x] 3.9 Test: `tests/unit/test_stat.py::test_batched_stat_omits_hidden_and_missing` — mapping holds only `/a.md`, and equals the mapping returned when `/secret/b.md` does not exist.
  Evidences `BatchedStat` / `BatchedStatOmitsHiddenAndMissing`.
- [x] 3.10 Test: `tests/unit/test_stat.py::test_batched_stat_includes_tombstoned_file`.
  Evidences `BatchedStat` / `BatchedStatIncludesTombstonedFile`.
- [x] 3.11 Test: `tests/unit/test_stat.py::test_batched_stat_decides_trash_entries_by_former_path` — a displaced entry is in the mapping for a principal with read on its former path and absent for a principal with read on `/` and nothing on `/secret/`, matching `stat` for each.
  Evidences `BatchedStat` ("exactly what `stat` returns"; trash write-site of the permission predicate).
- [x] 3.12 Test: `tests/unit/test_stat.py::test_batched_stat_too_many_paths_refused` — with `page_max=100`, 101 paths raise `ValueError` and the store-call probe records no call; 100 paths succeed.
  Evidences `BatchedStat` / `BatchedStatTooManyPathsRefused`.
- [x] 3.13 Test: `tests/unit/test_session.py::test_session_stat_many_resolves_paths` — `cwd` `/w/`; `stat_many(["a.txt", "../b.txt"])` is keyed by `/w/a.txt` and `/b.txt`.
  Evidences `BatchedStat` / `SessionBatchedStatResolvesPaths`.
- [x] 3.14 Test: `tests/unit/test_observability.py::test_stat_many_span` — `stat_many` of `/docs/a.md` and `/docs/sub/b.md` opens one `vfs.stat_many` span with `vfs.namespace`, `vfs.path = "/docs/"`, and `vfs.principal_id`, and its store calls are its child spans.
  Evidences `BatchedStat` (one VFS operation) and observability `OTelSpansOnAllOperations` / `StatManySpan`.
- [x] 3.15 Implement `VFS.stat_many` and `Session.stat_many` (design `BatchedStatPermissionOnce`).
- [x] 3.16 Test: `tests/unit/test_move.py::test_third_party_store_gets_move_retry` — a delegating store (not a SQL subclass) whose move transaction raises `RetryableTransactionError` on the first attempt; the move succeeds, F is at `/b.md` with its history, and exactly one move audit event is recorded.
  Evidences `MoveRetriesRetryableTransactionError` / `ThirdPartyStoreGetsMoveRetry`.
- [x] 3.17 Test: replace `tests/unit/test_move.py::test_move_stops_after_three_deadlock_failures` with `::test_move_retry_attempts_run_out` — `RetryableTransactionError` on every attempt; the move raises `RetryableTransactionError` after 3 attempts, F stays at `/a.md`, and no move audit event is recorded.
  Evidences `MoveRetriesRetryableTransactionError` / `MoveRetryAttemptsRunOut`.
- [x] 3.18 Test: replace `tests/unit/test_move.py::test_move_retries_serialization_failure` with `::test_untranslated_driver_error_not_retried` — an error carrying `sqlstate = "40001"` that is not a `RetryableTransactionError` is attempted once and reaches the caller.
  Evidences `MoveRetriesRetryableTransactionError` / `UntranslatedDriverErrorNotRetried`.
- [x] 3.19 Change the `VFS.move` retry loop to catch `RetryableTransactionError` only and re-raise it on exhaustion; delete `_is_retryable_move_transaction_error`; update the `_MAX_MOVE_TRANSACTION_ATTEMPTS` docstring (design `MoveRetriesOnTypeOnly`).
- [x] 3.20 Run the carried-over file-operations evidence and record the result: `tests/unit/test_move.py`, `tests/integration/test_postgres_metadata.py::test_opposite_replace_moves_do_not_deadlock`, `tests/integration/test_vfs_file_operations.py`.
  Result (2026-10-09): 74 passed, none skipped.

## 4. Access control

- [x] 4.1 Test: `tests/unit/test_permission_check.py::test_permitted_check_returns_none`.
  Evidences `PermissionCheck` / `PermittedCheckReturns`.
- [x] 4.2 Test: `tests/unit/test_permission_check.py::test_check_matches_operation_decision` parametrized over `read`, `write`, `delete`, `execute`, `admin`, each granted and denied — `require_permission` raises the same error type as the operation (`read`, `write`, `delete`, `execute` with an unknown provider name to observe a passed check, `grant` for `admin`).
  Evidences `PermissionCheck` / `CheckMatchesOperationDecision`.
- [x] 4.3 Test: `tests/unit/test_permission_check.py::test_hidden_trash_entry_check_not_found` — a hidden trash entry and a trash path no file holds both raise `NotFoundError`.
  Evidences `PermissionCheck` / `HiddenTrashEntryCheckNotFound` (trash-entry write-site).
- [x] 4.4 Test: `tests/unit/test_permission_check.py::test_trash_directory_check_follows_readable_entry` — `/.trash/<id>/` passes for a principal that may read the entry's former path and raises `NotFoundError` otherwise.
  Evidences `PermissionCheck` (trash-directory write-site of `_require_perm`).
- [x] 4.5 Test: `tests/unit/test_permission_check.py::test_unknown_operation_refused_before_storage` — `operation="rename"` raises `ValueError` and the store-call probe records no call; `tests/unit/test_permission_check.py::test_non_canonical_path_refused` — a non-canonical path raises `ValueError`.
  Evidences `PermissionCheck` / `UnknownOperationRefused` and the canonical-path clause.
- [x] 4.6 Test: `tests/unit/test_observability.py::test_require_permission_span` — one `vfs.require_permission` span with `vfs.namespace`, `vfs.path = "/workspace/"`, and `vfs.principal_id`; the permission lookup is its child span.
  Evidences `PermissionCheck` (one VFS operation) and observability `RequirePermissionSpan`.
- [x] 4.7 Add `_OPERATION_TYPES` and `VFS.require_permission` (design `PublicRequirePermissionWrapsPrivateCheck`).
- [x] 4.8 Run the carried-over access-control evidence and record the result: `tests/unit/test_execute.py` (`ExecutePermissionEnforced`, `ExecuteRequiresPermission`, `ExecuteCwdDenied`), `tests/integration/test_vfs_access_control.py`, `tests/unit/test_permission_aggregate.py`.
  Result (2026-10-09): 87 passed, none skipped.
- [x] 4.9 Test: `tests/unit/test_trash.py::test_grant_on_trash_refused_before_any_check` — `/.trash`, `/.trash/`, `/.trash/<id>/`, and `/.trash/<id>/plan.md` raise `ValueError` with the approved messages for a granter with admin and one without, the store-call probe records no call, and no permission is stored; `test_grant_beside_trash_accepted` — `/.trashy/`, `/x/.trash/`, `/.Trash/` are stored.
- [x] 4.10 Test: `tests/unit/test_permission_check.py::test_trash_check_refuses_as_the_operation_does` — `write` (against `write` and `rollback`), `execute`, and `admin` on a trash entry raise the actions' `ValueError` and message with no store call; `::test_trash_read_check_passes_where_read_works` and `::test_trash_delete_check_passes_where_delete_works` — `read` and `delete` pass and the actions succeed.
- [x] 4.11 Test: `tests/unit/test_trash.py::test_trash_root_exists_for_every_principal` — a principal with no permissions can `cd` into an empty `/.trash/`, `require_permission(read)` passes on `/.trash/` and `/.trash`, and its child listing is empty; `test_subtree_move_ignores_rules_in_trash` — a rule stored on `/.trash/` does not refuse a move of `/a/` to `/`.
- [x] 4.12 Test: the trash-write refusal tests in `tests/unit/test_trash.py` match the new message.
- [x] 4.13 Rework the trash fixtures that granted on `/.trash/` to `tests/vfs_world.py::secret_reader_and_outsider` (read on `/`, nothing on `/secret/`): `tests/unit/test_trash.py`, `tests/unit/test_permission_check.py`, `tests/unit/test_stat.py`, `tests/unit/test_search_dispatch.py`, `tests/access_search_contract.py`.
- [x] 4.14 Test: `tests/unit/test_trash.py::test_rollback_in_trash_refused`, `test_execute_in_trash_refused` (`/.trash`, `/.trash/`, `/.trash/<id>/`), `test_session_execute_after_cd_into_trash_refused`, `test_trash_root_spellings_decide_alike`; `test_permission_check.py::test_trash_check_refuses_as_the_operation_does` covers rollback and execute; `access_search_contract.check_trash_search_follows_former_path` adds a store-written read rule on `/.trash/` for the outsider (`StoredTrashRuleExposesNothing`, SQLite and Postgres); the hidden-directory `cd` test ends with `cd("/.trash/")`.
- [x] 4.15 Refuse grants in the trash prefix, refuse rollback and `execute` in it, align `require_permission`, open the trash root, and skip trash rules in the directory-move check (design `TrashGrantsRefused`).

## 5. Session

- [x] 5.1 Test: change the fake VFS in `tests/unit/test_session.py` to implement `require_permission(namespace_id, path, *, principal_id, operation)` instead of `_require_perm`; the existing cd tests keep their assertions.
  Evidences `CdOperation` / `CdAbsolute`, `CdRelative`, `CdPermissionDenied`, `CdDotDot`, `CdAtRoot`.
- [x] 5.2 Test: `tests/unit/test_observability.py::test_cd_traced` — `cd("/workspace/")` opens a `vfs.require_permission` span with `vfs.path = "/workspace/"`, and every metadata store call of the check is its child span.
  Evidences `CdOperation` / `CdTraced`.
- [x] 5.3 Test (passes on arrival): `tests/unit/test_session.py::test_search_scope_and_type_are_keyword_only` — `session.search("*.py", "/src/", SearchType.GLOB)` raises `TypeError`.
  Evidences `SessionSearch` / `PositionalScopeRefused`.
- [x] 5.4 Make `Session.cd` call `VFS.require_permission` (design `SessionUsesPublicVfsQueries`).
  Evidence: 5.1, 5.2, and `tests/unit/test_trash.py::test_former_path_reader_can_cd_into_trash` (`CdIntoTrashDirectoryWithReadableEntry`) and `::test_cd_into_hidden_trash_directory_is_indistinguishable_from_a_missing_one` (`CdIntoHiddenTrashDirectoryLooksMissing`).
- [x] 5.5 Run the carried-over session evidence and record the result: `tests/unit/test_session.py`, `tests/integration/test_session_operations.py` (`AllPathArgsResolved`, `CopyBothPathsResolved`, `SessionExecuteProxiesToVfs`, `FindPredicatesPassthrough`), `tests/unit/test_session.py::test_session_collections_return_page`.
  Result (2026-10-10): 43 passed, none skipped.
- [x] 5.6 Scope `tests/unit/test_observability.py::TestOperationMetric` to the records of the operation under test: `vfs.execute` checks its `cwd` through `Session.cd`, which is now its own `require_permission` operation with its own metric record (decided with the user on 2026-10-10).
- [x] 5.7 Test: `tests/unit/test_session.py::TestSessionRequirePermission` — a relative path reaches the VFS check resolved through `cwd` with the session's namespace and principal; a denial propagates; `operation` is keyword-only.
  Evidences `SessionProxiesVFS` / `SessionRequirePermissionResolved`.
- [x] 5.8 Add `Session.require_permission`; `SessionFsPort.mkdir` checks through it, and `Session.cd` checks the path it stores (design `SessionRequirePermission`, decided with the user on 2026-10-11).
  Evidence: 5.7, `tests/unit/test_session.py::TestSessionRequirePermission::test_cd_checks_the_cwd_it_sets`, and the FS-port `mkdir` tests in `tests/unit/test_fs_port.py`.

## 6. Execution

- [x] 6.1 Test: `tests/unit/test_execution_protocol.py::test_provider_without_reset_satisfies_protocol` — a class with only `execute` and `capabilities` passes `isinstance(..., ExecutionProvider)`, `vfs.execute` with it returns an `ExecutionResult`, and `ExecutionProvider` declares exactly `execute` and `capabilities`.
  Evidences `ExecutionProtocol` / `ProviderWithoutResetSatisfiesProtocol`.
- [x] 6.2 Remove `reset()` from `ExecutionProvider`, `MontyExecutionProvider`, `JustBashExecutionProvider`, and the fake in `tests/unit/test_execute.py`; delete the `reset()` assertions in `tests/unit/test_monty_provider.py` and `tests/unit/test_just_bash_provider.py`; drop `reset` from the protocol docstring (design `RemoveResetAndRegistryConfig`).
- [x] 6.3 Test: `tests/unit/test_execution_registry.py::test_resolve_takes_only_the_name` — `resolve_execution_provider` has one parameter, `name`; change the existing calls in `tests/unit/test_execution_registry.py`, `test_execute.py`, `test_monty_provider.py`, `test_just_bash_provider.py` to the one-argument form.
  Evidences `ExecutionProviderRegistry` / `UnknownProviderRejected`, `MissingMontyExtraRaises`, `MissingJustBashExtraRaises`.
- [x] 6.4 Test: `tests/unit/test_execute.py::test_provider_named_per_call` (skip unless both extras are installed) — with default `VFSConfig`, one call with `provider_name="monty"` and one with `"just-bash"` each run on the named provider, and each execute audit event names it.
  Evidences `ExecutionProviderRegistry` / `ProviderNamedPerCall`.
- [x] 6.5 Drop the `config` parameter of `resolve_execution_provider` and its `noqa`; call it with the name only from `VFS.execute`.
- [x] 6.6 Test (passes on arrival): `tests/unit/test_execute.py::test_execute_arguments_keyword_only` — `vfs.execute(code, ns, principal_id_value, "monty")` raises `TypeError` and no provider is resolved.
  Evidences `VfsExecutePermission` / `ExecuteArgumentsKeywordOnly`.
- [x] 6.7 Test: `tests/unit/test_fs_ops.py::TestOversizedReadReturnsError::test_read_verbs_refuse_oversized_files_before_content_is_read` parametrized over `cat`, `head`, `tail` — a file over `max_read_bytes` returns the structured `oversized_read` error, no blob read occurs, and the probe records no call.
  Evidences `ShellOperationsLayer` / `OversizedReadReturnsError` (`_check_size_before_read` write-site).
- [x] 6.8 Test: extend `tests/unit/test_fs_ops.py::test_grep_file_operand_over_max_read_bytes_is_refused` — `ResourceLimitExceededError` before the content is read, and the probe records no call.
  Evidences `ShellOperationsLayer` / `GrepFileOperandOversizedRefused` (`_grep_file` write-site).
- [x] 6.9 Test: rewrite `tests/unit/test_fs_ops.py::test_ls_long_includes_size` — each file item's `size` equals its current version's size, sizes come from one `Session.stat_many` call (spy), and the probe records no call; `::test_ls_long_of_directories_only_makes_no_size_lookup` — a page with no files makes no `stat_many` call.
  Evidences `ShellOperationsLayer` / `LsLongIncludesSize` (`_op_ls` write-site).
- [x] 6.10 Test: `tests/unit/test_observability.py::test_ls_long_metadata_reads_traced` — a fake provider calls `fs_ops.ls(path, long=True)` inside `vfs.execute`; a `vfs.stat_many` span is a descendant of `vfs.execute`, and every store span of the listing descends from a VFS operation span other than `vfs.execute` (inside `vfs.execute` the store-call probe counts every call as inside, so span ancestry replaces it).
  Evidences `ShellOperationsLayer` / `LsLongMetadataReadsTraced`.
- [x] 6.11 Test: `tests/unit/test_observability.py::test_execute_long_listing_spans` (skip unless the `just-bash` extra is installed) — bash `ls -l /docs/` produces `vfs.list_children` and `vfs.stat_many` (with `vfs.path = "/docs/"`) spans under `vfs.execute`, and each `metadata.*` span of the listing is a child of one of them.
  Evidences observability `OTelSpansOnAllOperations` / `ExecuteLongListingSpans`.
- [x] 6.12 Test: `tests/unit/test_observability.py::TestOperationCoverage::test_fs_port_stat_reports_size_through_session` — inside `vfs.execute`, `fs_port.stat` of a 1,234-byte file returns size 1,234 and the current version number, and every `metadata.*` span it causes descends from a `vfs.stat` span.
  Evidences `FsPortContract` / `FsPortStatThroughSession` (`SessionFsPort._stat` write-site).
- [x] 6.13 Test: extend `tests/unit/test_fs_port.py::test_read_over_max_read_bytes_is_refused_without_fetching` — the probe records no call.
  Evidences `FsPortContract` / `FsPortEnforcesResourceLimits` (`SessionFsPort._enforce_read_size` write-site).
- [x] 6.14 Test: `tests/unit/test_fs_ops.py::test_no_verb_calls_stores_outside_an_operation` parametrized over `cd`, `pwd`, `cat`, `head`, `tail`, `ls`, `ls(long=True)`, `grep` of a directory, `grep` of a file, `find`, `glob`, `write` — the probe records no call.
  Evidences `ShellOperationsLayer` ("SHALL NOT call the metadata store or the blob store directly").
- [x] 6.15 Test: `tests/unit/test_fs_port.py::test_no_port_operation_calls_stores_outside_an_operation` parametrized over `read`, `write`, `list`, `stat` (file and directory), `exists`, `delete`, `move` — the probe records no call.
  Evidences `FsPortContract` ("SHALL obtain a file's size and version only from `Session.stat`").
- [x] 6.16 Make `_oversized` a pure check on `FileStat.size`; change `_check_size_before_read`, `_grep_file`, `SessionFsPort._enforce_read_size`, `SessionFsPort._stat`, and `_op_ls(long=True)` to use `Session.stat` / `Session.stat_many`; confirm no `session._vfs._meta` remains under `src/vfs/execution/`.
- [x] 6.17 Test: `tests/unit/test_observability.py::test_execute_cwd_check_inside_execute_trace` — the `vfs.require_permission` span of `session.cd(cwd)` is a descendant of `vfs.execute`, and the execution produces one root span.
  Evidences observability `OTelSpansOnAllOperations` ("the invocation and its inner operations form one trace").
- [x] 6.18 Move the `Session` construction, `session.cd(cwd)`, and the `FsOperations` and FS-port construction inside the `vfs.execute` span, before the error-mapping `try` (design `ExecuteSessionSetupInsideExecuteSpan`).
- [x] 6.19 Run the carried-over execution evidence and record the result: `tests/unit/test_execution_protocol.py`, `tests/unit/test_execute.py`, `tests/unit/test_fs_ops.py`, `tests/unit/test_fs_port.py`, `tests/unit/test_monty_provider.py`, `tests/unit/test_monty_mount.py`, `tests/unit/test_just_bash_provider.py`, `tests/unit/test_execution_registry.py`.
  Result (2026-10-11): 338 passed, none skipped.
- [x] 6.20 Test: `tests/unit/test_just_bash_builtins.py::test_mkdir_in_a_denied_directory_fails_only_its_command` — `mkdir /ro/d; echo after` (read-only `/ro/`) writes `mkdir: cannot create directory '/ro/d': Permission denied`, exits 1, and prints `after`; the same call through `FsPort.mkdir` raises `PermissionDeniedError`.
  Carried over from `2026-09-19-unified-paging` (decided with the user on 2026-10-07): `mkdir` succeeds silently on a path the principal may not write, because directories are implicit; the check needs `VFS.require_permission` (task 4.7).
  Needs a spec sentence in this change's execution delta and a change to `FsPortContract` / `FsPortMkdirIsNoOp` (rung 2: the user decided the behavior; record the design decision here).
- [x] 6.21 Make `SessionFsPort.mkdir` check the `write` grant through `VFS.require_permission`, after it charges the operation like every sandbox call (design `FsPortMkdirChecksWrite`, `SandboxCallsChargedOnEntry`).
  Evidence: `tests/unit/test_fs_port.py::test_mkdir_without_write_refused_and_charged` and `::test_mkdir_checks_the_directory_form_of_the_path` (`FsPortMkdirRequiresWrite`), `mkdir` in `::test_no_port_operation_calls_stores_outside_an_operation`, and 6.20.
- [x] 6.22 Test: `tests/unit/test_observability.py::test_search_reads_stores_only_inside_its_operation` parametrized over REGEX and FULLTEXT — the store-call probe records no call.
  Found by 6.14: `grep` of a directory looked up the native capability before the `vfs.search` span opened.
- [x] 6.23 Open the `vfs.search` span before the capability lookup, the FULLTEXT index-profile read, and the cursor decoding (design `SearchSpanCoversCapabilityLookup`).
- [x] 6.24 Test: `tests/unit/test_just_bash_builtins.py::test_creating_in_the_trash_fails_only_its_command` over `mkdir`, `touch`, and `split` — each fails with the trash message and the run continues; `::test_store_value_error_ends_the_run` and `::test_touch_does_not_contain_a_value_error_outside_the_trash` — any other `ValueError`, including a decode error in the trash, ends the run; make the just-bash adapter turn a refused trash path (`ValueError`) into a failure of its command only.
- [x] 6.25 Test: `tests/unit/test_execute.py::test_cwd_read_denial_raises_before_the_provider_runs` — `execute` without `read` on `cwd` raises `PermissionDeniedError`, the provider never runs, and no execute audit event is written (`ExecuteSessionSetupInsideExecuteSpan`).
- [x] 6.26 Test: `tests/unit/test_fs_port.py::test_each_port_method_charges_the_shared_budget` covers `symlink`, `readlink`, `chmod`, and `utime`; `::test_mkdir_without_write_refused_and_charged`; `tests/unit/test_just_bash_builtins.py::test_refused_operation_spends_budget` (`ln -s`, the scenario) and `::test_refused_call_costs_one_operation` over `ln` (hard link) and `chmod` — each is refused by the FS-port and charges one operation; just-bash cannot reach `readlink` or `utimes` on a regular file, so the FS-port test covers them (`SandboxCallsChargedOnEntry`).
- [x] 6.27 Charge `mkdir` and the unsupported FS-port operations on entry, declare the unsupported operations on `FsPort`, and refuse just-bash's `chmod`, `symlink`, `link`, `readlink`, and `utimes` through the FS-port (design `SandboxCallsChargedOnEntry`).

## 7. Versioning

- [x] 7.1 Test: `tests/unit/test_cold_index_reindex.py::test_reindex_takes_no_provider_argument` — `vfs.reindex(ns, provider_name="default", scope="/")` raises `TypeError` and no version's `search_meta` changes.
  Evidences `SearchMetaReindex` / `ReindexTakesNoProviderArgument`.
- [x] 7.2 Test: `tests/unit/test_cold_index_reindex.py::test_reindex_without_capability_changes_nothing` — on a store without `NativeTextSearch`, with one version seeded with a non-empty manifest (`set_search_meta`), reindex returns 0 and every version's `search_meta` is unchanged.
  Evidences `SearchMetaReindex` / `ReindexWithoutCapabilityChangesNothing`.
- [x] 7.3 Change `VFS.reindex` to `(namespace_id, *, scope="/")`; make `IndexMaintenance.reindex(namespace_id, scope)` return 0 before reading a cursor when the store has no capability; key the resume position as `f"{namespace_id}:{scope}:{serving}"`; update the docstring (design `ReindexWithoutProvider`).
  The early return without the capability landed with the search group, when the provider indexing path went.
- [x] 7.4 Run the carried-over versioning evidence and record the result: `tests/unit/test_cold_index_reindex.py::test_reindex_resumes_from_cursor_without_rereading` (`ReindexResumesAfterInterruption`), the rest of `tests/unit/test_cold_index_reindex.py` (`BatchReindex`, `RollbackCopiesSearchMeta`, `CopyPropagatesSearchMeta`, `SearchPerformsNoLazyBackfill`), `tests/unit/test_native_text_search.py`, `tests/integration/test_postgres_metadata.py` (`MigrationReindexThenRetireKeepsSearchUp`), `tests/integration/test_vfs_versioning.py` (`VersionsNeverMutated`).
  Result (2026-10-11): 266 passed, none skipped, with `tests/integration/test_mongo_metadata.py` (the reindex cursor round trip) added.

## 8. Observability

Most span scenarios of this change are evidenced test-first in the group that produces the span: 1.12, 1.19, 2.9-2.11, 3.14, 4.6, 5.2, 6.10, 6.11, 6.12, 6.17.

- [x] 8.1 Test (passes on arrival after groups 3 and 4): extend `tests/unit/test_observability.py::test_all_vfs_operations_carry_principal_id_on_spans` with `stat_many` and `require_permission`.
  Evidences `OTelSpansOnAllOperations` (operation list; `vfs.namespace`, `vfs.path`, `vfs.principal_id` on every operation span).
- [x] 8.2 Run the carried-over observability evidence and record the result: `tests/unit/test_observability.py` (`WriteSpanAttributes`, `CopySpan`, `MoveSpan`, `ListChildrenSpan`, `WriteIsOneTrace`, `CallsOutsideOperationsUntraced`, `GcRunSpan`, `ReindexSpan`, `ExecuteSpan`, `ExecuteSpanParentsInnerOperations`, `ExecuteListingSpan`), `tests/integration/test_observability_backends.py`.
  Result (2026-10-11): 93 passed, none skipped (Postgres and Mongo up).

## 9. Documentation, release notes, and verification

- [x] 9.1 Update `CHANGELOG.md` Unreleased.
  Added: `FileStat`, `VFS.stat_many` / `Session.stat_many`, `VFS.require_permission` / `Session.require_permission`, `RetryableTransactionError`, `close()` on both store protocols.
  Changed: `stat` returns `FileStat`; `resolve_execution_provider(name)`; `VFS.reindex(namespace_id, *, scope)` with the one-time restart of an interrupted reindex; keyword-only store protocol signatures (the design table); `visible_occurrences` and `count_search_stragglers` moved to `NativeTextSearch`; Postgres translates 40001/40P01; `move` retries on `RetryableTransactionError` and raises it on exhaustion; error messages name capabilities; `vfs.execute` checks `cwd` inside its span; `grant` refuses a path prefix in the trash prefix with `ValueError`; `rollback` of a trash entry and `vfs.execute` with a `cwd` in the trash raise `ValueError`; the trash-write `ValueError` says how to edit a deleted file; the trash root exists for every principal.
  Removed: the `SearchProvider` protocol and `DefaultSearchProvider`, `SearchRequest`, `SearchResponse`, `SearchMetaEntry`, `SearchLimits` as public names; `update_search_meta`; `ExecutionProvider.reset`; `VFSConfig.search_providers` and `execution_providers` (set variables now fail construction).
  Add a migration note per design § Migration Plan, and revise the existing Unreleased entries that describe `SearchProvider`, `DefaultSearchProvider.index()`, the provider fallback of `reindex`, and the keyword-only entry that lists `provider_name` for `VFS.reindex`.
- [x] 9.2 Update docstrings that describe removed or moved members: `vfs/protocols/metadata.py` (`SearchProvider` mention), `NativeTextSearch` (`MetadataStore.visible_occurrences` reference), `VFS.search` dispatch section, `ExecutionProvider`, `IndexMaintenance`, `SearchPipeline` module docstring.
  Result (2026-10-11): each already matched the code; the groups that removed or moved the members updated them.
- [x] 9.3 Update `README.md` and `notebooks/01_vfs_tour.py` where they show `stat`, `reindex`, or settings; add to the README's list of what callers cannot do with the trash that they cannot grant permissions on it; show `FileStat.size` in the tour's `stat` cell; grep `demo/backend/` and `notebooks/` for every changed signature.
  Test: `uv run pytest tests/unit/test_consumer_samples.py`.
  Retarget the links in `docs/research/vfs-landscape-and-fit.md` to the removed `PluggableSearchProviders` and `SearchProviderProtocol` anchors (`SearchDispatchByCapability`, `NativeTextSearchCapability`).
- [x] 9.4 Hand off to the operation-journal change: recopy its `MetadataStoreProtocol`, `PydanticSettingsConfig`, and `SessionProxiesVFS` deltas from this change's post-sync text; add `audit_log_enabled` to `_REMOVED_SETTINGS`; apply the keyword-only rule to its six new store methods.
  Result (2026-10-11): the operation-journal tasks list these steps as its rebase prerequisites; its list of the post-cleanup surface now includes `stat_many`, `Session.require_permission`, `reindex` without a provider, and the read-only trash, and its config task adds to `_REMOVED_SETTINGS` instead of a separate validator.
  The recopy itself runs at that rebase, because it copies this change's post-sync baseline text.
- [x] 9.5 Run `uv run pytest -n auto` and `uv run pytest -m isolate`; record the results.
  2026-10-12 at ca617c4: 1967 passed, 12 skipped (S3 tests without an endpoint); `-m isolate` selects no tests.
- [x] 9.6 Start the compose stack with `podman compose -f tests/integration/docker-compose.yaml up -d` and run `uv run pytest tests/integration`; record the results.
  2026-10-12 at ca617c4, Postgres and Mongo up: 287 passed, 7 skipped (S3 tests; `rustfs` not started).
- [x] 9.7 Run `prek run --all-files` and `uv run ruff check --no-fix`.
  2026-10-12 at ca617c4: both clean.
- [x] 9.8 Run the `/simplify` and `/refactor` audits on the change's diff; fix duplication this change introduced in the same pass.
  2026-10-12: simplify fix pass (five lenses) and the refactor items the user approved; see group 13.
- [x] 9.9 Run a good-tests audit (`writing-tests` skill) on every test this change adds or changes, including the deletions listed in design `TestsRemovedWithTheirBehavior`. 2026-10-12: three area audits; every should-fix and nit the user approved is fixed, each new failure check proved against a broken copy of the code, and the fixes reviewed (13 mutation claims re-run).
  Execution `LsLongIncludesSize` is restated as an outcome (decided with the user on 2026-10-12).
- [ ] 9.10 Run `sdd-verify` for this change.
- [x] 9.11 Record the four commits that landed this change's surface before it was applied, so `sdd-verify` can attribute them (decided with the user on 2026-10-09): `927bfb6` (remove the unused hard delete and the unread search-entry field), `1334e4b` (keyword-only VFS and Session arguments), `279bfe6` (remove `get_search_meta_batch` from the metadata store protocol), and `6cfaf17` (`cd` into a trash directory that holds an entry the principal may read).
  For each, mark the tasks it already satisfies and add the spec sentence it needs to this change's deltas.
  Result (2026-10-11): no task of this change corresponds to these commits.
  `927bfb6` and `279bfe6` need no spec sentence: the baseline never required `delete_file` or `get_search_meta_batch`, and `SearchMetaEntry` is internal after this change.
  `6cfaf17` is covered by session `CdIntoTrashDirectoryWithReadableEntry` and `CdIntoHiddenTrashDirectoryLooksMissing`.
  `1334e4b` gets file-operations `KeywordOnlyArguments` (scenario `PositionalOptionalArgumentRefused`), evidenced by `tests/unit/test_protocol_surface.py::test_vfs_and_session_keyword_only_parameters` (design `KeywordOnlyVfsAndSessionArguments`).

## 10. Path lookup

Added to the change on 2026-10-11 (design `PathLookup`); it runs before the verification tasks 9.5 to 9.10.

- [x] 10.1 Test: `tests/unit/test_lookup.py` — a file is the `FileStat` that `stat` returns, read without the blob store; a directory with and without a slash; nothing for a missing path and for a file named with a slash; a deleted file and a directory holding only it are nothing; a file the principal may not read raises `PermissionDeniedError` and a directory of such files is nothing; a hidden trash entry, its directory, and a missing trash path are nothing, and the trash root is a directory; the root is a directory in an empty namespace; a file wins over a directory without a slash; a deleted file at `/a` falls through to the live directory `/a/`; a bare path denied as a file but readable beneath (a grant on `/proj/` alone) is the directory, and a denied path with nothing visible beneath still raises; `lookup` works on a store that implements only the protocol's required members; a non-canonical path raises `ValueError` before any store call; a miss is one `vfs.lookup` span that is not an error, with no `vfs.stat` or `vfs.list` span; `Session.lookup` resolves through `cwd`.
  SQLite only: `lookup` adds no store method, so the store calls it makes are already covered on every backend.
  Evidences `PathLookup` (every scenario) and `SessionProxiesVFS` / `SessionLookupResolved`.
- [x] 10.2 Test: `tests/unit/test_fs_port.py::test_probe_miss_is_not_an_error` and `::test_deleted_file_does_not_exist`; `tests/unit/test_just_bash_builtins.py::test_type_probes_ask_without_a_failed_operation` and `::test_deleted_file_is_not_a_file` (`test -e`, `test -f`, `ls`, `find`, `grep`, and `touch` on a deleted file); `tests/unit/test_monty_mount.py::test_opening_a_new_file_for_append_asks_without_a_failed_read`; `tests/unit/test_observability.py::TestOperationCoverage::test_fs_port_stat_reports_size_through_session` expects every store call inside a VFS operation span.
  Evidences `FsPortContract` / `FsPortProbeMissIsNotAnError`, `FsPortDeletedFileDoesNotExist`, `FsPortStatThroughSession`.
- [x] 10.3 Add `VFS.lookup` and `Session.lookup`; make the FS-port `stat` and `exists` and the `grep` and `find` file-operand check ask through `lookup`, and leave the append paths reading and catching the miss; add `lookup` to `tests/unit/test_protocol_surface.py::test_vfs_and_session_keyword_only_parameters` (design `PathLookup`).
- [x] 10.4 Add `lookup` and the deleted-file fix to `CHANGELOG.md` Unreleased; note in `.specs/changes/2026-07-18-posix-filesystem-semantics/proposal.md` that `lookup` exists, that directory records change its directory rules and retire its file-wins rule, that `DirectoryEntry` should be revisited then, and that the user raised its priority.

## 11. Outcome wording

Added on 2026-10-11 (design `OutcomesNotCallPaths`); it runs before the verification tasks 9.5 to 9.10.

- [x] 11.1 Test: `tests/unit/test_search_dispatch.py::test_brute_force_regex_never_reads_an_unreadable_file` — on a store without `NativeTextSearch`, a REGEX search over `/` reads no content of a file under a prefix the principal may not read, and returns only the readable match.
  Evidences search `GuardedContentReader` / `OutOfScopePathRefused`.
- [x] 11.2 Restate as outcomes: the FS-port and `cat` read-size checks, how `vfs.execute` sets up a run and what a denied call does (execution `FsPortContract`, `ShellOperationsLayer`, `VfsExecutePermission`), where `session.execute` runs its checks (session `SessionProxiesVFS`), `PathLookup`'s store sentence (file-operations, evidenced by `tests/unit/test_lookup.py::test_lookup_works_on_a_store_with_only_the_protocol_members`), and `GuardedContentReader` with its three scenarios (search).

## 12. Review fixes

Added on 2026-10-11 from the code review of this change; it runs before the verification tasks 9.5 to 9.10.

- [x] 12.1 Test: `tests/unit/test_just_bash_builtins.py::test_store_value_error_ends_the_run` (`cat` and `touch` on a trash path, and `mv`) — a store `ValueError` ends the run with `internal_error` and hides the store message; `tests/unit/test_just_bash_provider.py::TestBashMove::test_mv_failure_is_a_nonzero_exit_with_message` adds each of `move`'s own refusals, which still fail only the `mv` command.
  Evidences execution `VfsExecuteErrorTranslation`.
- [x] 12.2 Raise every refusal of an operation on well-formed paths (the trash refusals, `move`'s own refusals, a search scope that names a file) as one private `ValueError` subtype, and contain only that subtype in the just-bash adapter, its `touch`, and its `mv`.
- [x] 12.3 Test: `tests/unit/test_fs_ops.py::test_ls_long_row_describes_one_file_when_the_path_is_replaced` — a file moved over a listed path before the batched stat gives a long-listing row whose version, time, and size come from one file; `::test_ls_long_row_of_a_file_deleted_before_the_sizes_keeps_the_listed_version` — a file deleted in that window keeps its listed row with no size.
  Evidences execution `LsLongIncludesSize`.
- [x] 12.4 Build each long-listing file row from the batched `FileStat` when it has a live one.
- [x] 12.5 State in file-operations `PathLookup` that a bare path `stat` denies reports a directory the principal may read there and otherwise raises the denial, add scenario `LookupDeniedPathWithReadableDirectory`, and give `LookupReportsNothing` a read grant; test: `tests/unit/test_lookup.py::test_lookup_denied_path_with_readable_directory` and `::test_lookup_miss_beneath_a_readable_directory_is_nothing` and `::test_denied_file_over_a_readable_directory_reports_the_directory`, which the POSIX filesystem semantics change removes.

## 13. Closing refactor

Added on 2026-10-12 from the closing simplify and refactor audits; it runs before the verification tasks 9.9 and 9.10.

- [x] 13.1 Apply the simplify audit's verified edits across `src/` and the tests (duplication, removal, naming, docstrings).
- [x] 13.2 Replace the built-in search's request and response types and its content reader with plain functions called by the search pipeline; the pipeline reads each enumerated version's content and counts the read budget itself.
  Test: `tests/unit/test_search_dispatch.py::test_brute_force_regex_reads_the_enumerated_version_not_a_later_one` evidences search `GuardedContentReader` / `ReadsEnumeratedVersionNotLatest`; `tests/unit/test_builtin_search.py::test_brute_force_budget_exceeded` evidences `BudgetCeilingEnforced`.
- [x] 13.3 Move `PathRefusedError` to `vfs.errors`, not exported from `vfs`.
- [x] 13.4 Report a failed store transaction in `vfs.execute` and to a sandbox script as "Transaction failed; retry" (design `RetryableTransactionErrorInExecuteTable`, decided with the user on 2026-10-12).
  Test: `tests/unit/test_execute.py::TestErrorTranslationTable::test_failed_transaction_is_not_reported_as_a_version_conflict` and `tests/unit/test_execute.py::test_sandbox_sees_a_failed_transaction_as_one_to_retry`.

## 14. Verification fixes

Added on 2026-10-12 from the first `sdd-verify` run; it runs before task 9.10 runs again.

- [x] 14.1 Make `require_permission` with `execute` also check `read` on the path, as a run does on its `cwd` (design `PublicRequirePermissionWrapsPrivateCheck`); add access-control scenario `ExecuteCheckNeedsReadOnCwd`.
  Test: `tests/unit/test_permission_check.py::test_execute_check_requires_read_on_cwd`; `::test_check_matches_operation_decision` runs `execute` on a real provider so it reaches the run's `read` check.
- [x] 14.2 Narrow file-operations `KeywordOnlyArguments` and the storage protocol rule to "every optional argument is keyword-only", replace scenario `PositionalGrantRefused` with an optional-argument scenario, and make `set_index_profile`'s `serving` and `accepted` keyword-only (design `KeywordOnlyStoreSignatures`, `KeywordOnlyVfsAndSessionArguments`).
  Test: `tests/unit/test_protocol_surface.py::test_protocol_keyword_only_parameters` and `::test_store_signatures_match_protocol`.
- [x] 14.3 State in execution `JustBashProvider` that a path the VFS refuses fails only its command, and add scenario `RefusedPathFailsOnlyItsCommand` (design `RefusedPathFailsOnlyItsCommand`).
  Test: `tests/unit/test_just_bash_builtins.py::test_creating_in_the_trash_fails_only_its_command`; `tests/unit/test_just_bash_provider.py::TestBashMove::test_mv_failure_is_a_nonzero_exit_with_message`.
- [x] 14.4 Record the tombstone search predicate as a known limitation owned by operation-journal (design `BuiltinSearchBecomesPrivate`).
- [x] 14.5 Close the verification's test gaps: `tests/unit/test_just_bash_builtins.py::test_adapter_refuses_unreachable_operation_as_unsupported` (`readlink`, `utimes`), `tests/unit/test_observability.py::TestOperationCoverage::test_lookup_span`, `tests/unit/test_execute.py::test_non_canonical_cwd_refused_before_storage`, the source check in `tests/unit/test_fs_port.py::TestFsPortContract::test_fs_port_move_keeps_history_and_charges_budget`, and the follow-up search in `tests/unit/test_cold_index_reindex.py::test_rollback_to_stale_profile_version_derives_fresh_artifact`.

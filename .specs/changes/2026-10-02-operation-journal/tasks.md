# Tasks: Operation journal

Prerequisite: rebase `operation-journal` onto `main` (fast-forward only) after `unified-paging`, `concurrent-publish-retry`, and `observability-coverage` are synced and archived and `2026-10-03-protocol-surface-cleanup` is applied, synced, and archived.
At the rebase:

- Recopy the MODIFIED blocks for storage `MetadataStoreProtocol`, storage `PydanticSettingsConfig`, and session `SessionProxiesVFS` from the post-sync baseline, then re-apply this change's additions (journal persistence methods; `history` and `undo` on Session).
- Add `AIFS_AUDIT_LOG_ENABLED` to the cleanup's `_REMOVED_SETTINGS` list instead of a separate validator; the `RemovedAuditSettingFailsConstruction` scenario then tests that list.
- Apply the cleanup's keyword-only rule to the new store methods: leading identity arguments positional; optional arguments, and any argument a caller could swap with a same-type neighbour, keyword-only; source/destination path pairs stay positional.
- Build on the post-cleanup protocol: `close()` on both store protocols, `update_search_meta` removed, `visible_occurrences` and `count_search_stragglers` on `NativeTextSearch`, `RetryableTransactionError(ConflictError)` from stores, `VFS.stat` returning `FileStat`, `VFS.stat_many` and `Session.stat_many`, public `VFS.require_permission(namespace_id, path, *, principal_id, operation)` and `Session.require_permission(path, *, operation)`, `VFS.reindex(namespace_id, *, scope)`, and the read-only trash (`grant`, `rollback`, and `execute` refuse trash paths).

## Models and protocol

- [ ] Add `EffectState` and `JournalEffect` models to `src/vfs/models.py` (before/after state, governing paths); add `order_key`, `invocation_id`, `format_version`, `undo_of`, `effects`, and an `invertible` property to `AuditEvent`; add `HistoryPage(Page[AuditEvent])` with `coverage_key` to `src/vfs/paging.py`.
  Test: `tests/unit/test_models.py::test_audit_event_invertible_requires_order_key_and_effects`.
- [ ] Add `governing_path(path, former_path)` to `src/vfs/journal.py` (former path when `path` is in the trash prefix).
  Test: `tests/unit/test_journal.py::test_governing_path_uses_former_path_for_trash`.
- [ ] Extend `MetadataStore` (`src/vfs/protocols/metadata.py`): `allocate_order_key(namespace_id)`, `append_entry(event, effects)` replacing `append_audit_event`, `list_entries(namespace_id, *, after, until, principal, invocation, read_rules, admin_prefixes, principal_id, limit)`, `entries_for_identity_after(namespace_id, file_id, order_key)`, `get_coverage(namespace_id)`, `return_to_trash(file_id, src_path, trash_path, former_path)`; add `observed_path` to `put_version`.
  Test: `tests/unit/test_sqlite_metadata.py::test_store_satisfies_metadata_protocol` (runtime_checkable isinstance).

## Storage: schema and upgrade

- [ ] Add `journal_effects` and `journal_namespaces` tables, the three nullable `audit_events` columns, and the partial unique index to `src/vfs/stores/schema.py`.
- [ ] Add Alembic migration `0007_operation_journal` under `src/vfs/migrations/versions/`; bump `REQUIRED_SCHEMA_REVISION` in `postgres_metadata.py`.
  Test: `tests/integration/test_postgres_metadata.py::test_previous_revision_refused_until_migrated` (`PostgresRequiresJournalRevision`).
- [ ] Implement SQLite schema adoption in `SQLiteMetadataStore.initialize`: `create_all`, then `ALTER TABLE audit_events ADD COLUMN` for each missing column, then the partial index; idempotent.
  Test: `tests/unit/test_sqlite_metadata.py::test_legacy_database_upgraded_in_place` (build a pre-journal schema, write files and audit rows, initialize, assert files intact, legacy rows readable with `order_key is None`, new write gets a key) (`SQLiteLegacyDatabaseUpgraded`).
- [ ] Implement MongoDB index creation (partial unique on `(namespace_id, order_key)`, effects and namespaces collections) in `MongoMetadataStore.initialize`.
  Test: `tests/integration/test_mongo_metadata.py::test_legacy_events_retained_and_new_entry_keyed` (`MongoLegacyEventsRetained`).

## Storage: journal methods

- [ ] Implement `allocate_order_key` in `sql_metadata.py` (`INSERT ... ON CONFLICT DO NOTHING` for the namespace row, then `UPDATE ... RETURNING`), with the scaling note from `design.md` § `NamespaceCounterOrderKey` in its docstring.
  Test: `tests/unit/test_sqlite_metadata.py::test_order_keys_unique_and_independent_per_namespace` (`OrderKeyUniquePerNamespace`).
- [ ] Implement `allocate_order_key` in `mongo_metadata.py` with `find_one_and_update($inc, upsert)`; same docstring note.
  Test: `tests/integration/test_mongo_metadata.py::test_order_keys_unique_per_namespace`.
- [ ] Implement `append_entry` in `sql_metadata.py` (effects insert, then header insert, in the caller's transaction) and in `mongo_metadata.py` (effects, then header).
  Tests: `tests/unit/test_sqlite_metadata.py::test_append_entry_rolls_back_with_transaction` (`AppendRollsBackWithTransaction`); `tests/unit/test_sqlite_metadata.py::test_three_thousand_effects_round_trip` (`EffectsStoredPerIdentity`); `tests/integration/test_mongo_metadata.py::test_header_last_hides_torn_entry` (`HeaderLastOnDocumentFloor` and `HeaderDefinesEntry`: inject a failure between effects and header, then assert `history` omits the entry and `undo` of its id raises `ValueError`).
- [ ] Implement `list_entries` in both adapters: order-key range, principal and invocation filters, legacy rows ordered by timestamp before keyed rows, page bound plus one, and the visibility predicate (effects: `NOT EXISTS` effect with an unreadable governing path via `sql_visible_predicate`; effect-less: per-operation admin/principal rule).
  Tests: `tests/unit/test_sqlite_metadata.py::test_list_entries_range_and_filters` (`RangeByOrderKey`, `FilterByPrincipal`); `tests/unit/test_sqlite_metadata.py::test_list_entries_prunes_by_governing_paths`; `tests/unit/test_sqlite_metadata.py::test_list_entries_rejects_unknown_format_version` (`UnsupportedFormatVersionRejected`).
- [ ] Implement `entries_for_identity_after` in both adapters (index `(namespace_id, file_id, order_key)`).
  Test: `tests/unit/test_sqlite_metadata.py::test_entries_for_identity_after_key` (`EntriesForIdentityAfterKey`).
- [ ] Implement `get_coverage` in both adapters; set coverage on first allocation for a namespace row created lazily.
  Test: `tests/unit/test_sqlite_metadata.py::test_coverage_set_on_first_allocation`.
- [ ] Implement `return_to_trash` in both adapters (compare-and-swap on `src_path`; sets path to `trash_path` and `former_path`).
  Test: `tests/unit/test_sqlite_metadata.py::test_return_to_trash_restores_former_path`.
- [ ] Add `observed_path` to `put_version` in `sql_metadata.py` and `mongo_metadata.py`: pointer update conditioned on `path = observed_path`; mismatch raises `VersionCollisionError` and leaves no version row.
  Tests: `tests/unit/test_sqlite_metadata.py::test_put_version_path_mismatch_collides` (`PathMismatchRejectsPublish`); `tests/integration/test_mongo_metadata.py::test_put_version_path_mismatch_collides` (`MongoPathMismatchRejectsPublish`).
- [ ] Run the shared store contract (`tests/native_candidate_contract.py` pattern) for the new methods against SQLite, Postgres, and MongoDB.
  Test: `tests/integration/test_postgres_metadata.py::test_journal_methods_contract`.

## Config

- [ ] Remove `audit_log_enabled` from `VFSConfig`; add it to `_REMOVED_SETTINGS` in `src/vfs/config.py`, whose existing validator raises on the setting or on `AIFS_AUDIT_LOG_ENABLED` in the environment, naming the removed setting.
  Tests: `tests/unit/test_config.py::test_removed_audit_setting_fails_construction` (`RemovedAuditSettingFailsConstruction`); `tests/unit/test_config.py::test_defaults_have_no_audit_switch` (`SensibleDefaults`).
- [ ] Remove the `audit_log_enabled` keyword from every helper in `src/vfs/observability/audit.py` and every call site in `vfs.py` and `gc.py`.
  Test: `tests/unit/test_observability.py::test_write_always_journaled`.

## Journal emission

- [ ] Add `build_effects(before: FileMeta | None, after: VersionMeta, path)` and move-effect builders to `src/vfs/observability/audit.py`; stamp `format_version = 1`.
  Test: `tests/unit/test_journal.py::test_build_effects_first_write_has_no_before` (`FirstWriteEffectHasNoPriorState`).
- [ ] Give `delete` an `attempt(n)` closure with a `transaction()` block and route it through `VFS._publish_with_retries`, so every publishing operation has one shape before emission is added.
  Test: `tests/unit/test_fs_ops.py::test_delete_collision_retries_through_helper` (existing `DeleteCollisionRetries` behavior preserved).
- [ ] Move the entry append inside the publish transaction for `write`: in its `attempt` block after `_publish`, allocate the key, append effects then header.
  Tests: `tests/unit/test_observability.py::test_write_entry_records_predecessor` (`WriteEffectRecordsPredecessor`); `tests/unit/test_observability.py::test_failed_append_rolls_back_version` (`EntryAndVersionAtomic`); `tests/unit/test_observability.py::test_refused_write_has_no_entry` (`NoEntryWithoutStateChange`).
- [ ] Same for `delete`.
  Test: `tests/unit/test_observability.py::test_delete_effect_records_tombstone` (`DeleteEffectRecordsTombstone`).
- [ ] Same for `rollback` and `copy`, including the copy-over-existing path (write-site: copy onto a live destination records the destination's before state).
  Tests: `tests/unit/test_observability.py::test_rollback_entry_effect`; `tests/unit/test_observability.py::test_copy_over_existing_records_destination_before_state`.
- [ ] Same for `move`: single file, subtree, `replace`, and the partial-move path on MongoDB; one entry, one effect per renamed or displaced identity.
  Tests: `tests/unit/test_observability.py::test_subtree_move_with_replace_effects` (`SubtreeMoveWithReplaceEffects`); `tests/unit/test_observability.py::test_single_move_one_effect`; `tests/integration/test_mongo_metadata.py::test_partial_move_entry_lists_completed_effects`.
- [ ] Journal `execute`: allocate `invocation_id` before dispatch, set the `ContextVar`, stamp inner entries, write the outcome entry with `event_id = invocation_id` and detail limited to provider, outcome, `error_type`.
  Tests: `tests/unit/test_execute.py::test_inner_entries_carry_invocation` (`InnerEntriesCarryInvocation`, `ExecuteOutcomeDistinctFromInnerEntries`); `tests/unit/test_execute.py::test_cancelled_invocation_leaves_inner_entries` (`CancelledInvocationLeavesInnerEntries`); `tests/unit/test_execute.py::test_two_invocations_distinguishable` (`InvocationsDistinguishable`); `tests/unit/test_execute.py::test_outcome_entry_has_no_exception_text`.
- [ ] Journal `create_namespace` with the namespace row (`next_order_key`, `coverage_key = 1`), permission changes (no effects, `path_prefix` in detail), and GC runs (no effects); journal `bootstrap_admin` as `permission_change` with `detail.bootstrap = True`.
  Tests: `tests/unit/test_observability.py::test_new_namespace_covered_from_creation` (`NewNamespaceCoveredFromCreation`); `tests/unit/test_observability.py::test_permission_change_has_no_effects` (`PermissionChangeHasNoEffects`); `tests/unit/test_observability.py::test_bootstrap_admin_journaled_as_permission_change`; `tests/unit/test_observability.py::test_operation_vocabulary_is_closed` (every emitted `operation` is one of the ten values).
- [ ] Rename the `vfs_no_audit` test fixture: with the journal mandatory there is no no-audit mode; the fixture becomes a plain VFS instance and tests that asserted "no audit event" are updated to the journal contract.
- [ ] Trace id stamping unchanged; reads produce no entries.
  Tests: `tests/unit/test_observability.py::test_trace_id_recorded_when_active` (`TraceIdRecordedWhenActive`, `NoTraceContext`); `tests/unit/test_observability.py::test_read_not_journaled` (`ReadNotJournaled`).
- [ ] Order on transactional stores.
  Tests: `tests/unit/test_observability.py::test_order_keys_follow_visibility` (`OrderFollowsVisibilityOnTransactionalStore`); `tests/unit/test_observability.py::test_concurrent_writes_get_distinct_keys` (`OrderKeysUniqueAndTotal`, with `no_task_leaks`).
- [ ] Immutability: no code path updates or deletes `audit_events` or `journal_effects`; GC leaves them.
  Test: `tests/unit/test_observability.py::test_entry_unchanged_after_delete_and_gc` (`EntryUnchangedByLaterOperations`).

## Path-conditioned publish

- [ ] Pass `observed_path` from `_publish` for every publishing operation; the path mismatch is one `except` clause in `_publish_with_retries`, whose retry re-runs `attempt`, re-resolving the path and, when the path is vacated, creating a new file.
  Tests: `tests/unit/test_fs_ops.py::test_write_after_concurrent_move_lands_at_named_path` (`WriteAfterConcurrentMoveLandsAtNamedPath`); `tests/unit/test_fs_ops.py::test_write_does_not_follow_file_into_trash` (`WriteDoesNotFollowFileIntoTrash`); `tests/unit/test_fs_ops.py::test_write_after_move_onto_new_owner` (`WriteAfterMoveOntoNewOwner`).
- [ ] Copy destination and delete use the same condition (write-sites: `copy` publish, `delete` publish).
  Tests: `tests/unit/test_fs_ops.py::test_copy_destination_targets_path_at_publish`; `tests/unit/test_fs_ops.py::test_delete_targets_path_at_publish`.

## History

- [ ] Implement `VFS.history(namespace_id, *, principal_id, after=None, until=None, principal=None, invocation=None, limit=None, cursor=None) -> HistoryPage`: load `read_rules` and admin prefixes, decode a cursor bound to every argument but `limit`, call `list_entries`, return the coverage marker.
  Tests: `tests/unit/test_history.py::test_history_newest_first_paged` (`HistoryNewestFirstPaged`); `tests/unit/test_history.py::test_cursor_bound_to_arguments` (`CursorBoundToArguments`); `tests/unit/test_history.py::test_legacy_entries_readable_not_invertible` (`LegacyEntriesReadableNotInvertible`).
- [ ] Visibility rules end to end.
  Tests: `tests/unit/test_history.py::test_move_hidden_by_unreadable_source` (`MoveHiddenByUnreadableSource`); `tests/unit/test_history.py::test_trash_effect_governed_by_former_path` (`TrashEffectGovernedByFormerPath`); `tests/unit/test_history.py::test_permission_change_visible_to_prefix_admin` (`PermissionChangeVisibleToPrefixAdmin`); `tests/unit/test_history.py::test_execute_outcome_visible_to_invoker_not_cwd_admin` (`ExecuteOutcomeVisibleToInvokerNotCwdAdmin`); `tests/unit/test_history.py::test_namespace_and_gc_entries_root_admin_only` (`NamespaceAndGcEntriesRootAdminOnly`).
- [ ] `Session.history` proxy.
  Test: `tests/unit/test_session.py::test_session_history_and_undo_proxied` (`SessionHistoryAndUndoProxied`).

## Undo

- [ ] Implement the stack walk (`compensated(later_entries) -> list[AuditEvent]` returning the uncompensated remainder) and `is_reversed(entry, later_undos)` in `src/vfs/journal.py`.
  Tests: `tests/unit/test_journal.py::test_stack_walk_cancels_undo_pairs`; `tests/unit/test_journal.py::test_stack_walk_content_equality_is_not_compensation`.
- [ ] Implement `undo` in `src/vfs/undo.py`: resolve under visibility, invertibility checks (`ValueError`), per-effect conflict walk (`ConflictError` naming visible blockers), inverse permission checks (`PermissionDeniedError` naming no hidden path), inverse dispatch by prior state in the order renames → trash restorations → publishes, blob fence before content publishes, undo entry with own effects; one transaction on SQL, partial flag on MongoDB.
  Expose as `VFS.undo(namespace_id, entry_id, *, principal_id) -> AuditEvent` with the docstring guidance (newest first; undo of an undo redoes; confirm before another principal's entry).
- [ ] Version inverses.
  Tests: `tests/unit/test_undo.py::test_undo_write_restores_predecessor` (`UndoWriteRestoresPredecessor`); `tests/unit/test_undo.py::test_undo_first_write_tombstones` (`UndoFirstWriteTombstones`); `tests/unit/test_undo.py::test_undo_delete_revives` (`UndoDeleteRevives`); `tests/unit/test_undo.py::test_undo_reviving_write_tombstones` (`UndoRevivingWriteTombstones`); `tests/unit/test_undo.py::test_undo_copy_over_existing_restores_destination` (`UndoCopyOverExistingRestoresDestination`); `tests/unit/test_undo.py::test_undo_copy_to_new_path_tombstones` (`UndoCopyToNewPathTombstones`); `tests/unit/test_undo.py::test_undo_rollback_entry`.
- [ ] Path inverses.
  Tests: `tests/unit/test_undo.py::test_undo_subtree_move_with_replace` (`UndoSubtreeMoveWithReplace`); `tests/unit/test_undo.py::test_undo_move_leaves_later_files_alone` (`UndoMoveLeavesLaterFilesAlone`); `tests/unit/test_undo.py::test_undo_trash_restoration_returns_to_trash` (write-site: `return_to_trash`).
- [ ] Conflict rule.
  Tests: `tests/unit/test_undo.py::test_undo_refused_by_later_write` (`UndoRefusedByLaterWrite`); `tests/unit/test_undo.py::test_undo_after_compensation_allowed` (`UndoAfterCompensationAllowed`); `tests/unit/test_undo.py::test_content_equality_is_not_compensation` (`ContentEqualityIsNotCompensation`); `tests/unit/test_undo.py::test_undo_refused_by_hidden_blocker` (`UndoRefusedByHiddenBlocker`); `tests/unit/test_undo.py::test_concurrent_writer_after_walk_is_retried` (write-site: retry path after `VersionCollisionError` inside undo).
- [ ] Redo and double undo.
  Test: `tests/unit/test_undo.py::test_undo_of_undo_restores_change` (`UndoOfUndoRestoresChange`).
- [ ] Failure classes.
  Tests: `tests/unit/test_undo.py::test_undo_reclaimed_predecessor_fails` (`UndoReclaimedPredecessorFails`, run GC first); `tests/unit/test_undo.py::test_undo_requires_inverse_permissions` (`UndoRequiresInversePermissions`); `tests/unit/test_undo.py::test_legacy_entry_not_invertible` (`LegacyEntryNotInvertible`); `tests/unit/test_undo.py::test_effectless_entry_not_invertible`.
- [ ] Atomicity and the floor.
  Tests: `tests/unit/test_undo.py::test_undo_atomic_on_sqlite` (`UndoIsAtomicOnTransactionalStore`, inject a failure on the third rename); `tests/integration/test_mongo_metadata.py::test_partial_undo_records_completed_effects`.
- [ ] `Session.undo` proxy (covered by `test_session_history_and_undo_proxied`).
- [ ] Undo is journaled and visible.
  Test: `tests/unit/test_undo.py::test_undo_entry_has_effects_and_undo_of`.

## Public surface and documentation

- [ ] Export `HistoryPage`, `JournalEffect`, `EffectState` from `vfs/__init__.py`; keep `AuditEvent` import path.
  Test: `tests/unit/test_public_api.py::test_journal_types_exported`.
- [ ] Update `CHANGELOG.md` Unreleased: journal (ordered, co-written, effects), `history`, `undo`, path-conditioned publish, removed `audit_log_enabled`, Postgres migration `0007`, SQLite in-place upgrade, MongoDB floor statement, protocol additions for third-party adapters.
- [ ] Update the docs site pages for versioning and audit to describe `history` and `undo`, including the three docstring rules.
- [ ] Record for `sdd-sync`: move the observability baseline's "Why" note to `journal/spec.md`.

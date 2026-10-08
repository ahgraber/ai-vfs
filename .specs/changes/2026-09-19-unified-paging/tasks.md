# Tasks: Unified paging and work-bound search

Groups are in build-dependency order: contract types, storage, access-control, file-operations, versioning, search, session, execution, observability, callers and docs.
Unit tests live in `tests/unit/`; Postgres and Mongo legs live in `tests/integration/` and run via `podman compose`.
Every task that names a test is the evidence for the scenario(s) listed after it.
Follow TDD inside each group: write the named test, see it fail, then make the implementation task pass it.

## 1. Contract types and configuration

- [x] Add `DirectoryEntry` (frozen model: `path` ending in `/`, `name` property) to `src/vfs/models.py`.
- [x] Create `src/vfs/paging.py` with `Page[T]` (frozen dataclass: `items`, `next_cursor`, `truncated_by`) and the cursor codec `encode_cursor(op, bind, key) -> str` / `decode_cursor(token, op, bind) -> key` per design `PageAndCursor`.
- [x] Test `tests/unit/test_paging.py::test_cursor_round_trips_key` — encode then decode with the same `op` and `bind` returns the key.
- [x] Test `tests/unit/test_paging.py::test_cursor_refused_for_other_op_or_bind` — a different `op`, namespace, principal, or argument raises `ValueError` whose message names the minting `op` and arguments — evidence for `CursorRefusedForOtherArguments`, `CursorRefusedForOtherPrincipal` (codec level).
- [x] Test `tests/unit/test_paging.py::test_malformed_cursors_refused` — non-base64 input, JSON without `v`, and a legacy bare-path list cursor each raise `ValueError`.
- [x] Rename `VFSConfig.list_page_size`/`list_page_max` to `page_size` (100) / `page_max` (10000) in `src/vfs/config.py`; update every reader.
- [x] Test `tests/unit/test_config.py::TestVFSConfigDefaults::test_page_size_defaults` and `::test_page_size_settings_from_environment` — defaults and env overrides (`AIFS_PAGE_SIZE`, `AIFS_PAGE_MAX`).
- [x] Add `stderr: str = ""` and `output_truncated: bool = False` to `ExecutionResult`; set `ResourceLimits.max_result_items` default to `DEFAULT_PAGE_SIZE` (100) (`src/vfs/protocols/execution.py`).
- [x] Test `tests/unit/test_execution_protocol.py::TestExecutionResult::test_success_fields` and `::TestResourceLimitsDefaults::test_defaults` — evidence for `ExecutionResultFields`, `ResourceLimitsDefaults`.
- [x] Add `RunDiagnostics` (`output_truncated: bool`, `listing_refused: bool`) to `src/vfs/execution/` per design `ExecutionDiagnostics`.

## 2. Storage: byte-order paths

- [x] Write Alembic migration `src/vfs/migrations/versions/0006_byte_order_path_indexes.py` (PostgreSQL only): `idx_files_ns_path_c ON files (namespace_id, path COLLATE "C")`, `idx_files_ns_parent_path_c ON files (namespace_id, parent_path, path COLLATE "C")`; drop the redundant `idx_files_ns_path_pattern`; move `REQUIRED_SCHEMA_REVISION` to `0006`.
- [x] Add a `path_order(column)` helper in `src/vfs/stores/schema.py` that applies `COLLATE "C"` on PostgreSQL and is the identity on SQLite; use it in every `ORDER BY path` and every path keyset predicate in `sql_metadata.py`.
- [x] Test `tests/unit/test_migrations.py::test_postgres_store_expects_the_latest_migration` still passes with `0006` (existing pin test).
- [x] Test `tests/integration/test_postgres_metadata.py::test_path_order_is_byte_order_under_non_c_locale` — a database created with a non-C `LC_COLLATE` lists `/d/B.txt`, `/d/_x.txt`, `/d/a.txt` in that order — evidence for `PathOrderIsByteOrder` (Postgres).
- [x] Test `tests/unit/test_sqlite_metadata.py::test_path_order_is_byte_order` and `tests/integration/test_mongo_metadata.py::test_path_order_is_byte_order` — evidence for `PathOrderIsByteOrder` (SQLite, MongoDB).
- [x] Run `EXPLAIN ANALYZE` for the `list_dir` keyset query on a 10^5-file Postgres corpus; confirm an index scan on `idx_files_ns_path_c`; record the plan in `design.md` Risks.

## 3. Storage: collection queries (relational and document)

- [x] Change `MetadataStoreProtocol` (`src/vfs/protocols/metadata.py`): `list_dir`, `list_children`, `list_versions`, `list_search_files`, `visible_occurrences` take `after`, `limit`, optional `read_rules`, and return `(items, has_more)` per design `StoreCollectionQueries`; `count_search_stragglers` gains optional `parent_path`; remove the unpaged `list_dir` mode and the `include_child_prefixes` flag.
- [x] SQL: make `list_dir` always paged (remove the 10,000,000 cap and the legacy return).
- [x] SQL: implement paged `list_children` (child-segment CTE + `(name, is_dir)` keyset + `LIMIT limit + 1`, file before directory on a tie).
- [x] SQL: implement `list_versions(file_id, *, version_before, after, limit)` with `version_number < min(version_before, after)` descending.
  `version_before` was removed in the API review.
- [x] SQL: implement `list_search_files(namespace_id, scope, *, parent_path, read_rules, after, limit)` joining each file to its current non-tombstone version.
- [x] SQL: implement `visible_occurrences(namespace_id, scope, content_hashes, *, parent_path, read_rules, after, limit)` ordered by `(content_hash, path)`.
- [x] SQL: add `parent_path` to `count_search_stragglers`, normalizing `/src/` to `/src`.
- [x] Mongo: implement the same five methods and the `count_search_stragglers` `parent_path` filter in `src/vfs/stores/mongo_metadata.py`.
- [x] Test `tests/unit/test_sqlite_metadata.py::test_list_dir_paged` (existing, adapted to `(items, has_more)`) — evidence for `ListDirPaged` (SQLite).
- [x] Test `tests/unit/test_sqlite_metadata.py::test_list_versions_paged`, `tests/integration/test_postgres_metadata.py::test_list_versions_paged`, `tests/integration/test_mongo_metadata.py::test_list_versions_paged` — 120 versions, bound 50 → 120–71, 70–21, 20–1 — evidence for `ListVersionsPaged`.
- [x] Test `::test_page_bound_counts_visible_entries` on each store — every non-final page holds exactly 100 visible entries with half the files hidden — evidence for `PageBoundCountsVisibleEntries`.
- [x] Test `::test_search_selection_paged` on each store — `list_search_files` returns 100, 100, 50 in path order — evidence for `SearchSelectionPagedOnEveryFamily`.
- [x] Test `::test_list_search_files_excludes_tombstoned_current_version` on each store — a file whose current version is a tombstone is not returned.
- [x] Test `::test_visible_occurrences_paged` on each store — 3 hashes × 40 occurrences, bound 50, pages in `(content_hash, path)` order, each occurrence once; hidden occurrences never returned.
- [x] Test `::test_list_children_paged` on each store (shared check `check_list_children_paged` in `tests/store_collection_contract.py`) — evidence for `ChildrenPaged`, `ChildrenInterleaveByName`, `ChildrenNameTieFileFirst`, `ChildrenUnicodeByteOrder` (store level).
- [x] Test `::test_count_stragglers_respects_parent_path` on SQLite and Postgres — a stale descendant is counted only when `parent_path` is absent.

## 4. Storage: native candidate queries

- [x] Add `regex_candidates` and `fulltext_candidates` to `NativeTextSearch` in `src/vfs/protocols/search.py` per design `NativeCandidateQueries` (both start inclusively at `start_at`); `search_text` stays until the search pipeline stops calling it.
- [x] SQLite: implement both in `src/vfs/stores/sqlite_metadata.py` — FTS5 trigram / `unicode61` `MATCH` semi-joined to visible current versions in scope under accepted profiles, serving profile preferred, `content_hash` order (REGEX) and `(score DESC, content_hash)` order (FULLTEXT).
- [x] Postgres: implement both in `src/vfs/stores/postgres_metadata.py` — `pg_trgm` `LIKE` / `tsvector @@`, same semi-join, order, and profile preference; no unchunked hash list parameter.
- [x] Test `tests/unit/test_native_text_search.py::test_regex_candidates_batched_in_stable_order` (SQLite) and `tests/integration/test_postgres_metadata.py::test_regex_candidates_batched_in_stable_order` — 1,000 admitted contents, batch 100 → each batch starts at the previous batch's last content, every content returned, no batch over 100 — evidence for `RegexCandidatesBatchedInStableOrder`.
- [x] Test `::test_fulltext_candidates_paged_in_rank_order` (SQLite, Postgres) — evidence for `FulltextCandidatesPagedInRankOrder`.
- [x] Test `::test_candidates_limited_to_visible_scope` (SQLite, Postgres) — content held only in another namespace or under a hidden prefix is never a candidate — evidence for `CandidatesLimitedToVisibleScope`.
- [x] Test `::test_candidates_prefer_serving_profile_and_accept_previous` (SQLite, Postgres) — a content indexed under P1 (accepted) and P2 (serving) is returned once; one indexed only under P1 is returned — keeps `MigrationInProgressServesBothProfiles` covered at store level.
- [x] Run `EXPLAIN ANALYZE` for `regex_candidates` and `fulltext_candidates` on a 10^5-file Postgres corpus; record the plans in `design.md` Risks.

## 5. Access control

- [x] Test `tests/unit/test_permission_aggregate.py::test_store_pruned_search_matches_per_path_check` — grants on `/`, `/secret/` (none), `/secret/shared/`; identical content at 1000 paths; GLOB on SQLite with and without native search, REGEX and FULLTEXT with native search, each paged to the end; result paths equal the per-path `check_permission` set — evidence for `StorePrunedSearchMatchesPerPathCheck`.
- [x] Test `tests/integration/test_vfs_access_control.py::test_store_pruned_search_matches_per_path_check` on Postgres (GLOB, REGEX, FULLTEXT) and Mongo (GLOB).
- [x] Test `tests/unit/test_trash.py::test_trash_search_visibility_follows_former_path` — evidence for `TrashSearchVisibilityFollowsFormerPath`.

## 6. File operations: `list` and `list_children`

- [x] Change `VFS.list` to `(namespace_id, path_prefix, *, principal_id, recursive=False, limit=None, cursor=None) -> Page[FileMeta]` using the codec (`op="list"`, bind: namespace, principal, path, recursive); validate `limit` against `page_max`.
- [x] Change `VFS.list_children` to return `Page[FileMeta | DirectoryEntry]` (`op="list_children"`).
- [x] Remove `_encode_list_cursor` / `_decode_list_cursor` from `src/vfs/vfs.py`; update `tests/unit/test_pagination.py` to stop importing them.
- [x] Test `tests/unit/test_pagination.py::test_limit_is_a_maximum`, `::test_default_page_size_applies`, `::test_exact_multiple_has_no_empty_final_page` for `list` — evidence for `LimitIsAMaximum`, `DefaultPageSizeApplies`, `ExactMultipleHasNoEmptyFinalPage`.
- [x] Test `tests/unit/test_pagination.py::test_limit_out_of_range_refused` for `list` and `list_children` — evidence for `LimitOutOfRangeRefused` (the `versions` and `search` rows land with those operations).
- [x] Test `tests/unit/test_pagination.py::test_cursor_refused_for_other_arguments` — a `list` cursor passed to another scope, recursion, namespace, and to `list_children` — evidence for `CursorRefusedForOtherArguments`.
- [x] Test `tests/unit/test_pagination.py::test_cursor_refused_for_other_principal` for `list` and `list_children` — evidence for `CursorRefusedForOtherPrincipal` (one per minting operation; `versions` and each search type land with those operations).
- [x] Test `tests/unit/test_pagination.py::test_cursor_survives_writes` — evidence for `CursorSurvivesWrites`.
- [x] Test `tests/unit/test_pagination.py::test_cursor_does_not_disclose_hidden_path` for `list` and `list_children` — decode every cursor; no hidden path — evidence for `CursorDoesNotDiscloseHiddenPath` (each search type lands with search).
- [x] Test `tests/unit/test_pagination.py::test_list_paged_exactly_once` (existing, adapted to `Page`) — evidence for `ListPaged`; keep `NonRecursiveList`, `RecursiveList`, `ListExcludesDeleted` tests passing on the new return type.
- [x] Test `tests/unit/test_pagination.py::test_list_children_paged` — 150 files + 100 child directories, page 100 → 100, 100, 50 in name order, one metadata query per page (query-count spy) — evidence for `ChildrenPaged`, `ChildListingDoesNotScanSubtree`.
- [x] Test `tests/unit/test_permission_aggregate.py::test_child_prefixes_follow_visibility` (VFS level) — evidence for `ChildPrefixesFollowVisibility`.
- [x] Test `tests/unit/test_pagination.py::test_children_interleave_by_name`, `::test_children_name_tie_file_first` — evidence for `ChildrenInterleaveByName`, `ChildrenNameTieFileFirst`.

## 7. Versioning

- [x] Change `VFS.versions` to `(namespace_id, path, *, principal_id, limit=None, cursor=None, version_before=None) -> Page[VersionMeta]` (`op="versions"`, bind includes `version_before`).
  `version_before` was removed in the API review.
- [x] Test `tests/integration/test_vfs_versioning.py` and `tests/unit/test_move.py` version-history tests adapted to `Page` — evidence for `ListVersionsNewestFirst`, `HistoryVisibleUnderNewPath`.
- [x] Test `tests/unit/test_pagination.py::test_history_paged_to_end` — evidence for `HistoryPagedToEnd`.
- [x] Test `tests/unit/test_pagination.py::test_version_before_filters` — evidence for `VersionBeforeFilters`; removed with the filter and its scenario in the API review.
- [x] Test `tests/unit/test_pagination.py::test_versions_cursor_bound_to_version_before` — evidence for `CursorBoundToVersionBefore`; removed with the filter and its scenario in the API review.
- [x] Add `versions` to the operation tables of `test_limit_out_of_range_refused` and `test_cursor_refused_for_other_principal` in `tests/unit/test_pagination.py`.

## 8. Search: work-bound pipeline

- [x] Change `VFS.search` to `(..., recursive=True, limit=None, cursor=None) -> Page[SearchResult]` (`op="search"`, bind: namespace, principal, query, scope, search type, match mode, find predicates, recursive; FULLTEXT adds the serving `params_hash`).
- [x] Remove the whole-scope prelude from `VFS.search`: the unpaged `list_dir`, in-process `allowed()` pruning, the whole-scope `get_current_versions`, the Python straggler classification loop, and the final sort-and-slice.
- [x] Delete `NativeTextSearch.search_text` and its SQLite and Postgres implementations (with their private match helpers, `_build_fulltext_tsquery`, and the `_CANDIDATE_CHUNK_SIZE` constants), once the native REGEX and FULLTEXT loops call `regex_candidates` and `fulltext_candidates`.
- [x] Update `SearchRequest.search_metas` documentation to "one batch of visible files in path order" (`src/vfs/protocols/search.py`).
- [x] Implement the GLOB/FIND loop over `list_search_files` batches through `DefaultSearchProvider` per design `WorkBoundSearchPipeline`.
- [x] Extend `test_store_pruned_search_matches_per_path_check` (SQLite without native search, Mongo) with brute-force REGEX paged to the end, now that the read budget applies per page — completes `StorePrunedSearchMatchesPerPathCheck` for stores without `NativeTextSearch`.
- [x] Implement the brute-force REGEX loop: one file per provider call, one shared read counter per call, `ReadBudgetExceededError` when no result is held, budget-stop page with a scan-position cursor when at least one result is held.
- [x] Implement the native REGEX loop over `regex_candidates` (batch 64) + RE2 verification + `visible_occurrences`, keyed `(content_hash, path, line_number)`.
- [x] Implement the FULLTEXT loop over `fulltext_candidates` + `visible_occurrences`, keyed `(score, content_hash, path)`, resuming inclusively inside a content group.
- [x] Run `count_search_stragglers` (with `parent_path` when `recursive=False`) on every REGEX and FULLTEXT page on a native store.
- [x] Test `tests/unit/test_pagination.py::test_regex_results_paged` (existing, adapted: contiguity and line order, not path order) — evidence for `RegexResultsPaged`.
- [x] Test `tests/unit/test_native_text_search.py::test_ranked_results_page_in_rank_order` (existing, adapted) — evidence for `RankedResultsPageInRankOrder`.
- [x] Test `tests/unit/test_search_dispatch.py::test_glob_and_find_page_in_path_order` — SQLite with and without native search — evidence for `GlobAndFindPageInPathOrder`.
- [x] Test `tests/unit/test_search_dispatch.py::test_glob_page_work_bounded` — 10,000 files, `limit=10`; files handed to the provider are on the order of the page (provider spy); no blob reads — evidence for `GlobPageWorkBounded`, `ProviderNeverReceivesWholeScope`.
- [x] Test `tests/unit/test_search_dispatch.py::test_sparse_glob_last_page_scans_rest` — evidence for `SparseGlobLastPageScansRest`.
- [x] Test `tests/unit/test_native_text_search.py::test_page_work_bounded_by_candidates` (SQLite) and `tests/integration/test_postgres_metadata.py::test_page_work_bounded_by_candidates`, each for REGEX and FULLTEXT — candidates verified and version rows read are on the order of 5 (store spy), not 10,000; no blob reads — evidence for `RegexPageWorkBoundedByCandidates`, `StoredTextReadsBoundedByCandidates`.
- [x] Test `tests/unit/test_native_text_search.py::test_regex_with_no_match_ends_at_once` — evidence for `RegexWithNoMatchEndsAtOnce`.
- [x] Test `tests/unit/test_native_text_search.py::test_regex_matches_shared_content_across_pages` — evidence for `RegexMatchesSharedContentAcrossPages`.
- [x] Test `tests/unit/test_native_text_search.py::test_fulltext_shared_content_across_pages` — evidence for `FulltextSharedContentAcrossPages`.
- [x] Test `tests/unit/test_search_dispatch.py::test_non_recursive_search_limited_to_direct_files` — GLOB and REGEX, with and without native search — evidence for `NonRecursiveSearchLimitedToDirectFiles`.
- [x] Test `tests/unit/test_cold_index_reindex.py::test_non_recursive_freshness_ignores_descendants` — evidence for `NonRecursiveFreshnessIgnoresDescendants`.
- [x] Test `tests/unit/test_cold_index_reindex.py::test_straggler_between_pages_fails_loud` (SQLite) and `tests/integration/test_postgres_metadata.py::test_straggler_between_pages_fails_loud` — evidence for `StragglerBetweenPagesFailsLoud`.
- [x] Add `search` (each search type) to the operation tables of `test_limit_out_of_range_refused`, `test_cursor_refused_for_other_principal`, and `test_cursor_does_not_disclose_hidden_path`, and a `list` cursor passed to `search` to `test_cursor_refused_for_other_arguments`, in `tests/unit/test_pagination.py`.
- [x] Test `tests/unit/test_cold_index_reindex.py::test_ranked_cursor_refused_after_profile_change` — evidence for `RankedCursorRefusedAfterProfileChange`.
- [x] Test `tests/unit/test_default_search.py::test_brute_force_page_within_budget` — 12 files, first matches on 5 lines, `limit=5`: first page 5 results + cursor after ≤ 10 reads; second page empty with `next_cursor` `None` — evidence for `BruteForceRegexPageWithinBudget`.
- [x] Test `tests/unit/test_default_search.py::test_brute_force_look_ahead_finds_next_result` — evidence for `BruteForceLookAheadFindsNextResult`.
- [x] Test `tests/unit/test_default_search.py::test_brute_force_budget_exceeded` — evidence for `BruteForceRegexBudgetExceeded`, `RegexFallbackToBruteForce`.
- [x] Test `tests/unit/test_default_search.py::test_brute_force_cursor_does_not_reread_files` — after a budget stop, the next page reads no file the previous page read (reader spy) — write-site: budget-stop cursor.
- [x] Test `tests/unit/test_cold_index_reindex.py::test_resumed_path_with_decided_non_match_is_excluded` — write-site: a page that resumes inside a path applies the `ColdIndexFailsLoud` confirmed-non-match exclusion to that path, as the occurrence walk does.
- [x] Remove the whole-scope search prelude's call to `MetadataStore.get_current_versions`; the method stays for the batched size lookup of the sandbox `ls` long listing.
- [x] Keep existing tests passing, adapted to `Page`: `test_search_dispatch.py` (`NativeCapabilityServesRegex`, `GlobFindAlwaysAvailable`, `FulltextUnsupportedWithoutNativeCapability`, `UnknownCapabilityRejected`), `test_default_search.py` (`DefaultProviderMigratedToRequest`), `test_native_text_search.py` (the `NativeTextSearchCapability` scenarios), `test_cold_index_reindex.py` (the `ColdIndexFailsLoud` scenarios), `test_search_envelope.py`, `test_regex_engine.py`, `test_search_literal.py`, `test_postgres_fulltext_tsquery.py`, and the integration search tests.

## 9. Session and iterate-all

- [x] Make `Session.list`, `list_children`, `search`, `versions` return the VFS `Page` unchanged; add `recursive`, `limit`, `cursor`, `version_before` pass-through.
  `version_before` was removed in the API review.
- [x] Add `iter_list`, `iter_children`, `iter_search`, `iter_versions` async generators to `VFS`; add delegating versions to `Session` that resolve paths through `cwd`.
- [x] Remove `Session.list_all`.
- [x] Test `tests/unit/test_session.py::test_session_collections_return_page` — evidence for `SessionCollectionsReturnPage`; keep `AllPathArgsResolved`, `CopyBothPathsResolved`, `SessionExecuteProxiesToVfs`, `FindPredicatesPassthrough` passing.
- [x] Test `tests/unit/test_session.py::test_iter_list_spans_pages` and `::test_iter_list_excludes_unreadable` — evidence for `IterListSpansPages`, `IterListExcludesUnreadable`.
- [x] Test `tests/unit/test_session.py::test_iter_stops_early` — page-request spy — evidence for `IterStopsEarly`.
- [x] Test `tests/unit/test_session.py::test_iter_matches_paged_results` — `iter_children`, `iter_search` (each type), `iter_versions` — evidence for `IterMatchesPagedResults`.
- [x] Test `tests/integration/test_session_operations.py` adapted to `Page` and `iter_list`.

## 10. Execution

- [x] Thread one `RunDiagnostics` per run through `vfs.execute` → `fs_operations_for` and `SessionFsPort`.
- [x] `fs_ops`: `ls`, `grep`, `find`, `glob` take `limit` and `cursor`, clamp to `max_result_items`, set `truncated_by`, and return `{"items", "next_cursor", "truncated_by"}`; `ls` uses `session.list_children` and a page-scoped size lookup; `grep(recursive=False)` passes `recursive=False`.
- [x] `SessionFsPort.list`: `list_children` with `limit=max_result_items`; raise `ResourceLimitExceededError` naming `max_result_items` and set `listing_refused` when more exist; consume `iter_children` without a ceiling; return paths with `/` on directories.
- [x] just-bash: add `_parse_options` and route `grep`, `find`, `glob` through it with the option table from `JustBashProvider`.
- [x] just-bash: add `_LsCommand` (one name per line, `-l` format, dot-named files, missing-path error via `stat`, file operand prints the file) and register it.
- [x] just-bash: `ls`/`grep`/`find` write the truncation notice and set `output_truncated` when `next_cursor` is not `None`.
- [x] just-bash: return `stderr` on success; `vfs.execute` builds the final `ExecutionResult` with `stderr`, `output_truncated`, and the `budget_exceeded` escalation for a just-bash run with `listing_refused`.
- [x] Test `tests/unit/test_fs_port.py::test_list_includes_child_directories` — evidence for `FsPortListIncludesChildDirectories`.
- [x] Test `tests/unit/test_fs_port.py::test_list_over_ceiling_refused` — evidence for `FsPortListOverCeilingRefused`.
- [x] Test `tests/unit/test_fs_ops.py::test_ls_structured_output`, `::test_ls_long_includes_size` (existing, adapted to the page dict and directories) — evidence for `LsStructuredOutput`, `LsLongIncludesSize`.
- [x] Test `tests/unit/test_fs_ops.py::test_verb_page_clamped_by_ceiling` for `find`, and the same for `ls`, `grep`, `glob` — evidence for `VerbPageClampedByCeiling` (one per verb).
- [x] Test `tests/unit/test_fs_ops.py::test_verb_cursor_continues` for `grep`, and the same for `ls`, `find`, `glob`; each call charges one operation — evidence for `VerbCursorContinues` (one per verb).
- [x] Test `tests/unit/test_fs_ops.py::test_non_recursive_grep_pages` — evidence for `NonRecursiveGrepPages`.
- [x] Test `tests/unit/test_fs_ops.py::test_ls_pages_children` — evidence for `LsPagesChildren`.
- [x] Keep `GrepDispatchesToSearch`, `GrepPropagatesColdIndex`, `FindWithPredicates`, `GlobPatternMatch` tests passing on the page dict.
- [x] Test `tests/unit/test_monty_mount.py::test_native_iterdir_shows_subdirectories` — evidence for `NativeIterdirShowsSubdirectories`.
- [x] Test `tests/unit/test_monty_mount.py::test_native_iterdir_over_ceiling_fails` — evidence for `NativeIterdirOverCeilingFails`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_bash_ls_shows_subdirectories_in_name_order` — evidence for `BashLsShowsSubdirectoriesInNameOrder`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_bash_output_truncation_named` — `ls`, `grep`, `find` each — evidence for `BashOutputTruncationNamed`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_bash_output_untruncated_has_no_notice` — evidence for `BashOutputUntruncatedHasNoNotice`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_truncation_survives_pipeline` — through `vfs.execute` — evidence for `TruncationSurvivesPipeline`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_swallowed_listing_refusal_fails_run` — `du` through `vfs.execute` — evidence for `SwallowedListingRefusalFailsRun`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_bash_glob_expansion_over_ceiling_fails_run` — `echo /big/*` through `vfs.execute` — write-site: `readdir` via glob expansion.
- [x] Test `tests/unit/test_just_bash_provider.py::test_successful_run_returns_stderr` — a bash script that writes to stderr and exits 0.
- [x] Test `tests/unit/test_just_bash_provider.py::test_unsupported_option_rejected` — `grep -i`, `grep -l`, `find -type d`, `ls -R` — evidence for `UnsupportedOptionRejected`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_no_op_options_accepted` — evidence for `NoOpOptionsAccepted`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_valued_option_consumes_its_value` — `find /p -name '*.py'` keeps `/p` as the scope.
- [x] Test `tests/unit/test_just_bash_provider.py::test_ls_missing_path` — evidence for `LsMissingPath`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_ls_of_file_prints_file` — evidence for `LsOfFilePrintsFile`.
- [x] Keep the remaining `JustBashProvider`, `MontyNativeFilesystemMount`, `FsPortContract`, and `ShellOperationsLayer` scenario tests passing.
- [x] Wrap the act phase of the new `vfs.execute` tests in `no_task_leaks(action="raise")` and `no_thread_leaks(action="raise")` (pyleak), as `test_execute.py` does today.

## 11. Execution: builtin and GLOB corrections

- [x] `DefaultSearchProvider`: match GLOB patterns segment by segment, with `**` matching zero or more segments.
- [x] `fs_ops.grep`: match a file operand's lines directly, paged by line with a `grep` cursor.
- [x] `fs_ops.glob`: take `path` (default: the current directory).
- [x] just-bash: `grep` filters piped standard input; `grep`, `find`, and `ls` process each operand; operands and the `glob` scope resolve against the shell's `cwd`.
- [x] Test `tests/unit/test_default_search.py::test_directory_qualified_glob` — evidence for `DirectoryQualifiedGlob`; keep `NonRecursiveGlob` and `RecursiveGlob` passing.
- [x] Test `tests/unit/test_fs_ops.py::test_grep_file_operand` (paged across pages, cursor misuse refused) — evidence for `GrepFileOperand`.
- [x] Test `tests/unit/test_fs_ops.py::test_glob_in_path` — evidence for `GlobInPath`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_grep_filters_piped_input` — evidence for `GrepFiltersPipedInput`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_grep_without_path_reads_input` — evidence for `GrepWithoutPathReadsInput`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_grep_and_find_each_operand` — evidence for `GrepAndFindEachOperand`.
- [x] Test `tests/unit/test_just_bash_provider.py::test_relative_operands_follow_the_shell_cwd` (extended with `glob`) — evidence for `RelativeOperandsFollowShellCwd`.

## 12. Observability

- [x] Record `search_candidates` once per page with the files examined (GLOB, FIND, brute-force REGEX), candidates verified (native REGEX), or candidates fetched (FULLTEXT).
  Dropped with the user on 2026-10-05 (design `SearchCandidatesMetricDropped`): the metric, its run counter, its tests, and the `SearchCandidatesMeasurePageWork` scenario are removed; `OperationCountMetric` still passes.
- [x] Test `tests/unit/test_observability.py::test_search_candidates_measure_page_work` — 10,000 files, GLOB `limit=10`, recorded value at most one batch (100) and unchanged when the scope doubles — evidence for `SearchCandidatesMeasurePageWork`; keep `OperationCountMetric` passing.
  Removed with the metric; the work bound is evidenced by `test_page_work_bounded_by_candidates` and `test_glob_page_work_bounded`.

## 13. Callers, documentation, and verification

- [x] Migrate `demo/backend/agent.py` and `demo/backend/introspect.py` from `list_all` and the old shapes to `iter_list` and `Page`.
- [x] Render `ExecutionResult.stderr` and a truncation line in the demo `run_bash` and `run_code` tool output.
  Done for `run_bash` and `run_python`; `run_code` produces no `ExecutionResult`, so the file tools it calls report their own cuts (see `ExecutionDiagnostics` in `design.md`).
- [x] Update `notebooks/01_vfs_tour.py` `versions` and `search` calls to the `Page` shape (its `list` calls already use it).
- [x] Update `demo/tests/test_demo_backend.py` for the new shapes and the rendered truncation line.
- [x] Update `README.md`: the `Page` contract and `iter_*`; the `recursive` argument (`version_before` was removed in the API review); removal of `Session.list_all`; the `page_size`/`page_max` rename; byte-order paths and migration `0006`; the sandbox ceiling, the page dict, the replaced builtins' option table, `ExecutionResult.stderr`/`output_truncated`, and the obligation for tool wrappers to show them; refusal of legacy cursors.
  The README describes the current API only; the `list_all` removal and the settings rename go in the release changelog and the commit footer.
- [x] Add the migration and deprecation note to `design.md`: breaking changes land in one `MINOR` release (pre-1.0) with no deprecation window; `ai-vfs-migrate` applies `0006`; in-flight cursors are refused after upgrade.
- [x] Confirm the existing tests for the unchanged scenarios carried inside modified requirements still pass on the new shapes, adapting only return-type handling: storage (`SQLiteAdapter`, `PostgresAdapterRoundTrip`, `MigratedSchemaRequired`, `PackagedMigrationsUpgradeDatabase`, `UnversionedSchemaRefused`, `MongoAdapterRoundTrip`, `VersionsKeyedByFileIdentity`, `PathOwnedByOneFile`, `TwoDerivedRepresentationsPerBackend`, `ContentAddressedTextDedup`, `IndexTextInVersionTransaction`, `TextArtifactGcFollowsContentOrphan`, `LiveReferencedContentNeverSwept`, `ReviveDuringSweepNeverLoses`, `MongoHasNoNativeTextSearch`); access-control (`ListExcludesUnauthorized`, `SearchScopedToPermissions`, `AggregatePruningMatchesPerPathCheck`, `TrashVisibilityFollowsFormerPath`, `HiddenTrashEntryIndistinguishableFromMissing`); search (`IndexReturnsArtifactOrNone`, `IndexOnWriteProducesExternalArtifact`, `AcceleratedRegexAvoidsBlobReads`, `RankedFulltextAllMode`, `RankedFulltextAnyMode`, `ContentMatchExpandsToVisibleOccurrences`, `IdentityFromVisibleVersionAfterRollback`, `ResultSetEquivalentToBruteForce`, `AllModeCoherentAcrossBackends`, `AnyModeCoherentAcrossBackends`); execution (`ExecutionResultFailureFields`, `CapabilitiesExposeMemoryEnforcement`, the seven `FsPort*` scenarios, `HeadTailSlice`, `OversizedReadReturnsError`, `BinaryFileReturnsError`, the eight Monty mount scenarios, and the seven `Bash*`/`GrepRoutesToSearchIndex` scenarios).
- [x] Run `uv run pytest` with Postgres, Mongo, and RustFS up (`podman compose`), then `uv run pytest -m isolate`; record the counts here.
  Recorded 2026-09-27: 1270 passed, 5 skipped (`uv audit` used instead of `pip-audit`; three missing-extra paths with the extras installed); `-m isolate` selected no tests.
- [x] Run `prek` on changed files.

## 14. API review

Decision tasks for the user; each ends in a recorded decision, and any change it causes gets its own spec, design, and task edits.

- [x] Review the `versions` history filter `version_before`: dropped; the cursor is the only position.
  Codex (gpt-6-sol) pressure-tested the removal; the decision, the one remaining use case, and when to revisit are in `design.md` `VersionHistoryPaging`.
- [x] Decrease the default page size and make the size constants consistent: one `DEFAULT_PAGE_SIZE` (100) for pages, the sandbox ceiling, the demo tools, and internal store batches; the remaining sizes and their constraints are in `design.md` `SizeConstants`.
- [x] Make `limit` required on `MetadataStore.list_reclaimable_versions` so it has one return shape, `(versions, next_cursor)`, and remove the no-limit drain from both stores; versioning `TierBasedRetention` delta.
  The SQLite and Mongo reclaimable tests page with `limit` and assert the last page's cursor is `None`.
- [x] /simplify and /refactor audit
- [x] good tests audit: the test-quality findings over this change's tests are fixed; they add the following evidence.
  - Test `tests/unit/test_fs_ops.py::TestVerbLimitBounds` — `ls`, `grep` of a directory or a file, `find`, and `glob` refuse a `limit` outside 1..`page_max`; grep of one file now checks `limit` like every other listing (`ShellOperationsLayer`, `CollectionPaging`).
  - Test `tests/unit/test_pagination.py::test_search_cursor_refused_for_other_arguments` — a search cursor replayed with any other query, search type, scope, `recursive`, `match_mode`, or `find_predicates` is refused (`CursorRefusedForOtherArguments`).
  - Test `check_children_page_bound_counts_visible_entries` in `tests/store_collection_contract.py`, on SQLite, PostgreSQL, and MongoDB — `list_children` pages fill with visible entries when read rules hide children (`PageBoundCountsVisibleEntries`).
  - Test `tests/unit/test_move.py::test_history_visible_under_new_path` — a write after a move is in the history read under the new path (`HistoryVisibleUnderNewPath`).
  - Test `check_literal_free_regex_pages_across_candidate_batches` in `tests/native_candidate_contract.py`, on SQLite and PostgreSQL — a REGEX with no mandatory literal pages across candidate batches.
  - Tests that the per-page freshness check fails a FULLTEXT page as well as a REGEX page, that the brute-force REGEX path never discloses a hidden path in a cursor, and that every `iter_*` stops early.
- [x] assess spec drift over implementation: every delta requirement was checked against the code; the code is ground truth for eight wording and signature corrections and for two behavior changes the user ratified on 2026-10-03 (`GrepFileOperandAndPipedInput`, `ReclaimablePagesOnly`); the two shell defects found (`ls` of an unreadable path, `find` past its operand) are fixed in code.
- [x] Close the test gaps that verification found; they add the following evidence.
  - Tests `tests/unit/test_fs_ops.py::test_grep_file_page_clamped_by_ceiling` and `::test_grep_file_ceiling_not_named_when_nothing_follows` — grep of one file names `max_result_items` only when the ceiling cut the page (`VerbPageClampedByCeiling`).
  - Test `tests/unit/test_pagination.py::test_regex_cursor_resuming_inside_a_hidden_file_reveals_nothing`, native and brute-force — a cursor that resumes inside a hidden file returns none of its lines (`InvisiblePruning`, `CursorDoesNotDiscloseHiddenPath`).
  - Tests `tests/unit/test_pagination.py::test_cursor_survives_writes_on_every_paged_collection` and `::test_versions_cursor_survives_a_newer_version` — `CursorSurvivesWrites` for `list_children`, `versions`, and every search type.
  - Test `tests/unit/test_fs_ops.py::test_grep_file_cursor_refused_for_other_principal_and_namespace` (`CursorRefusedForOtherPrincipal`).
  - Shared checks `check_visible_occurrences_byte_order` and `check_count_stragglers_ignores_hidden_files` in `tests/store_collection_contract.py`, on SQLite, PostgreSQL, and MongoDB; the byte-order check also runs under the non-C PostgreSQL collation (`PathOrderIsByteOrder`, `InvisiblePruning`).
  - `check_list_reclaimable_versions_bounds_a_page_within_one_long_history` also runs on PostgreSQL (`TierBasedRetention`).
  - `test_page_work_bounded_by_candidates` covers FULLTEXT as well as REGEX, on SQLite and PostgreSQL (`SearchResultPaging` work bound).
  - `test_non_recursive_search_limited_to_direct_files` covers FIND and FULLTEXT (`NonRecursiveSearchLimitedToDirectFiles`).
  - `check_trash_search_follows_former_path` in `tests/access_search_contract.py` runs with and without native search on SQLite, and on PostgreSQL and MongoDB (`TrashSearchVisibilityFollowsFormerPath`).
  - `test_nonzero_exit_surfaces_stderr` asserts `ExecutionResult.stderr` on a failed run (`ExecutionProtocol`).
  - `check_list_reclaimable_versions_bounds_a_page_within_one_long_history`, on SQLite, PostgreSQL, and MongoDB, evidences the new scenario `ReclaimableVersionsPagedToEnd`.
- [x] Test `tests/unit/test_pagination.py::test_versions_of_a_path_with_no_file_raises_not_found` and `::test_versions_cursor_after_move_raises_not_found` (`VersionsOfMissingPathNotFound`, `VersionsCursorAfterMoveNotFound`).
- [x] Make `VFS.versions` raise `NotFoundError` when no file owns the path; remove the observability test that counted the empty lookup as a success (a failed operation records no metric, which `test_failure_records_no_metric` covers).
- [x] Tests `tests/unit/test_search_dispatch.py::test_unslashed_scope_searches_the_directory`, `::test_scope_naming_a_readable_file_is_refused`, `::test_scope_naming_a_hidden_file_looks_missing`, and `::test_slashed_scope_naming_a_file_is_an_empty_directory`, each search type with and without native search; shared check `check_scope_is_a_directory` in `tests/access_search_contract.py` on PostgreSQL and MongoDB (`GlobInUnslashedScope`, `UnslashedScopeIsADirectory`, `ScopeNamingReadableFileRefused`, `ScopeNamingHiddenFileLooksMissing`).
- [x] Make `vfs.search` treat a scope as a directory and refuse a scope that names a readable file; make the sandbox `find` of a file test that file's metadata against the predicates (`tests/unit/test_fs_ops.py::TestFindWithPredicates`, including the generated-name property `test_find_file_operand_returns_exactly_that_file` and `test_find_file_operand_does_not_search_its_directory`).
- [x] Tests `tests/unit/test_search_dispatch.py::test_hidden_file_scope_searches_the_readable_directory_beneath`, `::test_deleted_file_scope_searches_the_directory`, `::test_trash_entry_scope_follows_trash_visibility`, `::test_scope_naming_a_readable_file_is_refused_on_a_cursor_page`, and `::test_argument_errors_precede_the_file_scope_refusal` (`ScopeNamingHiddenFileLooksMissing`, `ScopeNamingReadableFileRefused`).
- [x] Test `tests/unit/test_just_bash_provider.py::test_truncation_lost_in_a_pipeline_reported_by_a_failed_run`; make a failed run's `error_message` carry the restored truncation notice, as its `stderr` does (`JustBashProvider`, `TruncationSurvivesPipeline`).
- [x] `tests/unit/test_pagination.py::test_versions_cursor_after_move_raises_not_found` also checks that the whole history is under the new path (`VersionsCursorAfterMoveNotFound`).
- [x] Make the sandbox `find` of a file check `limit` and refuse any cursor, as grep of one file does: tests `tests/unit/test_fs_ops.py::TestVerbLimitBounds` (`find_file`), `::TestFindWithPredicates::test_find_file_operand_refuses_any_cursor`, and `::test_find_hidden_file_operand_looks_missing` (`CollectionPaging`, `ShellOperationsLayer`).
- [x] Add story `metrics-mean-one-thing` for the trimmed `OTelMetrics`; widen `SearchScopeIsADirectory` to name every argument check that precedes the file check, with an unservable-search-type case in `test_argument_errors_precede_the_file_scope_refusal`; compare a hidden trash-entry scope with a missing one in `test_trash_entry_scope_follows_trash_visibility`.
- [x] Make the sandbox `ls`, `grep`, and `find` share one `max_result_items` ceiling across their operands and write one truncation notice per command: tests `tests/unit/test_just_bash_provider.py::test_bash_output_ceiling_spans_operands` (`ls`, `grep`, `find`) and `::test_bash_output_ceiling_filled_with_no_results_left_has_no_notice` (`BashOutputTruncationNamed`, `BashOutputUntruncatedHasNoNotice`), `::test_bash_ls_file_operands_share_the_ceiling`, and `::test_bash_ls_reports_a_missing_operand_after_the_ceiling_is_filled` (`LsMissingPath`).
- [x] Keep `output_truncated` when a later operand of the sandbox `ls`, `grep`, or `find` fails the run or the run times out: tests `tests/unit/test_just_bash_provider.py::test_truncation_kept_when_a_later_operand_fails_the_run` (`ls`, `grep`, `find`) and `::test_truncation_kept_when_a_later_operand_times_out` (`BashOutputTruncationNamed`).
- [x] Make the sandbox `ls`, `grep`, and `find` follow each operand's cursor while the ceiling has room, so a run with no `max_result_items` writes every result: test `tests/unit/test_just_bash_provider.py::test_bash_output_without_a_ceiling_reads_every_page` (`ls`, `grep`, `find`) (`BashOutputUntruncatedHasNoNotice`).
- [x] Make the sandbox `glob` read every page of its pattern under one ceiling, as `ls`, `grep`, and `find` do: test `tests/unit/test_just_bash_provider.py::test_bash_output_without_a_ceiling_reads_every_page` (`glob` case) (`JustBashProvider`).
- [x] Close the test gaps the 2026-10-06 verification found: `tests/unit/test_fs_ops.py::test_grep_hidden_file_operand_looks_missing` (`InvisiblePruning`), `tests/unit/test_file_identity.py::test_history_of_a_deleted_file_is_its_complete_history` (`VersionHistoryQuery`), `tests/unit/test_gc.py::TestTierEvaluator::test_iter_versions_for_gc_skips_tombstones` (`TierBasedRetention`), and `tests/unit/test_observability.py::test_write_records_blob_size` (`OTelMetrics`).
- [x] Keep a failed sandbox run's `stderr`: a VFS error ends the run through just-bash's `ExitError` with its output kept, and refuses every later VFS call: tests `tests/unit/test_just_bash_provider.py::test_failed_run_keeps_the_stderr_written_before_the_failure`, `::test_timed_out_run_keeps_its_truncation_notices`, and `::test_failure_inside_a_pipeline_or_subshell_stops_later_writes` (pipeline, subshell, command substitution) (`ExecutionProtocol`).
- [x] Report a VFS failure recorded before the timeout as the run's error, and keep `stderr` for the unsupported operations: tests `tests/unit/test_just_bash_provider.py::test_run_that_failed_before_its_timeout_reports_the_failure` and `::test_unsupported_operation_keeps_the_run_stderr` (`chmod`, `ln -s`) (`ExecutionProtocol`).
- [x] Fail only the command on a missing or inaccessible file, as in bash, and end the run on every other VFS error: tests `tests/unit/test_just_bash_provider.py::test_missing_file_fails_only_its_command` (`cat`, `stat`, `rg`), `::test_unreadable_file_fails_only_its_command`, and `::TestBashMove::test_mv_out_of_an_unwritable_path_fails_only_the_command` (`JustBashProvider`, `BashRespectsPermissions`, `MissingFileFailsOnlyItsCommand`).
- [x] Contain denied and unsupported file operations at the just-bash command boundary, implement `cp`/`lstat`/`link` and the `touch` override, and report a denied redirect as `permission_denied`: tests `tests/unit/test_just_bash_builtins.py` (every registered builtin on a missing and a denied file, exact messages, pipelines, write-only appends, the redirect) and `tests/unit/test_just_bash_provider.py::test_unsupported_operation_fails_only_its_command` (`JustBashProvider`, `EveryBuiltinFailsOnlyItsCommand`, `DeniedInputRedirectEndsTheRun`, `AppendNeverReplacesAnUnreadableFile`, `UnsupportedOperationFailsOnlyItsCommand`, `TouchCreatesOnlyMissingFiles`).
- [x] Keep principal and namespace IDs out of sandbox-visible errors (Monty native and verb errors, bash `mv`): tests `tests/unit/test_monty_provider.py::TestVfsErrorPropagation::test_caught_vfs_error_names_no_principal_or_namespace` and the identity check in `test_just_bash_builtins.py` (`ExecutionProtocol`).
- [x] Close the test audit's sampling gaps: every FS-port method and shell verb charges the budget (`test_fs_port.py`, `test_fs_ops.py`), every filesystem limit through every provider (`test_resource_limits_per_provider.py`), the exact retained set per tier band (`test_gc.py::TestTierEvaluator::test_tiers_cascade_newest_first`), and every shared store-contract check on every backend (`test_contract_coverage.py`; Postgres gains four checks and the child-listing statement count, SQLite the scope check).
- [x] Translate `UnsupportedOperationError` and `SearchTypeUnsupportedError` to `"unsupported"` and list `destination_exists`: tests `tests/unit/test_execute.py::TestErrorTranslationTable` and `::test_every_vfs_error_class_has_a_translation_row` (`VfsExecuteErrorTranslation`, `UnsupportedTranslated`).

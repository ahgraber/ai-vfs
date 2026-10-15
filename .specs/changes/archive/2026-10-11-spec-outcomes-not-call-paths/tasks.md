# Tasks: Specs state outcomes, not call paths

Prerequisite: `2026-10-03-protocol-surface-cleanup` is synced and archived.
Each group is one commit; a group's spec text and the tests that evidence it change together.
A test that already asserts the outcome needs no change beyond its docstring.

## 0. Recopy after the earlier sync

- [x] 0.1 For every MODIFIED block in this change's deltas, diff the block's source text (this change's text minus its rewrites) against the requirement now in `.specs/specs/`; where the baseline differs, copy it again and re-apply this change's rewrite (design `WriteNowRecopyAfterSync`).
  Result: five blocks differed; the design's recopy result lists each one.
  `NativeTextSearchCapability` left the change, because the baseline already states its outcome.
- [x] 0.2 Confirm each finding in the design's Finding inventory is either applied, superseded by the baseline, or listed as not a pin in the design; record the result here.
  Result: every finding is applied in the post-sync text, except B30, B32, and the guarded-reader part of D31, which the baseline supersedes; D7, which the user's decision on `LsLongIncludesSize` resolves (design `SpanNamesAsRouteProbes`); and the items under "Judged not a pin".
  Two phrases that the audit did not list remain, outside this change's inventory: search `FulltextWordRepresentation` names the SQLite and PostgreSQL tokenizers in a parenthetical, and execution `FsPortContract` says the FS-port charges each operation against "a shared operation counter", the wording that E1 and B8 remove elsewhere.
- [x] 0.3 Add a MODIFIED access-control `PermissionCheck` that separates its two claims, without changing what it guarantees: the trash refusals raise before any storage access, while the check for a trash directory, like `cd` into it, depends on whether it holds an entry the principal may read, which needs storage.
- [x] 0.4 Run `uv run --quiet <sdd skill>/scripts/check_spec_format.py` on this change's specs and `check_modified_completeness.py .specs --change 2026-10-11-spec-outcomes-not-call-paths`.
  Result: all six deltas pass the format check, and every MODIFIED requirement keeps its baseline scenarios.

## 1. Storage

- [x] 1.1 Test: `tests/integration/test_mongo_metadata.py::test_cas_conflict_at_write_site` — docstring states the outcome (`ConflictError`, the file stays at version 5) without naming the adapter call.
  Evidences `MetadataCASSemantics` / `MongoCASConflict`.
- [x] 1.2 Test: tag `tests/unit/test_sqlite_metadata.py::test_reclaimable_blobs_without_blob_enumeration` with `BlobReferenceRegistry` / `OrphanEnumerationDoesNotListBlobStore`, or record the gap.
  Result: tagged, and extended so one query covers all three hashes: the test backdates the referenced and the unreferenced hash past the grace window and leaves a freshly touched hash inside it.
- [x] 1.3 Move the per-backend mechanism removed from `MetadataTransactions`, `MetadataCASSemantics`, `PrefixQueryLiteralMatching`, and `NativeTextSearchStorage` into the store classes' docstrings (design `MechanismStaysInDesign`).
  Result: the SQL stores already document this mechanism (the PostgreSQL and SQLite class docstrings, the `put_version` comment, `path_startswith`, and `like_escape`); the MongoDB module docstring now describes its compare-and-swap and its literal prefix match.
- [x] 1.4 Run the storage evidence: `tests/unit/test_sqlite_metadata.py`, `tests/integration/test_postgres_metadata.py`, `tests/integration/test_mongo_metadata.py`, `tests/unit/test_native_text_search.py`; record the result.
  Result (2026-10-13): unit 139 passed; integration (PostgreSQL and MongoDB) 138 passed; none skipped; rerun after the review fixes below.

## 2. Access control

- [x] 2.1 Test: `tests/unit/test_execute.py::TestExecuteRequiresPermission::test_session_not_constructed_on_denied` — replace the `Session.__init__` probe with the outcome: no code runs, no write lands, and no execute audit event is recorded; reword the class docstring.
  Evidences `OperationGranularity` / `ExecutePermissionEnforced`.
  Result: the test is now `test_denied_run_runs_no_code_and_writes_nothing`; its provider records the call and writes a file if it runs.
  It asserts no audit outcome: no requirement says whether a refused operation is audited (decided with the user on 2026-10-13).
  A mutation that runs the provider before the permission check fails it.
- [x] 2.2 Test: `tests/access_search_contract.py::check_store_pruned_search_matches_per_path_check` — compute the expected visible set with `vfs.require_permission(..., operation="read")` instead of the store's `check_permission`.
  Evidences `InvisiblePruning` / `StorePrunedSearchMatchesPerPathCheck`, on SQLite and Postgres.
- [x] 2.3 Run the access-control evidence: `tests/unit/test_permission_aggregate.py`, `tests/unit/test_permission_check.py`, `tests/unit/test_trash.py`, `tests/integration/test_vfs_access_control.py`; record the result.
  Result (2026-10-13): with `tests/unit/test_execute.py`, 163 passed; the pruned-search contract ran on SQLite and PostgreSQL; none skipped.

## 3. Search

- [x] 3.1 Run the search evidence: `tests/unit/test_builtin_search.py`, `tests/unit/test_native_text_search.py`, `tests/unit/test_search_dispatch.py`, `tests/integration/test_postgres_metadata.py`; no assertion changes (the delta changes no scenario, only the REGEX cell of the availability table); record the result.
  Result (2026-10-13): 289 passed, none skipped.
  `test_regex_without_capability_uses_brute_force` and `test_brute_force_budget_exceeded` are the existing evidence for the unchanged `RegexFallbackToBruteForce`; the no-capability tests named `MongoRegexDeferred`, which no spec holds, and now name their scenarios.

## 4. Session

- [x] 4.1 Test: `tests/unit/test_session.py::TestSessionRequirePermission::test_relative_path_resolved_through_cwd` — run against a real VFS with a grant only under `/workspace/src/`, and assert the relative check passes there and fails elsewhere, instead of reading the fake's recorded arguments.
  Evidences `SessionProxiesVFS` / `SessionRequirePermissionResolved`.
- [x] 4.2 Test: `tests/unit/test_execute.py::TestSessionExecuteProxiesToVfs` — assert the result of a real run (the execute audit event's principal and `cwd`, or the sandbox's working directory) instead of the arguments captured by a patched `vfs.execute`.
  Evidences `SessionProxiesVFS` / `SessionExecuteProxiesToVfs`.
- [x] 4.3 Test: `tests/unit/test_execute.py::TestFindPredicatesPassthrough` — compare `session.search` results with `find_predicates` against a corpus with matching and non-matching files, instead of checking the forwarded object.
  Evidences `SessionSearch` / `FindPredicatesPassthrough`.
- [x] 4.4 Test: `tests/unit/test_observability.py::test_cd_traced` — find the operation span by its `vfs.path`, and assert every metadata store call of the check is its child, without naming the span or the store method.
  Evidences `CdOperation` / `CdTraced`.
  Result: the test asserts that the operation span is the only root and that each store span is a child of it, or of the store span whose method made the call (the store's own permission check makes a nested store call).
- [x] 4.5 Tag `tests/integration/test_session_operations.py::test_session_list_relative` (`AllPathArgsResolved`) and `::test_session_copy_relative_both` (`CopyBothPathsResolved`) with their scenarios; reword the `tests/unit/test_lookup.py::test_session_lookup_resolved_through_cwd` docstring.
- [x] 4.6 Run `tests/unit/test_session.py`, `tests/unit/test_execute.py`, `tests/integration/test_session_operations.py`; record the result.
  Result (2026-10-13): with `tests/unit/test_observability.py` and `tests/unit/test_lookup.py`, 221 passed; none skipped.

## 5. Execution

- [x] 5.1 No test change: `tests/unit/test_fs_ops.py::test_ls_long_includes_size` and its empty-page case already assert the sizes, that no store call is made outside a VFS operation, and the per-page cost bound of at most one `vfs.stat_many` operation (decided with the user on 2026-10-12); they run in the group's test run.
  Evidences `ShellOperationsLayer` / `LsLongIncludesSize`.
- [x] 5.2 Test: `tests/unit/test_observability.py::test_ls_long_metadata_reads_traced` — assert that every `vfs.*` span holding a `metadata.*` call descends from `vfs.execute`.
  Evidences `ShellOperationsLayer` / `LsLongMetadataReadsTraced`.
  Result: the test no longer requires a `vfs.stat_many` span; each store call of the listing must sit inside a VFS operation span that descends from `vfs.execute`.
- [x] 5.3 Test: `tests/unit/test_execute.py::TestExecuteCwdDenied` — add that no code runs (the provider records no call) and no file is touched.
  Evidences `VfsExecutePermission` / `ExecuteCwdDenied`.
  Result: the test uses a provider that records the call and writes `/ran.txt` if it runs, shared with the access-control denied-run test; both fail when the provider runs before the permission check.
- [x] 5.4 Test: `tests/unit/test_monty_provider.py::TestGrepBridgesAsyncSearch` — add a heartbeat task, as in the event-loop heartbeat test, so the scenario's "host event loop keeps running during the call" is asserted.
  Evidences `MontyProviderIntegration` / `GrepBridgesAsyncSearch`.
  Result: `test_host_event_loop_runs_during_grep` delays the search by 0.2 s and counts heartbeat ticks during it; it fails when the provider waits for the verb by blocking the host thread (for example, running it on a worker-thread loop).
- [x] 5.5 Test: `tests/unit/test_fs_ops.py::TestBudgetExceededOnOverflow` — exhaust the budget, then call a verb that reads a file, and assert `OperationBudgetExceededError` with no file read (no blob read and no `vfs.read` span); the current test uses `pwd`, which performs no VFS operation.
  Evidences `FsOperationsFactory` / `BudgetExceededOnOverflow`.
  Result: `test_budget_exceeded_before_the_file_is_read` calls `cat` past a budget of one and asserts no store call and no `vfs.read` span; it fails when the read verbs charge after reading.
- [x] 5.6 Reword the docstrings that name the route in `tests/unit/test_fs_ops.py::TestRelativePathResolved`, `::TestGrepDispatchesToSearch`, and `tests/unit/test_execute.py::TestUnknownProviderRejected`, `tests/unit/test_execution_registry.py::TestUnknownProviderRejected`; in `tests/unit/test_execute.py::TestUnknownProviderRejected`, replace the `Session.__init__` probe with the outcome: the error names the unknown provider and no code runs.
  Result: the probe test is deleted; with an unknown provider no code can run, and `test_unknown_provider_raises_value_error` already asserts that the error names the provider.
  The registry test's docstring already stated the outcome.
- [x] 5.7 Run `tests/unit/test_fs_ops.py`, `tests/unit/test_fs_port.py`, `tests/unit/test_execute.py`, `tests/unit/test_monty_provider.py`, `tests/unit/test_monty_mount.py`, `tests/unit/test_just_bash_builtins.py`; record the result.
  Result (2026-10-13): with `tests/unit/test_execution_registry.py` and `tests/unit/test_observability.py`, 517 passed; none skipped.

## 6. Observability

- [x] 6.1 Test: `tests/unit/test_observability.py::test_write_child_spans` and `tests/integration/test_observability_backends.py::test_write_child_spans_on_backend` — assert a child span whose name starts with `metadata.`, not `metadata.get_file`.
  Evidences `OTelSpansOnAllOperations` / `ChildSpans`, `ChildSpansSameOnEveryBackend`.
  Result: both tests also assert that the write makes no store call outside its span, since such a call creates no span to check; they fail when the write reads its file record before opening its span.
- [x] 6.2 Test: `tests/unit/test_observability.py::test_execute_long_listing_spans` — assert that every `metadata.*` span of the listing has a `vfs.*` parent that descends from `vfs.execute`, without requiring `vfs.list_children` or `vfs.stat_many`.
  Evidences `OTelSpansOnAllOperations` / `ExecuteLongListingSpans`.
- [x] 6.3 Test: the `ExecuteListingSpan` test in `tests/unit/test_observability.py` — assert that every `metadata.*` span of the listing is a child of a VFS operation span that descends from `vfs.execute`, without requiring a `vfs.list_children` span.
  Evidences `OTelSpansOnAllOperations` / `ExecuteListingSpan`.
  Result: 6.2 and 6.3 share one assertion: each store call of the run, except the run's own audit event, is held by a VFS operation span other than `vfs.execute` that descends from it; a store call nested in another store call counts under the outer call's operation.
  Both tests fail when `vfs.execute` makes a store call outside any inner operation.
- [x] 6.4 Run `tests/unit/test_observability.py`, `tests/integration/test_observability_backends.py`; record the result.
  Result (2026-10-13): 98 passed, none skipped.

## 7. Verification

- [x] 7.1 Run `uv run pytest -n auto`, `uv run pytest -m isolate`, and the integration suite against the compose stack; record the results.
  Result (2026-10-13): `uv run pytest -n auto` with PostgreSQL and MongoDB running: 1978 passed, 5 skipped (three missing-extra error tests skip because `asyncpg`, `motor`, and `aiobotocore` are installed; two `pip-audit` tests skip because `uv audit` runs instead); `-m isolate` selects no tests.
- [x] 7.2 Run `prek run --all-files` and `uv run ruff check --no-fix`.
  Result (2026-10-13): `ruff check --no-fix` passes; every hook passes on the files this change touched and changes nothing.
- [x] 7.3 Grep this change's deltas for the patterns in `AGENTS.md` "Outcomes, not call paths" (a private symbol, "via `…`", "through `…`", "is invoked", a module path) and confirm each remaining hit is public API, a protocol member, or an observable name.
  Result (2026-10-13): four hits, each allowed: result fields a caller reads (`next_cursor`, `truncated_by`, `output_truncated`), the public `Session` with its outcome stated, the provider a requirement defines named in a scenario, and the protocol member `FsPort.move(replace=True)` named as a capability.
- [x] 7.4 Run `sdd-verify` for this change.
  Result (2026-10-14): three passes in a separate verifier session; the last found no code or test findings and one missing approval record, now added.
  Ready for `sdd-sync`.
- [x] 7.5 Code review by a second harness (Codex) of the change's commits and the observability group; fix its findings.
  Result (2026-10-13): three findings, all fixed.
  The trace tests inspected only the spans that exist, so a store call that lost its span passed them; they now record the store calls and require one span per traced call made inside an operation (`assert_store_calls_traced`), and fail when the span of `get_file`, `check_permission`, or `list_dir` is dropped.
  The session permission test could not tell a file from its directory; a file rule that differs from its directory's now fails a check made on the directory.
  The event-loop test required exactly one search call; it now requires at least one, with ticks during each.
- [x] 7.6 Fix the first verification's findings that the user placed in this change (design `CompareAndSwapForExpectedVersionCalls`, `PermissionCheckSeparatesTrashRefusals`, `VerifierFindingsInThisChange`).
  Result (2026-10-13): storage `MetadataCASSemantics` limited to calls that supply an expected version; the CAS and `PermissionCheck` edits recorded as decided with the user.
  `PrefixQueryLiteralMatching` gains a Hypothesis property on SQLite, PostgreSQL, and MongoDB (`tests/prefix_literal_contract.py`): listing, child listing, FIND scope, the reindex listing, and a subtree move return exactly the paths that start with the prefix as a string; it fails when any backend's escaping is removed.
  `ChildSpansSameOnEveryBackend` compares backends with the same capabilities, and a backend without one adds no store call; the listing scenarios say "made inside"; the timeout sentence says the `timeout` argument wins over the run's resource limits.
  `DotDotResolved`, `AbsolutePathPassthrough`, and `CdPermissionDenied` gain real-VFS session tests; the no-capability dispatch class carries its scenario's name.
  `uv run pytest -n auto` with PostgreSQL and MongoDB running: 1988 passed, 5 skipped.
- [x] 7.7 Fix the re-verification's warnings that the user placed in this change (decided with the user on 2026-10-14).
  Result (2026-10-14): observability `ChildSpans` and session `CdTraced` say a store call span is a child of the operation span or of the store call span that made it; the write test asserts that. access-control `PermissionCheck` gains the scenario `TrashDirectoryCheckFollowsReadableEntry` for its trash-directory sentence.
  New tests: a session that ran any proxied file operation as a more privileged principal fails `test_session_acts_as_its_principal`; `VfsImportsWithoutAnyProvider` runs in a fresh interpreter with both drivers blocked before `vfs` is imported, and fails when `vfs` imports a driver eagerly; the MongoDB rename-onto-owned-path test asserts both files are unchanged; the MongoDB trash prefix's `.` matches literally; `HashRegisteredBeforeBytesStored` fails when the write stores bytes before registering the hash; `ReferencedHashIsNotReclaimable` covers a reference in a second namespace.

## 8. Follow-ups placed in this change

Decided with the user on 2026-10-14 (design `RelationalTransactionsStateWhatHolds`, `FollowUpEvidenceInThisChange`).

- [x] 8.1 Restate the storage contract-floor note on relational transactions as what holds on SQLite and Postgres.
- [x] 8.2 Replace the mock-argument checks in `tests/unit/test_session.py` with outcome tests on a real VFS.
  Result: `test_cd_stores_a_cwd_the_principal_may_read` fails when `cd` checks a spelling of a `//` path that the principal may read and stores one it may not.
- [x] 8.3 Replace the store span names in the `RequirePermissionSpan` and one-root write tests with outcome checks.
- [x] 8.4 Share one heartbeat probe among the three event-loop tests (`tests/event_loop_probes.py`); make the mount test count ticks during each native read and the compute test count ticks during the run.
  Result: all three fail when the provider runs the sandbox on the host loop's thread; the old mount and compute assertions passed against it.
- [x] 8.5 Test `BudgetExceededOnOverflow` for every shell verb.
  Result: `test_verb_over_budget_performs_no_vfs_operation` replaces `test_budget_exceeded_before_the_file_is_read` and `test_each_shell_verb_charges_one_operation`; it fails for `cd` and `write` when they charge the budget after they act.
- [x] 8.6 Test that a sandbox rename onto a free path and `mv -f` keep the moved file's identity and versions.
  Result: fails when the FS-port move copies the content and deletes the source.
- [x] 8.7 Name the find-by-name tests after the baseline scenario `FindByNamePattern`.
- [x] 8.8 Run `uv run pytest -n auto` with PostgreSQL and MongoDB running, and the hooks on the changed files; record the results.
  Result (2026-10-14): 2004 passed, 5 skipped (the same three missing-extra and two `pip-audit` skips as 7.1); every hook passes on the changed files.
- [x] 8.9 Run `sdd-verify` for this change again.
  Result (2026-10-14): passed in the separate verifier session; ready for `sdd-sync`.

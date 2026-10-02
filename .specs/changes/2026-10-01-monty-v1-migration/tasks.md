# Tasks: Migrate the Monty execution provider to pydantic-monty 1.0

Apply after `2026-09-19-unified-paging` is synced and archived.
Groups are in build-dependency order: file-operations, the provider lifecycle, the FS-port `rename`, the just-bash `mv` on that `rename`, then the pydantic-monty 1.0 dependency move with the provider rewrite, the mount, and the demo, which must land together.
Follow TDD inside each group: write the named test, see it fail, then make the implementation task pass it.
Unit tests live in `tests/unit/`; Postgres and Mongo legs live in `tests/integration/` and run via `podman compose`.

## 1. File operations: refusal names no hidden path

- [ ] Test `tests/unit/test_move.py::test_subtree_move_refusal_names_no_hidden_path` — evidence for `SubtreeMoveRefusalNamesNoHiddenPath` (mover has write but not read on the destination prefix; the message contains no path below `/archive/notes/`).
- [ ] Make a refused directory-style move raise `DestinationExistsError` naming only the two prefixes; single-file refusals keep naming the destination path.
- [ ] Run the existing subtree-move refusal tests on the Postgres and Mongo legs (`tests/integration/test_boundary_hardening.py`, `test_mongo_metadata.py`, `test_postgres_metadata.py`) and update any that match the old message text, recording why in the diff.

## 2. Provider lifecycle

- [ ] Test `tests/unit/test_execution_protocol.py::test_close_without_resources_is_noop` — evidence for `CloseWithoutResourcesIsNoOp`.
- [ ] Add async `close()` to the `ExecutionProvider` protocol; just-bash and Monty (on 0.0.18 for now) implement it as a no-op.
- [ ] Test `tests/unit/test_execute.py::test_provider_reused_across_execute_calls` (sequential and concurrent first calls) — evidence for `ProviderReusedAcrossExecuteCalls`.
- [ ] Test `tests/unit/test_execute.py::test_vfs_close_closes_resolved_providers` — evidence for `VfsCloseClosesResolvedProviders`.
- [ ] Test `tests/unit/test_execute.py::test_no_provider_without_execute` — evidence for `NoProviderWithoutExecute`.
- [ ] Make `resolve_execution_provider` construct the provider with `config`; keep a lock-guarded per-VFS provider dictionary in `vfs.execute`; close every stored provider in `VFS.close()` before the stores.
- [ ] Update the registry tests and the `patch.object(registry, "resolve_execution_provider", ...)` call sites that assume one resolution per call.

## 3. FS-port `rename`

- [ ] Test `tests/unit/test_fs_port.py::test_rename_onto_live_file_overwrites_in_place` — evidence for `FsPortRenameOntoLiveFileOverwritesInPlace` (destination identity kept, new version, source gone, nothing under `/.trash/`, rollback restores the prior content).
- [ ] Test `tests/unit/test_fs_port.py::test_rename_onto_same_path_changes_nothing` — evidence for `FsPortRenameOntoSamePathChangesNothing`.
- [ ] Test `tests/unit/test_fs_port.py::test_rename_onto_free_path_moves` — evidence for `FsPortRenameOntoFreePathMoves`.
- [ ] Test `tests/unit/test_fs_port.py::test_rename_falls_back_to_overwrite_when_destination_taken_concurrently` — write-site: the `DestinationExistsError` fallback from move to copy and delete.
- [ ] Test `tests/unit/test_fs_port.py::test_rename_failure_after_copy_keeps_source` — write-site: a delete failure after the copy leaves the source and the new destination version.
- [ ] Test `tests/unit/test_fs_port.py::test_rename_rejects_directory_source_and_charges_one_operation`.
- [ ] Implement `FsPort.rename` per design `RenameOverwritesInPlace` and add it to the `FsPort` protocol.

## 4. just-bash `mv`

- [ ] Test `tests/unit/test_just_bash_provider.py::test_mv_overwrites_file_in_place` (`mv` and `mv -f`) — evidence for `BashMvOverwritesFileInPlace`.
- [ ] Test `tests/unit/test_just_bash_provider.py::test_mv_no_clobber_keeps_destination` — evidence for `BashMvNoClobberKeepsDestination`.
- [ ] Test `tests/unit/test_just_bash_provider.py::test_mv_directory_refuses_occupied_destination` — evidence for `BashMvDirectoryRefusesOccupiedDestination`.
- [ ] Test `tests/unit/test_just_bash_provider.py::test_mv_force_merges_directory` — evidence for `BashMvForceMergesDirectory`.
- [ ] Test `tests/unit/test_just_bash_provider.py::test_mv_rejects_unsupported_option` — `mv -i` exits 2 under the options table.
- [ ] Implement `mv` per design `JustBashMv`; delete `test_mv_refuses_occupied` and `test_mv_force_replaces`, whose scenarios this change removes.

## 5. pydantic-monty 1.0: dependencies, provider, mount, demo

These tasks land as one commit: moving the lock to pydantic-monty 1.0 breaks the 0.0.18 provider and the demo's harness until all of them are done.

- [ ] Set the `monty` extra to `pydantic-monty>=1,<2` and the `codemode` extra to `pydantic-ai-harness[code-mode]>=0.52,<0.53`; run `uv lock` and `uv sync --all-extras`; confirm the `monty` worker binary is installed.
- [ ] Add `VFSConfig.monty_min_workers` (1), `monty_max_workers` (`None`), and `monty_max_runs_per_worker` (`None`); test `tests/unit/test_config.py::test_monty_pool_defaults`.
- [ ] Test `tests/unit/test_monty_provider.py::test_runs_do_not_share_state` — evidence for `RunsDoNotShareState`.
- [ ] Test `tests/unit/test_monty_provider.py::test_worker_crash_leaves_host_running` — evidence for `WorkerCrashLeavesHostRunning`.
- [ ] Test `tests/unit/test_monty_provider.py::test_operation_budget_is_the_only_io_cap` — evidence for `OperationBudgetIsTheOnlyIoCap`; pins the `max_suspensions` factor.
- [ ] Test `tests/unit/test_monty_provider.py::test_busy_pool_queues_runs` — evidence for `BusyPoolQueuesRuns`.
- [ ] Test `tests/unit/test_execute.py::test_monty_timeout_discards_worker_and_next_run_succeeds` — write-site: `vfs.execute`'s `wait_for` cancelling `feed_run`.
- [ ] Rewrite `MontyExecutionProvider` on `AsyncMonty` per design `MontyPoolMapping` and `LimitMapping`, including `close()`.
- [ ] Keep the existing provider scenarios passing on 1.0: `SimpleExpressionReturnsOutput`, `NativeFilesystemAccessFromSandbox`, `GrepBridgesAsyncSearch`, `MontyInternalTimeoutProducesProviderError`, `EventLoopHeartbeatDuringExecution`.
- [ ] Test `tests/unit/test_monty_mount.py::test_native_rename_onto_live_file_overwrites_in_place` (parametrized over `os.replace`, `os.rename`, `Path.rename`) — evidence for `NativeRenameOntoLiveFileOverwritesInPlace`.
- [ ] Test `tests/unit/test_monty_mount.py::test_native_rename_onto_free_path_moves` — evidence for `NativeRenameOntoFreePathMoves`.
- [ ] Test `tests/unit/test_monty_mount.py::test_native_listdir_shows_subdirectories` — evidence for `NativeListdirShowsSubdirectories`.
- [ ] Point `MontyVfsOS.path_rename` at `FsPort.rename`; delete `test_native_rename_refuses_occupied_and_translates` and `test_native_replace_is_not_available_in_sandbox`, whose scenarios this change removes.
- [ ] Keep the existing mount scenarios passing on 1.0, including `HostEventLoopNotBlockedDuringNativeFsCalls` and `NativeMountDenialTranslatesToPermissionDenied`.
- [ ] Move the demo to pydantic-ai 2.52 and harness 0.52; fix the demo backend for any API changes; run `uv run pytest demo/tests` and the `run_code` end-to-end test.
- [ ] Run the demo by hand: one `run_code` turn that reads and writes a file, and one `run_python` turn that uses `os.replace`; record the result in the commit body.

## 6. Documentation and verification

- [ ] Update `README.md`: Monty runs in worker processes, the three pool settings, and the sandbox rename behavior.
- [ ] Update `.specs/changes/2026-07-18-posix-filesystem-semantics/proposal.md`: the `move`/`rename` row describes overwrite-in-place for files and refusing directory moves, and points here.
- [ ] Run the full suite (`uv run pytest -n auto`), the Postgres and Mongo legs, and `prek`; compare suite time with the baseline before group 5.

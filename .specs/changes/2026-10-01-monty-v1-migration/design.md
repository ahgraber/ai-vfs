# Design: Migrate the Monty execution provider to pydantic-monty 1.0

## Context

- pydantic-monty 1.0 runs code only in a pool of `monty` worker subprocesses (`AsyncMonty`).
  Pool settings are fixed when the pool is entered; per-run limits go to `pool.checkout(limits=...)`; code, host functions (`external_lookup`), and the filesystem handler (`os=`) go to `session.feed_run(...)`.
  Source citations: `._scratch/monty-v1-config-research.md` (2026-10-01, from the 1.0.0 client wheel and sdist).
- Host callbacks (`external_lookup`, `os=`) run in the host process, so the provider's first-error sentinel keeps VFS error identity across the worker boundary, as it does on 0.0.18.
- `vfs.execute` resolves a provider on every call (`registry.resolve_execution_provider(name, config)` returns `cls()`), wraps `provider.execute` in `asyncio.wait_for(timeout=effective_timeout)`, and `VFS.close()` closes only the stores.
- `pydantic-ai-harness` 0.52.0 is the first release whose `codemode` extra requires pydantic-monty 1.0, and it pins `pydantic-ai-slim==2.52.0`.
  The demo resolves pydantic-ai 2.10.0 today.
  The library does not import pydantic-ai.
- `2026-09-19-unified-paging` modifies `ExecutionProtocol`, `FsPortContract`, `MontyNativeFilesystemMount`, and `JustBashProvider`; this change's deltas are written against those versions and apply after that change is archived.

## Decisions

### ProviderLifetimePerVfs

`VFS` keeps a dictionary of resolved providers keyed by provider name, guarded by an `asyncio.Lock` so concurrent first calls resolve once.
`execute` takes the provider from the dictionary or resolves and stores it.
`VFS.close()` awaits `close()` on each stored provider before it closes the stores, then clears the dictionary.
`resolve_execution_provider(name, config)` constructs the provider with `config`; providers that need no configuration ignore it.

- **Rationale:** the user chose one pool per VFS (proposal, Resolved Question 1).
  Lazy resolution keeps a VFS that never runs code free of worker processes.
- **Alternative rejected:** resolve at `VFS.initialize()`; it starts workers for every VFS, including the many that never execute code.

### MontyPoolMapping

`MontyExecutionProvider(config)` builds `AsyncMonty(min_processes=config.monty_min_workers, max_processes=config.monty_max_workers, max_checkouts_per_worker=config.monty_max_runs_per_worker)` and enters it on the first `execute`.
Each `execute` takes one checkout (a fresh interpreter), runs one `feed_run(code, external_lookup=..., os=MontyVfsOS(...))`, and finishes the checkout.
`close()` exits the pool, which stops its workers.
New `VFSConfig` fields: `monty_min_workers: int = 1`, `monty_max_workers: int | None = None` (pool default: CPU count), `monty_max_runs_per_worker: int | None = None` (never recycle).

- **Rationale:** one checkout per run gives the fresh-state guarantee; the pool's own queue gives the busy-pool wait, and the wait happens inside `vfs.execute`'s `wait_for`, so it counts toward `timeout_seconds`.
- **Alternative rejected:** a long-lived session reused across runs; state leaks between runs, and a timed-out session must be discarded anyway.

### LimitMapping

- `timeout_seconds` → `max_feed_duration_secs` (execution time inside the sandbox, excluding host waits). `vfs.execute`'s `wait_for` stays the wall-clock bound; cancelling `feed_run` discards that worker (`pool.rs:1645-1649`), and the pool replaces it.
- `max_memory_bytes` → `max_memory`.
- `max_operations` → `max_suspensions = 2 * max_operations + 100`.

`max_suspensions` counts every host round trip: injected-verb calls, filesystem callbacks, name lookups, and sleeps.
It cannot be disabled (default 1000).
A run that performs `max_operations` file operations makes at most about two round trips per operation (a name lookup and a call), plus a small fixed overhead, so the VFS operation counter, not the sandbox, ends an I/O-heavy run.
The `OperationBudgetIsTheOnlyIoCap` test pins the factor; raise it if the test shows a run stopped by the sandbox first.

- **Alternative rejected:** a fixed large `max_suspensions`; it lets a run that makes many lookups but no file operations spin far past any budget the caller set.

### RenameOverwritesInPlace

`FsPort.rename(src, dst)`:

1. Reject a directory-style `src` with `ValueError`; return without effect when `src == dst`.
2. Charge one operation.
3. If no live file owns `dst`, call `session.move(src, dst)`.
4. If a live file owns `dst`, call `session.copy(src, dst)` (a new version of the destination file, with search-artifact propagation and the collision retry from `2026-10-01-concurrent-publish-retry`), then `session.delete(src)`.
5. If step 3 raises `DestinationExistsError` because a file took `dst` concurrently, continue with step 4.

Copy before delete means a failure between the two leaves both files, never neither.
The operations are audited as one copy and one delete.
Monty's `MontyVfsOS.path_rename` and just-bash `mv` for a file source call `rename`.

- **Rationale:** reuses the publish path that already handles fences, collisions, and search artifacts; the destination keeps its identity, so path history and `rollback` reach the overwritten content (proposal, Resolved Question 2).
- **Alternative rejected:** a new store-level primitive; it duplicates `copy`'s publish logic in every backend for one sandbox verb.

### DirectoryMoveRefusalMessage

A directory-style move refused for an occupied destination raises `DestinationExistsError` with a message that names the two prefixes the caller gave and no path below them.
A single-file refusal keeps naming the destination path, which the caller supplied.

### JustBashMv

`mv` parses `-f`, `-n`, and combined short flags; any other option exits 2 under the existing unsupported-option rule.
A file source with `-n` and a live destination writes `mv: not replacing '<DST>'` and exits 1; otherwise a file source calls `FsPort.rename`.
A directory-style source calls `FsPort.move(replace=("-f" given))`.

- **Rationale for exit 1 on `-n`:** POSIX does not define `-n`; a non-zero status tells an agent that nothing moved.

### SandboxClockAndEntropy

Keep pydantic-monty's default `os_policy`: sandboxed code reads the worker's real clock and OS entropy, and `time.sleep` sleeps (capped per call by Monty).

- **Rationale:** agent code expects real time and randomness; a run's wall-clock bound still comes from `vfs.execute`.
- **Revisit if:** a deployment needs reproducible sandbox runs; a fixed policy is then a provider constant, not configuration.

### Packaging

- `monty` extra: `pydantic-monty>=1,<2` (the metapackage installs the client and the worker binary).
- `codemode` extra: `pydantic-ai-harness[code-mode]>=0.52,<0.53`.
- Demo: pydantic-ai 2.10 → 2.52, forced by the harness pin.
  The library does not import pydantic-ai.

## Architecture

```text
vfs.execute(code, provider_name="monty")
  │  resolve once per VFS (lock) ──► MontyExecutionProvider(config)
  │                                      │ first execute: enter AsyncMonty pool
  ▼                                      ▼
asyncio.wait_for(provider.execute(...), timeout)      ┌──────────────────────┐
  │                                                   │ monty worker process │
  ├─ pool.checkout(limits) ──────────────────────────►│  fresh interpreter   │
  ├─ session.feed_run(code,                           │                      │
  │      external_lookup=injected verbs ◄── calls ────┤  grep(...), cat(...) │
  │      os=MontyVfsOS(FsPort) ◄──────── callbacks ───┤  open(), os.replace  │
  │  )                                                └──────────────────────┘
  └─ finish checkout

FsPort.rename(src, dst)
  ├─ dst free  ─► session.move(src, dst)            (identity follows src)
  └─ dst live  ─► session.copy(src, dst) ; session.delete(src)   (dst keeps identity)

VFS.close() ─► provider.close() for each resolved provider ─► stores.close()
```

## Risks

- **Pool across event loops.**
  pytest-asyncio gives each test its own event loop; the pool runs on Monty's tokio runtime, so it should not bind to one loop (inferred).
  Mitigation: every test VFS is closed by its fixture; an integration test runs two VFS instances in sequence.
- **Worker processes in the test suite.**
  `min_workers=1` starts one worker per VFS that runs Monty code; with `-n auto` many workers can run at once.
  Mitigation: tests that run Monty use small pools and close their VFS; measure suite time before and after.
- **Filesystem callback threading.**
  The `MontyVfsOS` thread bridge is inferred to work under 1.0's tokio threads.
  Mitigation: the existing `HostEventLoopNotBlockedDuringNativeFsCalls` and heartbeat scenarios run against 1.0.
- **`max_suspensions` factor.**
  The two-per-operation estimate is inferred.
  Mitigation: `OperationBudgetIsTheOnlyIoCap` tests it at a budget above Monty's default.
- **pydantic-ai 2.10 → 2.52 in the demo.**
  The Vercel adapter and `CodeMode` APIs may have changed across 42 minor releases.
  Mitigation: the demo test suite and a manual demo run gate the change.
- **Worker binary availability.**
  A client-only install lacks the `monty` binary.
  Mitigation: the `monty` extra depends on the `pydantic-monty` metapackage, which installs the runtime wheel.

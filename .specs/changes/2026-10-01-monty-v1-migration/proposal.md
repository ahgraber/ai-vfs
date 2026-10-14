# Proposal: Migrate the Monty execution provider to pydantic-monty 1.0

> Depends on `2026-09-19-unified-paging`, which also modifies `MontyNativeFilesystemMount`. Apply this change after unified-paging is synced and archived.

## Intent

`MontyExecutionProvider` is built on pydantic-monty 0.0.18, which runs sandboxed code inside the host process. pydantic-monty 1.0 removes in-process execution: code runs only in a pool of `monty` worker subprocesses, so a crash or memory blowup in agent code cannot take down the host.
The 1.0 API replaces every call the provider makes today (`Monty(code).run_async`, `external_functions`, the limit keys).

The migration also changes four behaviors that callers can observe:

- **Worker pool lifetime.**
  Pool settings (warm workers, concurrency cap, worker recycling, checkout and request timeouts) are fixed when the pool starts.
  Today `vfs.execute` builds a new provider for every call, and the provider has no shutdown hook, so nothing can own a long-lived pool.
- **A new host-call ceiling.**
  pydantic-monty 1.0 stops a run after `max_suspensions` host calls (default 1000, cannot be disabled).
  Every VFS file operation from sandboxed code is a host call, so I/O-heavy runs would fail at a ceiling unrelated to the VFS operation budget.
- **Rename verbs.**
  1.0 adds `os.rename` and `os.replace`, and both reach the same `Path.rename` hook.
  The execution spec says a sandboxed rename never displaces an occupant, on the premise that the sandbox has no replacing form.
  That premise no longer holds, and POSIX `rename` replaces an existing file.
- **Time limit.**
  `max_duration_secs` becomes `max_feed_duration_secs`, which excludes time spent waiting on the host.
  A run blocked in slow VFS I/O no longer counts against it.

The demo's code mode (`run_code`, from `pydantic-ai-harness` 0.7.0) drives pydantic-monty through the 0.x API.
One environment holds one pydantic-monty version, so the demo must move to a harness release that requires pydantic-monty 1.0 in the same change.

## User Stories

### Story: crash-isolated-sandbox

As an operator embedding agents into a product, I want agent code to run in isolated worker processes that the VFS starts and stops, so that a crash or memory exhaustion in agent code cannot take down my service.

Ladders to `NORTH-STAR.md` principle 2 (trust: changes are contained) and principle 3 (code-mode interaction).

### Story: one-io-budget

As a builder setting sandbox limits, I want the operation budget I set in `ResourceLimits` to be the only cap on a run's file operations, so that an I/O-heavy agent run fails only when it exceeds the budget I chose.

Ladders to `NORTH-STAR.md` principle 2 (trust: contained, predictable limits).

### Story: posix-rename-in-sandbox

As an agent writing Python in the sandbox, I want `os.rename` and `os.replace` to behave as they do on a POSIX system, so that the common write-to-temp-then-replace pattern works without special cases.

Ladders to `NORTH-STAR.md` principle 3 (filesystem interface: familiar verbs).

### Story: hidden-names-stay-hidden

As an operator sharing a namespace among principals with different views, I want a refused move to name no file below the paths the mover gave, so that moving files cannot be used to learn the names of files a principal cannot read.

Ladders to `NORTH-STAR.md` principle 2 (trust: contained, with invisible pruning).

### Story: demo-code-mode-on-v1

As a developer evaluating ai-vfs through the demo, I want the demo's code mode to run on the same Monty version as the library, so that the demo shows the sandbox I would deploy.

Ladders to `NORTH-STAR.md` principle 3 (code-mode interaction).

## Scope

In scope, in build order:

- **file-operations** — `MoveFile`: a refused directory-style move names no path below the two prefixes.
- **execution** — `ExecutionProtocol` and `ExecutionProviderRegistry`: one provider instance per VFS that owns a worker pool and closes with the VFS; `FsPortContract`: a `rename` that overwrites a live destination file in place; `MontyProviderIntegration`: the 1.0 worker pool (with its `VFSConfig` settings), fresh state per run, crash isolation, and the operation budget as the only I/O cap; `MontyNativeFilesystemMount`: the 1.0 rename verbs and `os.listdir`; `JustBashProvider`: `mv` overwrites a file in place, `-n` keeps the destination, and a directory move refuses collisions unless `-f`.
- **demo** — `pydantic-ai-harness` upgrade so `run_code` uses pydantic-monty 1.0; the demo's `run_python` path follows the library provider.

Out of scope:

- The AG-UI and CopilotKit demo work (separate change).
- Remote Monty workers (`AsyncMontyWebsocket`).
- Telemetry from Monty workers (`instrument_telemetry`).
- just-bash provider changes.

## Approach

Rewrite `MontyExecutionProvider.execute` on `AsyncMonty` → `pool.checkout(limits=...)` → `session.feed_run(code, external_lookup=..., os=...)`, one checkout per `execute` so each run starts with a fresh interpreter.
Keep the `MontyVfsOS` thread bridge; 1.0 still dispatches synchronous `os=` callbacks off the asyncio loop.
Set `max_suspensions` from `max_operations` so the VFS operation budget, not the sandbox, ends an I/O-heavy run.
Keep the existing error-capture sentinel; 1.0 reduces host exceptions to their nearest built-in type, as 0.0.18 does.
Pin `pydantic-monty>=1,<2` in the `monty` extra and move the `codemode` extra to the matching `pydantic-ai-harness`.

Research with source citations: `._scratch/monty-v1-config-research.md` (2026-10-01).

## Resolved Questions

1. **Pool lifetime (2026-10-01): one pool per VFS.**
   The pool starts on the first `execute` that uses Monty and closes in `VFS.close()`.
   Pool settings live in `VFSConfig` and reach the provider through the registry's `config` argument.
   The provider protocol and registry gain a lifecycle: one provider instance per VFS and provider name, closed on shutdown.
   Rejected: one pool per `execute` call, which pays a process start on every run and leaves operators no concurrency cap or worker recycling.

2. **Sandbox rename onto an existing file (2026-10-01): overwrite in place.**
   In both sandboxes, a rename of a file onto an existing file (Monty `Path.rename`, `os.rename`, `os.replace`; just-bash `mv`) publishes the source's content as the destination's next version and then deletes the source.
   The destination keeps its identity and history, so `rollback` and the demo `undo` work after a write-to-temp-then-replace save, and nothing goes to `/.trash/`.
   Directory moves keep refusing an occupied destination by default; just-bash `mv -f` keeps the merging form that displaces occupants to `/.trash/`, and `mv -n` is accepted as the explicit refusing form.
   This reverses the `2026-09-19-scale-hardening` rule that every sandbox rename refuses an occupied destination; that rule rested on the sandbox having no replacing verb, which pydantic-monty 1.0 adds.
   Rejected: keep refusing (agents work around `os.replace` with extra calls); POSIX identity move (the file at the path becomes the source's identity, so path history and `undo` lose the prior versions, and every save adds a live file to `/.trash/`, which nothing empties).
   The library's `vfs.move(replace=True)` keeps its identity-move contract; the sandbox mapping is stated in the execution spec.

3. **Wall-clock bound and sandbox clock (2026-10-01): settled in `design.md`.**
   `vfs.execute`'s `wait_for` stays the wall-clock bound (`LimitMapping`), and the sandbox keeps pydantic-monty's default clock and entropy (`SandboxClockAndEntropy`).

## Open Questions

- **Containment of `DestinationExistsError`.**
  After this change only a directory `mv` raises `DestinationExistsError` (`DirectoryMoveRefusalMessage`); keep it in the set of errors a sandbox adapter contains per command, beside the path refusals, missing paths, and denials.
- **Provider lifetime in `execute`.**
  `execute` takes its provider from the per-VFS cache keyed by provider name (`ProviderLifetimePerVfs`) instead of resolving a new one per call; keep the permission check on `cwd` ahead of first use, so a denied caller starts no pool.
- **A sandbox rename is two operations.**
  `RenameOverwritesInPlace` performs a `copy` and a `delete` for one charged sandbox call; operation-journal records them as two entries, so say so in this change's design.
- **The default limits of a run** (assigned here by the user on 2026-10-14, from spec-outcomes-not-call-paths).
  `vfs.execute` without `resource_limits` runs with `VFSConfig.default_timeout_seconds` and `default_max_operations`, but no spec names these settings or says that they supply the run's limits.
  The `one-io-budget` story covers the budget a builder did not set, so state the two settings and the limits they supply with a scenario, as this change states its worker-pool settings in `MontyProviderIntegration`.

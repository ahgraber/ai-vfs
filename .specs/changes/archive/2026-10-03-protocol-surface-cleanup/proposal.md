# Proposal: Protocol surface cleanup

## Intent

The store and provider protocols declare more than the VFS uses, and in three places the VFS reaches around them.
Declarations from the original design survived two redesigns: search moved from choosing a provider by name to using the store's native index capability, and execution moved from a configured provider list to a provider named on each call.
A third-party storage backend author therefore implements methods nothing calls, misses one the VFS does call (`close`), and gets no retry on serialization failures; an operator can set two provider settings that do nothing.
This change makes each protocol declare exactly what its callers use, keeps capabilities that only some backends have optional, and makes every accepted setting mean something.

## User Stories

### Story: backend-works-on-first-run

As a builder writing a storage backend or an execution provider for ai-vfs, I want the store and provider protocols to declare exactly the methods the VFS calls, with backend-specific capabilities kept optional, so that a backend or provider that satisfies its protocol works end to end on its first run.

### Story: settings-mean-what-they-say

As an operator configuring ai-vfs, I want every setting the VFS accepts to change its behavior, and settings that no longer exist to fail at startup, so that I never deploy a configuration that silently does nothing.

### Story: examples-run-as-written

As a developer embedding ai-vfs, I want the specs and their examples to show the signatures the library accepts, so that an example I copy runs.

### Story: sandbox-calls-are-governed

As an operator who must account for what an agent did, I want every metadata read the sandbox makes to go through the VFS operation that serves it, so that each read is traced like any other operation and the operation journal can attribute it.

### Story: grants-mean-what-they-say

As an admin delegating access to an agent's files, I want a grant that could change no file's access refused with a message that says what to do instead, and every permission check to answer as the action would, so that I never believe I have shared or protected something I have not.
This ladders to north star principle 2: containment is only as good as the admin's picture of who can see what.

## Scope

In build-dependency order.

**In scope:**

- **storage** — `close()` declared on `MetadataStore` and `BlobStore`; `update_search_meta` removed from `MetadataStore`; `visible_occurrences` and `count_search_stragglers` moved from `MetadataStore` to the `NativeTextSearch` capability; `RetryableTransactionError`, which stores raise for serialization and deadlock failures; keyword-only arguments on store protocol methods where arguments are optional or order-sensitive; removed settings (`AIFS_SEARCH_PROVIDERS`, `AIFS_EXECUTION_PROVIDERS`) fail construction with a message that names them.
- **search** — the `SearchProvider` protocol removed and the default provider made internal to `vfs.search`; `VFSConfig.search_providers` removed; the native-search error names the missing capability, not backends.
- **file-operations** — `stat` returns the current size (`FileStat`); a batched `stat_many`; `lookup`, which reports what is at a path without raising for absence; move retries on `RetryableTransactionError`; the trash root exists for every principal, and the refusal of a write into the trash says how to edit a deleted file.
- **access-control** — a public permission check, `VFS.require_permission`; grants in the trash prefix refused; a trash entry's access follows its former path only.
- **session** — `Session.stat_many`, `Session.lookup`, and `Session.require_permission`; `cd` uses the public permission check; examples show the keyword-only signatures.
- **execution** — the sandbox reads sizes and versions, and asks what is at a path, only through `Session`; the FS-port's `mkdir` checks the write grant; `VFSConfig.execution_providers`, the `config` parameter of `resolve_execution_provider`, and `ExecutionProvider.reset()` removed; examples show the keyword-only signatures.
- **versioning** — `VFS.reindex` loses its `provider_name` argument; `list_reclaimable_versions` takes `namespace_id` as a keyword argument (`TierBasedRetention`).
- **observability** — spans follow the changed operations.

**Out of scope:**

- Streaming blob methods (`put_stream`, `get_stream`): a specified placeholder; unchanged.
- Module placement (`_gc_cursor`, `access.predicate`, the demo's private regex import).
- The operation-journal change's protocol additions; it rebases onto this change.
- Already done outside this change: `MetadataStore.delete_file` removed; `SearchMetaEntry.search_meta` removed; keyword-only arguments on `VFS` and `Session`.
  This change adds only the spec sentence for the keyword-only rule (file-operations `KeywordOnlyArguments`).

## Approach

- Each protocol member is kept only if a use case calls it or a spec names it as a deliberate seam; the audit at `._scratch/audit-2026-10-02/protocol-drift.md` maps use cases to members.
- Capabilities some backends lack stay behind optional, queryable capability objects, following `NativeTextSearch`.
- Stores translate driver errors into protocol errors, as they already do for version collisions; the VFS retries on the protocol error and never reads driver codes.
- Removed settings follow the operation-journal precedent for `AIFS_AUDIT_LOG_ENABLED`: construction fails with a message naming the setting.
- Apply and sync before the operation-journal change is implemented, so its six new `MetadataStore` methods join a clean protocol in one CHANGELOG section.

## Resolved Questions

- **Execution error table** (decided with the user on 2026-10-09).
  `RetryableTransactionError` gets its own row in `VfsExecuteErrorTranslation`, mapped to `"conflict"` like its parent `ConflictError`, so every VFS error class keeps a row.
  Its message says "Transaction failed; retry" instead of the version-conflict advice to re-read (decided with the user on 2026-10-12).
- **Retrying a failed transaction outside `move`** (decided with the user on 2026-10-09).
  `write`, `copy`, `rollback`, and `delete` do not retry `RetryableTransactionError`; it reaches the caller on the first failure.
  Only `move` retries it (`MoveRetriesRetryableTransactionError`); no story asks for more.
- **Grants on the trash** (decided with the user on 2026-10-10).
  A grant whose path prefix lies in the trash prefix is refused with `ValueError`, because a trash entry keeps the access of the path it held before displacement and a grant there changes nothing.
  The message tells the admin to restore the file by moving it out of the trash, then grant on the restored path; the grant is not translated to the former path, which would share a path, and any later file at it, rather than the deleted copy.
  Trash access is live: a later change to the rules on the former path applies to the entry in the trash; a snapshot taken at displacement is rejected, because revoking access must reach the trash.
  The trash root `/.trash/` exists for every principal.
  `require_permission` answers as the action would: `write`, `execute`, and `admin` on a trash path raise the actions' `ValueError`, and the refusal of a write into the trash says how to edit a deleted file.
  A trash entry's content never changes: `rollback` on a trash path is refused with the write-into-trash message, and the entry is rolled back after it is restored.
  `vfs.execute` with a `cwd` in the trash is refused with a message that says to change to a directory outside it; the trash root has no former path to hold an `execute` grant, and a `NotFoundError` right after a successful `cd` misleads.
  A rule already stored in the trash prefix has no effect on file access or on a directory move; one that holds `admin` still counts toward `has_any_admin` (decision `TrashGrantsRefused`).
- **`mkdir` on a path the principal may not write** (decided with the user on 2026-10-07, carried over from the unified-paging change).
  The FS-port's `mkdir` checks the write grant through `VFS.require_permission` and raises `PermissionDeniedError`, so `mkdir` in a denied directory fails only its command instead of succeeding silently (decision `FsPortMkdirChecksWrite`).
- **What the operation budget counts** (decided with the user on 2026-10-11).
  One unit per sandbox call (an injected verb or an FS-port method), charged when the call starts, whatever it does inside and however it ends; a refused `mkdir` and an operation with no VFS equivalent are charged like any other call (decision `SandboxCallsChargedOnEntry`).
  The operation metric counts VFS operations and the audit log counts state changes; each keeps its own unit.
- **Asking what is at a path** (decided with the user on 2026-10-11).
  `VFS.lookup` and `Session.lookup` return the path's `FileStat`, a `DirectoryEntry`, or `None`, without raising for absence; the sandbox's type probes and expected misses use it, so a probe miss is not a failed operation.
  A deleted file is nothing, so the sandbox's `exists` and `test -f` are false for it; without a trailing slash a file wins over a directory at the same path, and with one only a directory is reported.
  Preventing a path from being both a file and a directory stays with the POSIX filesystem semantics change, whose priority is raised (decision `PathLookup`).
- **Requirements state outcomes, not call paths** (decided with the user on 2026-10-11).
  The requirements this change modifies name an internal method only where it is public API, a protocol member, or an observable name; six sentences that named a call path are restated as outcomes, and (decided with the user on 2026-10-12) execution `LsLongIncludesSize` states the cost of `ls -l` sizes as at most one `vfs.stat_many` operation per page instead of naming the session call; the remaining findings go to the change `2026-10-11-spec-outcomes-not-call-paths` (decision `OutcomesNotCallPaths`).
- **The keyword-only rule for `VFS` and `Session`** (decided with the user on 2026-10-06).
  The rule shipped before this change without a spec sentence; this change states it in file-operations `KeywordOnlyArguments`, mirroring the store rule, so the specs show the signatures the library accepts (decision `KeywordOnlyVfsAndSessionArguments`).
  The user narrowed both rules to "every optional argument is keyword-only" on 2026-10-12: the wider wording contradicted itself for a source-and-destination pair.
  `list_reclaimable_versions` takes `namespace_id` keyword-only (versioning `TierBasedRetention`), as the store signature table approved with this proposal lists, and `set_index_profile` takes `serving` and `accepted` keyword-only, so a swap with `provider_key` raises instead of writing a wrong profile (decision `KeywordOnlyStoreSignatures`, decided with the user on 2026-10-12).
  Making required arguments keyword-only across the public API is left to a change of its own.
- **What the `execute` check covers** (decided with the user on 2026-10-12).
  `require_permission` with `operation="execute"` also checks `read` on the path, because a run reads its `cwd`; a principal with `execute` and no `read` fails the check as it fails the run (decision `PublicRequirePermissionWrapsPrivateCheck`).
- **A refused path in just-bash** (decided with the user on 2026-10-12).
  A write into the trash or a directory moved into itself fails only the command that made it, with the VFS's message on stderr, as a missing or denied path does; every other `ValueError` ends the run (decision `RefusedPathFailsOnlyItsCommand`).
- **The permission check on `Session`** (decided with the user on 2026-10-11).
  `Session.require_permission(path, *, operation)` resolves `path` through `cwd` and calls `VFS.require_permission`; the FS-port's `mkdir` checks through it instead of reading `Session` internals.
  The name stays `require_permission`: it returns or raises the action's own error, and the package's `has_*` and `is_*` names return a bool (decision `SessionRequirePermission`).
- **The brute-force read budget** (decided with the user on 2026-10-11).
  A constant of 10 content reads per REGEX page on a store without `NativeTextSearch`, named `max_content_reads` in the specs; `SearchLimits` is removed, and no setting changes the budget (decision `BuiltinSearchBecomesPrivate`).
- **Search provider seam.**
  Removed.
  A native index answers candidate queries over a whole scope without a file list, so it cannot satisfy `SearchProvider`, which filters a batch of files the caller lists; the default provider becomes internal to the search package.
  `SearchProvider.index()`, the provider-indexing path in `write` and `reindex`, `VFSConfig.search_providers`, and the `provider_name` argument of `VFS.reindex` go with it.
- **Execution provider list.**
  `VFSConfig.execution_providers` is removed, and `resolve_execution_provider` loses its unused `config` parameter.
  The `ExecutionProvider` protocol stays, because Monty and just-bash implement it and `VFS.execute` resolves the provider named on each call.
- **`ExecutionProvider.reset()`.**
  Removed: no caller uses it, and the protocol already says a provider keeps no state between executions.
- **Size query shape.**
  `VFS.stat` and `Session.stat` return the file record plus the current version's `size`, as a subtype of the file record, so existing callers keep working; listings carry no sizes.
  A batched stat on `VFS` and `Session` gives `ls -l` its sizes through a permission-checked, traced operation, and the sandbox reads sizes and versions only through `Session`.

# Design: Protocol surface cleanup

## Context

- The audit at `._scratch/audit-2026-10-02/protocol-drift.md` maps each use case to the protocol members it calls.
  It found members that nothing calls (`MetadataStore.update_search_meta`, `SearchProvider.capabilities`, `ExecutionProvider.reset`), members that only native text search can call (`visible_occurrences`, `count_search_stragglers`), a member the VFS calls but no protocol declares (`close`), backend knowledge in the VFS (`_is_retryable_move_transaction_error` reads Postgres SQLSTATE codes), and reach-ins from the execution layer to the metadata store (`fs_ops._oversized`, `fs_ops._op_ls`, `SessionFsPort._stat`).
- `MetadataStore` has no `delete_file`, and `SearchMetaEntry` has no `search_meta` field.
  The optional and order-sensitive arguments of `VFS` and `Session` are keyword-only.
  This change applies the same rule to the store protocols and records the `VFS`/`Session` signatures in the specs.
- `Session.cd` calls the private `VFS._require_perm`.
  The trash-directory rule for `cd` (a trash directory with a readable entry is a valid `cwd`; otherwise `NotFoundError`) is implemented in `VFS._require_perm` and tested in `tests/unit/test_trash.py`.
- `VFSConfig` is a pydantic-settings `BaseSettings` with `env_prefix="AIFS_"` and `extra="forbid"`.
  An unknown constructor argument already fails with a generic "Extra inputs are not permitted" error.
  An unknown `AIFS_*` environment variable is ignored silently.
- `instrument_calls(obj, prefix, protocol)` wraps every coroutine method that `protocol` declares.
  A wrapped call opens a child span only while a `vfs.*` operation span that allows child spans is open.
- The operation-journal change (`.worktrees/operation-journal`, `2026-10-02-operation-journal`) modifies `MetadataStoreProtocol`, `PydanticSettingsConfig`, and `SessionProxiesVFS`.
  It rebases onto this change.
- The observability-coverage change (`2026-10-02-observability-coverage`) is implemented but not yet synced.
  The `OTelSpansOnAllOperations` delta in this change is written against its post-sync text.
- The package is at `0.1.0` and unreleased.
  It has no external users, so this change removes members without a deprecation period.

## Decisions

Decisions are in build-dependency order: storage, search, file-operations, access-control, session, execution, versioning, observability, then cross-cutting.

### Decision: StoreCloseOnProtocol

**Chosen:** `MetadataStore` and `BlobStore` each declare `async def close(self) -> None`.
`LocalFSBlobStore` gains a `close()` that does nothing.
`CachedBlobStore.close` becomes `async`: it closes the wrapped store first and then the disk cache, the order `VFS.close` uses today.
`VFS.close` becomes `await self._meta.close()` then `await self._blob.close()`.
It drops the `isinstance(self._blob, CachedBlobStore)` check, the `._inner` reach-in, and the `getattr`/`inspect.isawaitable` probe; the `inspect` and `CachedBlobStore` imports go if nothing else in `vfs.py` uses them (`_maybe_wrap_cache` still constructs `CachedBlobStore`, so that import stays).
`instrument_calls` wraps `close` on both stores because it is now a declared coroutine method.
`VFS.close` opens no operation span, so the wrapped `close` creates no span.

**Rationale:** The VFS calls `close` on every store; a protocol that omits it lets a conforming third-party store fail at `VFS.close()` with `AttributeError`.
Closing the wrapped store inside the cache layer keeps the knowledge of what the cache wraps inside the cache layer.

**Alternatives considered:**

- Keep the duck-typed probe and document it: the protocol would still not describe what the VFS calls, which is the defect.
- Make `close` an optional capability: every shipped store already has resources or a trivial no-op, so the floor holds for all of them.

### Decision: RemoveUpdateSearchMetaWithTestHelper

**Chosen:** Remove `update_search_meta` from the protocol, `BaseSqlMetadataStore`, and `MongoMetadataStore`.
Delete its direct test (`tests/unit/test_sqlite_metadata.py::test_update_search_meta`).
The eight test sites that use it to make stragglers or malformed manifests call a test-only helper, `set_search_meta(store, version_id, search_meta)`, in `tests/store_probes.py`.
The helper writes the `versions.search_meta` column through the store's SQLAlchemy connection; MongoDB has no native text search, so no MongoDB test makes a straggler.
The shared check `native_candidate_contract.check_straggler_between_pages_fails_loud` imports the helper from `tests/store_probes.py`.

**Rationale:** No VFS operation replaces a whole manifest; `update_search_artifact` is the only production write and it merges per provider key.
`update_search_artifact` cannot write an empty or malformed manifest, which the straggler tests need, so the tests need their own writer.
The contract module is shared by SQLite and Postgres modules, so the writer lives in the shared probe module rather than in a backend module.

**Alternatives considered:**

- Keep `update_search_meta` as a test seam on the protocol: every third-party store would implement a method only tests call.
- Make each test write the column inline: eight copies of backend-specific SQL; the helper keeps one.

### Decision: NativeOnlyQueriesMoveToCapability

**Chosen:** Move `visible_occurrences` and `count_search_stragglers` from `MetadataStore` to `NativeTextSearch`.
On the capability, `count_search_stragglers` drops its `provider_key` argument, because the capability carries `provider_key`; its signature is `count_search_stragglers(namespace_id, scope, *, read_rules, accepted_params_hashes, parent_path=None)`.
`visible_occurrences(namespace_id, scope, content_hashes, *, parent_path=None, read_rules=None, after=None, limit)` keeps its signature.
The SQL implementations move from `BaseSqlMetadataStore` to `BaseSqlNativeTextSearch` and use the store through `self._store`.
MongoDB's implementations (about 150 lines in `mongo_metadata.py`) are deleted.
`store_collection_contract.check_visible_occurrences_paged` and `check_count_stragglers_respects_parent_path` move to `tests/native_candidate_contract.py`, take the capability, and stop running on MongoDB.
`SearchPipeline` calls both through `nts`, so the calls produce `search.visible_occurrences` and `search.count_search_stragglers` spans instead of `metadata.*` spans.

**Rationale:** Both queries take content hashes or a provider key, which only exist with the capability; the pipeline calls them only inside `if nts is not None`.
CLAUDE.md requires capabilities that only some backends provide to be optional and queryable.

**Alternatives considered:**

- Keep them on the protocol at the "family floor": a document-family store must implement two set-based queries that the VFS never calls on it.

### Decision: RetryableTransactionErrorAtTheStoreBoundary

**Chosen:** Add `RetryableTransactionError(ConflictError)` to `vfs.errors` and export it from `vfs`.
`BaseSqlMetadataStore._operation()` wraps its body, including the nested-reuse branch and the commit at `engine.begin()` exit, in `except sa.exc.DBAPIError`.
It calls a dialect hook `_is_retryable(exc) -> bool` and, when the hook returns `True`, raises `RetryableTransactionError(...) from exc`.
`PostgresMetadataStore._is_retryable` returns `True` when the driver error's SQLSTATE (`exc.orig.sqlstate`, or `pgcode`) is `40001` or `40P01`.
The base hook returns `False`, so SQLite translates nothing.
MongoDB's `transaction()` is a no-op and raises nothing new.
Because `transaction()` and `lock_files_for_update` both run inside `_operation()`, a failure in a statement, a row lock, or the commit is translated at the point it occurs, and an outer `_operation()` passes the translated error through.
`VFS._is_retryable_move_transaction_error` is deleted.
`VFS._publish` turns a `ConflictError` from `put_version` into `VersionCollisionError`, the publish race; it re-raises `RetryableTransactionError` unchanged first, so a failed transaction is never reported as a race.

**Rationale:** Stores already translate driver errors into protocol errors for version collisions (`MetadataCASSemantics`); retry classification is the same kind of knowledge.
`_operation()` is the one place every SQL statement and commit passes through, so one translation covers the three write-sites (statement, lock, commit).
`raise ... from exc` keeps the driver error as `__cause__` for diagnosis; the caller catches and sees only `RetryableTransactionError`.

**Alternatives considered:**

- Translate only in `transaction()` and `lock_files_for_update`: a statement failure inside the transaction would reach `lock_files_for_update`'s caller untranslated when the lock is nested.
- Translate SQLite `SQLITE_BUSY`: the SQLite store uses one pooled connection per process, so in-process writers serialize; a cross-process `SQLITE_BUSY` after `busy_timeout` is a timeout, not a conflict a retry resolves.
  Revisit if a multi-process SQLite deployment is supported.

### Decision: RetryableTransactionErrorInExecuteTable

**Chosen:** `VfsExecuteErrorTranslation` lists `RetryableTransactionError` with `error_type` `"conflict"`.
Its message is "Transaction failed; retry", in `vfs.execute`'s result and in the message a sandbox script sees, because a failed transaction is not a version conflict and re-reading does not help (decided with the user on 2026-10-12).
Publishing operations other than `move` do not retry the error; `VFS._publish` passes it to the caller unchanged.

**Rationale:** The requirement says every VFS error class has a row, and this change adds a class.
A retry in the publish loop would answer no story; the user kept retries to `move` (proposal, Resolved Questions).
The version-conflict message tells an agent to re-read before retrying, which helps when another version became current and does nothing for a serialization failure or a deadlock, where the same call can simply run again.

**Alternatives considered:**

- Keep the version-conflict message for the subclass: the advice is wrong for it, and an agent following it spends a read for nothing.
- Give the subclass its own `error_type`: the table maps it to `"conflict"` like its parent, so a caller that handles conflicts handles it; only the message needs to differ.

**Alternatives considered:**

- Leave the row out and rely on the subclass: the table would contradict its own "every class has a row" rule.
- Retry the error in the publish loop of `write`, `copy`, `rollback`, and `delete`: behavior no story asks for.

### Decision: KeywordOnlyStoreSignatures

**Chosen:** Apply the keyword-only rule that `VFS` and `Session` follow to `MetadataStore` and `BlobStore`.
The leading identity arguments stay positional: the arguments that name the record a method reads or writes.
A source-and-destination pair (`rename_file`, `rename_prefix`, `restore_from_trash`) stays positional, following `VFS.move(namespace_id, src, dst)` and `VFS.copy`.
Every other optional argument, and every non-identity argument with the same type as an adjacent argument, becomes keyword-only.
The spec states only the part every signature below meets and that a stricter rule would keep: every optional argument is keyword-only (storage `MetadataStoreProtocol`, `BlobStoreProtocol`; decided with the user on 2026-10-12).
The wider rule stays a design convention, because its two clauses (identity arguments positional, swappable arguments keyword-only) contradict each other for a source-and-destination pair.

| Method                                      | Signature after this change                         |
| ------------------------------------------- | --------------------------------------------------- |
| `get_version`                               | `(file_id, *, version_number=None)`                 |
| `check_permission`                          | `(principal_id, namespace_id, path, *, operation)`  |
| `set_name`                                  | `(entity_type, entity_id, *, display_name)`         |
| `resolve_name`                              | `(entity_type, *, display_name)`                    |
| `list_reclaimable_versions`                 | `(policy, *, namespace_id=None, after=None, limit)` |
| `claim_blob_for_reclaim`                    | `(content_hash, *, owner, ttl, grace)`              |
| `verify_and_renew_reclaim`                  | `(content_hash, *, owner, ttl)`                     |
| `clear_reclaim`, `delete_blob_row_if_owner` | `(content_hash, *, owner)`                          |
| `acquire_gc_lease`, `renew_gc_lease`        | `(name, *, owner, ttl)`                             |
| `release_gc_lease`                          | `(name, *, owner)`                                  |
| `set_gc_cursor`                             | `(name, *, cursor)`                                 |
| `set_reindex_cursor`                        | `(key, *, cursor)`                                  |
| `set_index_profile`                         | `(provider_key, *, serving, accepted)`              |

`get_permissions(principal_id, namespace_id)` and `update_search_artifact(version_id, provider_key, artifact)` keep their signatures: every argument names the record (a permission set is keyed by principal and namespace; an artifact by version and provider key).
`set_index_profile` makes `serving` keyword-only because it is a string beside the string `provider_key`: a swap would write the profile under a wrong key without an error (verification finding, decided with the user on 2026-10-12); `accepted` follows it.
`BlobStore` methods keep their signatures; none has an optional argument or an adjacent argument of the same type.
`NativeTextSearch` carries the rule too (search `NativeTextSearchCapability`): its leading identity argument stays positional and every other argument becomes keyword-only:

| Method                    | Signature after this change                                                                      |
| ------------------------- | ------------------------------------------------------------------------------------------------ |
| `index_text`              | `(version_id, *, content_hash, params_hash, text)`                                               |
| `regex_candidates`        | `(namespace_id, *, scope, literal, read_rules=None, parent_path=None, start_at=None, batch)`     |
| `fulltext_candidates`     | `(namespace_id, *, scope, query, mode, read_rules=None, parent_path=None, start_at=None, limit)` |
| `visible_occurrences`     | `(namespace_id, *, scope, content_hashes, parent_path=None, read_rules=None, after=None, limit)` |
| `count_search_stragglers` | `(namespace_id, *, scope, read_rules, accepted_params_hashes, parent_path=None)`                 |
| `delete_text_artifacts`   | `(*, content_hashes, retired_params_hashes)`                                                     |

`index_text` takes four strings, so a positional swap would write a wrong index entry without an error; `delete_text_artifacts` takes two lists of hashes.
`ExecutionProvider` keeps its signatures; its requirements do not carry the rule.
Every store, every test fake and monkeypatched replacement, and every call site in `src/`, `tests/`, `demo/`, and `notebooks/` changes in the same task as the protocol.
A test compares the parameter kinds of each concrete store method with the protocol, so a store and its protocol cannot drift.

**Rationale:** The rule prevents silent argument swaps such as `check_permission(p, ns, path, "read")` with `operation` and `path` exchanged.
Treating source/destination pairs as identity keeps the store consistent with the `VFS` precedent the user approved.

**Alternatives considered:**

- Make the destination of each pair keyword-only (literal reading of "exchangeable with an adjacent argument"): it contradicts the `VFS.move`/`VFS.copy` precedent; the user kept source/destination pairs positional.
- Reorder `check_permission` to `(namespace_id, path, *, principal_id, operation)` to match `VFS.require_permission`: more churn (38 call sites) for no added safety at the store level, where permission rows are keyed by principal first.

### Decision: KeywordOnlyVfsAndSessionArguments

**Chosen:** State the keyword-only rule that public `VFS` and `Session` methods already follow as the file-operations requirement `KeywordOnlyArguments`, worded like the store rule: every optional argument is keyword-only.
The requirement first also said that only the arguments naming what a method acts on are positional and that an argument a caller can exchange with its neighbor is keyword-only; those clauses contradict each other for `move(namespace_id, src, dst)`, so the user narrowed the requirement to optional arguments (decided with the user on 2026-10-12).
Making required arguments keyword-only across the public API is a breaking change for every caller, so it belongs to a change of its own.
`tests/unit/test_protocol_surface.py::test_vfs_and_session_keyword_only_parameters` pins the parameter kinds of every public method of both classes.
The behavior shipped before this change; the requirement and the test record it (decided with the user on 2026-10-06).

**Rationale:** The rule was a code convention with no spec sentence, so nothing stopped a new method from taking an optional argument positionally; the store rule in this change would otherwise have no counterpart on the public API.

**Alternatives considered:**

- Leave the rule unstated: the specs would show per-method signatures with no rule that a new method must follow.

### Decision: RemovedSettingsFailLoud

**Chosen:** Remove `search_providers` and `execution_providers` from `VFSConfig`.
Add a module-level mapping `_REMOVED_SETTINGS: dict[str, str]` in `vfs/config.py` from field name to a one-line reason, and a `model_validator(mode="before")` that raises `ValueError` naming the setting when either the constructor input holds a removed name or `os.environ` holds `AIFS_<NAME>` (compared case-insensitively, as pydantic-settings does).
The message reads, for example, `"search_providers was removed: search dispatches by the store's NativeTextSearch capability; unset AIFS_SEARCH_PROVIDERS"`.
The operation-journal change adds `audit_log_enabled` to the same mapping when it rebases, instead of adding its own validator.

**Rationale:** pydantic-settings ignores unknown prefixed variables, so only an explicit check makes a stale deployment fail.
A before-validator runs before `extra="forbid"`, so a removed constructor argument also gets the naming message instead of the generic one.
One mapping keeps the journal's precedent and this change's two names in one place.

**Alternatives considered:**

- Rely on `extra="forbid"`: covers constructor arguments only, with a message that does not say the setting was removed.
- Keep the fields and warn: the setting would still be accepted and still do nothing.

### Decision: ProtocolSurfaceEvidence

**Chosen:** Evidence for "declares every method the VFS calls and no other" comes from two tests in a new `tests/unit/test_protocol_surface.py`:

- A dynamic test runs a VFS over `ProtocolOnlyMetadataStore` and `ProtocolOnlyBlobStore` (`tests/protocol_only_stores.py`).
  Each class is built from the protocol's member names and delegates each member, and nothing else, to a real `SQLiteMetadataStore` or `LocalFSBlobStore`; `native_text_search()` returns `None`, and `close()` counts calls.
  The test injects them as `vfs._meta` and `vfs._blob` before `initialize()` and runs the `MinimalAdapterRunsEndToEnd` workload.
- A static test asserts that every `MetadataStore` and `BlobStore` member name is called as `.<name>(` somewhere in `src/vfs` outside `stores/` and `protocols/`.

**Rationale:** The dynamic test proves the VFS needs nothing outside the protocol; the static test proves the protocol has no member that only tests reach, which a single workload cannot prove for rare paths (GC reclaim, lease renewal).

**Alternatives considered:**

- Record which protocol methods the dynamic workload calls and require all of them: rare failure-path members (`clear_reclaim`, `renew_gc_lease`) would need contrived workloads.

### Decision: BuiltinSearchBecomesPrivate

**Chosen:** Remove the `SearchProvider` protocol.
The built-in search is three functions in `vfs/search/_builtin.py`, called by the search pipeline: glob and find over a batch of enumerated entries, and the line matches of one file's text (decided with the user on 2026-10-12, in the closing refactor).
The provider's request and response types and its content reader go with the seam: the pipeline reads each enumerated version's content by its content hash, and counts the read budget itself.
`SearchMetaEntry` stays in `vfs/search/_types.py`.
The specs drop the names of the removed reader and request type without changing a guarantee: the search delta's REGEX fallback text and scenarios, search `FindSearchPredicates` (predicates are the `find_predicates` argument of `VFS.search`), and versioning `DerivedIndexRebuild` ("the search reads no blob"); the review of the closing refactor found them (decided with the user on 2026-10-12).
`SearchLimits` is replaced by the constant `MAX_CONTENT_READS = 10` in `_pipeline.py`, its only reader (decided with the user on 2026-10-11).
`vfs/protocols/search.py` keeps `FindPredicates` (part of the public `search` signature) and `NativeTextSearch`.
`vfs/search/default.py` is deleted.
Deleted with the seam: `VFS._provider_search_meta` (writes use `{}` as the base manifest), `IndexMaintenance._index_with_provider`, the provider parameter of `IndexMaintenance`, and `instrument_calls(self._search, "search", SearchProvider)`.
`_SEARCH_TYPES` stays as the dispatch table.
The requirement `PluggableSearchProviders` is removed and `SearchDispatchByCapability` added, so tests and docstrings that cite the old name cite the new one.
Known limitation (decided with the user on 2026-10-12): `FindSearchPredicates` keeps the baseline's live/tombstone type, but `VFS.search` lists only live files, so `type="tombstone"` matches nothing, and `FindByType` is evidenced only by a test of the private find function.
The gap predates this change; whether to make the filter work or remove it belongs to the operation-journal change, whose proposal carries it.

**Rationale:** A native index answers candidate queries over a whole scope; it cannot satisfy a protocol that filters a caller-listed batch, so the seam had one implementation and one dead hook (`index()` returned `None`).
`NativeTextSearch` is the real extension point; keeping a second, unusable one misleads backend authors.
Without the seam, the request and response types and the per-batch reader had one producer and one consumer: every metadata batch built a reader that could not read, and the brute-force path built a one-entry reader per file to count one read.
The pipeline already enumerates only the files the principal may read, by version, so reading by the enumerated content hash and counting reads there keep the same guarantees with one layer fewer.

**Alternatives considered:**

- Keep `SearchProvider` and consult `capabilities()` in dispatch: preserves a seam no planned provider can implement.
- Keep a private `BuiltinSearch` class with its request and response types: first chosen to keep the diff small; the closing audits found the envelope carried fields only a test harness read and a reader that never read for glob and find, so it was flattened before the change synced.
- Keep `SearchLimits` as a one-field dataclass: with `SearchRequest.limits` gone, nothing passes a value, so it was only built to read its default.
- Make the read budget a `VFSConfig` setting (`AIFS_SEARCH_MAX_CONTENT_READS`): no story asks to tune it, and a setting can be added later without breaking anyone, while removing one would break callers.

### Decision: NoArtifactsWithoutCapability

**Chosen:** On a store without `NativeTextSearch`, `write` publishes `search_meta = {}`, and `IndexMaintenance.propagate_search_meta` returns `{}` (not `source.search_meta`) for `copy` and `rollback`.

**Rationale:** The spec requires every published manifest to be empty without the capability.
A source version can carry a non-empty manifest when the store lost the capability after the version was written (for example, SQLite without FTS5); copying it forward would publish an artifact nothing can serve.

**Alternatives considered:**

- Keep copying the source manifest: violates `SearchMetadataExtensible` for the lost-capability case.

### Decision: CapabilityNamedErrors

**Chosen:** The FULLTEXT-without-capability message becomes `"fulltext search requires the NativeTextSearch capability, which the active metadata store does not expose"`.
The unknown-type `ValueError` becomes `"search type 'semantic' is not supported; supported types: ['find', 'fulltext', 'glob', 'regex']"`.

**Rationale:** Contract-level messages name capabilities, not exemplar classes or backends (CLAUDE.md contract floor); "No search provider supports" names a concept this change removes.

**Alternatives considered:**

- Keep the backend hint ("Use a SQLite or PostgreSQL store"): names exemplars in a contract-level error.

### Decision: FileStatSubtypeFromCurrentVersion

**Chosen:** Add `class FileStat(FileMeta)` with `size: int` to `vfs/models.py`.
`VFS.stat` keeps its permission check and `get_file`, then calls `get_current_versions(namespace_id, [file.id])` and returns `FileStat(**file.model_dump(), size=version.size)`.
A tombstone version has `size=0`, so a tombstoned file reports 0 without a special case.
A file row whose current version is absent raises `NotFoundError`, as `read` does.
The record and the version are separate reads, so a write between them can make them disagree; `stat` and `stat_many` use a version only when it is the record's `current_version_id`, read the path again otherwise, and raise `ConflictError` after `_MAX_PUBLISH_ATTEMPTS` reads.
`Session.stat` returns the `FileStat` unchanged.

**Rationale:** A subtype keeps every caller that accepts `FileMeta` working.
Reading the size from the current version row keeps `stat` blob-free and keeps `get_current_versions` on the protocol with a VFS caller.

**Alternatives considered:**

- Add `size` to `FileMeta`: a persisted-model change in three stores and a migration, for a value the version row already holds.
- A separate `current_size(path)` query: two calls where one suffices, and two spans per sandbox size check.

### Decision: BatchedStatPermissionOnce

**Chosen:** `VFS.stat_many(namespace_id, paths, *, principal_id) -> dict[str, FileStat]`:

1. Refuse more than `page_max` paths with `ValueError`, then call `require_canonical` on each path, before any storage access.
2. Open the `vfs.stat_many` span with `vfs.path` set to the common directory prefix of the paths (`posixpath.commonpath` of their parent directories, with a trailing `/`; `/` for an empty list).
3. Read the principal's rules once with `get_permissions`.
4. For each path, call `get_file`; skip a missing file; decide readability with `access.evaluate.allowed(rules, governing_path, "read")`, where the governing path is the entry's `former_path` for a path in the trash prefix and the path otherwise; skip an unreadable file.
5. Call `get_current_versions` once for the kept files and build the `FileStat` values.

`Session.stat_many(paths)` resolves each path through `cwd` and returns the VFS mapping, which is keyed by the resolved paths.

**Rationale:** One rules read and one version batch replace a permission round-trip per path; the governing-path rule is the one `_require_perm` applies, so the mapping holds exactly what `stat` would return.
Omitting hidden and missing paths alike reveals nothing (`InvisiblePruning`).

**Alternatives considered:**

- Call `stat` per path: one span and one `check_permission` round-trip per path.
- Add a batched `get_files(namespace_id, paths)` store method: removes the per-path `get_file` round-trip but adds protocol surface to three stores; deferred until `ls -l` latency shows a need (see Risks).

### Decision: MoveRetriesOnTypeOnly

**Chosen:** The move loop catches `RetryableTransactionError` only.
It retries up to `_MAX_MOVE_TRANSACTION_ATTEMPTS` (3) attempts; on the last failure it audits any partial move (unchanged) and re-raises the `RetryableTransactionError`.
Any other exception is audited for partial progress and re-raised on the first attempt.
The constant's docstring names retryable transaction failures instead of serialization and deadlock codes.
The unit tests in `tests/unit/test_move.py` that inject an exception with `sqlstate = "40001"`/`"40P01"` change to inject `RetryableTransactionError` and expect `RetryableTransactionError`; a new test asserts that an untranslated error carrying `sqlstate = "40001"` is not retried.

**Rationale:** The retry decision depends only on the protocol error, so any store that translates gets the retry and the VFS holds no driver knowledge.
`RetryableTransactionError` is a `ConflictError`, so callers that catch `ConflictError` (including `vfs.execute`'s error mapping) keep working.

**Alternatives considered:**

- Keep raising `ConflictError("... three attempts")` on exhaustion: the spec requires `RetryableTransactionError`, and the subtype already satisfies `ConflictError` handlers.

### Decision: PublicRequirePermissionWrapsPrivateCheck

**Chosen:** Add `VFS.require_permission(namespace_id, path, *, principal_id, operation) -> None`.
It refuses an `operation` outside `_OPERATION_TYPES = frozenset({"read", "write", "delete", "execute", "admin"})` with `ValueError` and a non-canonical `path` via `require_canonical`, both before any storage access.
It then opens a `vfs.require_permission` span with `_op_attrs(namespace_id, path, principal_id)` and awaits `self._require_perm(...)`.
`_require_perm` stays private, and every VFS operation keeps calling it inside its own span; decision `TrashGrantsRefused` adds the trash refusals and the trash root.
For `execute`, it also checks `read` on the directory form of `path` after the `execute` check, because `vfs.execute` binds its session to `cwd` with `cd`, which checks `read` (verification finding, decided with the user on 2026-10-12).

**Rationale:** Delegating to the same private check makes "its decision equals the decision the VFS operations make" true by construction for every operation that checks one grant; the public wrapper adds only validation and the span.
`execute` checks two grants, so the wrapper repeats the second; otherwise a principal with `execute` and no `read` passes the check and the run then refuses it.
How many permission spans one run records stays with the operation telemetry change.

**Alternatives considered:**

- Rename `_require_perm` to public: internal callers would open a nested operation span per check.
- A narrower `check_read(path)`: `Session.cd` needs only read, but a general check with an explicit operation is the same size and serves future facade users.

### Decision: TrashGrantsRefused

**Chosen:** The VFS refuses every request that would grant on, write into, or run code in the trash prefix, using only the path the caller passed.
The message texts are quoted in the delta scenarios `TrashGrantRefused`, `DirectWriteIntoTrashRejected`, and `ExecuteInTrashRejected`.

- `VFS.grant` calls `_require_grantable(path_prefix)` after `require_canonical` and before the admin check.
  A prefix of the form `/.trash/<id>/<name>` gets a message that names `<name>` and says to restore it, then grant on the restored path; every other trash prefix gets a generic message that also says a deleted file keeps the access of the place it came from.
- `_require_writable` raises one message for every write, copy, and move into the trash, and for a rollback of a trash entry.
- `_require_runnable_cwd` refuses a `cwd` in the trash prefix at the start of `vfs.execute`.
- `require_permission` runs the same refusals for `operation="write"`, `"execute"`, and `"admin"` before its span opens, so the check and the action raise the same error and message.
- `_require_perm` passes a `read` check on `/.trash` and `/.trash/` without storage access, so `cd` into the trash root works for every principal; every other decision on either spelling of the root goes through the trash-entry branch and raises `NotFoundError`, so no stored rule decides it.
- `_grants_uniform_over_subtree` skips rules whose prefix is in the trash prefix.
- The refusals live in the VFS only; `MetadataStore.set_permission` still stores any canonical prefix.

**Rationale:** Every decision about a trash entry already reads the rules on its former path, so a grant in the trash prefix changes nothing, and an admin who makes one believes in a share or a restriction that does not exist.
Refusing it, with a message that says what to do, keeps the admin's picture accurate.
The messages use only the path the caller passed, so the refusals need no storage access and reveal nothing about which trash entries exist.
`PermissionCheck` promises the decision an action makes; without the three refusals in the check, it would pass `write`, `execute`, and `admin` on a trash entry that the actions refuse.
A move never places a file in the trash, so a stored trash rule cannot be the destination or the source of a directory move; counting it refused moves to `/` for no reason.
A rollback writes a version, so allowing it in the trash would make the write refusal's message false and let a deleted copy change.
Running code is checked against `cwd`, and the trash root has no former path to hold an `execute` grant; a path-only refusal replaces a `NotFoundError` that contradicted a successful `cd`.

**Alternatives considered:**

- Translate a grant on a trash entry into a grant on its former path: the stored grant covers the path, so a file later created there is shared too, and the stored rule differs from the request.
- Snapshot the readers of an entry at displacement: revoking a principal's access to the former path would not reach the trash, and each entry would need its own access list.
- Name the former path in the grant message: the displacing file usually holds that path, so restoring there fails or displaces it, and naming it would need a storage read and a visibility check.
- Refuse trash prefixes in `set_permission` too: a contract-floor change for every backend, and the evaluation rule already makes a stored trash rule inert for file access.
- Allow rollback in the trash as "choose the version to restore": a restore followed by a rollback does the same without changing a deleted copy.
- Allow `execute` in a trash directory: it needs a new rule for whose `execute` grant covers the trash root.
- Make `has_any_admin` ignore trash rules: every backend's query changes; only a direct store write can now create such a rule.

**Known limitation:** a rule in the trash prefix that holds `admin`, written to the store directly or left by earlier code, still counts toward `has_any_admin`, so `bootstrap_admin` stays closed for its namespace even if no other admin exists.
The VFS has no revoke, and `grant` refuses the prefix, so only a direct store write removes such a rule.

### Decision: RefusedPathFailsOnlyItsCommand

**Chosen:** Every refusal of an operation on well-formed paths raises one private `ValueError` subtype, `PathRefusedError`: a write, `rollback`, grant, or run in the trash, the three refusals of `move`, and a search scope that names a file.
In just-bash, a refused path fails only the command that used it, with the VFS's message on stderr, as a missing, denied, or unsupported path does (execution `JustBashProvider`, decided with the user on 2026-10-12).
Every other `ValueError` still ends the run.

**Rationale:** Each provider gives the script the errors it can act on in the script's own language.
A Monty script receives every VFS error as an exception it can catch, and the refusal arrives there as `ValueError`.
A bash script has no exception types, only a command's exit status and stderr, so the adapter splits errors in two: errors that bash reports for one file (`ENOENT`, `EACCES`, `EOPNOTSUPP`) fail that command, and errors that bash has no per-file form for (a conflict, an exhausted budget, a failed transaction) end the run, so `cmd || true` cannot hide them.
A refused path belongs to the first group: bash reports a write to a read-only filesystem (`EROFS`) and a directory moved into itself (`EINVAL`) per file.
One subtype lets the adapter contain exactly these refusals; a bare `ValueError` would also contain a decoding error or a programming error.

**Alternatives considered:**

- End the run on a refused path: a script that runs `mkdir` in the trash would stop, where bash would go on with the next command.
- A new `VFSError` subclass: it changes the type that library callers catch for these refusals, and the error's public name belongs to the operation telemetry change, where its class name becomes an observable value.

### Decision: SessionUsesPublicVfsQueries

**Chosen:** `Session.cd` calls `self._vfs.require_permission(self._namespace_id, resolved, principal_id=self._principal_id, operation="read")`.
`Session.stat` returns `FileStat`, and `Session.stat_many` is added.
The fake VFS in `tests/unit/test_session.py` replaces `_require_perm` with `require_permission`; the two `monkeypatch.setattr(vfs, "_require_perm", ...)` sites in `test_trash.py` and `test_move.py` stay, because they patch the internal check that operations use.

**Rationale:** `cd` becomes a traced VFS operation, which closes the audit's F9 bypass for `cd`.
It also counts on the operation metrics as `require_permission`, including the `cd` that `vfs.execute` makes into its `cwd`, so one execution records a `require_permission` and an `execute` metric; the operation-metric tests assert only the records of the operation under test (decided with the user on 2026-10-10).

**Alternatives considered:**

- Keep the private call and add a span in `Session`: `Session` would reach into private VFS state, the pattern this change removes.

### Decision: SessionRequirePermission

**Chosen:** `Session.require_permission(path, *, operation)` resolves `path` through `cwd` and calls `VFS.require_permission` with the session's namespace and principal.
`SessionFsPort.mkdir` checks through it, so a caller outside `Session` has one supported way to ask whether an action is allowed (decided with the user on 2026-10-11).
The name stays `require_permission` on both `VFS` and `Session`.
`Session.cd` keeps calling `VFS.require_permission` on the path it has already resolved, like every other `Session` method, so the path it checks is the cwd it stores.

**Rationale:** `SessionFsPort.mkdir` reached into `Session` internals to make the check; the method is the cwd-resolving proxy every other `Session` operation already is.
`cd` does not call the proxy: `posixpath.normpath` keeps a leading `//`, so resolving `cd`'s stored form a second time can change it (`cd("//")` would check `/` and store `///`).
The name says the method returns or raises: in this package `has_*`, `is_*`, and the store's `check_permission` return a bool, and this check raises the action's own error (`PermissionDeniedError`, `NotFoundError`, or the trash `ValueError` with its message), which a bool would drop.

**Alternatives considered:**

- `has_permission` or `is_permitted` returning a bool: easier for a yes/no preflight, but it loses why the action is refused, including the trash message.
  A bool form can be added beside this method if a caller needs one.
- `assert_has_permission`: suggests an `AssertionError` and a debug-only check.
- `authorize`: the Pundit and Laravel name for a raising check, but next to `grant` it reads as giving access.

### Decision: PathLookup

**Chosen:** `VFS.lookup(namespace_id, path, *, principal_id)` and the `Session` proxy return `FileStat | DirectoryEntry | None`: what is at the path, without raising for absence (decided with the user on 2026-10-11).
The FS-port's `stat` and `exists` ask through it instead of calling `stat` and catching `NotFoundError`, so every probe that goes through them does too: just-bash's `test`, `touch`, and `ls` of a file operand, and Monty's `open`, `os.path.exists`, and `os.path.isdir`; `grep` and `find` ask through it whether an operand is a file.
The append paths keep reading and catching the miss: Monty's `open(path, "a")` creates the file before any append reads it, and no just-bash builtin calls the adapter's `append_file`, so a check there would add a charged call and catch nothing.
A file result is `stat`'s, except that a deleted file is nothing, as `list` omits it.
So the sandbox treats a deleted file as missing everywhere: `test -e`, `test -f`, `ls`, and `find` report it missing, `grep` on it fails only its command instead of ending the run, and `touch` recreates it.
A directory is reported only when the principal may read a live file beneath it, which is the pruning `list` applies; one `list` page of one item settles it.
The root `/` and the trash root `/.trash/` are directories for every principal, as on POSIX, where `/` always exists (decided with the user on 2026-10-11); an empty namespace still has a root.
Without a trailing slash a file wins over a directory at the same path; with one, only a directory is reported.
Without a trailing slash, a path the principal may not read as a file can still be a directory the principal may read beneath (a grant on `/proj/` alone): `lookup` then reports the directory, and raises `stat`'s `PermissionDeniedError` only when no directory is visible there.
The requirement states this case (`LookupDeniedPathWithReadableDirectory`); the answer reveals nothing that `list` of the directory does not.
`lookup` uses the store calls `stat` and `list` already make, so it adds no store method.
`FsPortContract` states the outcomes the FS-port guarantees (store calls only through `Session` operations, so each is permission-checked and traced; a probe miss is not a failed operation; a read of a missing file raises), not the `Session` method each FS-port operation calls (decided with the user on 2026-10-11).
Naming the method made each refactor of the routing a spec change while the guarantee stayed the same.
Real misses keep raising: `cat` of a missing file, `mv` of a missing source, and the POSIX error translation still see `NotFoundError` from `read` or `move`.
Known limitation: just-bash implements `>>` and its file-descriptor redirections itself, by reading the target and treating `FileNotFoundError` as empty, so appending to a new file with `>>` still records one failed `vfs.read`; the adapter receives a plain read and cannot tell it from `cat` of a missing file.
Removing it needs a change in just-bash, or a check before every sandbox read, which would add a `vfs.lookup` to each `cat`.
Known limitation (accepted by the user on 2026-10-12): `lookup` and `list_children` report a directory when a readable file lies beneath it, while `cd` and `require_permission` with `read` decide by the rules on the directory's path, so a principal whose only grant is on `/d/a/` sees `/d/` and cannot `cd` into it.
One definition of directory access belongs to the POSIX filesystem semantics change, which owns directories; its proposal carries the handover.

**Rationale:** The sandbox asked what was at a path by calling `stat` and catching the miss, so every expected miss was a failed `vfs.stat` span and, under operation telemetry, an error measurement that buries real misses; a directory probe was also two operations, `stat` and `list`, where it is now one.
`FileStat | DirectoryEntry | None` reuses the types `list_children` already mixes, so callers branch on the model type as they do there, and no new public type is added.
Reporting a deleted file as nothing matches `list` and POSIX; through `stat`, the sandbox reported a deleted file as an existing empty file (`exists` and `test -f` were true).
The collision rule only states how `lookup` answers while a path can be both a file and a directory; preventing that state needs directory records and belongs to the POSIX filesystem semantics change, whose priority the user raised.

**Alternatives considered:**

- A new `PathEntry(kind, stat)` model: a second way to say "file or directory" beside `list_children`'s.
- An `is_dir` flag on `FileStat`: changes the type every `stat` caller receives, and a directory has no file record to fill it.
- Naming it `exists`: in Python and in the FS-port, `exists` returns a bool.
- Preventing a path from being both a file and a directory in this change: a check at write time cannot close the race between concurrent writers without directory records, and its refusal can reveal a file the writer may not read.
- Attaching `lookup` to the POSIX filesystem semantics change: that change is unscoped and carries a schema migration, so operation telemetry would wait for it or ship with every probe miss recorded as a failure; directory records extend `lookup`'s directory rules rather than replace them.

### Decision: OutcomesNotCallPaths

**Chosen:** Requirements this change modifies state the outcome they protect, not the internal call that produces it (decided with the user on 2026-10-11).
Six sentences that named a call path are restated: the FS-port read-size check and `cat`'s size check ("refused before any of its content is fetched"); how `vfs.execute` sets up a run (it checks read on `cwd`, runs the code on the named provider over the bound FS-port, and ends the run at `timeout`; a denied caller causes no code to run and no file to be touched); where `session.execute`'s checks run (it behaves as `vfs.execute` with the session's namespace, principal, and `cwd`); `PathLookup`'s store sentence (`lookup` needs no metadata store method beyond the protocol's required members, instead of naming the store calls `stat` and `list` make); and `GuardedContentReader`, which described the reader component and its request fields that this change made private and now states what a brute-force search reads.
`OutOfScopePathRefused` becomes a search-level scenario, evidenced by `tests/unit/test_search_dispatch.py::test_brute_force_regex_never_reads_an_unreadable_file`; `ReadsEnumeratedVersionNotLatest` and `BudgetCeilingEnforced` are evidenced through `VFS.search` too (`test_brute_force_regex_reads_the_enumerated_version_not_a_later_one`, `test_brute_force_budget_exceeded`).
The requirement names stay, so links and sync matching keep working.
The test-quality audit found one more: execution `LsLongIncludesSize` said the sizes come "from one batched stat through the session"; it now says the page's sizes cost at most one `vfs.stat_many` operation, an observable span the tests count (decided with the user on 2026-10-12).
The other findings of the same audit, in the baseline and in this change's medium and low cases, move to the change `2026-10-11-spec-outcomes-not-call-paths`, which runs after this change syncs.

**Rationale:** A sentence that names the call path changes with every refactor that keeps the behavior; the sizes-through-`stat`, then `stat_many`, then `lookup` history in this change is the example.

**Alternatives considered:**

- Fix every finding in this change: most are in requirements this change does not otherwise touch, so the change would grow by seven capabilities of rewording.

### Decision: SessionIdentityReachInsOutOfScope

**Chosen:** `fs_ops` keeps reading `session._vfs._page_limit`, `session._namespace_id`, and `session._principal_id` to size and key the `grep` and `find` cursors.
This change adds no public `Session` properties.
`SessionFsPort.mkdir` does not reach in: it checks through `Session.require_permission` (decision `SessionRequirePermission`).

**Rationale:** None of these is a metadata or blob store call, so `ShellOperationsLayer` does not forbid them.
The user has a separate, pending decision on public read-only `Session` properties; deciding it here would pre-empt that decision.
That decision is a dependency for removing the remaining reach-ins, not for this change.

**Alternatives considered:**

- Add `Session.namespace_id`, `principal_id`, and a page-limit accessor now: decides the pending question by side effect.

### Decision: SandboxSizesThroughSession

**Chosen:** `fs_ops._oversized(file_stat, max_read_bytes)` becomes a pure check on `FileStat.size`.
The four size-reading write-sites change:

- `_check_size_before_read` (`cat`, `head`, `tail`): uses the `FileStat` from `session.stat`.
- `_grep_file` (grep of a file operand): `_op_grep` already holds the `FileStat` from `session.stat`; `_grep_file` checks it.
- `SessionFsPort._enforce_read_size` and `SessionFsPort._stat`: use `FileStat.size` from `session.stat`; `_stat` makes no second call.
- `_op_ls(long=True)`: calls `session.stat_many` with the paths of the page's files and reads `size` by path.

No module under `vfs/execution/` references `session._vfs._meta` afterwards.
`ls -l` thereby trades one batched version lookup for `stat_many`'s permission read, one record read per file, and one batched version lookup; a page without files skips the call.
The cost is the `stat_many` round-trip risk recorded under Risks, whose follow-up is a batched record read.
Evidence for "only through the bound `Session`" comes from a probe, `record_store_calls_outside_operations(vfs, monkeypatch)` in `tests/store_probes.py`, that wraps every `MetadataStore` and `BlobStore` protocol method on the VFS's stores and records each call made while no `vfs.*` span is open (the `vfs.observability.tracing._child_spans` context variable is false).
A sweep test runs every `FsOperations` verb and every FS-port operation and asserts that the probe recorded nothing.

**Rationale:** Each reach-in followed a permission-checked `stat` or listing of the same file, so it was no authorization hole, but it ran outside any operation span and so escaped tracing and, later, journal attribution.
The probe tests the contract (no untraced store call) rather than the absence of an attribute access.

**Alternatives considered:**

- A grep test for `_vfs._meta` in `vfs/execution/`: tests the spelling, not the behavior; a helper could still call the store outside an operation.

### Decision: FsPortMkdirChecksWrite

**Chosen:** `SessionFsPort.mkdir` charges the operation budget, then checks `write` on `dir_prefix(path)` through `Session.require_permission` (decision `SessionRequirePermission`), and creates nothing.
The just-bash adapter's denial wrapper turns the error into `mkdir: cannot create directory '<path>': Permission denied` for that command only.

**Rationale:** Directories are implicit, so `mkdir` has nothing to store, but a silent success told an agent it could create files where it cannot.
The directory form of the path matches a grant stored as a directory prefix, as `cd` does.
The call is charged before the check, like every sandbox call (decision `SandboxCallsChargedOnEntry`).

**Alternatives considered:**

- Keep `mkdir` a no-op: the user decided against it on 2026-10-07.
- Check through the private `_require_perm`: the check would run outside any VFS operation and produce no span.

### Decision: SandboxCallsChargedOnEntry

**Chosen:** One unit of `max_operations` is one call to an injected verb or an FS-port method, charged first, before any argument, permission, or size check, whatever operations the call performs inside and whether it succeeds or fails.
`SessionFsPort.mkdir` charges before its permission check; `symlink`, `readlink`, `chmod`, and `utime` charge before they raise; `FsPort` declares those four, and the just-bash adapter refuses `chmod`, `symlink`, `link`, `readlink`, and `utimes` through them.
A call the provider answers without the FS-port (path arithmetic, Monty's own refusals) is not a call to the governed surface and is not charged.

**Rationale:** The budget bounds the work an untrusted script makes the VFS do, and the script decides how often to retry, so a refused call must cost as much as a permitted one; otherwise a loop of refused calls runs until the timeout.
Counting calls, not VFS operations or store queries, keeps a script's cost predictable: an `ls -l` costs one unit whatever the size of the page.
The verbs and the FS-port read, write, and listing methods already charged on entry; this decision states the rule and brings `mkdir` and the unsupported operations into it.

**Alternatives considered:**

- Charge only permitted calls: a script can retry a denied call without limit.
- Charge per VFS operation or per store query: the cost of a call depends on implementation details the script cannot see.

### Decision: SearchSpanCoversCapabilityLookup

**Chosen:** `VFS.search` opens its `vfs.search` span before it looks up the native search capability, reads the FULLTEXT index profile for the cursor binding, and decodes the cursor.

**Rationale:** A FULLTEXT search read the index profile (`get_index_profile`) before the span opened, so the read was untraced, and a REGEX `grep` from the sandbox looked up the capability outside any operation, which `ShellOperationsLayer` forbids.
The errors those steps raise (`ValueError`, `SearchTypeUnsupportedError`) now end the span instead of preceding it; callers see the same errors.

**Alternatives considered:**

- Exclude synchronous capability lookups from the store-call probe: the FULLTEXT index-profile read would still run outside the span.

### Decision: ExecuteSessionSetupInsideExecuteSpan

**Chosen:** In `VFS.execute`, the `Session` construction, `session.cd(cwd)`, and the construction of `FsOperations` and the FS-port move inside the `with self._op("execute", ...)` block, before the `try` that maps execution-time errors.
The `execute` permission check and provider resolution stay before the span.

**Rationale:** `cd` now opens a `vfs.require_permission` span.
Outside the execute span it would start a second root trace for every execution; inside, the invocation remains one trace.
A `PermissionDeniedError` from `cd` still propagates as a Tier 1 error, because it is raised outside the `try`.

**Alternatives considered:**

- Leave the order unchanged: each execution produces two traces, and an operator cannot attribute the `cwd` check to the execution.

### Decision: RemoveResetAndRegistryConfig

**Chosen:** Remove `ExecutionProvider.reset()` from the protocol, `MontyExecutionProvider`, `JustBashExecutionProvider`, and the fake provider in `tests/unit/test_execute.py`; delete the two "reset does not raise" assertions.
`resolve_execution_provider(name)` drops the `config` parameter and its `noqa: ARG001`; `VFS.execute` calls it with the name only.

**Rationale:** No caller uses `reset`, and the protocol already states that a provider keeps no state between executions.
A public function with a dead parameter is part of the public contract, so it changes now, before a release.

**Alternatives considered:**

- Keep `config` for future provider settings: speculative; a future need can add a keyword-only parameter.

### Decision: ReindexWithoutProvider

**Chosen:** `VFS.reindex(namespace_id, *, scope="/")`.
`IndexMaintenance.reindex(namespace_id, scope)` returns 0 before it reads a cursor when the store has no `NativeTextSearch`.
The resume key becomes `f"{namespace_id}:{scope}:{serving}"`.
A cursor saved under the old key (`{ns}:{scope}:{provider_name}:{serving}`) is not read again, so an interrupted reindex restarts from the beginning once after upgrade.
No migration step deletes the old rows: they are unreachable and few (one per interrupted run), and `reindex` is idempotent.
The CHANGELOG states the one-time restart.

**Rationale:** `provider_name` selected only which saved position to read; two labels gave two positions for the same work.
Without the capability there is nothing to repair, and the early return makes "changes no version" hold without walking the scope.

**Alternatives considered:**

- Rewrite old cursor keys at startup: a migration for a resumable, idempotent operation whose only cost is repeating work once.

### Decision: SpansFollowOperations

**Chosen:** `stat_many` and `require_permission` open operation spans through `_op` and record the operation metric like every other operation.
Removing the `SearchProvider` instrumentation removes the `search.index` child span from every write; on a store with the capability a write still has `search.index_text`.
The existing tests that expect `search.index` (`tests/unit/test_observability.py::test_write_child_spans`, `tests/integration/test_observability_backends.py::test_write_child_spans_on_backend`) change to the spec's expected set; `test_all_vfs_operations_carry_principal_id_on_spans` gains `stat_many` and `require_permission`.
Span tests for new operations are written in the group that adds the operation, test-first; the observability group holds the remaining span scenarios.

**Rationale:** The observability requirement says every operation has a span and every capability call inside one has a child span; the new operations join the existing mechanism with no new tracing code.

**Alternatives considered:**

- Collect all span tests in the observability group: they would be written after the code they test, which breaks test-first.

### Decision: TestsRemovedWithTheirBehavior

**Chosen:** The following tests are deleted, not rewritten, because the behavior they test is removed by a spec delta in this change:

- `tests/unit/test_sqlite_metadata.py::test_update_search_meta`.
- `tests/unit/test_default_search.py::test_conforms_to_protocol`, `test_capabilities`, `test_index_returns_none`.
- `tests/unit/test_search_envelope.py::TestDefaultProviderProtocol` (`test_index_returns_none`, and the two tests of the provider request and response shape): they test `SearchProviderProtocol`; `tests/unit/test_builtin_search.py` keeps the glob and find behavior.
- `tests/unit/test_write_failure_paths.py::test_write_rejects_a_provider_that_returns_the_wrong_type`.
- `tests/integration/test_vfs_file_operations.py::test_write_updates_search_meta` (provider artifact on write).
- `tests/unit/test_cold_index_reindex.py` test that patches `vfs._search.index` to make reindex store a provider artifact (around line 310).
- The `reset()` assertions in `tests/unit/test_monty_provider.py` and `tests/unit/test_just_bash_provider.py`.
- `tests/unit/test_config.py::test_search_providers_default`.
- `tests/unit/test_vfs_uri_resolution.py::TestVFSCloseDispatches::test_close_calls_sync_inner_close` (a synchronous `close` no longer satisfies `BlobStore`).
- The MongoDB wrappers of the moved occurrence and straggler checks (`test_visible_occurrences_paged`, `test_visible_occurrences_byte_order`, `test_count_stragglers_respects_parent_path`, `test_count_stragglers_ignores_hidden_files`) and `tests/integration/test_mongo_metadata.py::test_straggler_count_covers_the_visible_scope`: they tested the MongoDB implementations that `NativeOnlyQueriesMoveToCapability` deletes.

`tests/unit/test_search_dispatch.py::test_glob_page_work_bounded` measures batch sizes by patching `vfs._search.search`; it changes to measure the rows `list_search_files` returns, with the same bound.

**Rationale:** CLAUDE.md forbids weakening a test to make it pass; listing each deletion with its removing requirement lets the reviewer check that each removal traces to the spec.

**Alternatives considered:**

- Keep them skipped: dead tests for removed behavior.

### Decision: LandBeforeOperationJournal

**Chosen:** This change is applied and synced before the operation-journal change is implemented.
The operation-journal change then rebases: its `MetadataStoreProtocol` delta copies the post-change requirement text (with `close`, the keyword-only rule, and without the two moved queries); its six new store methods follow the keyword-only rule; it adds `audit_log_enabled` to `_REMOVED_SETTINGS`; its `SessionProxiesVFS` delta includes `stat_many`.
The CHANGELOG's "protocol changes for third-party adapters" entry is written once, by this change, and the journal extends it.

**Rationale:** The journal adds six methods and a `put_version` parameter; landing them on a protocol that still carries dead members would make that changelog entry describe an incoherent protocol.

**Alternatives considered:**

- Land the journal first: the cleanup would then rewrite the journal's new signatures a second time.

## Architecture

```text
            Session (cwd)                     vfs.execution
   cd ──► VFS.require_permission       fs_ops / SessionFsPort
   require_permission ─► VFS.require_permission
                                        │ FS-port mkdir ─────────► Session.require_permission
   stat ─► VFS.stat ──────────────┐     │ cat/head/tail/grep-file ─► Session.stat
   stat_many ─► VFS.stat_many ───┐│     │ ls -l ─────────────────► Session.stat_many
                                 ││     │ FS-port read/stat ─────► Session.stat
                                 ▼▼
                 VFS (spans via _op; _require_perm private)
            ┌──────────────┬───────────────────┬──────────────────────┐
            ▼              ▼                   ▼                      ▼
     MetadataStore     BlobStore        SearchPipeline          IndexMaintenance
     + close()         + close()        └─ built-in search (private: glob/find/
     keyword-only      Cached closes       brute-force regex)
     raises Retryable-   wrapped        └─ NativeTextSearch (optional capability)
     TransactionError                       + visible_occurrences
          │                                 + count_search_stragglers
          ▼
     SQL _operation(): DBAPIError --_is_retryable--> RetryableTransactionError
                                                    │
                     VFS.move retry loop ◄──────────┘ (type only, 3 attempts)
```

`VFSConfig` validates against `_REMOVED_SETTINGS` before field validation.
`resolve_execution_provider(name)` resolves the provider named on each `vfs.execute` call.

## Migration Plan

The package is at `0.1.0`, unreleased, with no external users; there is no deprecation period.
Each contract change below is recorded in the CHANGELOG under Unreleased so that the first release notes describe the final surface.

- **Third-party `MetadataStore` / `BlobStore` authors:** implement `async close()`; drop `update_search_meta`; move `visible_occurrences` and `count_search_stragglers` (without `provider_key`) to the `NativeTextSearch` object if the store has one, otherwise delete them; make the keyword-only parameters in the `KeywordOnlyStoreSignatures` table keyword-only; raise `RetryableTransactionError` for serialization and deadlock failures.
- **Callers of `VFS.stat` / `Session.stat`:** none; `FileStat` is a `FileMeta`.
- **Callers of `VFS.reindex`:** drop `provider_name`.
  An interrupted reindex restarts from the beginning once after upgrade; no data migration.
- **Callers of `resolve_execution_provider`:** drop the second argument.
- **Execution provider authors:** delete `reset()`.
- **Code importing `SearchProvider`, `DefaultSearchProvider`, `SearchRequest`, or `SearchResponse`:** call `VFS.search` or `Session.search`; a backend that serves REGEX or FULLTEXT from its own index implements `NativeTextSearch`.
- **Operators:** unset `AIFS_SEARCH_PROVIDERS` and `AIFS_EXECUTION_PROVIDERS`; `VFSConfig` construction fails while either is set.
- **Code catching `ConflictError` from `move`:** unchanged; exhaustion now raises the subtype `RetryableTransactionError`.
- **Callers granting in the trash prefix:** grant on the restored path instead; `grant` raises `ValueError` for a trash prefix.
- **Code matching the text of the trash-write `ValueError`:** the message changed; the type did not.
- **Callers rolling back a trash entry:** restore it by moving it out of the trash, then roll it back; `rollback` raises `ValueError` for a trash path.
- **Callers running code with a `cwd` in the trash:** pass a `cwd` outside the trash; `vfs.execute` raises `ValueError` where it raised `NotFoundError`.
- **Persisted data:** no schema change.
  `search_meta` rows written by a provider artifact (none shipped) are left in place and ignored.
  Permission rows in the trash prefix (only tests created them) are left in place; they affect no file access and no move, and one holding `admin` keeps `bootstrap_admin` closed (decision `TrashGrantsRefused`).

## Risks

- **`stat_many` round-trips:** one `get_file` per path, up to `page_max` (10,000) per call.
  Mitigation: `ls -l` pages are bounded by `max_result_items` (default 100); the design names a batched `get_files` store method as the follow-up if latency is measured as a problem.
- **Real-database retry tests are timing-sensitive:** the Postgres serialization and deadlock tests depend on two concurrent transactions.
  Mitigation: coordinate the two transactions with `asyncio.Event`s, set the isolation level explicitly in the test, and bound each test with `asyncio.timeout`; the deadlock test relies on Postgres's `deadlock_timeout` (1 s default).
- **Translating inside `_operation()` changes the error type for every SQL statement that fails with 40001/40P01**, not only in moves.
  Mitigation: `RetryableTransactionError` is a `ConflictError`, which write paths and `vfs.execute` already handle; the full suite and the Postgres integration suite run in the final group.
- **Keyword-only churn hides a missed call site:** a positional call to a now keyword-only parameter raises `TypeError` only at run time.
  Mitigation: the signature-conformance test covers the stores; the full unit, integration, and isolate suites cover call sites (`prek` runs no type checker); each keyword-only task greps for the method name across `src/`, `tests/`, `demo/`, and `notebooks/` before it is marked done.
- **The probe for untraced store calls relies on a private context variable** (`_child_spans`).
  Mitigation: the probe lives in one helper in `tests/store_probes.py`; if the tracing internals change, one helper changes.
- **Rebase conflicts with the operation-journal change** in `protocols/metadata.py`, `config.py`, `session.py`, and the storage and session deltas.
  Mitigation: land this change first (decision `LandBeforeOperationJournal`) and record in the journal change which delta texts to recopy.
- **Sync order with observability-coverage:** this change's `OTelSpansOnAllOperations` delta assumes that change's post-sync baseline.
  Mitigation: sync `2026-10-02-observability-coverage` before syncing this change.

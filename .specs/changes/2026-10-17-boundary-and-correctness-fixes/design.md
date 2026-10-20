# Design: Boundary and correctness fixes

## Context

A review of every docstring in the package found calls that return a wrong result, raise a raw driver or Python error, or behave differently on different stores.
The user decided each behavior on 2026-10-17 (proposal, Resolved Questions); this design records how the code meets each one.

Constraints that shape the design:

- Parameters are keyword-only, with at most one positional parameter (`AGENTS.md`); every new or changed signature follows that rule.
- The metadata protocol is defined at the contract floor of the relational and document families (storage `MetadataTransactions`): a fix may not rely on a multi-document transaction.
- SQLite has no `SELECT ... FOR UPDATE`, and the sqlite-transaction-isolation change, which makes SQLite transactions include their reads, is not yet applied.
- `search_meta` is JSON on SQLite, JSONB on PostgreSQL, and a subdocument on MongoDB.
- Every datetime column is text written with `isoformat()`; the library always writes UTC-aware values, so stored text written by ai-vfs carries `+00:00`.
- Out of scope, by decision: paths that start with `//` (posix-filesystem-semantics), the FIND filter for deleted files (operation-journal), and `Namespace.retention_policy` (the `VFSConfig` provider-settings discussion).

Prior art on restore and undo, surveyed independently of this repository, is in `docs/research/rollback-and-undo-prior-art.md`.
Every surveyed system that keeps history for several writers restores by appending a version, and returns a file to a deleted state with a new delete that needs delete permission; the rollback decision below follows that pattern.

## Decisions

### Decision: SingleKeyArtifactUpdate

**Chosen:** the SQL store updates one provider key of `search_meta` in one `UPDATE` statement: `json_set` on SQLite and `jsonb_set` on PostgreSQL, each applied to the column's current value.
MongoDB keeps its `$set` of one dotted key.

**Rationale:** one statement reads and writes the column in the same row update, so two updates for different keys cannot overwrite each other.
It needs no row lock, which SQLite cannot take, and does not depend on the transaction-isolation change.

**Alternatives considered:**

- Lock the version row before the read: SQLite has no row lock, and a whole-database write lock serializes unrelated writes.
- Read, then write with a compare on the old value and retry: more code for the same result, and a retry loop to test.

### Decision: StoreErrorsTranslatedWhereRaised

**Chosen:** each store translates a constraint violation into the VFS error at the call that raised it.
On the unique `(namespace_id, path)` key, a file write raises `DestinationExistsError`.
On the file identity key, a file write whose identity exists at a different path raises `ConflictError`.
On the grant identity key, a grant write raises `ConflictError`.
In the SQL store each write is one upsert whose `ON CONFLICT` clause absorbs the conflict on its own key, so the only constraint left to violate is the identity key, and the store translates any integrity error of that statement; this holds while the `files` and `permissions` tables carry no other unique, foreign-key, or check constraint, and a new constraint on either table must be told apart by name.
The MongoDB store reads the record by its identity after a duplicate-key error, because not every MongoDB-wire server names the violated index: a stored identity at another key is the identity conflict, and anything else is the key conflict.
On a grant, a key conflict means a concurrent writer inserted the same grant first, so the store retries the upsert once, which then updates that grant; a second failure raises `ConflictError`.

**Rationale:** the store is the only layer that sees the driver error, and the VFS already treats these error classes (storage `MetadataStoreProtocol`).
Translating only the violation the statement can raise keeps an unrelated integrity error from turning into a misleading one; the read-back on MongoDB answers the same question on a server that omits the index name.

**Alternatives considered:**

- Check for the conflict before writing: a check and a write are two calls, so a concurrent writer passes the check; the constraint still has to be translated.
- Translate every driver error to `ConflictError`: hides constraints that signal a real bug.

### Decision: FileRecordKeepsItsPath

**Chosen:** `put_file` never changes the path of an existing file.
A write whose identity exists at another path raises `ConflictError`; a rename goes through `rename_file`.
On SQL, the identity primary key raises the violation that `StoreErrorsTranslatedWhereRaised` translates; on MongoDB, the upsert matches on identity and path, so a record with a known identity and a new path collides on the identity index.

**Rationale:** the stores disagreed (MongoDB moved the file; SQL raised a driver error), and the protocol already says the caller does not change the path through `put_file`.
Refusing is the behavior both families can give with one statement.

**Alternatives considered:**

- Let `put_file` move the file: duplicates `rename_file` without its conflict and trash rules.

### Decision: AtomicBlobPut

**Chosen:** the local blob store writes the bytes to a temporary file in the target directory, syncs it to disk, renames it onto the content-hash path with `os.replace`, and then syncs the directory.
Without the syncs, a power loss after the put returns can leave the rename on disk ahead of the bytes, and a short file at the hash path then reads as a complete blob that no later put replaces; the syncs cost one disk flush per new blob.
S3 already stores an object only when the upload completes.
The cache layer stores its copy only after the wrapped store's put returns.

**Rationale:** a rename within one directory is atomic on POSIX file systems, so `exists` sees either no file or the whole file.
A leftover temporary file never answers `exists` or `get`, because its name is not a content hash, and `list_hashes` skips it, because its name starts with `.`; otherwise `repair_blob_registry` would report it as an unregistered blob.
A failed put removes its temporary file; a process that dies mid-put leaves one, which nothing reads.

**Alternatives considered:**

- Write in place and verify the hash on read: costs a hash on every read and still answers `exists` wrongly.

### Decision: UtcTimestampsInModels

**Chosen:** one annotated datetime type rejects a value with no timezone (`ValueError`) and converts an aware value to UTC; every datetime field of the public models uses it (`FileMeta`, `VersionMeta`, `Permission`, `AuditEvent`, `Namespace`, `Principal`, and the GC and index models).
`FindPredicates` applies the same check in its constructor.
A store row mapper parses stored datetime text with one helper that reads offset-less text as UTC before it builds a model.

**Rationale:** the models are the one place every datetime passes through, on the way in and on the way out, so the rule cannot be bypassed by a direct store call.
The read-side rule exists only for rows that ai-vfs did not write: every timestamp ai-vfs writes carries `+00:00`, so reading offset-less stored text as UTC changes no value ai-vfs produced, while refusing it would make such a row unreadable.
A caller's argument is never read as UTC; only stored text is.

**Alternatives considered:**

- Validate in each VFS method: misses direct store callers and read-back values.
- Refuse offset-less stored text: a row written by an import tool would fail every read of its file.

### Decision: RollbackToTombstoneTakesTheDeletePath

**Chosen:** `rollback` checks `write` on the path first, as today, then loads the target version.
If the target is a tombstone, it raises `NotFoundError` when the file's current version is a tombstone, then checks `delete` on the path, then publishes a version shaped as `delete` publishes it (`is_tombstone`, empty `content_hash`, size 0, empty `search_meta`) with `parent_version_id` set to the target.
It skips blob registration and search-artifact propagation, which have no content to act on.
The audit event is the rollback event, with a `deletion` flag in its detail.

**Rationale:** the surveyed systems return a file to a deleted state with a new delete authorized as a delete; requiring `delete` stops a principal with only `write` from deleting through `rollback`.
Raising `NotFoundError` for a file that is already deleted matches `delete` (file-operations `DeleteCreatesTombstone`).
One rollback event keeps one event per operation, and the flag lets a reader find deletions.
`parent_version_id` records the version restored, as it does for a content rollback.

**Alternatives considered:**

- Refuse a rollback to a tombstone: leaves no way to return a file to a deleted state at a chosen version, which operation-journal's undo needs.
- Emit a delete event as well as a rollback event: two events for one operation, and an audit reader counts the operation twice.

### Decision: DeleteOfDeletedRefused

**Chosen:** `delete` raises `NotFoundError` when the file's current version is a tombstone, before it publishes.
When the publish loses a race (the conditional pointer update fails) and the retry finds a tombstone, the retry raises `NotFoundError`.

**Rationale:** a deleted file reads as absent, so a second delete is a delete of an absent file, which POSIX `rm` refuses with `ENOENT`.
The retry path is the second write-site of this rule: two concurrent deletes must give one tombstone and one `NotFoundError`.

**Alternatives considered:**

- Idempotent delete (a no-op, or another tombstone, as S3 does): hides a caller's stale view, and an agent's shell knowledge expects `rm` of a missing file to fail.

### Decision: TierConfigValidatedAtLoad

**Chosen:** the rules live on the models, and the configuration applies them by building the policy.
`RetentionTier` refuses a `max_age` or a `keep_every` that is zero or negative; `RetentionPolicy` refuses tiers whose `max_age` values do not strictly ascend; `VFSConfig` builds a `RetentionPolicy` from `retention_tiers`, so a bad tier list fails when the configuration loads.
Each raises `ValueError` (pydantic's `ValidationError` is a `ValueError`).
A positive `max_age` was decided with the user on 2026-10-19: a `max_age` of zero or less makes an empty band, so every version past it is reclaimed except the first and current.
Putting the rules on the models was decided with the user on 2026-10-19: a policy built in code is refused as the configuration is, which goes beyond the requirement's "when it loads".
Nothing reads `Namespace.retention_policy` back today; when a reader is added, a stored policy that breaks these rules will fail to load.
GC builds the tier policy without `max_recent_versions`.
The tier evaluator computes a version's age as `max(now - created_at, 0)`.

**Rationale:** a zero `keep_every` aborted the sweep with `ZeroDivisionError`, and an unsorted list silently kept fewer versions than configured; refusing at load surfaces both before any GC runs.
A writer whose clock runs ahead of the GC host stamps versions in the future; age zero places them in the newest tier, which keeps them, where a negative age placed them outside every tier and made them reclaimable.

**Alternatives considered:**

- Sort the tiers instead of refusing them: guesses the operator's intent.
- Apply `max_recent_versions` as a cap under tiers: contradicts the requirement that tiers replace the count rule, and an operator who sets tiers expects time-based retention.

### Decision: ReindexScopeNormalized

**Chosen:** `reindex` converts its scope to directory form (`dir_prefix`) before it queries the store and before it builds the resume-cursor key.
The freshness check skips a file whose current artifact under the serving profile has status `unsupported` for the version's `content_hash`, and re-derives one with status `failed`.

**Rationale:** search already normalizes its scope this way (search `SearchResultPaging`), and one normalized key makes `/src` and `/src/` resume together.
An `unsupported` artifact records that the content cannot be decoded, which does not change while the content does not; a `failed` artifact can come from a temporary error.

**Alternatives considered:**

- Normalize inside each store: two places to keep in step, and the cursor key is built in the VFS.

### Decision: GrantOperationsValidated

**Chosen:** `grant` checks its operations against the operation set that `require_permission` uses, before the admin check, and raises `ValueError` naming each unknown operation.

**Rationale:** one operation set and one error for both calls; checking before the admin check means a malformed call fails the same way for every caller and touches no storage.

### Decision: DirectoryArgumentsNormalized

**Chosen:** `VFS.list` converts its directory to directory form before it calls the store, for the recursive and the non-recursive listing alike, and the store's trash rule reads the normalized value.
The store methods that take a directory prefix (the recursive listing, `list_files_for_reindex`, `rename_dir`) document that they expect directory form.

**Rationale:** of every code path that treats a path as a directory, only the recursive listing and `reindex` passed the raw string; normalizing at the VFS fixes both without changing the store protocol.

**Alternatives considered:**

- Add the slash inside each store: the VFS is the boundary that sees both forms.

## Architecture

```text
caller ── VFS method ──────────────────────────────── store
           │ normalize directory (dir_prefix)            │ one-statement JSON key update
           │ validate grant operations                   │ constraint → VFS error
           │ rollback: write → target → (tombstone:      │ put_file keeps path
           │   deleted? NotFound; delete check;          │ blob: temp file + os.replace
           │   tombstone version, no blob, no search)    │
           │ delete: current tombstone? NotFound         │
models ── UTC datetime type (reject naive, convert aware); row mappers read stored text as UTC
GC ────── tiers validated at config load; age = max(now - created_at, 0); no count rule
```

## Risks

- **Breaking behavior for callers**: `delete` of a deleted file, `grant` with an unknown operation, and a naive datetime now raise where they succeeded or failed differently.
  Mitigation: CHANGELOG entries marked as breaking changes, with the error each call now raises.
- **A reindex in progress loses its resume position**: a cursor stored under a scope without its trailing slash is keyed differently after normalization, so that reindex starts again from the beginning.
  Mitigation: a restart repeats work but changes no result; the CHANGELOG notes it.
- **A custom store sees new obligations**: the protocol now requires `DestinationExistsError`, `ConflictError` for an identity at a new path and for a reused grant identity, and UTC datetimes.
  Mitigation: a CHANGELOG entry marked as a breaking change lists them for store authors.
- **Rows written outside ai-vfs**: offset-less stored datetime text is read as UTC, which is wrong if that tool wrote local time.
  Mitigation: ai-vfs never writes such text; the read rule is stated in the store docstrings.
- **Stored timestamps that do not end in `+00:00`**: a read converts them to UTC, but the stores order versions by the stored text, so the GC sweep's `(created_at, version_number)` keyset compares such text as a string.
  A row written outside ai-vfs without an offset, or a row a direct store caller wrote at another offset before this change, can sort out of time order; on MongoDB a resume position never equals offset-less text, so a sweep that resumes at that instant skips that row until the next sweep.
  Mitigation: every timestamp ai-vfs writes after this change is `+00:00` text; the VFS itself always wrote UTC, so only direct store callers or other tools could have written such rows.
  No migration rewrites existing rows.
- **A refused write inside a caller's PostgreSQL transaction ends that transaction**: when `put_file` or `set_permission` raises `ConflictError` or `DestinationExistsError` inside `transaction()`, PostgreSQL has aborted the transaction, so the next statement in the block fails, where SQLite continues; `set_name` already behaves this way.
  Mitigation: no VFS operation catches these errors and continues inside a transaction; the error ends the operation and the block rolls back.

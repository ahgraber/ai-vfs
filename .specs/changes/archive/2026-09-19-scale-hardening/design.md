# Design: Scale hardening

## Context

- Library-first SDK; several app replicas embed the VFS and share one metadata store and one blob store.
  There is no coordinator process, so every cross-replica guarantee must come from the metadata store.
- Two backend families behind one protocol at the weakest-common-denominator floor: multi-document atomicity is a relational bonus; single-document CAS is the floor.
  Every mechanism below has a relational form and a document form, and the document form is allowed to be "partially applied, never lossy".
- The SQL base adapter today holds one connection and one `asyncio.Lock`; `transaction()` depends on that (`ContextVar` re-entry).
  The GC no-interleave guarantee and the CAS retry loop lean on that lock; both must be re-derived on database semantics before the lock goes.
- Content is addressed by BLAKE3 hash and shared across namespaces; `search_text_artifacts` is keyed by `(provider_key, params_hash, content_hash)`.
- Schema evolution is Alembic-owned (`migrations/versions/0001`, `0002`); `initialize()` still runs `create_all` for the dev profile.
- Governance: every schema change ships with a migration and a `MINOR` bump.

## Decisions

### Decision: FileIdentityColumn

**Chosen:** `files.id` (ULID) becomes the primary key; `(namespace_id, path)` becomes a unique constraint; `versions.file_path` is replaced by `versions.file_id`.
The public API keeps path arguments; `VFS` resolves path → `FileMeta` once per operation at the boundary.
`FileMeta` gains `id` and `former_path` (nullable; set only for trash entries).

**Rationale:** history follows the file for free — a rename touches one row and zero version rows.
Rollback, versions, and search identity all key on `file_id`, so they are unaffected by renames.
ULID keeps file ids time-sortable for debugging, consistent with `Namespace.id` and `VersionMeta.id` (`ULIDIdentifiers`).

**Alternatives considered:**

- Keep path identity and copy the version chain on move: O(versions) row rewrites per rename, not atomic on best-effort stores, and version ids would have to be re-minted or shared.
- Path identity with a "moved-to" pointer chain: history resolution becomes a chain walk; cycles and deletions complicate it; nothing simpler than a stable id.

### Decision: RenameIsPathCAS

**Chosen:** single-file rename is `UPDATE files SET path = :dst, parent_path = :dst_parent WHERE id = :id AND path = :src`.
Zero rows → `ConflictError`.
A unique-constraint violation on `(namespace_id, path)` → `DestinationExistsError`.
Subtree rename is the same statement over every live row whose `path` starts with the source prefix, in one `transaction()`, with occupancy checked per destination path before the first update.
A directory-style source (ending in `/`) requires a directory-style destination and a file source a file destination; a mismatch raises `ValueError`, since it would otherwise store a trailing slash in a file path or splice `/archive` and `a.md` into `/archivea.md`.
A directory-style source under `/.trash/` is rejected; trash entries are restored one file at a time (`MoveAuthorizedAsCopyAndDelete`).
On relational stores every move first locks all affected rows — sources and occupants — with `SELECT … FOR UPDATE ORDER BY id`, re-validates paths and occupancy under the lock, then updates; a serialization or deadlock error aborts and retries the whole transaction up to 3 times before surfacing `ConflictError`.
On the document family the per-file updates run in destination order; a failure leaves a prefix of the subtree renamed.

**Rationale:** the CAS on `path` gives the "concurrent rename loses cleanly" guarantee at the floor (single-document update with a filter).
The unique constraint is the occupancy check; no read-then-write race.

**Alternatives considered:**

- Application-side existence check then update: racy between check and write on every backend.
- Advisory lock per namespace for subtree moves: not available on the document family; unnecessary once the per-row CAS + unique constraint hold.
- Occupant-then-source update order without a lock order: two opposite `replace` moves deadlock on Postgres (Astra design review §3); the `id`-ordered pre-lock removes the cycle.

### Decision: TrashPrefixForDisplacedFiles

**Chosen:** a displaced occupant is re-pathed to `/.trash/<file_id>/<basename>` in the same transaction as the rename, `former_path` set to the path it held, `is_deleted` unchanged (a live occupant stays live; a tombstoned one stays tombstoned).
`_require_canonical` gains a reserved-prefix check: a caller-supplied target path under `/.trash/` for `write`, `copy`, or `move` destination raises `ValueError`.
`list_dir` and search enumeration add `NOT (path LIKE '/.trash/%')` unless the requested scope is at or below `/.trash/`.
Invisible pruning evaluates `former_path` (when set) instead of `path`, and so does the permission check of every operation addressed to a trash path (`stat`, `read`, `versions`, `move`), so a grant on `/.trash/` alone exposes nothing.
That check needs the entry, so a trash path the principal may not use raises the same `NotFoundError` as a missing one; distinct errors would reveal which entries exist.
Restore is an ordinary single-file `move` whose source is under `/.trash/`, tombstoned entries included; the move clears `former_path`.
A directory-form source under `/.trash/` is rejected (see `MoveAuthorizedAsCopyAndDelete`).

**Rationale:** discoverable through the shell verbs agents already use (bet #3); reuses `MoveFile`, path uniqueness (the id in the path guarantees it), and `InvisiblePruning` without new API surface.
Matches the desktop-trash convention every agent model knows.

**Alternatives considered:**

- Identity-addressed recovery API (`read`/`versions`/`move` by file id): correct but invisible to shell verbs; an agent would never find or restore a displaced file on its own.
- Tombstone the occupant with no path: retained but unreachable except through the audit log; fails the reversibility bet in practice.

### Decision: MoveAuthorizedAsCopyAndDelete

**Assumption made explicit:** grants are path prefixes, so a file's protection depends on its path, and a move changes which grants govern the file.
POSIX avoids this because permissions are attributes of the file; here they are not.

**Chosen:** a move is allowed only where the principal could copy and delete each file itself, so a move grants no capability beyond read, write, and delete.
A directory move requires read and delete on every path under the source prefix and write on every path under the destination prefix, decided from the principal's grants alone: the rule governing the prefix must allow the operations, and no narrower rule below it may take any away.
Otherwise the whole move is refused with `PermissionDeniedError` and nothing changes.
The decision does not depend on which files exist, so a refusal reveals nothing about files the principal cannot read; repeated attempts can reveal where the principal's own grants narrow, which is policy, not content.
Trash entries are governed by their former paths, which a grants-only check cannot see, so a directory-form source under `/.trash/` is rejected and entries are restored one file at a time.

**Rationale:** a directory is never split, and no file changes hands without a principal that could already read and delete it.
The refusal is conservative: it applies even when the restricted area is empty.

**Alternatives considered:**

- Move only the files the principal can read: no leak, but a less-privileged principal splits a directory that other principals see whole.
- Refuse per file present: less conservative, but the refusal reveals that an unreadable file exists under the prefix.
- Grants attached to file identity (the POSIX model): directory moves keep every file's protection and never need refusal, but it replaces the access-control model and its grant administration; a separate change if the product wants it.

### Decision: ReviveOnWrite

**Chosen:** `write` resolves the path's owner including tombstoned files.
If the owner is tombstoned, the write clears `is_deleted` and appends version `current + 1`.
A new file is created only when no row owns the path.

**Rationale:** preserves today's observable behavior (`versions(path)` shows the whole chain across a delete) and keeps "one owner per path" simple.

**Alternatives considered:**

- New identity on re-create: the old chain becomes unreachable by path; a regression from today's behavior.

### Decision: BlobClaimFence

**Chosen:** table `blobs(content_hash PK, first_seen_at, last_touched_at, reclaim_owner NULL, reclaim_expires_at NULL)`.
Every step below that changes the row is a single-row conditional update (the floor primitive on both families); on relational stores the version transaction additionally holds the row lock.
The `reclaim_*` pair is a **durable fence**: it is committed before any destructive step and survives a later transaction abort, so a writer never has to infer deletion from a side effect.

Write path:

1. **Touch** (autocommit): `INSERT … ON CONFLICT DO UPDATE SET last_touched_at = now()` **conditioned on** `reclaim_owner IS NULL OR reclaim_expires_at < now()`.
   If the condition fails (a live fence), wait with backoff until the row is gone or the fence has expired, then retry the touch — the retry re-creates the row if GC removed it.
   The wait is bounded by a 5 s budget, after which the write raises `ConflictError`: a live fence normally clears within one blob delete, and it lasts to its ttl only when the GC worker died, which a write call should not block on.
   If the fence has expired, the touch also clears `reclaim_*` (takeover).
2. `blob.put(hash, bytes)` (idempotent).
3. Inside the version `transaction()`: **re-touch with the same condition** (on relational stores this statement also takes the row lock).
   If the condition fails or the row is absent, abort the transaction and go back to step 1 — GC took the hash between steps 1 and 3; the retry re-registers and re-puts.
   Then `index_text`, `put_version`, commit.

GC path, per batch of N candidates selected set-wise (`blobs` anti-join `versions`, `last_touched_at < now() - grace`, no live fence):

1. **Claim** (autocommit CAS): set `reclaim_owner = me, reclaim_expires_at = now() + ttl` **where** `last_touched_at < now() - grace AND (reclaim_owner IS NULL OR reclaim_expires_at < now())`.
   Zero rows → a writer touched it or another sweep owns it; skip.
2. Re-check `versions` references; if referenced, clear the fence and skip.
   No row lock is taken here: the fence from step 1 already excludes writers, because a writer's touch and in-transaction re-touch are both conditioned on no live fence.
3. Verify `reclaim_owner = me AND reclaim_expires_at > now()` (and renew), then `blob.delete(hash)` with a short call timeout; a lost fence or a timeout skips the hash.
4. In one `transaction()`, verify and renew again, then delete the hash's text artifacts.
   On a relational store the renewal locks the registry row until the delete commits, so a writer's touch waits and then meets a live fence: a GC worker stalled at this step, however long, cannot delete text a writer published.
   On the document family `transaction()` is best-effort, so a worker stalled past its fence between the renewal and the delete can still remove text a writer just indexed (see Risks).
   Text goes only after the bytes, so a hash abandoned at any earlier step keeps its text: a copy or rollback that finds the bytes (it checks them after its touch) also finds the text its propagated artifact names.
5. Delete the `blobs` row **where** `reclaim_owner = me`; a zero-row result means a writer took over after expiry — nothing further.

Grace window default 24 h (`gc_blob_grace_seconds`); fence ttl default 5 min (`gc_claim_ttl_seconds`), renewed per step.

**Rationale:** the registry makes orphan detection a set-based query with no blob-store enumeration.
The fence is what a writer tests, and it is durable and explicit: an aborted GC transaction leaves it in place (the writer waits or takes over and re-puts), and a Mongo writer holding a fresh touch excludes a GC claim because the claim's CAS re-evaluates the grace predicate atomically.
A writer stalled beyond the grace window fails its in-transaction re-touch if GC has claimed, and re-registers; it never publishes against a fence.
Two writers of identical content coexist: touches only extend `last_touched_at`; neither needs an exclusive claim.

**Assumption the guarantee rests on:** a GC worker performs no destructive step after its fence expired.
Steps 3–5 check the fence immediately before acting and the blob delete has a short timeout, so the residual window is "fence expires during an in-flight delete call" — bounded by that timeout and made negligible by ttl ≫ timeout.
This is the same class of assumption as the sweep lease; it is stated in Risks.

**Alternatives considered:**

- Row-recreation test (`first_seen_at` comparison) instead of a fence: an aborted GC transaction after the S3 delete restores the row unchanged and the writer publishes against a missing blob (Astra design review §1).
- Idempotent `blob.put` under the row lock on every write: closes the abort case but costs an S3 round trip per write and still needs a fence against a paused deleter.
- Grace window only, no fence: a writer stalled beyond the window, or an orphan revived during deletion, still loses (Astra F-6).
- Reference counting on `blobs`: eager counts drift under partial failures on best-effort stores; the spec already rejects eager counts for text artifacts.
- Blob-store-side generational GC (S3 lifecycle + tags): not available on the local FS store; couples correctness to a vendor feature.

### Decision: GCLeaseAndCheckpoints

**Chosen:** table `gc_leases(name PK, owner, expires_at)`; acquire with a conditional update (`expires_at < now() OR owner = :me`); renew every lease/3; release on completion.
Every sweep takes the same lease, `gc:*`, whatever its namespace scope, because every sweep also runs the global blob phase.
Table `gc_progress(name PK, cursor)` records, for retention GC, the last processed file and, when a unit stopped inside one file's history, the last version processed there; and the last processed `content_hash` for blob GC.
Cursors are JSON arrays, so they store in any text column.
Batch size N = 1000 for candidate selection and for `delete_versions` statements.
A unit is bounded in versions, not files: `list_reclaimable_versions` returns at most N versions and visits at most N files per call, stopping inside a long history when it must; the tier path reads a file's history from `iter_versions_for_gc` in ascending `(created_at, version_number)` order, evaluates it as a stream (one window key of state), and deletes and checkpoints every N versions read.
A tier sweep resumed inside a file starts a fresh window there, which can keep more versions than an uninterrupted sweep, never fewer.
The lease is checked before each unit and renewed once a third of its lifetime has passed, and renewed again after each page.

**Rationale:** one owner per sweep at the floor (conditional single-row update); bounded statements stay under bind-parameter limits; a killed sweep resumes from its cursor.

**Alternatives considered:**

- External scheduler/leader election: not a library concern; the store is the only shared component.

### Decision: IndexProfileRecordAndDualAcceptance

**Chosen:** table `index_profiles(provider_key PK, serving_params_hash, accepted_params_hashes JSON)`.
The `NativeTextSearch` capability exposes `accepted_params_hashes()`; `SearchArtifact.is_usable` takes the accepted set.
Migration runbook: `vfs.index_profile_migrate(provider, new_hash)` sets serving = new, accepted += old; writers index under serving; `reindex` (resumable, see below) repairs; `vfs.index_profile_retire(provider, old_hash)` removes it from the accepted set and deletes the text artifacts stored under it.
Rollback/copy propagation: if the source artifact's `params_hash` is not accepted, read the blob and `index_text` under serving inside the version transaction.

**Rationale:** no manifest-shape change; the accepted set is the whole migration state.
The derive-on-propagate path is rare (rollback to a pre-migration version after retirement), so reading the blob there is acceptable and simpler than reusing `raw_text` across profiles whose extractor may differ.

**Alternatives considered:**

- Generation-scoped index with dual writes and atomic flip: cleanest, but a manifest and lifecycle data change that small-to-mid scale does not need.
- Maintenance window: rejected by the user; rolling upgrades must keep search up.

### Decision: ResumableReindex

**Chosen:** `reindex` walks files keyset-ordered by `file_id` within the scope, in batches of 200, and records `(namespace_id, scope, serving params_hash, last_file_id)` in `reindex_progress` after each batch; a re-run with the same key resumes from the cursor; completion deletes the row.
The serving `params_hash` is part of the key because a position is valid only for the profile it was indexing toward: after the serving profile changes, files before the position may be stale again.

### Decision: ParentPathColumnAndPaging

**Chosen:** `files.parent_path` (text, maintained on every path write) with index `(namespace_id, parent_path)`; non-recursive `list_dir` is an equality query.
Recursive listing uses `path LIKE :prefix ESCAPE '\'` with index `(namespace_id, path text_pattern_ops)` on Postgres (`text_pattern_ops` makes the prefix `LIKE` index-eligible under non-C collations).
Cursor pagination on `list`: `limit` (default 1000, max 10 000) and `cursor` (opaque, base64 of the last key) become the store's keyset bound, so work scales with the page.
The store applies the principal's compiled visibility predicate (`AggregatePermissionEvaluation`) inside the page query, so the last key is always an entry the principal was shown and the cursor cannot name a hidden path.
On SQLite, whose `LIKE` folds ASCII case, prefix matches compile to `GLOB` instead, so `/notes/` never matches `/NOTES/`.
`search` accepts the same two arguments as a **response bound only**: the pipeline evaluates the whole scope (enumeration, pruning, current-version fetch, provider pass), then sorts the full result (REGEX/GLOB/FIND by path; FULLTEXT by `(score DESC, path)`) and returns a window.
The work-bound search pipeline is deferred to a follow-up change (proposal Open Questions); until then the `search_candidates` metric reports the pruned scope size, which is the honest cost signal.
`parent_path` is a derived column, not a directory entity; the POSIX-semantics change may later promote it.

### Decision: SearchReturnShapeDeferred

**Chosen:** `vfs.search` and `Session.search` keep a union return in this change: a bare `list[SearchResult]` when the caller passes neither `limit` nor `cursor`, and `(results, next_cursor)` when either is passed.
`list` is always `(entries, next_cursor)`.
The divergence is deliberate and temporary: `2026-09-19-unified-paging` replaces both with one `Page` envelope, so no caller-facing shape from this change survives it.

**Rationale:** `search`'s `limit` is a response bound while `list`'s is a work bound (`ParentPathColumnAndPaging`).
Giving both the same signature and return shape now would present two operations with the same contract and different cost.
The union is a visible seam; the follow-up removes it together with the cost difference.
The sandbox verbs (`grep`/`find`/`glob`) take no paging arguments here for the same reason: they are rebuilt in the follow-up as the `Page` dict under the sandbox ceiling, and building a bare `limit` first would be done twice.

**Alternatives considered:**

- Collapse to always-tuple now: hides the cost difference behind an identical signature; second churn when `Page` lands.
- Add `limit`/`cursor` to the `fs_ops` verbs now: pre-empts the bash-builtin decision (no paging flags) already taken for the follow-up, and is built twice.

### Decision: AggregatePermissionEvaluation

**Chosen:** a pure function `visible_paths(rules, candidates) -> set` shares its matching logic with `check_permission` (`_prefix_matches`, longest prefix wins).
`list` and `search` fetch the principal's rules once and evaluate in memory.
The straggler check in `_native_search` becomes one set-based query over the visible scope: the principal's rules compile to a SQL/`$regex` visibility predicate (a disjunction of allow-prefix terms each minus its more-specific non-read prefixes), joined with an artifact-identity predicate on the current version's `search_meta`.

**Rationale:** the equivalence scenario (`AggregatePruningMatchesPerPathCheck`) is what makes the predicate compiler verifiable against the per-path oracle.

### Decision: PostgresTrigramPrune

**Chosen:** move `_fts5_literal_from_pattern` to `vfs/search/_literal.py`; Postgres `_regex_search` adds `AND raw_text LIKE '%' || :lit || '%'` when a mandatory literal of ≥ 3 chars exists (served by the existing `gin_trgm_ops` index), fetches candidates in chunks of 500 hashes, and keeps in-process RE2 line verification.
Add an expression index `gin(to_tsvector('simple', raw_text))` in the migration for FULLTEXT.

### Decision: PooledConnections

**Chosen:** `SQLMetadataStore` drops the held connection and lock.
`_operation()` runs `async with self._engine.begin() as conn` unless a transaction is bound to the **current task** for **this store**; `transaction()` opens `engine.begin()` and binds `(owner_task, store, connection)` in the `ContextVar`.
The store is part of the key because one task may hold transactions on several stores; a call to one store never runs on another store's connection.
Because `asyncio.create_task` copies the context, a child task inherits the binding; `_operation()` therefore checks `asyncio.current_task() is owner_task` and, when it is not, opens its own connection rather than sharing the parent's transaction (Astra design review, `PooledConnections` limit).
Postgres pool: `pool_size=10, max_overflow=10` (config).
SQLite keeps `pool_size=1`; it remains serial by nature and is the dev profile.

**Rationale:** every invariant that leaned on the process lock now leans on a row lock (`BlobClaimFence`), a unique constraint (`RenameIsPathCAS`, `NoCASVersionCollision`), or a conditional update (`GCLeaseAndCheckpoints`).

### Decision: PackagedMigrationsCommand

**Chosen:** the Alembic scripts ship inside the package at `vfs/migrations` (resource form `vfs:migrations`), and the console script `ai-vfs-migrate` (`vfs.migrate:main`) upgrades the metadata database to head in-process, with no `alembic.ini`.
The command reads the database only from `AIFS_METADATA_STORE_URI`, which must be set, and converts it to the async driver URL the store uses; `mongodb://` exits with an error, because the document family has no schema migrations.
It passes the URL to `env.py` as the `database_url` config attribute, which `env.py` prefers over `ALEMBIC_DB_URL` and `sqlalchemy.url`.
A database that holds store tables but no `alembic_version` is refused unchanged, with the manual steps: verify the schema against `0002_search_text_artifacts` (including the `pg_trgm` extension and index), stamp that revision from a checkout, rerun.
The root `alembic.ini` stays for developers (`alembic revision`, autogenerate) and points at `vfs:migrations`.
`REQUIRED_SCHEMA_REVISION` stays a constant, pinned to the scripts' head by a test, so startup does not load the scripts.

**Rationale:** a separate migrate step run before the server starts is the pattern of Airflow (`airflow db migrate`), Superset (`superset db upgrade`), and Prefect (`prefect server database upgrade`); those read the database from the application's configuration, not an argument.
Requiring the variable avoids silently migrating the config default `sqlite:///./aifs.db` when an operator meant PostgreSQL; having no URL argument keeps passwords out of the process list and shell history.
The config attribute avoids ini interpolation, which rejects the `%` of a URL-encoded password, and stops a stray `ALEMBIC_DB_URL` from pointing the command at another database.
Unstamped databases exist only from pre-release builds, whose PostgreSQL startup ran `create_all` with a best-effort trigram index; a blind `stamp` would skip the 0003 and 0004 backfills, so adoption stays a verified manual step.

**Alternatives considered:**

- A `--url` argument (MLflow's `mlflow db upgrade <url>`): puts the password in `ps` output and shell history.
- Automatic adoption of unstamped databases: needs schema comparison for a population of pre-release development databases only.
- `downgrade`, `current`, and offline `--sql` subcommands, or a public Python API: not needed for the upgrade path; integrators can call Alembic's `command.upgrade()` with `vfs:migrations`.

The plan was debated with Codex (gpt-6-sol) on 2026-09-25; the required-variable rule, the config attribute, the refusal of unstamped databases, and the installed-wheel test came from that review.

## Architecture

```text
write(path, bytes)
  resolve owner by path ──► files (id, path, parent_path, former_path, is_deleted)
  blobs.touch(hash) [CAS: no live fence; wait/takeover otherwise]
    ──► blob.put(hash) ──► [txn] blobs.re-touch (same CAS; fails ⇒ restart from touch)
                                 index_text
                                 put_version(file_id, n+1)
                                 commit
move(src, dst, replace)
  [txn] occupant? ── replace ──► UPDATE occupant path=/.trash/<id>/<name>, former_path=dst
        UPDATE files SET path=dst WHERE id=F AND path=src   (unique violation → DestinationExists)
        audit(move: files[], displaced[])

GC sweep (one owner, gc_leases)
  candidates = blobs ⟕ versions WHERE no ref AND last_touched < now-grace   (batch N, cursor)
  per hash: claim fence (CAS on grace + no live fence)
            ── [txn] recheck refs ── delete text ── commit
            ── verify fence ── blob.delete (short timeout)
            ── delete row WHERE reclaim_owner = me

search(scope, query, principal, limit, cursor)
  rules = permissions(principal)                     (one fetch)
  stragglers = COUNT(current versions in visible(scope) with artifact ∉ accepted)   (one query)
  candidates = native index (trigram prune / tsvector) ∩ visible(scope)             (paged)
  verify in-process (RE2) ── page ── results
```

## Risks

- **Migration of `files` PK and `versions.file_path`**: a multi-step Alembic migration (add `id`, backfill, add `versions.file_id`, backfill by join, swap constraints, drop `file_path`).
  Migration plan: take a database backup, rehearse `alembic upgrade 0005_postgres_indexes` on a production-shaped copy, verify that every `versions.file_id` joins to `files.id` and that file/version counts are unchanged, then schedule a maintenance window for the Postgres constraint swap.
  Deploy application version 0.1.0 only after the migration reaches head.
  Rollback restores each version's path from its owning file's current path, so rollback after any rename is lossy; restore the pre-migration backup instead when historical paths must be preserved.
- **Best-effort stores leave subtree/replace moves partially applied.**
  Mitigation: the contract says so; the audit event lists what completed, marked `partial`; callers re-resolve.
- **Trash growth**: nothing reclaims trash entries until tombstone-expiry policy exists (audit C1).
  Mitigation: `find` can enumerate `/.trash/` by age; flagged as the next change.
- **Postgres index eligibility of prefix `LIKE`** depends on `text_pattern_ops`; a deployment with a pre-existing plain index will seq-scan.
  Mitigation: the migration creates the `text_pattern_ops` index; `EXPLAIN` is part of the benchmark task.
- **Grace window vs. clock skew across replicas**: `last_touched_at` is written with the writer's clock.
  Mitigation: every registry, fence, and lease timestamp is written and compared with the database clock (`clock_timestamp()` on Postgres, `$$NOW` on MongoDB), never the app clock.
- **A GC worker paused past its fence expiry** could issue the blob delete after a writer took over and re-put (Astra design review §1/§4).
  Mitigation: the fence is verified immediately before the delete, the delete call has a short timeout, and `gc_claim_ttl_seconds` ≫ that timeout; the residual window is one in-flight call.
  Stated as an operational assumption.
  The text delete has no such window on relational stores (it shares a transaction with the fence renewal); on the document family a worker stalled past its fence between renewal and text delete can remove text a writer just indexed, and the version then fails loud as a straggler until `reindex`.
- **Deadlock on concurrent moves** (opposite `replace` renames, overlapping subtree moves).
  Mitigation: `id`-ordered pre-lock of every affected row and a bounded whole-transaction retry (`RenameIsPathCAS`).
- **SQLite stays serial** after pooling; acceptable for the dev profile, stated in docs.
- **Straggler predicate compiler** is the one new piece of non-trivial logic; if the compiled SQL and the per-path oracle disagree, results leak or fail loud spuriously.
  Mitigation: property test the compiler against `check_permission` over random rule sets and paths (`AggregatePruningMatchesPerPathCheck`).

## Verification notes

Cross-replica scenarios (`PublishDuringSweepNeverLoses`, `ReviveDuringSweepNeverLoses`, `OnlyOneSweepAtATime`, `SecondSweepRefusedWhileLeaseHeld`) are testable without multiple processes: two `VFS` instances over the same Postgres and blob store in one test, with the interleaving forced by holding the GC transaction open at a checkpoint.
They run in the Postgres integration leg (`podman compose`), not the SQLite unit leg.
No verification waivers are requested.

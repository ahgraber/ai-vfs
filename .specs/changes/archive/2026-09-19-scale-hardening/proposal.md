# Proposal: Scale hardening — stable file identity, no-loss GC, dual-profile index freshness, bounded list/search

## Intent

The 2026-09-18 feasibility audit (`._scratch/feasibility-audit/REPORT.md`) found no core contract that must be redesigned for small-to-mid enterprise scale, but it found four places where the specs promise less than the north star needs, or accept a loss the north star forbids, and five implementation defects that make the current code unusable at 10^5–10^6 files per namespace.

- `MoveFile` says "Version history is not transferred", so after an agent reorganizes a knowledge base every file's history lives under a name that no longer exists.
  Bet #2 (reversibility) does not survive a rename.
- `NativeTextSearchStorage` accepts a GC race "at PoC scale" that deletes the bytes of a live version.
  A plain first write also races GC, because the blob is stored before any reference to it exists.
  Bet #2 is violated by the reclamation process itself.
- `ColdIndexFailsLoud` plus a single `params_hash` per provider make every index-profile change a search outage for the duration of an unresumable, sequential `reindex`; `SearchMetaReindex` then re-introduces stale artifacts on rollback.
- `list` and `search` have no pagination and enumerate the whole scope — one permission query and one version query per file — before the index is consulted; every metadata operation in a process serializes on one connection; Postgres native regex transfers the whole in-scope corpus to the app.

This change fixes the four contracts and schedules the five defects so that a target-scale benchmark (10^5 files, 20 concurrent agents, Postgres + S3) can be run honestly.

## User Stories

### Story: history-survives-reorganization

As a builder embedding agents into a product, I want a file's version history to follow the file through renames, so that after an agent reorganizes a knowledge base I can still answer "what did the agent do to this file, and can I undo it" for every file under its current name.

### Story: no-accidental-clobber

As an operator, I want a rename onto an occupied path to be refused unless the caller explicitly asks to replace the occupant, so that a non-deterministic writer cannot take another file's name by accident.

### Story: no-content-loss-from-gc

As an operator, I want garbage collection to never delete content that any retained version references or that a write is in the middle of publishing, so that reversibility holds while tens of agents write continuously and GC runs on a schedule across several replicas.

### Story: search-stays-up-through-index-upgrades

As an operator, I want search to keep answering while an index-profile migration is in progress, and a rollback or copy to never re-break a repaired index, so that upgrading the search stack is a background job and not an outage.

### Story: rename-from-the-sandbox

As a builder running code-mode agents, I want `Path.rename` and `mv` inside the sandbox to rename a file or a subtree on the governed VFS with the same refuse-unless-replace contract as `vfs.move`, so that ordinary Python and bash written by an agent works without a bespoke tool and without a second definition of rename.

### Story: enterprise-scale-listing-and-search

As a builder, I want `list` and `ls` over a namespace of 10^5–10^6 files to cost in proportion to the page, not the scope, and native `grep`/`search` to read stored text in proportion to the candidates the index selects, so that agents can use shell verbs on an enterprise corpus without a per-query full scan.

Search's metadata cost (scope enumeration, permission pruning, current-version fetch) is still proportional to the scope in this change; a work-bound search pipeline is a named follow-up (see Open Questions).

### Story: bounded-search-responses

As a builder calling `vfs.search` or `Session.search`, I want a search to return at most a requested number of results with a cursor for the rest, so that a broad match set does not flood the caller.

The sandbox verbs (`grep`, `find`, `glob`) do not take a caller-requested bound in this change; that surface is delivered by `2026-09-19-unified-paging` under its `bounded-sandbox-output` story.

## Scope

Capabilities are listed in build-dependency order; the same order is used in `design.md` and `tasks.md`.

**In scope:**

- **storage** — `MetadataStoreProtocol`: file identity (`File.id`) as the key for version CRUD; `list_dir` with cursor pagination; a blob reference registry that records a content hash before its bytes are stored and lets GC find orphans without enumerating the blob store; a GC lease so at most one owner sweeps at a time; the index-profile record that names the serving profile and any profile still accepted as fresh.
  `MetadataCASSemantics`: the rename CAS.
  `NativeTextSearchStorage`: remove the "accepted at PoC scale" clause; state the no-loss guarantee in mechanism-neutral form.
- **file-operations** — `ULIDIdentifiers`: add `File.id`.
  `MoveFile`: history follows; rename is a single identity-preserving operation; a directory-style source renames every file under the prefix as one operation; an occupied destination is refused unless `replace` is set; `replace` displaces the occupant to a reserved `/.trash/<file_id>/` prefix, live and restorable by an ordinary move.
  `TrashPrefix` (new): the reserved prefix, rejection of direct writes into it, exclusion from root-scoped list/search, restore by move.
  `WriteCreatesVersion` / `DeleteCreatesTombstone`: a write to a path owned by a tombstoned file revives that file and continues its chain.
  `CopyFile`: copy creates a new identity (unchanged semantics, restated against identity).
  `ListDirectoryContents`: pagination.
- **versioning** — `VersionGarbageCollection`: the no-loss guarantee (referenced or pending content is never reclaimed), single-owner sweep, bounded work.
  `SearchMetaReindex`: propagation re-derives a stale-profile manifest under the serving profile instead of copying it; `reindex` is resumable.
  `RollbackCreatesNewVersion` / `VersionHistoryQuery`: restated against identity (path resolves to the file).
- **search** — `SearchArtifactEnvelope` / `ColdIndexFailsLoud`: an artifact is fresh when its `params_hash` is the serving profile or a profile the index-profile record still accepts; `ReindexRequiredError` only for artifacts outside that set.
  Bounded search responses: a maximum result count and cursor (a response bound; the search still evaluates its whole scope).
  Replace the "zero blob reads" cost metric with "bytes read from any store".
- **access-control** — `InvisiblePruning`: delete the "Deferred (perf)" note; pruning cost is stated as proportional to candidates.
- **observability** — `MoveAudited`: a move records `file_id`, `src_path`, `dst_path`, and (with `replace`) the displaced occupant's identity, former path, and trash path; there is no destination version.
  A subtree move is one audit event listing the files renamed.
- **execution** — `FsPortContract`: the FS-port exposes `move(src, dst, replace)` with the `vfs.move` contract.
  `MontyNativeFilesystemMount`: the sandbox's one rename verb, `Path.rename`, maps to the refusing form; the interpreter provides no `Path.replace`, `os.rename`, or `os.replace`, so the replacing form is reachable only through `FsPort.move(replace=True)` and `mv -f`.
  `JustBashProvider`: `mv` maps to the refusing form and `mv -f` to the replacing form.
- **session** — `SessionListAll` (new): `Session.list_all` follows `list` cursors to the last page, for callers that need a whole scope.
- **In-spec implementation tasks (no contract change):** pooled, task-bound metadata connections; one permission fetch per operation with in-memory evaluation; set-based current-version retrieval; a `parent_path` column so non-recursive listing is a query; Postgres trigram candidate prune and a `tsvector` expression index; batched, checkpointed GC with bounded delete statements.
- Alembic migrations and a `MINOR` version bump for every schema change above (governance: data-shape change requires a migration plan).

**Out of scope:**

- Document-family (Mongo/Cosmos) production search capability and a recoverable publication protocol for standalone Mongo (audit A1 — a north-star scope decision, not yet made).
- Multi-document transactions on MongoDB replica sets: the adapter's `transaction()` stays best-effort on every deployment, so Mongo moves follow the best-effort, never-lossy rule.
  A follow-up change owns this once the document-family decision is made.
- Tenancy model / tenant-scoped content keys (audit A2).
- Tombstone expiry and audit archival (audit C1); write-size cap and index-size ceiling (C2); permission administration plane — discovery, expiry, principal disable (C3); recording executed code in the `execute` audit event (C4); quotas.
- The rest of `2026-07-18-posix-filesystem-semantics`: real directory objects (`mkdir`/`rmdir` semantics, empty directories), symlinks, file modes, `utime`.
  The `parent_path` column added here is a derived query column, not a directory entity.
- Anchored editing.
- Benchmarks themselves; this change makes them possible.

## Approach

Mechanism parking lot; formalized in `design.md`.

**Identity.**
`files` gains `id` (ULID) as primary key with a unique constraint on `(namespace_id, path)`; `versions.file_path` becomes `versions.file_id`.
The public API keeps path arguments; the VFS resolves path → file at the boundary.
`move(src, dst)` is `UPDATE files SET path = dst WHERE id = :id AND path = :src` — a CAS on the path — so a concurrent rename of the same file loses cleanly.
An occupied destination surfaces as the unique-constraint violation and is raised as a distinct error.
`move(..., replace=True)` runs "displace the occupant to the trash prefix, then rename" in one `transaction()`; on best-effort stores the order makes a mid-operation failure leave the occupant in the trash and the source intact — recoverable, never lossy.
A write to a path whose `files` row is tombstoned clears `is_deleted` on that row and continues its version chain (revive).
Copy creates a new `files` row.
A directory-style source (`/notes/`) renames every `files` row under the prefix in one `transaction()` — a prefix rewrite over `path` and `parent_path`.
Each destination is checked for occupancy and `replace` applies per file.
On best-effort stores the per-file order is documented as partially applicable, never lossy.
`FsPort.move(src, dst, replace)` delegates to `session.move`.
Monty's `Path.rename` maps to `replace=False` (the sandbox has no replacing verb); just-bash `mv` maps to `replace=False` and `mv -f` to `replace=True`.

**No-loss GC.**
A `blobs` registry table keyed by `content_hash` with `last_touched_at` and a durable reclaim fence (`reclaim_owner`, `reclaim_expires_at`).
The write path touches the row _before_ `blob.put` and re-touches it inside the version transaction; both touches are conditional updates that fail while a live fence exists, so a writer waits for GC to finish (or takes over an expired fence) and then re-registers and re-puts.
GC selects candidates set-wise (no `versions` reference, `last_touched_at` older than a grace window, no live fence), claims each with a CAS that re-evaluates the grace predicate, deletes text artifacts in a transaction, verifies the fence, deletes the blob, then deletes the row only while it still owns the fence.
A `gc_leases` row (owner, expires_at) gives one owner per sweep; replicas that lose the lease skip.
Retention GC checkpoints by `(namespace_id, last file id)`; `delete_versions` batches ids.
`BlobEnumeration` stays in the protocol for a repair/consistency job but GC no longer depends on it.

**Dual-profile freshness.**
An `index_profiles` record per provider names the `serving` `params_hash` and a set of `accepted` previous hashes.
Freshness = artifact `params_hash` ∈ {serving} ∪ accepted.
A profile migration is: add new profile as serving with the old one accepted → writers index under serving → `reindex` (resumable: checkpoint per namespace by last file id, batch size N) → remove the old hash from accepted and delete the text artifacts stored under it (`index_profile_retire`).
Propagation on rollback/copy: if the source manifest's `params_hash` is not serving, re-derive the artifact under the serving profile — from the stored `raw_text` when the profiles differ only in derived representation, from the blob otherwise — before the new version is published.

**Bounded list/search.**
`parent_path` column (indexed with `namespace_id`) so non-recursive `list_dir` is an equality query; cursor pagination (`after_path`, `limit`) on `list_dir` and `search`.
One permission fetch per operation, evaluated in memory by a pure function shared with `check_permission`.
Current versions fetched in one set-based query (join `files.current_version_id`).
Straggler detection as a scoped set-based query, not an app-side loop.
Postgres regex: newline-insensitive trigram prune using the longest mandatory literal (port the SQLite extractor) through the existing `gin_trgm_ops` index; a `gin(to_tsvector('simple', raw_text))` expression index for FULLTEXT; fetch candidates in bounded batches.

**Concurrency.**
The SQL base adapter moves from one held connection + `asyncio.Lock` to the engine's pool with a connection per operation; `transaction()` binds a connection to the task via the existing `ContextVar`.
Invariants that leaned on the lock (GC no-interleave, CAS retry) are re-derived on the `blobs` row lock and the unique constraints.

## Open Questions

- Grace window and fence ttl defaults (design: 24 h and 5 min); the residual risk is a GC worker paused past its fence expiry issuing one in-flight blob delete, bounded by the delete timeout and stated in `design.md` Risks.
- Retention of trash entries: they live until the tombstone-expiry policy (audit C1, out of scope) exists.
- Work-bound search (follow-up change, not this one): a candidate-first pipeline where the index yields content matches, visible occurrences are expanded by query, and REGEX verification runs as a fetch-verify loop that stops when a page is full.
  Page boundaries fall on content-group boundaries so one content's occurrences never straddle a page; the fail-loud check stays a whole-scope aggregate.
  The paging API shape across `list`, `search`, and `versions` is decided in that change.
  Resolved: `replace=True` on a best-effort document store is allowed, with the same "partially applied, never lossy" contract `MoveFile` already gives subtree moves.

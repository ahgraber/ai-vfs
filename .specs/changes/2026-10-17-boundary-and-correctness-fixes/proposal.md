# Proposal: Boundary and correctness fixes

## Intent

A review of every docstring in the package found calls that return a wrong result, raise a raw driver or Python error, or behave differently from store to store.
Three are bugs against the current specs.
The rest are cases the specs do not decide, so each store or call path decided for itself.
This change decides each case, states it in the specs, and fixes the code to match.

## User Stories

### Story: vfs-errors-at-the-boundary

As a library caller, I want bad input and conflicting state to raise a VFS error before anything changes, so that I can handle each failure without catching driver or Python errors.

Ladders to `NORTH-STAR.md` principle 2 (trust: an agent's actions are contained) and principle 4 (one contract from local development to enterprise backends).

### Story: one-store-contract

As a store author or operator, I want every declared store to give the same result and the same error for the same call, so that I can change backends without changing the application.

Ladders to `NORTH-STAR.md` principle 4 (portable: one contract holds from local development to enterprise backends).

### Story: history-survives-faults

As an operator who gives an agent write access, I want versions, blobs, and search entries to stay correct under crashes, concurrent writers, and clock differences, so that every change stays reversible.

Ladders to `NORTH-STAR.md` principle 2 (trust: every change is reversible through versions and rollback).

## Scope

**In scope**, in build order:

- **storage**
  - The SQL store's search-artifact update keeps every other provider's entry under concurrent updates (a bug against `MetadataStoreProtocol`).
  - A same-path race on a store raises `DestinationExistsError` (the Mongo store raises a raw driver error).
  - `put_file` with an existing file ID and a new path raises `ConflictError` on every store, also when another file owns that path; only `rename_file` changes a path.
  - A grant ID is unique; a store asked to reuse it under a different key raises `ConflictError`.
  - A blob store reports a blob present only after all of its bytes are stored; the local store writes to a temporary file and renames it.
  - Every datetime that a model accepts, when built or when a field is assigned, is timezone-aware and normalized to UTC; a naive datetime raises `ValueError`.
  - A search artifact's provider key is stored exactly on every store: SQLite needs 3.45 or later, and MongoDB encodes the key as its field name.
  - A `file` blob store URI follows RFC 8089, a plain path names a local directory, and an ambiguous `file` URI is refused; `postgres`, `postgresql+asyncpg`, and `mongodb+srv` URIs resolve.
- **versioning**
  - A rollback to a deleted version publishes a new deletion and needs `delete` permission as well as `write`.
    A rollback to a deleted version of a file that is already deleted raises `NotFoundError`.
  - With retention tiers set, the count rule (`retention_max_recent`) does not apply.
  - Tier configuration is validated when it loads: every `max_age` is positive and ascends, and `keep_every` is positive.
  - A version timestamped after the GC's clock is treated as age zero, so the newest tier keeps it.
  - `reindex` scope matches whole path segments, and a scope with or without its trailing slash resumes from the same position.
  - `reindex` skips a file whose current artifact is `unsupported` (a bug against the search spec) and retries a `failed` one.
- **access-control**
  - `grant` with an operation name outside the defined set raises `ValueError`.
- **search**
  - A FIND predicate with a naive datetime raises `ValueError`.
- **file-operations**
  - An argument read as a directory means the same directory with or without its trailing slash, and selects only the files beneath it by whole path segments.
    Where an argument can name a file or a directory (`lookup`, the `move` source and destination, a `read` permission check), the slash still selects which one.
  - An argument that only ever names a file (`read`, `write`, `stat`, `stat_many`, `delete`, `versions`, `rollback`, `copy`) refuses a trailing slash with `ValueError`.
    A recursive `list` of `/src` does not return `/src2/a`, and a recursive `list` of the trash does not return `/.trashed/x`.
  - `delete` of a file that is already deleted raises `NotFoundError`.
- **observability**
  - The audit event of a rollback to a deleted version marks the rollback as a deletion.

**Out of scope:**

- Paths that start with `//`.
  The user assigned this to posix-filesystem-semantics on 2026-10-14, where the directory model decides it.
- The FIND filter for deleted files, which never matches.
  It is an open question in operation-journal, where one option answers it from the journal.
- `Namespace.retention_policy`, which is stored and never read.
  It goes to the discussion of `VFSConfig` provider settings.
- Store differences the protocols permit: trash displacement checks, reclaim claims, `touch_blob` refusals, `rename_dir` result order, and the Mongo store's non-transactional writes and file locks.
- Rows that migration `0004` seeded with `CURRENT_TIMESTAMP`.
  They affected GC timing only on the day the migration ran.

## Approach

The specs change first, then a failing test for each case, then the code.

- The SQL search-artifact update uses one statement that sets a single key of the JSON value, or locks the version row, so that no read-modify-write spans the update.
- Store errors are translated where they occur: the unique-path violation becomes `DestinationExistsError`, and a grant-ID violation becomes `ConflictError`.
- The datetime rule lives in the models, so it covers library calls, store inputs, and values read back from a store.
  A test checks that each datetime the API returns is UTC.
- A rollback to a deleted version takes the deletion path: no blob registration, no search indexing, an empty `search_meta`, and `parent_version_id` set to the target.
- The segment rule reuses the helpers that search and grants already use, so `list` and `reindex` pass a directory prefix to the store.

## Resolved Questions

- 2026-10-17 `reindex` and artifacts: skip an `unsupported` artifact; retry a `failed` one, because a failure can be temporary.
  Decided with the user.

- 2026-10-17 Rollback to a deleted version: publish a new deletion, needing `delete` permission as well as `write`; audited as a rollback marked as a deletion; a file that is already deleted raises `NotFoundError`.
  Decided with the user.

- 2026-10-17 Directory arguments: every operation that treats a path as a directory matches whole path segments.
  Decided with the user.

- 2026-10-17 Delete of a deleted file: raise `NotFoundError`.
  Decided with the user.

- 2026-10-17 Naive datetimes: reject at the boundary with `ValueError`; models reject naive values and normalize aware ones to UTC.
  Decided with the user.

- 2026-10-17 `grant` with an unknown operation: raise `ValueError`.
  Decided with the user.

- 2026-10-17 A reused grant ID under a different key: raise `ConflictError`; the protocol states that a grant ID is unique.
  Decided with the user.

- 2026-10-17 `put_file` with an existing ID and a new path: every store raises `ConflictError`.
  Decided with the user.

- 2026-10-17 Blob writes: a blob is present only when complete, on every blob store.
  Decided with the user.

- 2026-10-17 Retention tiers: no count rule when tiers are set; validate tiers at load; a future-dated version counts as age zero.
  Decided with the user.

- 2026-10-17 Leading `//`, the deleted-file FIND filter, and `Namespace.retention_policy` stay out of this change.
  Decided with the user.

- 2026-10-19 Retention tiers: every `max_age` must be positive; the tier rules live on `RetentionTier` and `RetentionPolicy`, so a policy built in code is refused as the configuration is.
  Decided with the user.

- 2026-10-20 Datetimes: an aware datetime is converted to UTC and the caller's timezone is not stored; a model refuses a naive datetime when a field is assigned, as it does when the model is built.
  Decided with the user.

- 2026-10-20 Trailing slash: both slash forms select the same files wherever an operation reads an argument as a directory; `list`, `list_children`, `reindex`, `cd`, and `execute`'s working directory always do.
  Where an argument can name a file or a directory (`lookup`, the `move` source and destination, a `read` permission check), the slash still selects which one, and a search scope keeps its refusal of an unslashed scope that names a file, until posix-filesystem-semantics makes a path one or the other.
  An argument that only ever names a file refuses a trailing slash with `ValueError`.
  Decided with the user.

- 2026-10-20 A file record write that gives an existing file a path another file owns breaks both store rules; every store raises `ConflictError`.
  Decided with the user.

- 2026-10-20 The SQLite metadata store refuses to start on SQLite older than 3.45, with an error that names both versions.
  Decided with the user.

- 2026-10-20 Store URIs: a `file` URI follows RFC 8089, a blob store URI with no scheme is a directory path (the default `./aifs_blobs/`), and the earlier `file:///./x/` and `file:////x/` spellings are refused with the spelling to use; `postgres`, `postgresql+asyncpg`, and `mongodb+srv` URIs resolve too.
  Decided with the user; added to this change's scope.

- 2026-10-20 MongoDB provider keys: the store names each `search_meta` field by the key in URL-safe base64 and exports `encode_provider_key` and `decode_provider_key`.
  Decided with the user.

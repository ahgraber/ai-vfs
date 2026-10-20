# Tasks: Boundary and correctness fixes

Each fix starts with a failing test; run the full suite (`uv run pytest -n auto`) after each group.
Store tests run on SQLite always and on PostgreSQL and MongoDB in the integration suite.

## 1. Storage: UTC timestamps

- [x] 1.1 Write failing tests: a model built with a naive datetime raises `ValueError` (`NaiveTimestampRefused`); a datetime at +02:00 is stored and read back as UTC on each store (`OffsetTimestampStoredAsUtc`); every timestamp on a file's metadata, versions, grants, and audit events read back through each store has offset zero (`ReturnedTimestampsAreUtc`).
- [x] 1.2 Add the annotated UTC datetime type in `vfs.models` (reject naive, convert aware to UTC) and use it on every datetime field of the public models.
- [x] 1.3 Add one helper that parses stored datetime text, reading offset-less text as UTC, and use it in every SQL and MongoDB row mapper and in the GC cursor decoder.
- [x] 1.4 Add a test that a row whose stored datetime text has no offset reads back as UTC on SQLite.

## 2. Storage: metadata store contract

- [x] 2.1 Write a failing test that concurrent artifact updates for two provider keys on one version keep both, on each store (`ConcurrentArtifactUpdatesKeepBothKeys`).
- [x] 2.2 Replace the SQL read-modify-write in `update_search_artifact` with one `UPDATE` using `json_set` (SQLite) and `jsonb_set` (PostgreSQL); keep `ArtifactUpdateKeepsOtherProviderKeys` passing.
- [x] 2.3 Write failing tests: a second file record at an owned path raises `DestinationExistsError` (`PathOwnedByOneFile`); two concurrent creates of one path give one success and one `DestinationExistsError` on each store (`ConcurrentCreatesOfOnePathRefused`).
- [x] 2.4 Translate the MongoDB duplicate-key error on the `(namespace_id, path)` index into `DestinationExistsError` in `put_file`.
- [x] 2.5 Write a failing test that a file record with an existing identity and a new path raises `ConflictError` and changes nothing, on each store (`FileRecordCannotChangePath`).
- [x] 2.6 Make `put_file` raise `ConflictError` for an existing identity at another path: translate the SQL identity-key violation, the only one the upsert leaves, and make the MongoDB upsert collide on the identity index.
- [x] 2.7 Write failing tests: a grant write reusing another grant's identity under a different key raises `ConflictError` and stores nothing (`GrantIdentityNotReused`); a regrant on the same key replaces the grant (`RegrantReplacesGrant`); on each store.
- [x] 2.8 Translate the grant-identity violation into `ConflictError` in both stores' `set_permission`.
- [x] 2.9 Update the `MetadataStore` protocol docstrings for `put_file`, `set_permission`, and `update_search_artifact` to state the new errors and the concurrency rule.

## 3. Storage: blob put

- [x] 3.1 Write a failing test that a local-store put interrupted after a partial write leaves no blob that `exists` reports, and that a second put stores the whole blob (`InterruptedPutLeavesNoBlob`); keep `DuplicatePutNoop` passing with the keyword call form.
- [x] 3.2 Make `LocalFSBlobStore.put` write to a temporary file in the target directory and `os.replace` it onto the content-hash path.
- [x] 3.3 Write a test that the cache layer stores nothing in its cache when the wrapped store's put raises.
- [x] 3.4 Write a test that `list_hashes` skips a temporary file left by an unfinished put, so `repair_blob_registry` never reports one as an unregistered blob.

## 4. Versioning: rollback to a tombstone

- [x] 4.1 Write failing tests: a rollback to a tombstone publishes a tombstone with `parent_version_id` set to the target, a read raises `NotFoundError`, and `versions` lists every version (`RollbackToTombstoneDeletes`); a principal without `delete` gets `PermissionDeniedError` and the file is unchanged (`RollbackToTombstoneNeedsDelete`); a rollback to a tombstone of a deleted file, including to its current tombstone, raises `NotFoundError` and creates no version (`RollbackToTombstoneOfDeletedFileRefused`).
- [x] 4.2 Write a test that a rollback to a content version revives a deleted file (`RollbackRevivesDeletedFile`).
- [x] 4.3 Implement the tombstone branch of `VFS.rollback`: after the target loads, refuse a deleted file with `NotFoundError`, check `delete`, and publish the tombstone shape without blob registration or search-artifact propagation.
- [x] 4.4 Write a test that the tombstone rollback's retry path (a lost conditional publish) publishes one tombstone, and refuses with `NotFoundError` when a concurrent delete won.
- [x] 4.5 Write a test that a rollback to a tombstone creates no blob-registry row for the empty content hash.

## 5. Versioning: tier retention

- [x] 5.1 Write failing tests: with tiers set, `max_recent_versions=2` reclaims nothing that the tiers keep (`CountRuleIgnoredWithTiers`); non-ascending `max_age` and a zero `keep_every` raise `ValueError` at config load (`InvalidTiersRefused`); a non-current version dated after the GC's `now` is retained (`FutureDatedVersionKept`).
- [x] 5.2 Add the positive `max_age` and `keep_every` validators to `RetentionTier` and the ascending-`max_age` validator to `RetentionPolicy`, and make `VFSConfig.retention_tiers` build a `RetentionPolicy`.
- [x] 5.3 Build the tier policy without `max_recent_versions` in `GarbageCollector.run`, and clamp a version's age at zero in the tier evaluator.

## 6. Versioning: reindex

- [x] 6.1 Write failing tests: scope `/src` indexes `/src/a.py` and leaves `/src2/b.py` (`ReindexScopeMatchesWholeSegments`); an interrupted reindex with scope `/src/` resumes under scope `/src` (`ReindexScopeSlashFormsShareProgress`).
- [x] 6.2 Normalize the reindex scope with `dir_prefix` before the store query and the resume-cursor key.
- [x] 6.3 Write failing tests: a file whose serving-profile artifact is `unsupported` is not updated and its blob is not read (`ReindexSkipsUnsupportedContent`); a `failed` artifact is derived again and becomes `ready` (`ReindexRetriesFailedArtifact`).
- [x] 6.4 Change the reindex freshness check to treat an `unsupported` artifact for the current content as done and a `failed` one as stale.
- [x] 6.5 Write a test that a rollback to a tombstone publishes a version with empty `search_meta`, and that a later search over its scope raises no `ReindexRequiredError`.

## 7. Access control: grant operations

- [x] 7.1 Write a failing test that `grant` with `read` and `erase` raises `ValueError` naming `erase` and stores no permission (`UnknownOperationRefused`).
- [x] 7.2 Validate `grant`'s operations against the operation set before the admin check.

## 8. Search: FIND time bounds

- [x] 8.1 Write failing tests: a naive `mtime_after` raises `ValueError` and returns no result (`NaiveTimeBoundRefused`); a bound at +02:00 is compared as the same UTC instant (`OffsetTimeBoundCompared`).
- [x] 8.2 Validate and normalize the time bounds in the `FindPredicates` constructor with the UTC datetime rule.

## 9. File operations

- [x] 9.1 Write failing tests: a recursive list of `/src` and of `/src/` returns `/src/a.py` and `/src/sub/b.py` and never `/src2/c.py`, on each store (`RecursiveListMatchesWholeSegments`); a non-recursive list of both forms returns only `/src/a.py` (`NonRecursiveListSlashFormsEqual`); a recursive list of `/.trash` returns the trash entry and not `/.trashed/x.md` (`RecursiveTrashListExcludesLookalikeDirectory`).
- [x] 9.2 Normalize the directory in `VFS.list` with `dir_prefix` before the store call, and make the stores' trash rule read the normalized value.
- [x] 9.3 Document in the `MetadataStore` docstrings that the recursive listing, `list_files_for_reindex`, and `rename_dir` take a directory in directory form.
- [x] 9.4 Write one parametrized test over every operation that takes a directory (`list`, `list_children`, `lookup`, `search` scope and `parent_dir`, `reindex`, `require_permission`, a directory `move`, `Session.cd`, and the sandbox `ls`, `grep`, `find`, and `glob`) that `/src` and `/src/` select the same files and never `/src2/`.
- [x] 9.5 Write a failing test that deleting a deleted file raises `NotFoundError` and leaves the current version (`DeleteOfDeletedFileRefused`).
- [x] 9.6 Refuse `delete` of a file whose current version is a tombstone with `NotFoundError`, before the publish.
- [x] 9.7 Write a test that two concurrent deletes of one live file produce one tombstone and one `NotFoundError` (the publish retry path).
- [x] 9.8 Check the `execute` grant against the directory form of the working directory in `VFS.execute` and in `require_permission` with `execute`, and test that a grant on `/workspace/` lets a run start in `/workspace` or `/workspace/`.

## 10. Observability

- [x] 10.1 Write failing tests: a rollback to a tombstone writes one rollback audit event whose detail records the target and sets the deletion flag (`RollbackToTombstoneAuditedAsDeletion`); a rollback to a content version has no deletion flag (`RollbackToContentNotMarkedAsDeletion`).
- [x] 10.2 Add the deletion flag to the rollback audit event's detail.

## 11. Documentation

- [x] 11.1 Update the docstrings of `VFS.rollback`, `VFS.delete`, `VFS.grant`, `VFS.list`, `VFS.reindex`, `FindPredicates`, `RetentionTier`, and `VFSConfig.retention_tiers` to state the new behavior.
- [x] 11.2 Add CHANGELOG `[Unreleased]` entries, with "Breaking" entries for the new errors on `delete`, `grant`, naive datetimes, and the store obligations, and a note that an in-progress reindex with an unslashed scope restarts.
- [x] 11.3 Add this change to `.specs/changes/ORDER.md` first, before sqlite-transaction-isolation, and note that operation-journal must copy `AuditLogStateChanges` and `MetadataStoreProtocol` again after this change syncs.

## 12. Verification

- [x] 12.1 Run the full suite and the integration suite (PostgreSQL, MongoDB, MinIO), and record the counts. 2026-10-19: full suite 2228 passed, 5 skipped, nothing excluded; integration suite with `AIVFS_INTEGRATION=reuse`, S3 included, 334 passed, none skipped; `-m isolate` selects no test.
- [x] 12.2 Run hooks on the changed files and `uv run ty check`. 2026-10-19: hooks pass on the 41 changed files; `ty` reports no new diagnostic except two `sa.exc` possibly-missing-submodule warnings that match six existing ones in the same module.
- [x] 12.3 Run a review subagent over the change and resolve its findings. 2026-10-19: no correctness defect; fixed the misfiled CHANGELOG entries, flagged the operation-journal conflict in ORDER.md, made a second lost MongoDB grant upsert raise `ConflictError` with tests, and aligned the design, proposal, task, and docstring text.

## 13. Review fixes

- [x] 13.1 Write failing tests: assigning a naive datetime to a model field raises `ValueError` and keeps the old value (`NaiveTimestampAssignmentRefused`); assigning an offset datetime stores it as UTC (`OffsetTimestampAssignedAsUtc`).
- [x] 13.2 Make the models validate on assignment.
- [x] 13.3 Write failing tests on every store: artifacts stored under the provider keys `a"b` and `a\b` are held under exactly those keys (`ArtifactKeyKeptExactly`).
- [x] 13.4 Encode the provider key as a JSON string in the SQLite JSON path.
- [x] 13.5 Write failing tests on every store: a file record that gives file F the path of file G raises `ConflictError` and moves neither (`FileRecordCannotTakeAnotherFilesPath`); on MongoDB, a write that loses a duplicate-key race to the identical record updates it, and a second loss raises `ConflictError`.
- [x] 13.6 Make the file identity the SQL file upsert's conflict target, with the update conditioned on the stored path, and make the MongoDB store retry the file upsert once when the stored record matches the write; update the `MetadataStore.put_file` docstring.
- [x] 13.7 Write failing tests: each file-only argument (`read`, `write`, `stat`, `stat_many`, `delete`, `versions`, `rollback`, `copy` source and destination) refuses a trailing slash with `ValueError` before any storage access (`TrailingSlashFileArgRejected`).
- [x] 13.8 Refuse a trailing slash on the file-only arguments with one shared path helper.
- [x] 13.9 Write tests for both slash forms of `move` with a file at `/src` and files under `/src/` (`SlashStillSelectsFileOrDirectory`, `DirectorySlashLeavesSameNamedFile`), and correct the directory-argument test docstrings that class `lookup` and the `read` check as directory arguments.
- [x] 13.10 Add CHANGELOG entries for the trailing-slash refusal and the both-rules `ConflictError`.
- [x] 13.11 Write a failing sandbox test: `cat`, `cp`, and a redirect given a path ending in `/` fail only their command; make the trailing-slash refusal a `PathRefusedError` so the sandbox reports it.
- [x] 13.12 Make the file identity the SQL file upsert's conflict target, and translate the remaining integrity error to `DestinationExistsError`.
- [x] 13.13 Write a failing test: the SQLite store refuses to start on SQLite older than 3.45; add the version check.
- [x] 13.14 Write failing tests for store URIs (`FileURINamesAbsoluteDirectory`, `PlainPathNamesLocalDirectory`, `AmbiguousFileURIRefused`, the `postgres`, `postgresql+asyncpg`, and `mongodb+srv` forms); resolve URIs by scheme; make `./aifs_blobs/` the default; rewrite the repository's `file:///` URIs.
- [x] 13.15 Write failing tests: provider keys with `.` and a leading `$` round-trip on every store, through a version write and an artifact update, and `encode_provider_key` and `decode_provider_key` are inverses; encode `search_meta` field names in the MongoDB store.
- [x] 13.16 Add CHANGELOG entries for the SQLite version floor, the store URI rules, and the MongoDB key encoding.
- [x] 13.17 Write failing tests for the review's URI findings (`ai-vfs-migrate` with every PostgreSQL and MongoDB URI form; empty, pathless, relative, percent-encoded, query, and fragment `file` URIs; `LOCALHOST`); share the scheme sets and the `file` parsing between the VFS and `ai-vfs-migrate`, and check the decoded path.
- [x] 13.18 Run the full suite, the integration suite, hooks on the changed files, and `uv run ty check`, and record the results. 2026-10-20: integration suite with `AIVFS_INTEGRATION=reuse`, run by the user outside the sandbox, 344 passed, none skipped.
  After the concurrent identical-write check was removed and the review's URI findings were fixed: full suite 2300 passed, 5 skipped, nothing excluded; hooks pass on the changed files; `ty` reports no diagnostic on an added line.
- [x] 13.19 Close the verify findings: record the user's approval of the `ArtifactKeyKeptExactly` quote and backslash keys and of the `BlobStoreProtocol` and `BlobCaching` respelling; test that a refused write to `/x/` leaves no file, that a rollback to a tombstone records one audit event across a retry, that a grant names every unknown operation, that a missing driver names its extra in every environment, and that reindex skips a file deleted after it was listed.

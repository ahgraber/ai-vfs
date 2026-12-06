# Tasks: SQL Server Metadata Store

Each group is one commit.
Tests come before the code they evidence and fail before it lands.
SQL Server tests live under `tests/integration/` and skip when the SQL Server service is unreachable, as the PostgreSQL and MongoDB suites do.

## 0. Recopy after the earlier syncs

- [ ] 0.1 Diff the source text of each MODIFIED block (file-operations `AbsolutePathsOnly`; storage `MetadataStoreProtocol`, `MetadataTransactions`, `URIBasedStoreResolution`, `PrefixQueryLiteralMatching`, `NativeTextSearchStorage`; search `NativeTextSearchCapability`, `ColdIndexFailsLoud`, `FulltextWordRepresentation`, `SearchResultPaging`, `SearchDispatchByCapability`) against the requirement now in `.specs/specs/`; where the baseline differs, copy it again and re-apply this change's edits.
- [ ] 0.2 Run the spec format check and the MODIFIED-completeness check on this change's specs.
- [ ] 0.3 List the migration revisions, tables, and indexes that `2026-11-10-access-grants-and-identity`, `2026-10-02-operation-journal`, and `2026-07-18-posix-filesystem-semantics` added, and the public objects and methods that take a path, a principal or namespace identifier, or a display name.
  Update the parametrized lists in 1.3 and 2.1, and the revision list in 7.3, from it; record the list in `design.md`.

## 1. File operations: the path character rule

- [ ] 1.1 Test: `tests/unit/test_paths.py::test_path_character_rule` (property-based, Hypothesis): generate canonical paths from segments drawn from printable ASCII, spaces inside a segment, non-ASCII letters, and astral characters, then insert at a random segment one of: a control character U+0001 to U+001F, a trailing space, NUL, or a lone surrogate.
  Assert a control character or a trailing space raises `PathRefusedError`, NUL or a lone surrogate raises a `ValueError` that is not a `VFSError`, and an unmodified path passes.
  Evidences `AbsolutePathsOnly` (`NulInPathRejected`, `UnencodablePathRejected`, `ControlCharacterInPathRefused`, `SegmentEndingInSpaceRefused`, `InnerSpaceAccepted`).
- [ ] 1.2 Extend `require_canonical` in `src/vfs/_paths.py` with the four checks (design `CharacterRuleAtTheVfsBoundary`), and update the docstrings of `require_canonical`, `require_file_path`, and `PathRefusedError`.
- [ ] 1.3 Test: `tests/unit/test_vfs_path_arguments.py::test_every_path_argument_refuses_trailing_space` — parametrized over every public method that takes a path (the list from 0.3) (each path of `read`, `write`, `stat`, `stat_many`, `delete`, `versions`, `rollback`, `copy` source and destination, `move` source and destination, `list`, `search` scope, `grant` prefix, `require_permission`, `Session.cd`); each raises `PathRefusedError` for `/notes` before any store call (a store double that fails on any call).
  Evidences every write-site of the rule and `GrantPrefixEndingInSpaceRefused`.
- [ ] 1.4 Test: `tests/unit/test_just_bash_builtins.py::test_refused_file_name_fails_only_its_command` — a script runs `touch 'notes '` then `echo ok > /a.md`; the first command writes the refusal to stderr and exits non-zero, the second succeeds, and the run succeeds.
  Evidences the execution behavior the design relies on.
- [ ] 1.5 Run the scenarios `NulInPathRejected`, `UnencodablePathRejected`, `ControlCharacterInPathRefused`, `SegmentEndingInSpaceRefused`, `GrantPrefixEndingInSpaceRefused`, and `InnerSpaceAccepted` through `tests/integration/test_vfs_file_operations.py` on SQLite, PostgreSQL, and MongoDB (SQL Server joins in 7.9).

## 2. Storage: exact string identity on the existing stores

- [ ] 2.1 Test: `tests/unit/test_vfs_identifier_arguments.py::test_every_identifier_argument_is_checked` — parametrized over every public method parameter named `principal_id`, `namespace_id`, `grantor_id`, `grantee_id`, or `display_name` (found by signature introspection, so a new method is covered without editing the test); each raises a `ValueError` that is not a `VFSError` for a value ending in a space and for a value holding a tab, before any store call.
  Evidences the identifier clause of `ExactStringIdentity` (`IdentifierEndingInSpaceRejected`, `DisplayNameEndingInSpaceRejected`, `DisplayNameWithControlCharacterRejected`).
- [ ] 2.2 Add the identifier helper to `src/vfs/_paths.py` and call it at each public method that takes one of these arguments, before the permission check (design `CharacterRuleAtTheVfsBoundary`).
- [ ] 2.3 Contract module `tests/string_identity_contract.py`, written so a third-party store can run it:
  - a differential test (Hypothesis): generate sets of names from the allowed alphabet (letters of both cases, digits, `!`, `.`, space inside a name, `é`, and an astral character), create the files under one directory, list it page by page with a page bound of 1, and compare the order with Python's `sorted(key=lambda p: p.encode())`; also assert two generated names that differ in any character are two files;
  - the fixed scenarios `PathsDifferingInCaseAreDistinct` and `PathsPagedInUtf8ByteOrder`.
    Run it from `tests/unit/test_sqlite_metadata.py`, `tests/integration/test_postgres_metadata.py`, and `tests/integration/test_mongo_metadata.py`.
    Evidences `ExactStringIdentity` on those stores.

## 3. Storage: the path limit

- [ ] 3.1 Add `max_path_bytes` to the `MetadataStore` protocol in `src/vfs/protocols/metadata.py` with its docstring; SQLite and MongoDB return `None`, PostgreSQL returns `1300` (design `PathLimitValues`).
- [ ] 3.2 Test: `tests/unit/test_path_limit.py` against a store double that reports a limit of 200 bytes, one test per write-site: a write of a new file, a copy destination, a move destination, and a restore destination over the full-path limit or the file-name limit each raise `PathRefusedError` whose message names the path, its byte length, and the limit, and change nothing; a new version of an existing file whose path is over the limit succeeds.
  Include a path of two-byte characters whose character count is under the limit and whose byte count is over it.
  Evidences `OverlongWriteRefused`, `LimitCountsUtf8Bytes`, `OverlongFileNameRefused`, `OverlongMoveDestinationRefused`, `OverlongCopyDestinationRefused`.
- [ ] 3.3 Add the two-limit check to the VFS at those four write-sites.
- [ ] 3.4 Test: `tests/store_collection_contract.py::check_directory_move_refused_when_a_member_overflows` — a directory move where one member's new path exceeds the store's limit raises `PathRefusedError` naming that member and moves nothing; run on PostgreSQL (and on SQL Server in 7.9).
  Evidences `DirectoryMoveWithOneOverlongMemberRefused`.
- [ ] 3.5 Add the member-length check to `rename_dir` in the shared base, inside the move transaction.
- [ ] 3.6 Test: `tests/integration/test_postgres_metadata.py::test_postgres_refuses_path_it_cannot_hold` (10,000-byte path) and `::test_displacing_a_preexisting_long_path_is_refused_cleanly` (insert a file whose path is 2,000 bytes with a short parent directly through the store, then delete it so it moves to the trash; assert `PathRefusedError` or success, and never a driver error).
  Evidences `PostgresRefusesPathItCannotHold` and the no-driver-error clause of `StorePathLimit`.
- [ ] 3.7 Translate SQLSTATE `54000` into `PathRefusedError` in the PostgreSQL adapter.
- [ ] 3.8 Tests for the remaining scenarios: `LimitReportedOnEveryStore` (in `tests/store_collection_contract.py`, every store), `SqliteHoldsLongPath` (`tests/unit/test_sqlite_metadata.py`, a 10,000-byte path round-trips), and `DisplacedFileAlwaysFitsTheTrash` (PostgreSQL now, SQL Server in 7.9).

## 4. Storage: PostgreSQL migration and feature checks

- [ ] 4.1 Test: `tests/integration/test_postgres_metadata.py::test_migration_refuses_database_holding_rejected_string` — a database at the revision before `reject_malformed_strings` with a file at `/notes` and a principal whose display name holds a tab; `ai-vfs-migrate` fails, its error names both strings, and the revision and data are unchanged.
  Evidences `PostgresMigrationRefusesDatabaseHoldingRejectedString`.
- [ ] 4.2 Add revision `reject_malformed_strings`, numbered after the last existing revision (design `FeatureChecksBeforeSchemaAndAtStartup`), and set `REQUIRED_SCHEMA_REVISION` to it.
- [ ] 4.3 Test: `tests/integration/test_postgres_metadata.py::test_migration_refuses_database_without_trigram_extension` — a role that cannot create `pg_trgm` on a database without it; the run fails before any schema change and names `pg_trgm`.
  Evidences `PostgresMigrationRefusesDatabaseWithoutTrigramExtension`.
- [ ] 4.4 Add the PostgreSQL feature probe to the migration command, before the first revision runs.
- [ ] 4.5 Update `tests/unit/test_migrations.py` and `tests/unit/test_migrate_command.py` for the new revision.

## 5. Storage: shared-base hooks

- [ ] 5.1 Tests: add `BracketInPrefixMatchesLiterally` and `BracketInReadRuleMatchesLiterally` to `tests/prefix_literal_contract.py`; run on SQLite, PostgreSQL, and MongoDB.
- [ ] 5.2 Escape `[` in `like_escape` in `src/vfs/stores/schema.py`.
- [ ] 5.3 Add the upsert hook to `BaseSqlMetadataStore`; move the SQLite and PostgreSQL `ON CONFLICT` statements into it.
  The existing upsert tests in `tests/store_collection_contract.py` must pass unchanged.
- [ ] 5.4 Add the row-lock hook; SQLite and PostgreSQL keep `with_for_update()`.
  `tests/transaction_contract.py` must pass unchanged.
- [ ] 5.5 Add the listing-predicate hook used by `list_dir` and `list_children`; SQLite and PostgreSQL keep the current predicate.

## 6. Storage: SQL Server test environment and probes

- [ ] 6.1 Add the `mssql` extra (`aioodbc`, `pyodbc`) to `pyproject.toml` and update `uv.lock`; document ODBC Driver 18 as a system prerequisite in `tests/integration/README.md`.
- [ ] 6.2 Add a SQL Server 2025 image with `mssql-server-fts` (`tests/integration/sqlserver/Dockerfile`), a `sqlserver` service in `tests/integration/docker-compose.yaml` with a health check, and `tests/integration/_sqlserver.py` with the connection defaults and the skip when unreachable.
- [ ] 6.3 Probe: `tests/integration/test_sqlserver_probes.py::test_padding_cannot_change_allowed_strings` — on a `VARCHAR` column with `Latin1_General_100_BIN2_UTF8`, compare Hypothesis-generated pairs from the allowed alphabet with `=` and `ORDER BY`, against Python's UTF-8 byte comparison.
  If it fails, stop and take the result to the user: design `SchemaOnSqlServer` rests on it.
- [ ] 6.4 Probe: `::test_native_json_round_trips_through_aioodbc` — write and read a JSON field of the native `json` type, and read one key with `JSON_VALUE`.
  If it fails, stop and take the fallback in design Risks to the user.
- [ ] 6.5 Probe: `::test_fulltext_on_utf8_varchar_max` — a full-text index with `LANGUAGE 0` and `STOPLIST = OFF` on a UTF-8 `VARCHAR(max)` column finds an ASCII word, a word with `é`, and the word `the`.

## 7. Storage: the SQL Server store

- [ ] 7.1 Tests: `tests/unit/test_vfs_uri_resolution.py` — `SqlServerURIResolution`, `MigrationCommandAcceptsSqlServerURI`, `MissingSqlServerExtraRaises`, and `MissingOdbcDriverRaises` (with `pyodbc.drivers()` patched to return an empty list).
- [ ] 7.2 Add `SqlServerMetadataStore` in `src/vfs/stores/sqlserver_metadata.py` with the engine, URI parsing, driver default, and missing-driver check (design `DriverAndConnection`), and register the `mssql` and `mssql+aioodbc` schemes.
- [ ] 7.3 Add the SQL Server dialect variants to every existing revision (design `SchemaOnSqlServer`, and the list from 0.3): bounded binary-UTF-8 `VARCHAR` columns, the `json` type, the `parent_path_hash` computed column, and the SQL Server indexes; in `0002`, the `ft_key` column, the full-text catalog, and the full-text index inside `autocommit_block()`.
  `reject_malformed_strings` is a no-op on SQL Server.
- [ ] 7.4 Tests: `tests/integration/test_sqlserver_metadata.py::test_migration_refuses_database_without_required_feature` (a database at compatibility level 160 stands in for SQL Server 2022; the Full-Text case uses the stock image without `mssql-server-fts`) and `::test_store_refuses_to_start_without_required_feature`.
  Evidences `MigrationRefusesDatabaseWithoutRequiredFeature` and `StoreRefusesToStartWithoutRequiredFeature`.
- [ ] 7.5 Add the feature probes to the SQL Server migration path and to `initialize` (design `FeatureChecksBeforeSchemaAndAtStartup`).
- [ ] 7.6 Implement the dialect hooks: `MERGE ... WITH (HOLDLOCK)` upsert, `UPDLOCK, ROWLOCK` row lock, the `parent_path_hash` listing predicate, the JSON field accessors, and the function branches (design `SqlServerAdapterOnTheSharedBase`).
- [ ] 7.7 Tests: `tests/integration/test_sqlserver_metadata.py::test_locked_record_makes_other_writer_wait` and `::test_deadlock_is_translated` (two transactions that lock two files in opposite order).
  Evidences `LockedSqlServerRecordWaits` and `SqlServerDeadlockTranslated`.
- [ ] 7.8 Implement `_is_retryable` for error 1205 and the unique-violation mapping for 2627 and 2601 (design `IsolationAndRetries`).
- [ ] 7.9 Add SQL Server to every cross-store fixture and contract run: `store_collection_contract`, `transaction_contract`, `publish_contract`, `prefix_literal_contract`, `string_identity_contract`, `paging_properties`, `access_search_contract`, and the integration VFS suites (`test_vfs_file_operations.py`, `test_vfs_access_control.py`, `test_vfs_versioning.py`, `test_move_races.py`, `test_gc_cross_replica.py`, `test_session_operations.py`).
  Evidences `SqlServerAdapterRoundTrip`, the SQL Server partitions of every `MetadataStoreProtocol` scenario, `ExactStringIdentity`, `StorePathLimit` (limit 1600, `DisplacedFileAlwaysFitsTheTrash`), `PrefixQueryLiteralMatching`, and the unmodified requirements that name every transactional store.

## 8. Search: native text search on SQL Server

- [ ] 8.1 Add a test helper in `tests/integration/_sqlserver.py` that waits until `OBJECTPROPERTYEX(OBJECT_ID('search_text_artifacts'), 'TableFullTextPendingChanges')` is 0 and the population status is idle, and one that runs `ALTER FULLTEXT CATALOG ... REORGANIZE` and waits for the merge.
- [ ] 8.2 Tests: `tests/integration/test_sqlserver_metadata.py::test_text_record_in_version_transaction` and `::test_regex_reflects_commit` (write, then REGEX search with no wait, on SQL Server).
  Evidences `TextRecordInVersionTransactionOnSqlServer` and `RegexReflectsCommitOnEveryStore`.
- [ ] 8.3 Implement `SqlServerNativeTextSearch` REGEX candidates: the mandatory-literal `LIKE` under the binary collation, scoped to visible contents (design `RegexOnSqlServer`).
- [ ] 8.4 Test: `tests/native_search_harness.py` differential REGEX test (Hypothesis): generate contents with `\n` and `\r\n` line endings and patterns with and without a mandatory literal, including `^` and `$`; compare each store's native REGEX results with the brute-force RE2 scan.
  Run on SQLite, PostgreSQL, and SQL Server.
  Evidences `LineAnchorsMatchCrlfContent`, `ResultSetEquivalentToBruteForce`, and `RegexStillMatchesSubstrings` on every store.
- [ ] 8.5 Implement FULLTEXT candidates with `CONTAINSTABLE`, quoted terms, `ALL` and `ANY`, and rank order with the shared tie-break (design `FulltextOnSqlServer`).
- [ ] 8.6 Tests, each waiting with 8.1 before searching: `DeferredRepresentationCatchesUpWithoutTrigger`, `RankedFulltextAllMode`, `RankedFulltextAnyMode`, `AllModeCoherentAcrossBackends`, `AnyModeCoherentAcrossBackends`, `ShortTermFulltextIsRepresentable`, `FulltextMatchesWholeWordsNotSubstrings`, and `FulltextCandidatesPagedInRankOrder` (after 8.1's merge).
  Add a query-injection case: the query `a" OR "b` searches for the literal tokens and raises no syntax error.
- [ ] 8.7 Test: `::test_index_without_automatic_change_tracking_refuses_start` — set change tracking to manual, then initialize the store.
  Evidences `IndexThatDoesNotUpdateItselfRefusesStart`; implement the startup check if 7.5 did not.
- [ ] 8.8 Tests: `::test_indexing_delay_omission_is_not_a_straggler` (500 writes, an immediate FULLTEXT search returns no error and a subset of the matches, and after 8.1 returns all) and `::test_delay_allowance_does_not_cover_stragglers` (a version with no text record fails loud).
  Evidences `IndexingDelayOmissionIsNotAStraggler` and `DelayAllowanceDoesNotCoverStragglers`.
- [ ] 8.9 Implement the FULLTEXT omission rule in the freshness check: content with a text record that the index has not processed is not a straggler.
- [ ] 8.10 Test: `FulltextMatchesAtCommitWhereStoreCan` on SQLite and PostgreSQL (write, then FULLTEXT search with no wait).
- [ ] 8.11 Tests: `RegexPageWorkBoundedByCandidates` and `StoredTextReadsBoundedByCandidates` on SQL Server, and `NativeCapabilityServesRegex` in `tests/unit/test_search_dispatch.py` with a SQL Server store double.
  Evidences the SQL Server partitions of `SearchResultPaging` and `SearchDispatchByCapability`.
- [ ] 8.12 Add SQL Server to `tests/integration/test_vfs_search.py` and `tests/native_candidate_contract.py`.

## 9. Documentation

- [ ] 9.1 Operator guide for the SQL Server store: the URI and driver parameters, ODBC Driver 18 install, the Full-Text Search feature on-premises, the Managed Instance update policy, the `READ_COMMITTED_SNAPSHOT` recommendation, and the caveats from design "Where SQL Server is a poor fit", each as what a user or operator sees.
- [ ] 9.2 Document the character rule and `max_path_bytes` in the public API docs, including the per-store limits and the one-time `ai-vfs-migrate` run for existing PostgreSQL deployments.
- [ ] 9.3 Add SQL Server to the README's list of metadata backends.

## 10. Verification

- [ ] 10.1 Run `just test`, `just test isolate`, and `just test integration` with the SQL Server service; record the counts.
- [ ] 10.2 Run `ruff check --no-fix`, the type checker, and `complexipy` on the changed files, and `prek run --files` on the changed files.
- [ ] 10.3 Check each SHALL in the delta specs against the tasks above and record any requirement without runnable evidence.

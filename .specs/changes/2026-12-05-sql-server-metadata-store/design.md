# Design: SQL Server Metadata Store

## Context

ai-vfs has two relational metadata stores, SQLite and PostgreSQL, on a shared SQLAlchemy Core base (`BaseSqlMetadataStore` in `src/vfs/stores/sql_metadata.py`), and one document store, MongoDB.
Each dialect adapter overrides a small set of hooks: the engine, the dialect insert, the JSON field accessors, the search candidate predicates, and the retryable-error test.
PostgreSQL schema comes from Alembic migrations (`src/vfs/migrations/versions/`), and the store refuses to start unless the database is at `REQUIRED_SCHEMA_REVISION`.
SQLite creates its schema at startup with `metadata.create_all` and has no migration gate.

Search keeps one decoded text record per content in `search_text_artifacts.raw_text`, written in the version transaction.
PostgreSQL prunes REGEX candidates with a `pg_trgm` GIN index and `LIKE '%literal%'`, and ranks FULLTEXT with `to_tsvector('simple', raw_text)` at query time.
SQLite uses FTS5 tables.
In both, the word and substring representations reflect a commit at commit.

SQL Server differs from both in ways the shared base does not absorb today:

- SQLAlchemy's `mssql` dialect renders nothing for `with_for_update()`, so a locking read silently becomes a plain read.
- There is no `INSERT ... ON CONFLICT`; the native upsert is `MERGE`.
- Generic `Text` renders as `VARCHAR(max)`, which cannot be an index key, and an index key holds at most 1,700 bytes.
- `[` is a `LIKE` pattern character.
- The default collations are case-insensitive, and every `=` and `<` comparison pads the shorter string with spaces.
- Full-Text Search updates its index in the background after commit, and its rank values change when the index merges its fragments.

Target databases are SQL Server 2025, Azure SQL Database, and Azure SQL Managed Instance on the SQL Server 2025 or Always-up-to-date update policy, at compatibility level 170.
The 2025 floor rests on the native `json` type, which is generally available only on those targets (Microsoft Learn, "JSON data type", checked 2026-12-06).
The change does not use `REGEXP_LIKE`, so the floor no longer depends on it.

## Decisions

### Decision: CharacterRuleAtTheVfsBoundary

**Chosen:** The VFS rejects malformed strings before any permission check or storage access.

- Paths and grant prefixes: `require_canonical` in `src/vfs/_paths.py` rejects NUL, a lone surrogate, a control character U+0001 to U+001F anywhere, and a segment that ends with a space.
  Every path argument already passes through `require_canonical` or `require_file_path`, including `VFS.grant`'s `path_prefix`, so the check needs no new call sites.
- Identifiers and display names: a new helper in the same module rejects the same characters and a trailing space.
  Each public method (on the objects that take these arguments) calls it on every `principal_id`, `namespace_id`, and `display_name` argument it receives, before `_authorize`.
- A path or grant prefix with a control character or a segment ending in a space raises `PathRefusedError`: POSIX allows the name, and the VFS refuses it.
  In a just-bash run, the bridge already turns `PathRefusedError` into a failure of only the command that used the path (execution spec, just-bash file operations), so `touch 'notes '` fails and the script continues.
- NUL, a lone surrogate, and a malformed identifier or display name raise a plain `ValueError`, as the spec requires for a malformed argument (file-operations `PathRefusedErrorClass`).

**Rationale:** SQL Server pads the shorter of two strings with spaces before it compares them.
Padding changes a result only when the longer string continues with trailing spaces (`/a` equals `/a `) or with a character below the space character (`/a` followed by a tab orders before `/a`).
The rule makes both impossible on every store, so a plain column with the binary UTF-8 collation gives exact equality and UTF-8 byte order, and the adapter needs no padding-safe encoding.
The rule applies per segment, not only at the end of the string, because `/d /a` is the same user error as `/d/a `, and Windows strips both.
POSIX allows these characters; POSIX.1-2024 lets file creation refuse a newline, and Windows forbids control characters and strips trailing spaces.

**Alternatives considered:**

- Keep POSIX's character set and store a padding-safe form (a binary copy of each key, or a sentinel suffix): every string column and every comparison on SQL Server would carry the encoding, and the adapter would diverge from the shared queries.
- Reject a trailing space only at the end of the whole string: the smallest departure from POSIX, but it leaves `/d /a` legal while `/d/a` is not.

### Decision: FulltextDelayHasNoCapabilityProperty

**Chosen:** FULLTEXT MAY lag on a store that cannot index at commit, and no queryable property reports which stores lag.
REGEX never lags.

**Rationale:** AGENTS.md requires a contract-floor change to use the capability-detection form, so callers can detect a difference between backends.
This is a deliberate exception.
Under continuous writes from many users, the index is never "caught up" in a way a caller can act on, so a property would add surface with no caller.
The omission rule in search `ColdIndexFailsLoud` keeps the failure mode visible: content that the index has not processed yet may be missing, but a version that has no text record still fails loud.

**Alternatives considered:**

- An `indexes_at_commit` property on `NativeTextSearch`: removed after the adversarial spec review, with the `know-when-writes-are-searchable` story.
- A per-write "searchable now" signal: out of scope; no caller can use it under concurrent writes.

### Decision: SqlServerAdapterOnTheSharedBase

**Chosen:** `SqlServerMetadataStore` subclasses `BaseSqlMetadataStore`, as the SQLite and PostgreSQL adapters do.
The shared base gains three hooks, and all three SQL adapters implement them:

- Upsert: the base asks the adapter for the upsert statement.
  SQLite and PostgreSQL keep `INSERT ... ON CONFLICT`; SQL Server builds `MERGE ... WITH (HOLDLOCK)`, so two concurrent upserts of one key cannot both insert.
- Row lock: `lock_files_for_update` and the move path ask the adapter for a locking select.
  PostgreSQL and SQLite keep `with_for_update()`; SQL Server adds the `UPDLOCK, ROWLOCK` table hints with `with_hint`.
- `LIKE` escape: `like_escape` also escapes `[`.
  PostgreSQL and SQLite treat an escaped `[` as a literal `[`, so their results do not change.

Function differences (`CHARINDEX` for position, `JSON_VALUE` for JSON fields, `SYSUTCDATETIME`, `OBJECT_ID`, and a `ROW_NUMBER()` window in place of `DISTINCT ON`) are dialect branches in the existing hooks.

**Rationale:** The shared base already holds every query, the transaction model, and the retry loop.
A separate implementation would duplicate about 1,500 lines and drift.
The silent `FOR UPDATE` drop is the most dangerous difference, so the lock goes through an explicit hook, and a contract test (`LockedSqlServerRecordWaits`) proves a second writer waits.

**Alternatives considered:**

- A standalone SQL Server store: duplicates the shared queries.
- Raw T-SQL strings in the adapter: loses SQLAlchemy's parameter handling and the shared query builders.

### Decision: DriverAndConnection

**Chosen:** The store connects with `mssql+aioodbc` and Microsoft ODBC Driver 18.
The `mssql` extra installs `aioodbc` and `pyodbc`.
`mssql://` and `mssql+aioodbc://` URIs resolve to the store; the `driver` query parameter defaults to `ODBC Driver 18 for SQL Server`, and `Encrypt` and `TrustServerCertificate` pass through.
At construction, the store compares the driver name with `pyodbc.drivers()`.
If the driver is absent, it raises an error that names the driver and the Microsoft install page.

**Rationale:** `aioodbc` is the async ODBC driver that SQLAlchemy supports for `mssql`.
`mssql-python` (Microsoft's own driver) is synchronous, and the store's base is async.
The missing-driver check runs before the first connection, because the ODBC error for a missing driver (`IM002`) does not say which package to install.

**Alternatives considered:**

- `mssql-python` in a thread pool: every call crosses a thread, and `pyleak` thread checks would have to cover the pool.
- `pymssql`: not async, and it lacks the newer TDS features that Azure SQL uses.

### Decision: SchemaOnSqlServer

**Chosen:** The SQL Server column types are dialect variants in the existing migrations, so the PostgreSQL and SQLite DDL does not change.

- Key and identifier columns: `VARCHAR(128) COLLATE Latin1_General_100_BIN2_UTF8`.
- `files.path`, `files.former_path`, and `permissions.path_prefix`: `VARCHAR(1600) COLLATE Latin1_General_100_BIN2_UTF8`.
- `files.parent_path`: the same type, plus a persisted computed column `parent_path_hash = HASHBYTES('SHA2_256', parent_path)` (32 bytes).
- `raw_text`, audit detail, and other unindexed text: `VARCHAR(max)` with the same collation.
- JSON fields: the native `json` type.
- Indexes: unique `(namespace_id, path)` and `(namespace_id, parent_path_hash, path)` in place of PostgreSQL's `COLLATE "C"` indexes.
  The directory listing on SQL Server adds `parent_path_hash = HASHBYTES('SHA2_256', :parent)` to the shared predicate, through the dialect hook for listing predicates.

**Rationale:** The binary UTF-8 collation is case-sensitive and orders by code point, which is the same order as UTF-8 bytes.
With the character rule, padding changes no comparison (`CharacterRuleAtTheVfsBoundary`).
The parent-path hash keeps the listing index under the 1,700-byte key limit: 128 + 32 + 1,600 = 1,760 is the declared maximum, but real namespace identifiers are 26 (ULID) or 36 (UUID) bytes, so a real key is at most 36 + 32 + 1,600 = 1,668 bytes.
SQL Server checks the key length per row, not per declared type, and warns at index creation.

**Alternatives considered:**

- `NVARCHAR` with a UTF-16 collation: doubles storage for ASCII paths, and UTF-16 code unit order differs from UTF-8 byte order above U+FFFF.
- Indexing `(namespace_id, parent_path, path)` as PostgreSQL does: both columns may hold 1,600 bytes, so the key could reach 3,200 bytes.

### Decision: PathLimitValues

**Chosen:**

- SQL Server reports `max_path_bytes = 1600`, from the index arithmetic in `SchemaOnSqlServer`.
- PostgreSQL reports `max_path_bytes = 1300`.
  A B-tree entry holds at most 2,704 bytes on an 8 KB page.
  The widest entry is `(namespace_id, parent_path, path COLLATE "C")`, where the parent path is shorter than the path, so a 1,300-byte path gives an entry under 2,700 bytes with a 36-byte namespace and tuple overhead.
- SQLite and MongoDB report `None`.
- The VFS checks both limits (full path, and file name at most the limit minus 35 bytes) when a call creates a file or gives a file a new path: write of a new file, copy destination, move destination, and restore destination.
  A new version of an existing file keeps its path, so the VFS does not check it.
- The store checks a directory move inside the move transaction: one query finds the first member whose new path would exceed the limit, and the store raises `PathRefusedError` naming that path.
- PostgreSQL also translates SQLSTATE `54000` ("index row size exceeds maximum") into `PathRefusedError`.

**Rationale:** The file-name limit leaves room for `/.trash/<file_id>/` (35 bytes with a 26-byte ULID), so displacing a file to the trash never exceeds the limit.
An existing PostgreSQL database can already hold a path between 1,300 bytes and about 2,600 bytes when its parent path is short.
Those files stay readable and writable, because the check applies only when a call chooses a new path.
Displacing such a file to the trash can exceed the index entry limit, and the `54000` translation turns that into `PathRefusedError` instead of a driver error, as `StorePathLimit` requires.

**Alternatives considered:**

- Hash the parent path on PostgreSQL too: aligns the stores, but needs a migration of existing PostgreSQL databases and changes the shared listing query (decided against with the user on 2026-12-05).
- Rely on the translated database error alone: the error comes after the statement fails and names no limit, and SQL Server raises it only for the rows that exceed the key size, so the limit would not be reportable.

### Decision: FeatureChecksBeforeSchemaAndAtStartup

**Chosen:** The migration command and store startup on SQL Server run the same probes, and refuse with an error that names each failed probe:

- Engine: `SERVERPROPERTY('EngineEdition')` is 5 (Azure SQL Database) or 8 (Managed Instance), or `SERVERPROPERTY('ProductMajorVersion')` is at least 17.
- Database: `compatibility_level` in `sys.databases` for `DB_NAME()` is at least 170.
- Native JSON: `SELECT CAST(N'{}' AS json)` succeeds.
  This catches a Managed Instance on an older update policy.
- Full-Text Search: `FULLTEXTSERVICEPROPERTY('IsFullTextInstalled') = 1`.
- At startup only: the full-text index on `search_text_artifacts` has `change_tracking_state = 'A'` (automatic) in `sys.fulltext_indexes`.

The migration command also refuses a PostgreSQL database that holds a path, grant prefix, identifier, or display name that the character rule rejects.
That check is a new revision, `reject_malformed_strings`, numbered after the last revision of the changes that land before this one; it raises with the list of offending strings and changes nothing.
On SQL Server the revision does nothing, because a SQL Server database starts empty.
`REQUIRED_SCHEMA_REVISION` moves to that revision, so an existing PostgreSQL deployment must run `ai-vfs-migrate` once after the upgrade.

**Rationale:** A missing feature found at the first search, or after half the schema exists, leaves the operator with a partial database.
Probing features (the `json` cast, the Full-Text service) instead of a version string also covers Managed Instance, whose version number does not show the update policy.
The change-tracking check exists because a full-text index set to manual tracking stops updating silently, and FULLTEXT would then omit every new write forever.

**Alternatives considered:**

- Check only the version: misses an on-premises install without the Full-Text feature and a Managed Instance on the SQL Server 2022 policy.
- Scan for rejected strings at every startup: a full scan of every path on each start, for data that is probably rare.
  SQLite and MongoDB are therefore not checked; a database that already holds such a string keeps it, and the VFS cannot name it (proposal, 2026-12-06).

### Decision: FulltextOnSqlServer

**Chosen:**

- The migration creates a full-text catalog and a full-text index on `search_text_artifacts.raw_text` with `LANGUAGE 0` (neutral), `STOPLIST = OFF`, and `CHANGE_TRACKING = AUTO`.
  A full-text index needs a single-column unique key, so the SQL Server variant of the table gains a `ft_key BIGINT IDENTITY` column with a unique index.
- `CREATE FULLTEXT CATALOG` and `CREATE FULLTEXT INDEX` cannot run in a user transaction, so the migration runs them in Alembic's `autocommit_block()`.
- A FULLTEXT query becomes a `CONTAINSTABLE` condition.
  Each query token is a quoted term (`"token"`, with `"` doubled), so query text cannot inject full-text operators.
  `ALL` joins the terms with `AND`, and `ANY` with `OR`.
- Results order by `RANK` descending, then by the shared tie-break, so the paging position is the same shape as on PostgreSQL.

**Rationale:** Native Full-Text Search is the decided mechanism (proposal, 2026-12-04).
The neutral language and disabled stoplist keep tokens close to PostgreSQL's `simple` configuration: no stemming, and no dropped stopwords, so `the` and `for` remain searchable in code.
Quoted terms are the documented way to pass user text to `CONTAINSTABLE` without operator parsing.

**Alternatives considered:**

- Adapter-owned token tables: rejected by the user (proposal, 2026-12-04); they duplicate a native feature and need their own tokenizer.
- `FREETEXTTABLE`: applies stemming and thesaurus expansion, which the ALL and ANY modes do not describe.

### Decision: RegexOnSqlServer

**Chosen:** REGEX prunes candidates with the pattern's mandatory literal, as PostgreSQL does: `raw_text LIKE '%literal%' ESCAPE '\'` under the binary collation, scoped to the contents visible in the search scope.
A pattern with no mandatory literal selects every content in scope.
The VFS then verifies each line with RE2, as on every store.

**Rationale:** The filter reads the base table, so REGEX reflects a commit at commit.
`REGEXP_LIKE` matches the whole stored text, so it would drop line matches (for example `foo$` on `foo\r\n`), and it refuses text over 2 MB and patterns over 8,000 bytes.
SQL Server has no substring index, so the filter reads the stored text of every content in scope; the search spec records this cost in `SearchResultPaging`.

**Alternatives considered:**

- `REGEXP_LIKE` as the filter: wrong results for line anchors, and size limits.
- An n-gram table maintained by the adapter: an adapter-built replacement for a missing native feature, which the project avoids.

### Decision: IsolationAndRetries

**Chosen:** The store runs at the database's default `READ COMMITTED` level and does not require `READ_COMMITTED_SNAPSHOT`.
Error 1205 (deadlock victim) is retryable and maps to the existing deadlock translation.
Errors 2627 and 2601 (unique key violation) map to the same conflict errors that the PostgreSQL and SQLite adapters raise.
The operator documentation recommends `READ_COMMITTED_SNAPSHOT ON`, which Azure SQL Database enables by default.

**Rationale:** The transaction contract (`MetadataTransactions`) relies on row locks for writes, not on the read isolation level, so it holds with or without snapshot reads.
Without snapshot reads, a reader waits for a writer's row lock, and lock waits make deadlocks more likely; the retry loop absorbs them.

**Alternatives considered:**

- Require `READ_COMMITTED_SNAPSHOT ON` at startup: on-premises databases default to off, and turning it on needs exclusive access to the database, which is an operator decision.

## Architecture

```text
VFS public method
  |-- require_canonical / identifier check   (character rule, every store)
  |-- path limit check (max_path_bytes)     (new path chosen by the call)
  |-- _authorize
  v
BaseSqlMetadataStore  (shared queries, transactions, retry loop)
  |-- hooks: engine, insert/upsert, row lock, JSON field, listing predicate,
  |          search candidates, retryable errors
  |
  +-- SqliteMetadataStore    (create_all at startup, FTS5)
  +-- PostgresMetadataStore  (Alembic revisions, pg_trgm, to_tsvector)
  +-- SqlServerMetadataStore (dialect variants of every revision,
                              Full-Text Search, LIKE prefilter)

search on SQL Server
  REGEX:    scope -> raw_text LIKE '%literal%'  (base table, at commit)
            -> VFS RE2 per line
  FULLTEXT: scope -> CONTAINSTABLE(raw_text, '"a" AND "b"')
            (full-text index, after background update) -> RANK order
```

## Where SQL Server is a poor fit

SQL Server can hold an ai-vfs workspace and pass the same contract tests as PostgreSQL.
It does so through accommodations, and some of them weaken what users and operators can expect.
An organization that can choose PostgreSQL should know these costs.

- **A new write is not searchable by FULLTEXT at once.**
  Full-Text Search updates its index in the background after commit, and Microsoft gives no time bound.
  An agent that writes a file and then searches for one of its words may not find it.
  On PostgreSQL and SQLite the same search finds it.
  REGEX search does find it at once on SQL Server, so an agent that needs read-your-writes search must use REGEX.
- **FULLTEXT ranks change without a write.**
  The index merges its fragments in the background, and a merge changes `RANK` values.
  A FULLTEXT search paged across a merge may repeat or skip a result.
  The paging contract allows this for any item whose position changes, but on SQL Server it happens even when no one writes.
- **REGEX search reads all text in scope.**
  SQL Server has no substring index, so every REGEX search reads the stored text of every file in its scope, and its cost grows with the total text size.
  A REGEX search over a large workspace root is much slower than on PostgreSQL, which uses a trigram index.
  Narrow scopes keep it fast.
- **The path limit cannot be raised.**
  The longest path is 1,600 bytes, and the longest file name 1,565 bytes.
  The 1,700-byte index key fixes this limit, and no database setting raises it.
  SQLite and MongoDB have no limit.
  PostgreSQL's limit under this change (1,300 bytes) is lower, but it comes from the current index layout, which a later migration could change.
- **Every store gives up some POSIX file names.**
  The character rule (no control characters, no space at the end of a segment) exists only because SQL Server pads strings before it compares them.
  It applies to every store, so SQLite and PostgreSQL users lose names they could use before.
- **Collation and padding need care in every new query.**
  Every string column must carry the binary UTF-8 collation.
  A column created without it compares case-insensitively, and a query on it returns wrong matches with no error.
  A future change that adds a column must remember this.
- **Readers can wait for writers.**
  Without `READ_COMMITTED_SNAPSHOT`, a read waits for a writer's row lock, and lock waits cause deadlocks that the store retries.
  Under heavy concurrent use, latency rises and retries increase.
- **Each application host needs an ODBC driver.**
  Microsoft ODBC Driver 18 is a system package, not a Python dependency, so `pip install` alone does not make the store work.
  Container images and developer machines need an extra install step.
- **Full-Text Search is optional on-premises.**
  An on-premises SQL Server 2025 install may lack the Full-Text feature, and the store refuses to start without it.
  The DBA must install it.
- **Managed Instance needs the right update policy.**
  A Managed Instance on the SQL Server 2022 update policy lacks the native `json` type, and the store refuses it.
  Changing the policy is an instance-level operation.
- **Local testing is heavier.**
  The SQL Server container image runs only on amd64, and the stock image does not include Full-Text Search, so tests need a custom image.
  On Apple Silicon the image runs under emulation, which is slow and may be unreliable.

## Spec Notes

- **Versioning scenarios:** `MigrationReindexThenRetireKeepsSearchUp` and `RollbackToStaleProfileVersionDerivesFreshArtifact` assert only that a search succeeds without `ReindexRequiredError`.
  The FULLTEXT omission allowance keeps them true on SQL Server, so versioning needs no delta.
- **`DerivedIndexRebuild`:** on SQL Server, the word representation is the full-text index, and its initial population runs in the background after the migration.
  The rebuild requirement says fresh results depend on the rebuild completing before serving.
  For FULLTEXT on SQL Server, the omission allowance in `ColdIndexFailsLoud` covers the time before population completes, so the requirement needs no change.
- **`MoveFile`:** the atomic-move sentence names its transactional stores ("SQLite, PostgreSQL") in a parenthesis, and this change does not modify `MoveFile`.
  The move guarantees for SQL Server rest on `MetadataTransactions`, which now lists SQL Server.
  Sync adds SQL Server to the parenthesis as a baseline wording fix.

## Risks

- **The SQL Server identity and order claims rest on reasoning about padding, not on a live server yet.**
  Mitigation: the differential identity and order test runs first in the task order, against a live SQL Server, with generated strings.
- **`aioodbc` or ODBC Driver 18 may not return the native `json` type cleanly.**
  Mitigation: an early task round-trips a JSON field on a live server; the fallback is `NVARCHAR(max)` with `ISJSON`, which would lower the version floor, and that goes back to the user.
- **Full-Text Search may behave differently on a `VARCHAR(max)` column with a UTF-8 collation.**
  Mitigation: the FULLTEXT contract tests run with non-ASCII content.
- **Every earlier change adds schema that SQL Server must also hold.**
  This change starts after `2026-07-18-posix-filesystem-semantics` syncs (`ORDER.md`), so the revisions of `2026-11-10-access-grants-and-identity` (grant limits and the operator actor), `2026-10-02-operation-journal` (journal tables), and `2026-07-18-posix-filesystem-semantics` (directory records) exist when it starts.
  Mitigation: task 0.3 lists each table and index those revisions add, and task 7.3 gives each a SQL Server variant under the same key-length and collation rules; a directory-record index that holds a path follows the `parent_path_hash` layout if its key could exceed 1,700 bytes.
- **The public API moves before this change starts.**
  `2026-11-10-access-grants-and-identity` moves the principal operations from `VFS` to `Namespace`, `Session`, and `AccessManager`.
  Mitigation: the identifier and path-limit checks go on the public objects that exist when this change starts; task 0.3 confirms the list.
- **The test image is amd64-only and needs Full-Text Search installed.**
  Mitigation: the integration suite builds a custom image and runs SQL Server tests under the existing `just test integration` path; on Apple Silicon they may need a remote amd64 host.

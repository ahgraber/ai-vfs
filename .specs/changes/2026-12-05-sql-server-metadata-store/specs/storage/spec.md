# Delta for Storage

## ADDED Requirements

### Requirement: ExactStringIdentity

Every metadata store SHALL treat two strings that the protocol compares as equal only when they are the same sequence of characters.
This SHALL hold for paths, the path prefixes of grants, principal identifiers, namespace identifiers, and display names, in every lookup, uniqueness check, and grant match.
A store SHALL NOT treat as equal two such strings that differ only in letter case or in any other character.
Path order SHALL be the byte order of the paths' UTF-8 encodings on every store: of two paths, the one whose encoding is a prefix of the other's orders first, and otherwise the first byte that differs decides the order.

The VFS SHALL reject a principal identifier, namespace identifier, or display name argument that holds NUL, a control character (U+0001 to U+001F), or a character that cannot be encoded as UTF-8, or that ends with a space.
It SHALL raise `ValueError` before any permission check or storage access, and it SHALL create, change, and return nothing for that call.
Paths and grant path prefixes follow the same character rule, per segment, under file-operations `AbsolutePathsOnly`, which refuses a control character or a trailing space with `PathRefusedError`.

The migration command SHALL refuse to upgrade a database that holds a path, grant path prefix, identifier, or display name that these rules reject.
The refusal SHALL name each such string and SHALL leave the schema and data unchanged.

Serves: run-on-approved-database

#### Scenario: PathsDifferingInCaseAreDistinct

- **GIVEN** a SQLite, Postgres, SQL Server, or MongoDB metadata store
- **WHEN** `/A.md` is written with content X and `/a.md` is written with content Y
- **THEN** both writes create a file, a read of `/A.md` returns X, and a read of `/a.md` returns Y

#### Scenario: PathsPagedInUtf8ByteOrder

- **GIVEN** files `/d/é`, `/d/b`, `/d/a.md`, `/d/a!`, `/d/a b`, `/d/a`, and `/d/B`, on the SQLite, Postgres, SQL Server, and MongoDB stores, and a page bound of 1
- **WHEN** `/d/` is listed page by page on each store, each call passing the position from the previous page
- **THEN** each store returns `/d/B`, `/d/a`, `/d/a b`, `/d/a!`, `/d/a.md`, `/d/b`, and `/d/é` in that order, each exactly once

#### Scenario: IdentifierEndingInSpaceRejected

- **GIVEN** a SQLite, Postgres, SQL Server, or MongoDB metadata store, and a principal P with a read grant on `/notes/` and a file `/notes/a.md`
- **WHEN** `/notes/a.md` is read with P's identifier followed by one space as the principal
- **THEN** a `ValueError` that is not a `VFSError` is raised before any permission check or storage access, and no content is returned

#### Scenario: DisplayNameEndingInSpaceRejected

- **GIVEN** a SQLite, Postgres, SQL Server, or MongoDB metadata store and a principal whose display name is `agent-bob`
- **WHEN** the display name `agent-bob` followed by one space is resolved for the principal entity type
- **THEN** a `ValueError` that is not a `VFSError` is raised before any storage access, and no identifier is returned

#### Scenario: DisplayNameWithControlCharacterRejected

- **GIVEN** a SQLite, Postgres, SQL Server, or MongoDB metadata store
- **WHEN** a principal is created with the display name `agent` followed by a tab and `bob`
- **THEN** a `ValueError` that is not a `VFSError` is raised before any storage access, and no principal or name is stored

#### Scenario: PostgresMigrationRefusesDatabaseHoldingRejectedString

- **GIVEN** a Postgres metadata database at the revision before this change, holding a file at `/notes` (one trailing space) and a principal whose display name is `agent` followed by a tab
- **WHEN** the migration command runs
- **THEN** it refuses, its error names `/notes` and the display name, and the database's schema revision and data are unchanged

### Requirement: StorePathLimit

Each metadata store SHALL report the longest path it can hold, as a number of UTF-8 bytes, through a protocol member (`max_path_bytes`); a store with no limit SHALL report `None`.
A store that reports a limit SHALL hold every path that meets both of these limits:

- the path's UTF-8 encoding is no longer than the reported limit, and
- the path's last segment (the file name) is no longer than the reported limit minus 35 bytes, so the file's path under the trash prefix (file-operations `TrashPrefix`) also fits.

A write, copy, or move that would give a file a path over either limit, or a path the store cannot hold, SHALL raise `PathRefusedError` (file-operations `PathRefusedErrorClass`) and SHALL change nothing.
The error message SHALL name the path, its length in UTF-8 bytes, and the limit it exceeds.
A move of a directory SHALL be refused as a whole when any path it would give a member is over a limit.
A store SHALL NOT let a driver or database error about a path it cannot hold reach the caller.

Serves: run-on-approved-database

#### Scenario: LimitReportedOnEveryStore

- **GIVEN** a SQLite, Postgres, SQL Server, and MongoDB metadata store
- **WHEN** `max_path_bytes` is read on each
- **THEN** SQLite and MongoDB report `None`, Postgres and SQL Server report a positive number, and on each of those two a write of a path of random letters and digits whose directory part and file name are as long as both limits allow succeeds

#### Scenario: OverlongWriteRefused

- **GIVEN** a SQL Server metadata store and a canonical path whose UTF-8 encoding is longer than its `max_path_bytes`
- **WHEN** a principal writes a file at that path
- **THEN** the write raises `PathRefusedError` whose message names the path, its length in bytes, and the limit, and no file and no version exist at that path

#### Scenario: LimitCountsUtf8Bytes

- **GIVEN** a SQL Server metadata store and a canonical path of `é` characters (two UTF-8 bytes each) whose character count is within `max_path_bytes` but whose UTF-8 encoding is longer than it
- **WHEN** a principal writes a file at that path
- **THEN** the write raises `PathRefusedError`, and no file exists at that path

#### Scenario: OverlongFileNameRefused

- **GIVEN** a SQL Server metadata store and a canonical path whose whole length fits `max_path_bytes` but whose file name is longer than `max_path_bytes` minus 35 bytes
- **WHEN** a principal writes a file at that path
- **THEN** the write raises `PathRefusedError`, and no file exists at that path

#### Scenario: OverlongMoveDestinationRefused

- **GIVEN** a SQL Server metadata store, file F at `/a.md`, and a canonical destination path longer than `max_path_bytes`
- **WHEN** a principal moves F to that destination
- **THEN** the move raises `PathRefusedError`, and F is still at `/a.md`

#### Scenario: OverlongCopyDestinationRefused

- **GIVEN** a SQL Server metadata store, file F at `/a.md`, and a canonical destination path longer than `max_path_bytes`
- **WHEN** a principal copies F to that destination
- **THEN** the copy raises `PathRefusedError`, F is unchanged, and no file exists at the destination

#### Scenario: DirectoryMoveWithOneOverlongMemberRefused

- **GIVEN** a SQL Server metadata store and a directory `/d/` holding a short-named file and a file whose path under a longer destination prefix would exceed `max_path_bytes`
- **WHEN** a principal moves `/d/` to that longer prefix
- **THEN** the move raises `PathRefusedError` naming the member that does not fit, and both files are still under `/d/`

#### Scenario: DisplacedFileAlwaysFitsTheTrash

- **GIVEN** a SQL Server metadata store, file G at a path whose file name is exactly `max_path_bytes` minus 35 bytes long, and file F at `/a.md`
- **WHEN** a principal moves F onto G's path with `replace`
- **THEN** the move succeeds, F is at G's former path, and G is under the trash prefix

#### Scenario: PostgresRefusesPathItCannotHold

- **GIVEN** a Postgres metadata store and a canonical path of 10,000 random letters and digits
- **WHEN** a principal writes a file at that path
- **THEN** the write raises `PathRefusedError`, no driver error reaches the caller, and no file exists at that path

#### Scenario: SqliteHoldsLongPath

- **GIVEN** a SQLite metadata store and a canonical path of 10,000 random letters and digits
- **WHEN** a principal writes a file at that path and reads it back
- **THEN** the write succeeds and the read returns the written content

## MODIFIED Requirements

### Requirement: MetadataStoreProtocol

> Previously: the shipped exemplar adapters were SQLite, Postgres, and MongoDB; the protocol had no path-limit member; the migration command and store startup did not check the database for features the store requires; and the cross-store scenarios did not sample SQL Server.

The system SHALL define a MetadataStore protocol with methods for store lifecycle (`initialize` and `close`), file CRUD, version CRUD, permission checks, audit event persistence, name resolution, search artifact updates, GC queries, the blob reference registry, the GC sweep lease, the index-profile record, and the store's path limit (`StorePathLimit`).
All adapters SHALL implement this protocol.
The protocol SHALL declare every method the VFS calls on a metadata store, and SHALL declare no method that no VFS operation calls.
A method that only native text search uses SHALL belong to the optional `NativeTextSearch` capability (search `NativeTextSearchCapability`), not to this protocol.
A search artifact update SHALL replace the artifact of one provider key on one version and SHALL keep the artifacts of all other provider keys on that version, also when updates for different provider keys on that version run at the same time.
`close()` SHALL release the connections and other resources that the store holds; when the VFS is closed, it SHALL close its metadata store.
Every protocol method SHALL take its arguments as file-operations `KeywordOnlyArguments` states, and the VFS SHALL pass every argument by name.
The protocol spans two backend families — **relational** (SQLite, Postgres, SQL Server, and any other RDBMS) and **document** (MongoDB-wire stores, including Azure Cosmos DB for MongoDB) — and is defined at the **weakest common denominator** of the two, so any backend in either family is substitutable behind it (see `MetadataTransactions`, `MetadataCASSemantics`).
The shipped exemplar adapters are SQLite, Postgres, SQL Server, and MongoDB; each round-trips files and versions identically and persists the extensible `search_meta` and `detail` fields as backend-native structures (JSON for SQLite, JSONB for Postgres, the `json` type for SQL Server, subdocuments for document stores).

Every file SHALL have a stable identity (`File.id`) that does not change when the file's path changes.
Version records SHALL be keyed by the owning file's identity; the file's path is a mutable attribute of the file record.
Within a namespace, at most one file — live or tombstoned — SHALL own a given path at a time.
A file record write that would give a path to a second file SHALL raise `DestinationExistsError` and change nothing, also when two writers create the path at the same time.
A file record write SHALL NOT change the path of an existing file: a write that carries an existing file's identity with a different path SHALL raise `ConflictError` and change nothing, and only a rename changes a file's path.
A write that does both, giving an existing file a path that another file owns, SHALL raise `ConflictError`.
Each grant SHALL have an identity that no other grant holds: a grant write that reuses the identity of a grant with a different principal, namespace, or path prefix SHALL raise `ConflictError` and change nothing.
A write of a grant with the same principal, namespace, and path prefix as a stored grant SHALL replace that grant.
Every collection query in the protocol — the recursive and non-recursive file listing, the immediate-children listing, the version history of a file, and the files a GLOB or FIND search selects — SHALL accept a page bound and an opaque position, SHALL return entries in a stable order from that position, and SHALL report whether more entries follow the page.
When the caller supplies a principal's read rules, each such query SHALL return only entries visible under those rules (access-control `InvisiblePruning`), and the page bound SHALL count visible entries, so pruning never shortens a page that is not the last.
Every adapter in both families SHALL answer these queries; none is an optional capability.
An adapter whose schema is managed by migrations rather than created at startup SHALL refuse to start unless the schema is at the revision the installed package requires — including a database that was never migrated — with an error naming the found and required revisions and the migration command; its startup SHALL NOT create or alter schema.
The installed package SHALL ship those migrations and a migration command that upgrades the configured metadata database to the required revision, reading the database from the store's own configuration; the command SHALL refuse, without changing the schema, a database that holds the store's tables but records no migration revision.
The command SHALL also refuse, before it changes any schema, a database that lacks a database feature or version the store requires, with an error that names the missing feature or the found and required versions.
The store SHALL refuse to start against such a database with the same error.

Serves: run-on-approved-database

#### Scenario: SQLiteAdapter

- **GIVEN** metadata_store_uri="sqlite:///./aifs.db"
- **WHEN** the VFS is initialized
- **THEN** a SQLiteMetadataStore is instantiated and tables are created

#### Scenario: PostgresAdapterRoundTrip

- **GIVEN** a PostgresMetadataStore initialized against metadata_store_uri="postgresql://localhost/aifs"
- **WHEN** a file and a version carrying non-empty `search_meta` and `detail` are written, then read back
- **THEN** the returned FileMeta and VersionMeta equal what was written, including the `search_meta` and `detail` contents stored as JSONB

#### Scenario: MigratedSchemaRequired

- **GIVEN** a PostgreSQL database whose schema is at an older migration revision, or was never migrated
- **WHEN** a PostgresMetadataStore is initialized against it
- **THEN** initialization fails with an error naming the found and required revisions and the `ai-vfs-migrate` command, and the database schema is unchanged

#### Scenario: PackagedMigrationsUpgradeDatabase

- **GIVEN** the installed package and a PostgreSQL database that is empty or at an earlier migration revision
- **WHEN** `ai-vfs-migrate` runs with `AIFS_METADATA_STORE_URI` set to that database
- **THEN** the schema is at `REQUIRED_SCHEMA_REVISION` and a PostgresMetadataStore initializes against it

#### Scenario: UnversionedSchemaRefused

- **GIVEN** a database that holds the store's tables but no Alembic version record
- **WHEN** `ai-vfs-migrate` runs against it
- **THEN** it fails without changing the schema, and the error names the manual steps: verify the schema, stamp the matching revision, and rerun the command

#### Scenario: MongoAdapterRoundTrip

- **GIVEN** a MongoMetadataStore initialized against metadata_store_uri="mongodb://localhost/aifs"
- **WHEN** a file and a version carrying non-empty `search_meta` and `detail` are written, then read back
- **THEN** the returned FileMeta and VersionMeta equal what was written, including the `search_meta` and `detail` contents stored as native subdocuments

#### Scenario: VersionsKeyedByFileIdentity

- **GIVEN** a file with identity F at path `/a.md` and three versions
- **WHEN** the file's path attribute is changed to `/b.md` and versions are queried for F
- **THEN** the same three version records are returned

#### Scenario: PathOwnedByOneFile

- **GIVEN** a file (live or tombstoned) owns `/x.md` in namespace N
- **WHEN** a second file record in N is written with path `/x.md`
- **THEN** the write raises `DestinationExistsError`, and the first file still owns `/x.md`

#### Scenario: ConcurrentCreatesOfOnePathRefused

- **GIVEN** a SQLite, Postgres, SQL Server, or MongoDB metadata store and no file at `/x.md` in namespace N
- **WHEN** two writers each write a new file record with path `/x.md` at the same time
- **THEN** one write succeeds, the other raises `DestinationExistsError`, and exactly one file owns `/x.md`

#### Scenario: FileRecordCannotChangePath

- **GIVEN** a SQLite, Postgres, SQL Server, or MongoDB metadata store and file F at `/a.md`
- **WHEN** a file record with F's identity and path `/b.md` is written
- **THEN** the write raises `ConflictError`, F is still at `/a.md`, and nothing is at `/b.md`

#### Scenario: FileRecordCannotTakeAnotherFilesPath

- **GIVEN** a SQLite, Postgres, SQL Server, or MongoDB metadata store, file F at `/a.md`, and file G at `/b.md`
- **WHEN** a file record with F's identity and path `/b.md` is written
- **THEN** the write raises `ConflictError`, F is still at `/a.md`, and G is still at `/b.md`

#### Scenario: GrantIdentityNotReused

- **GIVEN** a SQLite, Postgres, SQL Server, or MongoDB metadata store and a stored grant G for principal P on `/a/`
- **WHEN** a grant with G's identity is written for principal P on `/b/`
- **THEN** the write raises `ConflictError`, G is unchanged, and no grant on `/b/` is stored

#### Scenario: RegrantReplacesGrant

- **GIVEN** a stored grant for principal P on `/a/` with operations `read`
- **WHEN** a grant with a new identity is written for principal P on `/a/` with operations `read` and `write`
- **THEN** P holds one grant on `/a/`, with the new identity and operations `read` and `write`

#### Scenario: ListDirPaged

- **GIVEN** 250 live files under `/data/` and a page bound of 100
- **WHEN** `list_dir` is called three times, each passing the cursor from the previous page
- **THEN** the pages contain 100, 100, and 50 entries in ascending path order with no duplicates or gaps, and only the last page reports that no more entries follow

#### Scenario: ListVersionsPaged

- **GIVEN** a file with 120 versions on each of the SQLite, Postgres, SQL Server, and MongoDB stores, and a page bound of 50
- **WHEN** the version history is read three times, each passing the position from the previous page
- **THEN** the pages hold versions 120–71, 70–21, and 20–1, and only the last page reports that no more entries follow

#### Scenario: PageBoundCountsVisibleEntries

- **GIVEN** 300 files under `/data/` of which every second file is under a prefix the principal may not read, and a page bound of 100
- **WHEN** the file listing is paged with the principal's read rules on each store
- **THEN** every page except the last holds exactly 100 visible entries, and no page holds a hidden entry

#### Scenario: SearchSelectionPagedOnEveryFamily

- **GIVEN** 250 files matching a GLOB pattern on the SQLite, Postgres, SQL Server, and MongoDB stores, and a page bound of 100
- **WHEN** the files the pattern selects are paged
- **THEN** each store returns 100, 100, and 50 entries in ascending path order, and only the last page reports that no more entries follow

#### Scenario: MinimalAdapterRunsEndToEnd

- **GIVEN** a third-party metadata store that implements every method of the MetadataStore protocol with the protocol's parameter names, declares every parameter keyword-only, implements no other method, and whose `native_text_search()` returns `None`
- **WHEN** a VFS over it initializes, writes, reads, lists, runs GLOB, FIND, and REGEX searches, moves, deletes, runs GC and reindex, and closes
- **THEN** every operation completes without an `AttributeError` or `TypeError`, and the store's `close()` ran once

#### Scenario: StoreClosedWithVfs

- **GIVEN** a VFS over a SQLite, Postgres, SQL Server, or MongoDB metadata store
- **WHEN** `VFS.close()` completes
- **THEN** the metadata store's `close()` ran once

#### Scenario: OptionalArgumentIsKeywordOnly

- **GIVEN** a SQLite, Postgres, SQL Server, or MongoDB metadata store and a file F with three versions
- **WHEN** `get_version(F.id, 2)` is called with the version number as a positional argument, and then `get_version(file_id=F.id, version_number=2)` is called
- **THEN** the first call raises `TypeError`, and the second returns version 2

#### Scenario: ArtifactUpdateKeepsOtherProviderKeys

- **GIVEN** a version whose `search_meta` holds artifacts under provider keys A and B
- **WHEN** the artifact under A is updated
- **THEN** the version holds the new artifact under A and the unchanged artifact under B

#### Scenario: ConcurrentArtifactUpdatesKeepBothKeys

- **GIVEN** a SQLite, Postgres, SQL Server, or MongoDB metadata store and a version whose `search_meta` holds artifacts under provider keys A and B
- **WHEN** the artifact under A and the artifact under B are updated at the same time
- **THEN** the version holds both new artifacts

#### Scenario: ArtifactKeyKeptExactly

- **GIVEN** a SQLite, Postgres, SQL Server, or MongoDB metadata store and a version
- **WHEN** artifacts are stored under the provider keys `a"b`, `a\b`, `vfs.a.b`, and `$a`
- **THEN** the version holds each artifact under exactly the key it was given

#### Scenario: EveryArgumentByName

- **GIVEN** a SQLite, Postgres, SQL Server, or MongoDB metadata store and a file at `/a.md` in namespace N
- **WHEN** `get_file(N, path="/a.md")` is called with the namespace positional, and then `get_file(namespace_id=N, path="/a.md")` is called
- **THEN** the first call raises `TypeError`, and the second returns the file

#### Scenario: SqlServerAdapterRoundTrip

- **GIVEN** a SQL Server metadata store initialized against an Azure SQL Database or SQL Server 2025 database migrated to the required revision
- **WHEN** a file and a version carrying non-empty `search_meta` and `detail` are written, then read back
- **THEN** the returned FileMeta and VersionMeta equal what was written, including the `search_meta` and `detail` contents stored as the `json` type

#### Scenario: MigrationRefusesDatabaseWithoutRequiredFeature

- **GIVEN** a SQL Server 2022 database, and separately a SQL Server 2025 database without Full-Text Search installed
- **WHEN** `ai-vfs-migrate` runs against each
- **THEN** each run fails without changing the schema, the first error names the found and required versions, and the second names Full-Text Search

#### Scenario: PostgresMigrationRefusesDatabaseWithoutTrigramExtension

- **GIVEN** a PostgreSQL database on which the `pg_trgm` extension is not available
- **WHEN** `ai-vfs-migrate` runs against it
- **THEN** the run fails without changing the schema, and the error names `pg_trgm`

#### Scenario: StoreRefusesToStartWithoutRequiredFeature

- **GIVEN** a SQL Server database migrated to the required revision, from which Full-Text Search was later removed by restoring it to an instance without Full-Text Search
- **WHEN** a SQL Server metadata store is initialized against it
- **THEN** initialization fails with an error that names Full-Text Search

### Requirement: MetadataTransactions

> Previously: the SQLite and PostgreSQL stores were the transactional stores.

The MetadataStore protocol SHALL include an optional `transaction()` async context manager for atomic multi-step operations.

A metadata store is **transactional** when it gives every `transaction()` block two guarantees, and a transactional store SHALL give both:

- **Atomicity:** the writes made inside the block SHALL all commit when the block exits normally, and none SHALL be visible when it raises.
- **No lost update:** for every record the block locked for update or changed with a conditional write (one that applies only while the record holds the state the block read), the block SHALL NOT commit a write based on a state of that record that another writer committed after the block read it; the other writer waits until the block ends, the conditional write fails with `ConflictError`, or the block fails with `RetryableTransactionError`.

A store that is not transactional makes neither guarantee, and its `transaction()` MAY run the block without a database transaction.

When a transaction, or a lock taken inside a transaction, fails because of a serialization failure, a deadlock, or a write over a read that the database reports as stale — a failure that a new attempt of the whole transaction can resolve — the store SHALL raise `RetryableTransactionError`, a subclass of `ConflictError`, and SHALL NOT let the driver's error reach the caller.
A store SHALL NOT raise `RetryableTransactionError` for any other failure.
`RetryableTransactionError` is the only signal from which a caller decides to retry a transaction (file-operations `MoveRetriesRetryableTransactionError`).

**Contract floor (weakest common denominator).**
Being transactional is not part of the protocol contract.
The SQLite, PostgreSQL, and SQL Server stores are transactional.
The MongoDB store is not, on any deployment: its `transaction()` runs the block without a database transaction.
Callers performing multi-document mutations on a store that is not transactional SHALL NOT rely on `transaction()` rollback for non-destructiveness; they SHALL order writes so partial failure is non-destructive (see file-operations `MoveFile`).

> **Pre-implementation gate (document family):** before implementing or certifying a document-store adapter, verify the target deployment's actual transaction support, Mongo wire-protocol version, and indexing/throughput behavior (e.g. Cosmos RU limits and required field indexes) against current vendor documentation — the Mongo-wire compatibility surface differs across MongoDB replica sets and Cosmos tiers.

Serves: run-on-approved-database

#### Scenario: TransactionRollbackOnError

- **GIVEN** a transaction is active on a transactional store (SQLite, PostgreSQL, or SQL Server)
- **WHEN** an exception occurs during the transaction
- **THEN** all operations within the transaction are rolled back

#### Scenario: SecondSqliteWriterWaits

- **GIVEN** two SQLite stores over one database file, and a transaction on the first that has read file F
- **WHEN** the second store changes F while that transaction is open, and the transaction then changes F
- **THEN** the second store's change waits until the transaction ends, so the transaction's change is based on the F it read, and both changes commit in that order

#### Scenario: LockedPostgresRecordWaits

- **GIVEN** a PostgreSQL transaction that has locked file F for update
- **WHEN** another writer changes F while that transaction is open
- **THEN** the other writer's change waits until the transaction ends

#### Scenario: LockedSqlServerRecordWaits

- **GIVEN** a SQL Server transaction that has locked file F for update
- **WHEN** another writer changes F while that transaction is open
- **THEN** the other writer's change waits until the transaction ends

#### Scenario: SerializationFailureTranslated

- **GIVEN** two concurrent Postgres transactions that conflict so that the database aborts one of them with a serialization failure
- **WHEN** the aborted transaction ends
- **THEN** the store raises `RetryableTransactionError`, which is a `ConflictError`, and the driver's error does not reach the caller

#### Scenario: DeadlockTranslated

- **GIVEN** two concurrent Postgres transactions that lock the same two files in opposite order, so that the database aborts one of them as a deadlock
- **WHEN** the aborted transaction ends
- **THEN** the store raises `RetryableTransactionError`, and the driver's error does not reach the caller

#### Scenario: SqlServerDeadlockTranslated

- **GIVEN** two concurrent SQL Server transactions that lock the same two files in opposite order, so that the database chooses one of them as the deadlock victim
- **WHEN** the victim transaction ends
- **THEN** the store raises `RetryableTransactionError`, and the driver's error does not reach the caller

#### Scenario: OtherFailureNotRetryable

- **GIVEN** a transaction on a SQLite, Postgres, SQL Server, or MongoDB store that fails because a rename targets a path that another file owns
- **WHEN** the transaction ends
- **THEN** the store raises `DestinationExistsError`, not `RetryableTransactionError`

### Requirement: URIBasedStoreResolution

> Previously: the metadata URI schemes were `sqlite`, `postgresql`, and `mongodb` with their alternate spellings, and only a missing Python extra had an actionable error.

The system SHALL resolve storage adapter implementations from the URI scheme at VFS construction time: `sqlite`, `postgresql` (also written `postgres` or `postgresql+asyncpg`), `mssql` (also written `mssql+aioodbc`), and `mongodb` (also written `mongodb+srv`) for metadata, and `file` and `s3` for blobs.
The `mongodb` scheme covers any Mongo-wire-compatible document store, including Azure Cosmos DB for MongoDB.
A blob store URI with no scheme SHALL name a local directory: an absolute path as given, and a relative path relative to the working directory when the VFS is constructed; an empty blob store URI SHALL be refused with `ValueError`.
A `file` URI SHALL name the directory that RFC 8089 defines: `file:///data/blobs/` and `file://localhost/data/blobs/` name the absolute directory `/data/blobs/`.
A `file` URI whose decoded path is not absolute, holds a `.` or `..` segment, or begins with `//`, that names a host other than `localhost`, or that has a query or a fragment, SHALL be refused with `ValueError` at VFS construction, with a message that gives the plain path or the `file:///` URI to use instead.
The migration command SHALL accept every metadata store URI form that the VFS accepts.
Importing an adapter whose optional dependency is not installed SHALL raise a clear, actionable error naming the missing extra.
An `mssql` URI SHALL accept the ODBC driver and connection-encryption options as query parameters; a URI that names no driver SHALL select Microsoft ODBC Driver 18 for SQL Server.
Initializing the SQL Server store on a host where the driver its URI selects is not installed SHALL raise an actionable error naming that driver.

Serves: run-on-approved-database

#### Scenario: URIResolution

- **GIVEN** metadata_store_uri starts with "sqlite:///"
- **WHEN** the VFS initializes
- **THEN** SQLiteMetadataStore is used

#### Scenario: PostgresURIResolution

- **GIVEN** metadata_store_uri starts with "postgresql://", "postgres://", or "postgresql+asyncpg://"
- **WHEN** the VFS initializes
- **THEN** PostgresMetadataStore is used

#### Scenario: SqlServerURIResolution

- **GIVEN** metadata_store_uri starts with "mssql://" or "mssql+aioodbc://"
- **WHEN** the VFS initializes
- **THEN** the SQL Server metadata store is used

#### Scenario: MongoURIResolution

- **GIVEN** metadata_store_uri starts with "mongodb://" or "mongodb+srv://"
- **WHEN** the VFS initializes
- **THEN** MongoMetadataStore is used, with the URI as given

#### Scenario: S3URIResolution

- **GIVEN** blob_store_uri starts with "s3://"
- **WHEN** the VFS initializes
- **THEN** S3BlobStore is used

#### Scenario: FileURINamesAbsoluteDirectory

- **GIVEN** blob_store_uri="file:///data/blobs/"
- **WHEN** the VFS initializes
- **THEN** the local FS blob store keeps its blobs under `/data/blobs/`, whatever the working directory

#### Scenario: PlainPathNamesLocalDirectory

- **GIVEN** blob_store_uri="./aifs_blobs/" and a working directory W
- **WHEN** the VFS initializes
- **THEN** the local FS blob store keeps its blobs under `W/aifs_blobs/`

#### Scenario: AmbiguousFileURIRefused

- **GIVEN** blob_store_uri="file:///./aifs_blobs/", and separately "file:////data/blobs/", "file://otherhost/data/", "file:///a/%2E%2E/b/", and "file:///data/blobs/?mode=ro"
- **WHEN** the VFS is constructed
- **THEN** each construction raises `ValueError` whose message gives the spelling to use instead, and no blob directory is created

#### Scenario: MigrationCommandAcceptsEveryURIForm

- **GIVEN** AIFS_METADATA_STORE_URI is a `postgres://` or `postgresql+asyncpg://` URI, and separately a `mongodb+srv://` URI
- **WHEN** the migration command runs
- **THEN** it migrates the PostgreSQL database, and it reports that the MongoDB backend has no migrations

#### Scenario: MigrationCommandAcceptsSqlServerURI

- **GIVEN** AIFS_METADATA_STORE_URI is an `mssql://` URI, and separately an `mssql+aioodbc://` URI, naming an empty SQL Server 2025 database
- **WHEN** the migration command runs
- **THEN** it migrates the database to the required revision, and a SQL Server metadata store initializes against it

#### Scenario: MissingExtraRaises

- **GIVEN** a `postgresql://` URI but the `asyncpg` extra is not installed
- **WHEN** the VFS initializes
- **THEN** an error is raised naming the missing optional dependency

#### Scenario: MissingSqlServerExtraRaises

- **GIVEN** an `mssql://` URI but the `mssql` extra is not installed
- **WHEN** the VFS initializes
- **THEN** an error is raised naming the `mssql` extra

#### Scenario: MissingOdbcDriverRaises

- **GIVEN** an `mssql://` URI with no driver parameter, the `mssql` extra installed, and no Microsoft ODBC Driver 18 for SQL Server on the host
- **WHEN** the VFS initializes
- **THEN** an error is raised naming Microsoft ODBC Driver 18 for SQL Server, and no driver-library error reaches the caller

### Requirement: PrefixQueryLiteralMatching

> Previously: the requirement named only `%`, `_`, and `\` as characters that match only themselves, and did not cover the path prefixes of read rules.

The system SHALL treat path-prefix arguments to storage queries as **literal strings**, not as SQL LIKE patterns or regex expressions.
Every character in a path prefix SHALL match only itself on every store, including each character that a store's pattern syntax treats as special, such as `%`, `_`, `\`, `[`, `]`, and `^`.
This SHALL also hold for the path prefixes of the read rules that a query applies (access-control `InvisiblePruning`).

A file at path `/my_dir/report.txt` SHALL be returned when listing the prefix `/my_dir/`, and SHALL NOT be returned when listing `/myXdir/` (where `X` is any single character), even though the SQL LIKE pattern `/my_dir/%` would match `/myXdir/` if `_` were treated as a wildcard.

Serves: run-on-approved-database

#### Scenario: UnderscoreInPrefixMatchesLiterally

- **GIVEN** a file exists at `/my_dir/report.txt`
- **WHEN** the prefix `/my_dir/` is used to list files
- **THEN** `/my_dir/report.txt` is returned and `/myXdir/report.txt` is NOT returned

#### Scenario: PercentInPrefixMatchesLiterally

- **GIVEN** a file exists at `/data%2F/file.txt`
- **WHEN** the prefix `/data%2F/` is used to list files
- **THEN** `/data%2F/file.txt` is returned and only files under that exact prefix are returned

#### Scenario: BracketInPrefixMatchesLiterally

- **GIVEN** files at `/proj[1]/a.txt` and `/proj1/b.txt` on the SQLite, Postgres, SQL Server, and MongoDB stores
- **WHEN** the prefix `/proj[1]/` is used to list files on each store
- **THEN** each store returns `/proj[1]/a.txt` and does not return `/proj1/b.txt`

#### Scenario: BracketInReadRuleMatchesLiterally

- **GIVEN** a principal whose only read rule covers the prefix `/proj[1]/`, and files at `/proj[1]/a.txt` and `/proj1/b.txt`, on the SQLite, Postgres, SQL Server, and MongoDB stores
- **WHEN** the principal lists `/` recursively on each store
- **THEN** each store returns `/proj[1]/a.txt` and does not return `/proj1/b.txt`

### Requirement: NativeTextSearchStorage

> Previously: only the SQLite and Postgres stores implemented the capability, each store derived a trigram representation for REGEX, and `index_text` populated every derived representation in the version transaction.

The SQLite, Postgres, and SQL Server metadata stores SHALL implement the `NativeTextSearch` capability, persisting the raw decoded text as content-addressed text records keyed by `(provider_key, params_hash, content_hash)`.
From that stored text each store SHALL serve both search modalities:

- REGEX, whose candidates SHALL include every content that holds a line the pattern matches; a store MAY narrow the candidates with a **trigram** (substring) representation derived from the stored text, or by a literal that every match of the pattern contains, and
- FULLTEXT, through a **word-token** representation derived from the stored text.

Every derived representation SHALL be **non-stemming** (language-neutral) and derived from the same `raw_text`.
The word-token representation SHALL impose no minimum token length, so sub-trigram terms (e.g. `s3`) are matchable in FULLTEXT.
Introducing or rebuilding the word representation SHALL NOT change `params_hash` (the stored `raw_text` is tokenizer-independent, and `params_hash` is shared by every representation derived from it); see versioning `DerivedIndexRebuild`.

The capability SHALL return REGEX candidates — the content that the store's REGEX candidate filter admits for the query — in a stable content order starting at a given position (inclusive), a bounded batch at a time.
The capability SHALL return FULLTEXT candidates ranked by the store, in a stable order of descending rank starting at a given position (inclusive), under a page bound.
The stored text returned for one batch or page SHALL be bounded by that batch or page, not by the number of candidates the query admits.
Ranking MAY examine every content that matches the FULLTEXT terms, on each page; the store SHALL NOT keep ranking state between pages.

`index_text` SHALL run in the same transaction as the version write on these stores: the text record and the version's search artifact SHALL commit with the version, or not at all.
On every store, REGEX candidate selection SHALL reflect a text record as soon as the transaction that wrote it commits.
A store whose word-token representation can reflect a text record when the transaction that wrote it commits SHALL do so.
A store whose word-token representation reflects a text record only after that commit SHALL begin to reflect the record without an operator action, a scheduled job, or a later write, and the record becomes matchable by FULLTEXT once the representation has processed it (search `ColdIndexFailsLoud` states what a search may omit before then).
Such a store SHALL refuse to start when its word-token representation is not set to update itself after each commit, with an error that names the setting.
A text artifact SHALL be reclaimed only when its `content_hash` is reclaimable per the `BlobReferenceRegistry` (no retained version references it and no in-progress write holds it) or when its `params_hash` belongs to a retired index profile; reclamation SHALL be derived at GC time, not from an eager reference count, and SHALL remove the content from all derived representations.
Reclamation of a content hash — the reference check, the text-artifact deletion, and the blob deletion — SHALL be mutually exclusive with any write that publishes a version referencing that hash, on every replica that shares the store: a write that publishes before reclamation begins keeps its text and blob; a write that begins after reclamation has taken the hash re-registers and re-stores it.
There SHALL be no window in which a retained version's blob or text artifact is absent.
Document stores SHALL NOT expose the capability — `NativeTextSearch` is a relational-exemplar feature; a document store's `native_text_search()` SHALL return `None`.
The stored text SHALL be treated as content at the same confidentiality level as blob content.

Serves: grep-on-sql-server

#### Scenario: TwoDerivedRepresentationsPerBackend

- **GIVEN** a SQLite, Postgres, or SQL Server store with `NativeTextSearch` active and a text version written
- **WHEN** the content is indexed, and on SQL Server its full-text index reports no pending changes
- **THEN** the content is matchable both by REGEX (substring) and by FULLTEXT (non-stemming word tokens), and a sub-trigram FULLTEXT term such as `s3` matches the content that contains it

#### Scenario: ContentAddressedTextDedup

- **GIVEN** two versions (different paths) share the same `content_hash` under one index profile
- **WHEN** both are indexed
- **THEN** a single stored text record holds the text, referenced by both versions' artifacts

#### Scenario: IndexTextInVersionTransaction

- **GIVEN** a write to a SQLite or Postgres store with `NativeTextSearch` active
- **WHEN** the version row is committed
- **THEN** the text artifact (and its derived representations) are committed in the same transaction (both present, or neither on rollback)

#### Scenario: TextRecordInVersionTransactionOnSqlServer

- **GIVEN** a write to a SQL Server store with `NativeTextSearch` active, and a second write whose transaction is rolled back
- **WHEN** the first version row is committed
- **THEN** the first write's text record and search artifact are committed with its version, and the rolled-back write left neither

#### Scenario: RegexReflectsCommitOnEveryStore

- **GIVEN** a SQLite, Postgres, or SQL Server store with `NativeTextSearch` active
- **WHEN** a text file containing the word `quokka` is written, and a REGEX search for `quokka` runs as soon as the write returns
- **THEN** the search returns the file

#### Scenario: DeferredRepresentationCatchesUpWithoutTrigger

- **GIVEN** a SQL Server store with `NativeTextSearch` active, and a text file containing the word `quokka` written with no later write, operator action, or scheduled job
- **WHEN** the store's full-text index reports no pending changes, and a FULLTEXT search for `quokka` runs
- **THEN** the search returns the file

#### Scenario: IndexThatDoesNotUpdateItselfRefusesStart

- **GIVEN** a SQL Server database migrated to the required revision whose full-text index change tracking an operator set to manual
- **WHEN** a SQL Server metadata store is initialized against it
- **THEN** initialization fails with an error that names full-text change tracking

#### Scenario: TextArtifactGcFollowsContentOrphan

- **GIVEN** a `content_hash` whose last referencing version is reclaimed by GC
- **WHEN** the blob-orphan sweep runs
- **THEN** the blob and the content-addressed text artifacts for that `content_hash` — across both derived representations — are deleted

#### Scenario: LiveReferencedContentNeverSwept

- **GIVEN** a `content_hash` referenced by at least one live (non-tombstone) version
- **WHEN** the blob-orphan sweep runs
- **THEN** neither its blob nor its text artifacts are deleted — the live reference is honored

#### Scenario: ReviveDuringSweepNeverLoses

- **GIVEN** a `content_hash` with no references that a sweep has selected for reclamation, and a concurrent write on another replica that publishes a version referencing that hash
- **WHEN** both complete in either order
- **THEN** the published version's blob and text artifact are present and readable — either the sweep skipped the hash or the write re-registered and re-stored it

#### Scenario: MongoHasNoNativeTextSearch

- **GIVEN** a MongoMetadataStore
- **WHEN** `native_text_search()` is called
- **THEN** it returns `None`

#### Scenario: RegexCandidatesBatchedInStableOrder

- **GIVEN** 1,000 indexed contents that a REGEX literal admits, on SQLite, on Postgres, and on SQL Server, and a batch bound of 100
- **WHEN** candidates are read batch by batch, each batch starting at the last content of the previous batch
- **THEN** every admitted content is returned, consecutive batches share only that boundary content, and no batch returns more than 100 text records

#### Scenario: FulltextCandidatesPagedInRankOrder

- **GIVEN** 300 indexed contents that match a FULLTEXT ANY query, on SQLite, on Postgres, and on SQL Server after its full-text index reports no pending changes and its index fragments are merged, with no write while the pages are read, and a page bound of 100
- **WHEN** candidates are read page by page, each page starting at the last candidate of the previous page
- **THEN** every matching content is returned, consecutive pages share only that boundary candidate, every candidate on a page ranks at or above every candidate on the next page, and no page returns more than 100 text records

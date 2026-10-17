# Delta for Storage

## MODIFIED Requirements

### Requirement: MetadataStoreProtocol

> Previously: the artifact-update rule had only a sequential scenario, a second file at an owned path was "rejected" with no named error, and the protocol was silent on a file record that changes an existing file's path and on grant identities.

The system SHALL define a MetadataStore protocol with methods for store lifecycle (`initialize` and `close`), file CRUD, version CRUD, permission checks, audit event persistence, name resolution, search artifact updates, GC queries, the blob reference registry, the GC sweep lease, and the index-profile record.
All adapters SHALL implement this protocol.
The protocol SHALL declare every method the VFS calls on a metadata store, and SHALL declare no method that no VFS operation calls.
A method that only native text search uses SHALL belong to the optional `NativeTextSearch` capability (search `NativeTextSearchCapability`), not to this protocol.
A search artifact update SHALL replace the artifact of one provider key on one version and SHALL keep the artifacts of all other provider keys on that version, also when updates for different provider keys on that version run at the same time.
`close()` SHALL release the connections and other resources that the store holds; when the VFS is closed, it SHALL close its metadata store.
Every protocol method SHALL take its arguments as file-operations `KeywordOnlyArguments` states, and the VFS SHALL pass every argument by name.
The protocol spans two backend families — **relational** (SQLite, Postgres, and any other RDBMS) and **document** (MongoDB-wire stores, including Azure Cosmos DB for MongoDB) — and is defined at the **weakest common denominator** of the two, so any backend in either family is substitutable behind it (see `MetadataTransactions`, `MetadataCASSemantics`).
The shipped exemplar adapters are SQLite, Postgres, and MongoDB; each round-trips files and versions identically and persists the extensible `search_meta` and `detail` fields as backend-native structures (JSON for SQLite, JSONB for Postgres, subdocuments for document stores).

Every file SHALL have a stable identity (`File.id`) that does not change when the file's path changes.
Version records SHALL be keyed by the owning file's identity; the file's path is a mutable attribute of the file record.
Within a namespace, at most one file — live or tombstoned — SHALL own a given path at a time.
A file record write that would give a path to a second file SHALL raise `DestinationExistsError` and change nothing, also when two writers create the path at the same time.
A file record write SHALL NOT change the path of an existing file: a write that carries an existing file's identity with a different path SHALL raise `ConflictError` and change nothing, and only a rename changes a file's path.
Each grant SHALL have an identity that no other grant holds: a grant write that reuses the identity of a grant with a different principal, namespace, or path prefix SHALL raise `ConflictError` and change nothing.
A write of a grant with the same principal, namespace, and path prefix as a stored grant SHALL replace that grant.
Every collection query in the protocol — the recursive and non-recursive file listing, the immediate-children listing, the version history of a file, and the files a GLOB or FIND search selects — SHALL accept a page bound and an opaque position, SHALL return entries in a stable order from that position, and SHALL report whether more entries follow the page.
When the caller supplies a principal's read rules, each such query SHALL return only entries visible under those rules (access-control `InvisiblePruning`), and the page bound SHALL count visible entries, so pruning never shortens a page that is not the last.
Every adapter in both families SHALL answer these queries; none is an optional capability.
An adapter whose schema is managed by migrations rather than created at startup SHALL refuse to start unless the schema is at the revision the installed package requires — including a database that was never migrated — with an error naming the found and required revisions and the migration command; its startup SHALL NOT create or alter schema.
The installed package SHALL ship those migrations and a migration command that upgrades the configured metadata database to the required revision, reading the database from the store's own configuration; the command SHALL refuse, without changing the schema, a database that holds the store's tables but records no migration revision.

Serves: vfs-errors-at-the-boundary, one-store-contract, history-survives-faults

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

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store and no file at `/x.md` in namespace N
- **WHEN** two writers each write a new file record with path `/x.md` at the same time
- **THEN** one write succeeds, the other raises `DestinationExistsError`, and exactly one file owns `/x.md`

#### Scenario: FileRecordCannotChangePath

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store and file F at `/a.md`
- **WHEN** a file record with F's identity and path `/b.md` is written
- **THEN** the write raises `ConflictError`, F is still at `/a.md`, and nothing is at `/b.md`

#### Scenario: GrantIdentityNotReused

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store and a stored grant G for principal P on `/a/`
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

- **GIVEN** a file with 120 versions on each of the SQLite, Postgres, and MongoDB stores, and a page bound of 50
- **WHEN** the version history is read three times, each passing the position from the previous page
- **THEN** the pages hold versions 120–71, 70–21, and 20–1, and only the last page reports that no more entries follow

#### Scenario: PageBoundCountsVisibleEntries

- **GIVEN** 300 files under `/data/` of which every second file is under a prefix the principal may not read, and a page bound of 100
- **WHEN** the file listing is paged with the principal's read rules on each store
- **THEN** every page except the last holds exactly 100 visible entries, and no page holds a hidden entry

#### Scenario: SearchSelectionPagedOnEveryFamily

- **GIVEN** 250 files matching a GLOB pattern on the SQLite, Postgres, and MongoDB stores, and a page bound of 100
- **WHEN** the files the pattern selects are paged
- **THEN** each store returns 100, 100, and 50 entries in ascending path order, and only the last page reports that no more entries follow

#### Scenario: MinimalAdapterRunsEndToEnd

- **GIVEN** a third-party metadata store that implements every method of the MetadataStore protocol with the protocol's parameter names, declares every parameter keyword-only, implements no other method, and whose `native_text_search()` returns `None`
- **WHEN** a VFS over it initializes, writes, reads, lists, runs GLOB, FIND, and REGEX searches, moves, deletes, runs GC and reindex, and closes
- **THEN** every operation completes without an `AttributeError` or `TypeError`, and the store's `close()` ran once

#### Scenario: StoreClosedWithVfs

- **GIVEN** a VFS over a SQLite, Postgres, or MongoDB metadata store
- **WHEN** `VFS.close()` completes
- **THEN** the metadata store's `close()` ran once

#### Scenario: OptionalArgumentIsKeywordOnly

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store and a file F with three versions
- **WHEN** `get_version(F.id, 2)` is called with the version number as a positional argument, and then `get_version(file_id=F.id, version_number=2)` is called
- **THEN** the first call raises `TypeError`, and the second returns version 2

#### Scenario: ArtifactUpdateKeepsOtherProviderKeys

- **GIVEN** a version whose `search_meta` holds artifacts under provider keys A and B
- **WHEN** the artifact under A is updated
- **THEN** the version holds the new artifact under A and the unchanged artifact under B

#### Scenario: ConcurrentArtifactUpdatesKeepBothKeys

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store and a version whose `search_meta` holds artifacts under provider keys A and B
- **WHEN** the artifact under A and the artifact under B are updated at the same time
- **THEN** the version holds both new artifacts

#### Scenario: EveryArgumentByName

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store and a file at `/a.md` in namespace N
- **WHEN** `get_file(N, path="/a.md")` is called with the namespace positional, and then `get_file(namespace_id=N, path="/a.md")` is called
- **THEN** the first call raises `TypeError`, and the second returns the file

### Requirement: BlobIdempotentPut

> Previously: nothing stated when a blob counts as present, so an interrupted put could leave a partial blob that later puts skipped and reads returned.

The system SHALL make blob put operations idempotent.
If a blob with the given content hash already exists, put SHALL be a no-op.
A blob store SHALL report a blob as existing, and SHALL return it, only after all of its bytes are stored: a put that is interrupted before it completes SHALL leave no blob under that content hash, so a later put of the same hash stores the whole blob.

Serves: history-survives-faults, one-store-contract

#### Scenario: DuplicatePutNoop

- **GIVEN** a blob with hash "abc123" already exists
- **WHEN** `put(content_hash="abc123", data=data)` is called again
- **THEN** no error occurs and the existing blob is unchanged

#### Scenario: InterruptedPutLeavesNoBlob

- **GIVEN** a local FS blob store, and a put of hash H that stops after writing part of its bytes
- **WHEN** `exists(content_hash=H)` is called, and then `put(content_hash=H, data=data)` is called again
- **THEN** `exists` returns false, and after the second put `get(content_hash=H)` returns all of `data`

## ADDED Requirements

### Requirement: TimestampsAreUtc

Every timestamp that the VFS or a metadata store accepts or returns SHALL be timezone-aware and expressed in UTC.
A model or protocol argument given a timestamp with no timezone SHALL raise `ValueError` before any storage access.
A timestamp given in another timezone SHALL be converted to the same instant in UTC.
A timestamp read back from any metadata store SHALL be timezone-aware UTC.

Serves: vfs-errors-at-the-boundary, history-survives-faults

#### Scenario: NaiveTimestampRefused

- **GIVEN** a version record whose `created_at` has no timezone
- **WHEN** the record is built
- **THEN** `ValueError` is raised and nothing is stored

#### Scenario: OffsetTimestampStoredAsUtc

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store, and a version record whose `created_at` is 12:00 at offset +02:00
- **WHEN** the version is stored and read back
- **THEN** its `created_at` is 10:00 UTC

#### Scenario: ReturnedTimestampsAreUtc

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store and a file written through the VFS
- **WHEN** the file's metadata, versions, grants, and audit events are read back
- **THEN** every timestamp they hold is timezone-aware with offset zero

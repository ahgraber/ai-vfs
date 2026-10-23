# Storage — Spec

## Purpose

The same workspace runs on SQLite and local files in development and on a relational or document database with S3-compatible object storage in production.
This capability defines the metadata and blob store protocols at what every backend can guarantee, and covers transactions, compare-and-swap, store selection by URI, settings, blob layout and caching, native text search storage, and the records that garbage collection and reindexing rely on.

## Requirements

### Requirement: MetadataStoreProtocol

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
A write that does both, giving an existing file a path that another file owns, SHALL raise `ConflictError`.
Each grant SHALL have an identity that no other grant holds: a grant write that reuses the identity of a grant with a different principal, namespace, or path prefix SHALL raise `ConflictError` and change nothing.
A write of a grant with the same principal, namespace, and path prefix as a stored grant SHALL replace that grant.
Every collection query in the protocol — the recursive and non-recursive file listing, the immediate-children listing, the version history of a file, and the files a GLOB or FIND search selects — SHALL accept a page bound and an opaque position, SHALL return entries in a stable order from that position, and SHALL report whether more entries follow the page.
When the caller supplies a principal's read rules, each such query SHALL return only entries visible under those rules (access-control `InvisiblePruning`), and the page bound SHALL count visible entries, so pruning never shortens a page that is not the last.
Every adapter in both families SHALL answer these queries; none is an optional capability.
An adapter whose schema is managed by migrations rather than created at startup SHALL refuse to start unless the schema is at the revision the installed package requires — including a database that was never migrated — with an error naming the found and required revisions and the migration command; its startup SHALL NOT create or alter schema.
The installed package SHALL ship those migrations and a migration command that upgrades the configured metadata database to the required revision, reading the database from the store's own configuration; the command SHALL refuse, without changing the schema, a database that holds the store's tables but records no migration revision.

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

#### Scenario: FileRecordCannotTakeAnotherFilesPath

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store, file F at `/a.md`, and file G at `/b.md`
- **WHEN** a file record with F's identity and path `/b.md` is written
- **THEN** the write raises `ConflictError`, F is still at `/a.md`, and G is still at `/b.md`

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

#### Scenario: ArtifactKeyKeptExactly

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store and a version
- **WHEN** artifacts are stored under the provider keys `a"b`, `a\b`, `vfs.a.b`, and `$a`
- **THEN** the version holds each artifact under exactly the key it was given

#### Scenario: EveryArgumentByName

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store and a file at `/a.md` in namespace N
- **WHEN** `get_file(N, path="/a.md")` is called with the namespace positional, and then `get_file(namespace_id=N, path="/a.md")` is called
- **THEN** the first call raises `TypeError`, and the second returns the file

### Requirement: BlobStoreProtocol

The system SHALL define a BlobStore protocol with put, get, delete, exists methods for whole-object operations, put_stream, get_stream methods for streaming (initially raising NotImplementedError), and a `close()` method.
`close()` SHALL release the connections and other resources that the store holds; an adapter that holds none SHALL provide a `close()` that has no effect.
Closing a blob store that wraps another blob store (`BlobCaching`) SHALL close the wrapped store.
When the VFS is closed, it SHALL close its blob store.
Every protocol method SHALL take its arguments as file-operations `KeywordOnlyArguments` states.
The protocol SHALL be satisfied by the local FS and S3 adapters, each storing and returning blob bytes verbatim under content-hash keys.

#### Scenario: LocalFSAdapter

- **GIVEN** blob_store_uri="./aifs_blobs/"
- **WHEN** the VFS is initialized
- **THEN** a LocalBlobStore is instantiated with the specified base path

#### Scenario: S3AdapterRoundTrip

- **GIVEN** an S3BlobStore initialized against blob_store_uri="s3://my-bucket/aifs"
- **WHEN** `put(content_hash=content_hash, data=data)` is called and then `get(content_hash=content_hash)`
- **THEN** the returned bytes equal `data`, and a second `put` of the same hash is a no-op

#### Scenario: LocalStoreCloseHasNoEffect

- **GIVEN** a VFS over blob_store_uri="./aifs_blobs/" with the cache disabled
- **WHEN** `VFS.close()` completes
- **THEN** no error is raised and the blobs under the base path are unchanged

#### Scenario: CacheLayerClosesWrappedStore

- **GIVEN** a VFS over blob_store_uri="s3://my-bucket/aifs" with the cache enabled
- **WHEN** `VFS.close()` completes
- **THEN** the cache layer is closed and the S3 store it wraps is closed

#### Scenario: ThirdPartyBlobStoreClosed

- **GIVEN** a third-party blob store that implements every method of the BlobStore protocol and no other method
- **WHEN** a VFS over it is closed
- **THEN** the store's `close()` ran once

#### Scenario: BlobPutArgumentsByName

- **GIVEN** a local FS or S3 blob store
- **WHEN** `put(content_hash, data=data)` is called with the content hash positional
- **THEN** the call raises `TypeError`, and no blob is stored under `content_hash`

### Requirement: BlobIdempotentPut

The system SHALL make blob put operations idempotent.
If a blob with the given content hash already exists, put SHALL be a no-op.
A blob store SHALL report a blob as existing, and SHALL return it, only after all of its bytes are stored: a put that is interrupted before it completes SHALL leave no blob under that content hash, so a later put of the same hash stores the whole blob.

#### Scenario: DuplicatePutNoop

- **GIVEN** a blob with hash "abc123" already exists
- **WHEN** `put(content_hash="abc123", data=data)` is called again
- **THEN** no error occurs and the existing blob is unchanged

#### Scenario: InterruptedPutLeavesNoBlob

- **GIVEN** a local FS blob store, and a put of hash H that stops after writing part of its bytes
- **WHEN** `exists(content_hash=H)` is called, and then `put(content_hash=H, data=data)` is called again
- **THEN** `exists` returns false, and after the second put `get(content_hash=H)` returns all of `data`

### Requirement: BlobPrefixDirectoryStructure

Content-addressed blob stores SHALL key blobs under a sharded `{hash[0:2]}/{hash[2:4]}/{hash}` layout.
The local FS store applies this as a directory path; the S3 store applies it as an object key prefix.

#### Scenario: BlobPathStructure

- **GIVEN** a blob with hash "abcdef1234..."
- **WHEN** the blob is stored in the local FS store
- **THEN** it is written to {base_path}/ab/cd/abcdef1234...

#### Scenario: S3KeyStructure

- **GIVEN** a blob with hash "abcdef1234..." and blob_store_uri="s3://my-bucket/aifs"
- **WHEN** the blob is stored in the S3 store
- **THEN** the object key is aifs/ab/cd/abcdef1234...

### Requirement: BlobCaching

The system SHALL provide an optional diskcache-backed caching layer for blob stores.
Cache is keyed by content hash.
When `blob_cache_enabled` is explicitly set, that value wraps (True) or bypasses (False) any blob store.
When `None` (auto), the cache wraps remote stores (`s3://`) and is disabled for the local FS store (a `file` URI or a plain path).

#### Scenario: CacheHit

- **GIVEN** a blob was previously read and cached
- **WHEN** the same blob is read again
- **THEN** the blob is served from cache without accessing the inner store

#### Scenario: CacheWriteThrough

- **GIVEN** caching is enabled
- **WHEN** a blob is written via the cached store
- **THEN** the blob is stored in both the cache and the inner store

#### Scenario: CacheEviction

- **GIVEN** the cache has reached its max_size_mb limit
- **WHEN** a new blob is cached
- **THEN** the least recently used blob is evicted

#### Scenario: RemoteAutoEnable

- **GIVEN** blob_store_uri="s3://my-bucket/aifs" and `blob_cache_enabled` unset (auto)
- **WHEN** the VFS is initialized
- **THEN** the S3 blob store is wrapped in the diskcache layer

#### Scenario: LocalAutoDisable

- **GIVEN** blob_store_uri="./aifs_blobs/" and `blob_cache_enabled` unset (auto)
- **WHEN** the VFS is initialized
- **THEN** the local FS blob store is not wrapped

### Requirement: StreamingProvisions

The BlobStore protocol SHALL include put_stream and get_stream methods for large file handling.
Initial adapters MAY raise NotImplementedError for these methods.

#### Scenario: StreamingNotYetImplemented

- **GIVEN** a LocalBlobStore
- **WHEN** put_stream is called
- **THEN** NotImplementedError is raised

### Requirement: BlobEnumeration

The BlobStore protocol SHALL include a method to enumerate all stored content hashes.
Garbage collection SHALL NOT depend on this enumeration to find reclaimable content (it uses the `BlobReferenceRegistry`); the enumeration serves a consistency-repair job that finds blobs absent from the registry or registry entries absent from the blob store.

#### Scenario: EnumerateAllBlobs

- **GIVEN** blobs with hashes "aaa...", "bbb...", "ccc..." exist in the store
- **WHEN** the blob store is enumerated
- **THEN** all three hashes are returned

#### Scenario: RepairFindsUnregisteredBlob

- **GIVEN** a blob exists in the blob store with no registry entry
- **WHEN** the consistency-repair job runs
- **THEN** the blob is reported as unregistered and is not deleted by that job

### Requirement: MetadataTransactions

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
The SQLite and PostgreSQL stores are transactional.
The MongoDB store is not, on any deployment: its `transaction()` runs the block without a database transaction.
Callers performing multi-document mutations on a store that is not transactional SHALL NOT rely on `transaction()` rollback for non-destructiveness; they SHALL order writes so partial failure is non-destructive (see file-operations `MoveFile`).

> **Pre-implementation gate (document family):** before implementing or certifying a document-store adapter, verify the target deployment's actual transaction support, Mongo wire-protocol version, and indexing/throughput behavior (e.g. Cosmos RU limits and required field indexes) against current vendor documentation — the Mongo-wire compatibility surface differs across MongoDB replica sets and Cosmos tiers.

#### Scenario: TransactionRollbackOnError

- **GIVEN** a transaction is active on a transactional store (SQLite or PostgreSQL)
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

#### Scenario: SerializationFailureTranslated

- **GIVEN** two concurrent Postgres transactions that conflict so that the database aborts one of them with a serialization failure
- **WHEN** the aborted transaction ends
- **THEN** the store raises `RetryableTransactionError`, which is a `ConflictError`, and the driver's error does not reach the caller

#### Scenario: DeadlockTranslated

- **GIVEN** two concurrent Postgres transactions that lock the same two files in opposite order, so that the database aborts one of them as a deadlock
- **WHEN** the aborted transaction ends
- **THEN** the store raises `RetryableTransactionError`, and the driver's error does not reach the caller

#### Scenario: OtherFailureNotRetryable

- **GIVEN** a transaction on a SQLite, Postgres, or MongoDB store that fails because a rename targets a path that another file owns
- **WHEN** the transaction ends
- **THEN** the store raises `DestinationExistsError`, not `RetryableTransactionError`

### Requirement: MetadataCASSemantics

The MetadataStore SHALL implement compare-and-swap semantics for version mutations.
When a call supplies an expected version, every adapter SHALL advance the file's current-version pointer only while the file's stored version number equals it, as one atomic step, and SHALL raise `ConflictError` otherwise.

> **In the contract floor:** unlike multi-document transactions, **single-document CAS is part of the floor** — every adapter in both families provides it. It is the coordination primitive the VFS relies on (CAS writes plus destination-before-source ordering) precisely because multi-document atomicity is not guaranteed.

When two concurrent writers both attempt to insert the same `version_number` without an `expected_version` (no-CAS write), the store SHALL translate the resulting unique-constraint violation (`IntegrityError` for SQL, `DuplicateKeyError` for MongoDB) into a `VersionCollisionError` — distinct from `ConflictError`.
The VFS layer retries on `VersionCollisionError`; `ConflictError` from a CAS mismatch continues to propagate un-retried.

A rename SHALL be a compare-and-swap on the file's path and live state: it SHALL succeed only while the file's current path equals the source path the caller observed and the file is not deleted, and SHALL fail with `ConflictError` otherwise.
A deleted file leaves the trash prefix only through a restore (file-operations `RestoreFromTrash`), which does not require a live file.
A rename whose destination path is owned by another file SHALL fail with `DestinationExistsError`, distinct from `ConflictError`, unless the caller displaces the occupant (file-operations `MoveFile`).

A displacement to the trash prefix SHALL be a compare-and-swap on the occupant: it SHALL succeed only while the file's path and its deleted-or-live state equal what the caller observed, and SHALL fail with `ConflictError` otherwise, changing nothing.
Every adapter in both families SHALL apply this condition, so a caller that decided to displace a tombstoned occupant never displaces a file another writer revived or moved after the caller read it.

#### Scenario: CASConflictDetected

- **GIVEN** a file at version 5
- **WHEN** put_version is called with expected_version=3
- **THEN** a ConflictError is raised

#### Scenario: MongoCASConflict

- **GIVEN** a file at version 5 in MongoMetadataStore
- **WHEN** put_version is called with expected_version=3
- **THEN** a ConflictError is raised and the file stays at version 5

#### Scenario: NoCASVersionCollision

- **GIVEN** a file at version N
- **WHEN** two concurrent writers both call put_version with version_number=N+1 and no expected_version
- **THEN** the losing writer receives VersionCollisionError (not IntegrityError or DuplicateKeyError)

#### Scenario: RenameCASOnSourcePath

- **GIVEN** file F at `/a.md`, and a concurrent rename has already moved F to `/c.md`
- **WHEN** a rename of F from `/a.md` to `/b.md` is attempted
- **THEN** ConflictError is raised and F remains at `/c.md`

#### Scenario: RenameRefusesDeletedFile

- **GIVEN** a deleted file F at `/a.md`, observed by a caller as live before another writer deleted it
- **WHEN** a rename of F from `/a.md` to `/b.md` is attempted
- **THEN** ConflictError is raised and F stays deleted at `/a.md`

#### Scenario: RenameOntoOwnedPathIsDistinctError

- **GIVEN** file F at `/a.md` and a live file G at `/b.md`
- **WHEN** a rename of F to `/b.md` is attempted without displacement
- **THEN** DestinationExistsError is raised, not ConflictError, and both files are unchanged

#### Scenario: DisplacementCASOnPathAndState

- **GIVEN** a tombstoned file G at `/b.md`, observed by a caller at `/b.md` as tombstoned, after which another writer published a new version of G
- **WHEN** the caller displaces G to the trash prefix, expecting `/b.md` and the tombstoned state
- **THEN** ConflictError is raised and G stays live at `/b.md`

#### Scenario: DisplacementCASOnMovedOccupant

- **GIVEN** file G observed at `/b.md`, after which a rename moved G to `/c.md`
- **WHEN** the caller displaces G to the trash prefix, expecting `/b.md`
- **THEN** ConflictError is raised and G stays at `/c.md`

### Requirement: URIBasedStoreResolution

The system SHALL resolve storage adapter implementations from the URI scheme at VFS construction time: `sqlite`, `postgresql` (also written `postgres` or `postgresql+asyncpg`), and `mongodb` (also written `mongodb+srv`) for metadata, and `file` and `s3` for blobs.
The `mongodb` scheme covers any Mongo-wire-compatible document store, including Azure Cosmos DB for MongoDB.
A blob store URI with no scheme SHALL name a local directory: an absolute path as given, and a relative path relative to the working directory when the VFS is constructed; an empty blob store URI SHALL be refused with `ValueError`.
A `file` URI SHALL name the directory that RFC 8089 defines: `file:///data/blobs/` and `file://localhost/data/blobs/` name the absolute directory `/data/blobs/`.
A `file` URI whose decoded path is not absolute, holds a `.` or `..` segment, or begins with `//`, that names a host other than `localhost`, or that has a query or a fragment, SHALL be refused with `ValueError` at VFS construction, with a message that gives the plain path or the `file:///` URI to use instead.
The migration command SHALL accept every metadata store URI form that the VFS accepts.
Importing an adapter whose optional dependency is not installed SHALL raise a clear, actionable error naming the missing extra.

#### Scenario: URIResolution

- **GIVEN** metadata_store_uri starts with "sqlite:///"
- **WHEN** the VFS initializes
- **THEN** SQLiteMetadataStore is used

#### Scenario: PostgresURIResolution

- **GIVEN** metadata_store_uri starts with "postgresql://", "postgres://", or "postgresql+asyncpg://"
- **WHEN** the VFS initializes
- **THEN** PostgresMetadataStore is used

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

#### Scenario: MissingExtraRaises

- **GIVEN** a `postgresql://` URI but the `asyncpg` extra is not installed
- **WHEN** the VFS initializes
- **THEN** an error is raised naming the missing optional dependency

### Requirement: PydanticSettingsConfig

The system SHALL use pydantic-settings for configuration, with environment variable support (AIFS\_ prefix) and sensible local defaults.
Every setting that `VFSConfig` accepts SHALL change the behavior of the VFS under some configuration.
The settings `search_providers` and `execution_providers` are removed.
A set `AIFS_SEARCH_PROVIDERS` or `AIFS_EXECUTION_PROVIDERS` environment variable, or a `search_providers` or `execution_providers` constructor argument, SHALL fail `VFSConfig` construction with an error naming the removed setting, so a removed setting is never silently ignored.

#### Scenario: EnvironmentOverride

- **GIVEN** AIFS_BLOB_STORE_URI is set to "file:///tmp/custom_blobs/"
- **WHEN** VFSConfig is constructed without arguments
- **THEN** the custom blob path is used

#### Scenario: SensibleDefaults

- **GIVEN** no environment variables or arguments
- **WHEN** VFSConfig is constructed
- **THEN** metadata uses SQLite, blobs use local FS, OTel is enabled, audit is enabled

#### Scenario: RemovedProviderVariableFailsConstruction

- **GIVEN** AIFS_SEARCH_PROVIDERS is set to any value, and separately AIFS_EXECUTION_PROVIDERS is set to any value
- **WHEN** VFSConfig is constructed
- **THEN** each construction fails with an error naming the removed setting (`search_providers` or `execution_providers`)

#### Scenario: RemovedProviderArgumentFailsConstruction

- **GIVEN** no environment variables
- **WHEN** VFSConfig is constructed with `search_providers=["default"]`, and separately with `execution_providers=["monty"]`
- **THEN** each construction fails with an error naming the removed setting

### Requirement: ProcessIdentification

The system SHALL set a descriptive process title using setproctitle when running as a service or background GC process.

#### Scenario: GCProcessTitle

- **GIVEN** ai-vfs GC is running as a background process
- **WHEN** the process list is inspected
- **THEN** the process title contains "ai-vfs:"

### Requirement: PrefixQueryLiteralMatching

The system SHALL treat path-prefix arguments to storage queries as **literal strings**, not as SQL LIKE patterns or regex expressions.
A `%`, `_`, or `\` character in a path prefix SHALL match only itself.

A file at path `/my_dir/report.txt` SHALL be returned when listing the prefix
`/my_dir/`, and SHALL NOT be returned when listing `/myXdir/` (where `X` is any single
character), even though the SQL LIKE pattern `/my_dir/%` would match `/myXdir/` if `_`
were treated as a wildcard.

#### Scenario: UnderscoreInPrefixMatchesLiterally

- **GIVEN** a file exists at `/my_dir/report.txt`
- **WHEN** the prefix `/my_dir/` is used to list files
- **THEN** `/my_dir/report.txt` is returned and `/myXdir/report.txt` is NOT returned

#### Scenario: PercentInPrefixMatchesLiterally

- **GIVEN** a file exists at `/data%2F/file.txt`
- **WHEN** the prefix `/data%2F/` is used to list files
- **THEN** `/data%2F/file.txt` is returned and only files under that exact prefix are returned

### Requirement: NativeTextSearchStorage

The SQLite and Postgres metadata stores SHALL implement the `NativeTextSearch` capability, persisting the raw decoded text as content-addressed text records keyed by `(provider_key, params_hash, content_hash)`.
From that stored text each store SHALL derive **two representations**, one per search modality:

- a **trigram** representation for REGEX/substring matching, and
- a **word-token** representation for FULLTEXT matching.

Both representations SHALL be **non-stemming** (language-neutral) and derived from the same `raw_text`.
The word-token representation SHALL impose no minimum token length, so sub-trigram terms (e.g. `s3`) are matchable in FULLTEXT.
Introducing or rebuilding the word representation SHALL NOT change `params_hash` (the stored `raw_text` is tokenizer-independent and `params_hash` is shared with the trigram representation); see versioning `DerivedIndexRebuild`.

The capability SHALL return REGEX candidates — the content the trigram representation admits for the query — in a stable content order starting at a given position (inclusive), a bounded batch at a time.
The capability SHALL return FULLTEXT candidates ranked by the store, in a stable order of descending rank starting at a given position (inclusive), under a page bound.
The stored text returned for one batch or page SHALL be bounded by that batch or page, not by the number of candidates the query admits.
Ranking MAY examine every content that matches the FULLTEXT terms, on each page; the store SHALL NOT keep ranking state between pages.

`index_text` SHALL run in the same transaction as the version write on these stores and SHALL populate every derived representation for the content.
A text artifact SHALL be reclaimed only when its `content_hash` is reclaimable per the `BlobReferenceRegistry` (no retained version references it and no in-progress write holds it) or when its `params_hash` belongs to a retired index profile; reclamation SHALL be derived at GC time, not from an eager reference count, and SHALL remove the content from all derived representations.
Reclamation of a content hash — the reference check, the text-artifact deletion, and the blob deletion — SHALL be mutually exclusive with any write that publishes a version referencing that hash, on every replica that shares the store: a write that publishes before reclamation begins keeps its text and blob; a write that begins after reclamation has taken the hash re-registers and re-stores it.
There SHALL be no window in which a retained version's blob or text artifact is absent.
Document stores SHALL NOT expose the capability — `NativeTextSearch` is a relational-exemplar feature; a document store's `native_text_search()` SHALL return `None`.
The stored text SHALL be treated as content at the same confidentiality level as blob content.

#### Scenario: TwoDerivedRepresentationsPerBackend

- **GIVEN** a SQLite or Postgres store with `NativeTextSearch` active and a text version
  written
- **WHEN** the content is indexed
- **THEN** the content is matchable both by REGEX (trigram/substring) and by FULLTEXT
  (non-stemming word tokens), and a sub-trigram FULLTEXT term such as `s3` matches the
  content that contains it

#### Scenario: ContentAddressedTextDedup

- **GIVEN** two versions (different paths) share the same `content_hash` under one index profile
- **WHEN** both are indexed
- **THEN** a single stored text record holds the text, referenced by both versions' artifacts

#### Scenario: IndexTextInVersionTransaction

- **GIVEN** a write to a SQLite or Postgres store with `NativeTextSearch` active
- **WHEN** the version row is committed
- **THEN** the text artifact (and its derived representations) are committed in the same
  transaction (both present, or neither on rollback)

#### Scenario: TextArtifactGcFollowsContentOrphan

- **GIVEN** a `content_hash` whose last referencing version is reclaimed by GC
- **WHEN** the blob-orphan sweep runs
- **THEN** the blob and the content-addressed text artifacts for that `content_hash` — across
  both derived representations — are deleted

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

- **GIVEN** 1,000 indexed contents that a REGEX literal admits, on SQLite and on Postgres, and a batch bound of 100
- **WHEN** candidates are read batch by batch, each batch starting at the last content of the previous batch
- **THEN** every admitted content is returned, consecutive batches share only that boundary content, and no batch returns more than 100 text records

#### Scenario: FulltextCandidatesPagedInRankOrder

- **GIVEN** 300 indexed contents that match a FULLTEXT ANY query, on SQLite and on Postgres, and a page bound of 100
- **WHEN** candidates are read page by page, each page starting at the last candidate of the previous page
- **THEN** every matching content is returned, consecutive pages share only that boundary candidate, every candidate on a page ranks at or above every candidate on the next page, and no page returns more than 100 text records

### Requirement: BlobReferenceRegistry

The metadata store SHALL hold a registry of content hashes.
A content hash SHALL be present in the registry before its bytes are stored in the blob store, and SHALL remain present while any retained version references it or any write that registered it has neither published a version nor abandoned the write.
The registry SHALL be able to enumerate hashes that no retained version references and that no in-progress write holds, without enumerating the blob store.

#### Scenario: HashRegisteredBeforeBytesStored

- **GIVEN** a write of new content is in progress
- **WHEN** the blob store receives the bytes
- **THEN** the content hash is already present in the registry and is marked as held by an in-progress write

#### Scenario: OrphanEnumerationDoesNotListBlobStore

- **GIVEN** a registry with hashes A (referenced by a version), B (held by an in-progress write), and C (neither)
- **WHEN** GC asks for reclaimable hashes
- **THEN** only C is returned without enumerating the blob store

#### Scenario: ReferencedHashIsNotReclaimable

- **GIVEN** a hash referenced by at least one retained version in any namespace
- **WHEN** GC asks for reclaimable hashes
- **THEN** the hash is not returned

### Requirement: GCSweepLease

At most one garbage-collection sweep SHALL hold the sweep lease at a time across every process that shares the metadata store.
A sweep that cannot acquire the lease SHALL not sweep.
A lease SHALL expire so that a sweep that dies without releasing it does not block later sweeps.

#### Scenario: SecondSweepRefusedWhileLeaseHeld

- **GIVEN** a sweep on replica A holds an unexpired lease
- **WHEN** replica B attempts to start a sweep
- **THEN** replica B does not acquire the lease and performs no reclamation

#### Scenario: ExpiredLeaseIsAcquirable

- **GIVEN** a lease whose holder died and whose expiry has passed
- **WHEN** a sweep attempts to acquire the lease
- **THEN** the lease is acquired and the sweep proceeds

### Requirement: IndexProfileRecord

For each native-text provider the metadata store SHALL persist the serving `params_hash` and the set of previously serving hashes that are still accepted as fresh.
The operator SHALL be able to accept a previous hash and to retire it.
Freshness decisions (search `SearchArtifactEnvelope`) SHALL read this record.

#### Scenario: ServingAndAcceptedPersisted

- **GIVEN** a provider migrates from profile P1 to P2 with P1 accepted
- **WHEN** the record is read back on any replica
- **THEN** the serving hash is P2 and the accepted set contains P1

#### Scenario: RetireRemovesFromAccepted

- **GIVEN** a record with serving P2 and accepted {P1}
- **WHEN** the operator retires P1
- **THEN** the accepted set is empty and P1 artifacts are no longer fresh

### Requirement: TimestampsAreUtc

Every timestamp that the VFS or a metadata store accepts or returns SHALL be timezone-aware and expressed in UTC.
A model or protocol argument given a timestamp with no timezone SHALL raise `ValueError` before any storage access, whether the timestamp is given when the model is built or assigned to a field later.
A timestamp given in another timezone SHALL be converted to the same instant in UTC.
A timestamp read back from any metadata store SHALL be timezone-aware UTC.

#### Scenario: NaiveTimestampRefused

- **GIVEN** a version record whose `created_at` has no timezone
- **WHEN** the record is built
- **THEN** `ValueError` is raised and nothing is stored

#### Scenario: NaiveTimestampAssignmentRefused

- **GIVEN** a valid version record
- **WHEN** a timestamp with no timezone is assigned to its `created_at`
- **THEN** `ValueError` is raised at the assignment, and `created_at` keeps its earlier value

#### Scenario: OffsetTimestampAssignedAsUtc

- **GIVEN** a valid version record
- **WHEN** 12:00 at offset +02:00 is assigned to its `created_at`
- **THEN** its `created_at` is 10:00 UTC

#### Scenario: OffsetTimestampStoredAsUtc

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store, and a version record whose `created_at` is 12:00 at offset +02:00
- **WHEN** the version is stored and read back
- **THEN** its `created_at` is 10:00 UTC

#### Scenario: ReturnedTimestampsAreUtc

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store and a file written through the VFS
- **WHEN** the file's metadata, versions, grants, and audit events are read back
- **THEN** every timestamp they hold is timezone-aware with offset zero

### Requirement: PublishConditionedOnPathOwnership

A version publish SHALL accept the path the caller resolved and SHALL advance the file's current-version pointer only while the file still owns that path, in the same compare-and-swap as the version-number condition (`MetadataCASSemantics`).
A path mismatch SHALL be reported as `VersionCollisionError`, so the VFS retry loop re-resolves the path; no version row SHALL be left behind.

#### Scenario: PathMismatchRejectsPublish

- **GIVEN** file F resolved at `/a.md` at version 2, then renamed to `/b.md`
- **WHEN** a version is published for F with observed version 2 and observed path `/a.md`
- **THEN** `VersionCollisionError` is raised, F stays at version 2, and no version row exists for the attempt

#### Scenario: MongoPathMismatchRejectsPublish

- **GIVEN** the same state in a MongoMetadataStore
- **WHEN** the same publish is attempted
- **THEN** `VersionCollisionError` is raised and no version document remains

# Delta for Storage

## MODIFIED Requirements

### Requirement: MetadataStoreProtocol

> Previously: the protocol required the visible-occurrence query and the straggler count, which only native text search uses; it declared a whole-manifest `update_search_meta` that no VFS operation calls; it did not declare `close()`, which the VFS calls; and it set no rule for keyword-only arguments.

The system SHALL define a MetadataStore protocol with methods for store lifecycle (`initialize` and `close`), file CRUD, version CRUD, permission checks, audit event persistence, name resolution, search artifact updates, GC queries, the blob reference registry, the GC sweep lease, and the index-profile record.
All adapters SHALL implement this protocol.
The protocol SHALL declare every method the VFS calls on a metadata store, and SHALL declare no method that no VFS operation calls.
A method that only native text search uses SHALL belong to the optional `NativeTextSearch` capability (search `NativeTextSearchCapability`), not to this protocol.
A search artifact update SHALL replace the artifact of one provider key on one version and SHALL keep the artifacts of all other provider keys on that version.
`close()` SHALL release the connections and other resources that the store holds; when the VFS is closed, it SHALL close its metadata store.
Only the leading identity arguments of a protocol method SHALL be positional; an optional argument, and an argument that a caller can exchange with an adjacent argument without an error, SHALL be keyword-only.
The protocol spans two backend families — **relational** (SQLite, Postgres, and any other RDBMS) and **document** (MongoDB-wire stores, including Azure Cosmos DB for MongoDB) — and is defined at the **weakest common denominator** of the two, so any backend in either family is substitutable behind it (see `MetadataTransactions`, `MetadataCASSemantics`).
The shipped exemplar adapters are SQLite, Postgres, and MongoDB; each round-trips files and versions identically and persists the extensible `search_meta` and `detail` fields as backend-native structures (JSON for SQLite, JSONB for Postgres, subdocuments for document stores).

Every file SHALL have a stable identity (`File.id`) that does not change when the file's path changes.
Version records SHALL be keyed by the owning file's identity; the file's path is a mutable attribute of the file record.
Within a namespace, at most one file — live or tombstoned — SHALL own a given path at a time.
Every collection query in the protocol — the recursive and non-recursive file listing, the immediate-children listing, the version history of a file, and the files a GLOB or FIND search selects — SHALL accept a page bound and an opaque position, SHALL return entries in a stable order from that position, and SHALL report whether more entries follow the page.
When the caller supplies a principal's read rules, each such query SHALL return only entries visible under those rules (access-control `InvisiblePruning`), and the page bound SHALL count visible entries, so pruning never shortens a page that is not the last.
Every adapter in both families SHALL answer these queries; none is an optional capability.
An adapter whose schema is managed by migrations rather than created at startup SHALL refuse to start unless the schema is at the revision the installed package requires — including a database that was never migrated — with an error naming the found and required revisions and the migration command; its startup SHALL NOT create or alter schema.
The installed package SHALL ship those migrations and a migration command that upgrades the configured metadata database to the required revision, reading the database from the store's own configuration; the command SHALL refuse, without changing the schema, a database that holds the store's tables but records no migration revision.

Serves: backend-works-on-first-run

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
- **THEN** the store rejects the write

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

- **GIVEN** a third-party metadata store that implements every method of the MetadataStore protocol and no other method, and whose `native_text_search()` returns `None`
- **WHEN** a VFS over it initializes, writes, reads, lists, runs GLOB, FIND, and REGEX searches, moves, deletes, runs GC and reindex, and closes
- **THEN** every operation completes without an `AttributeError` or `TypeError`, and the store's `close()` ran once

#### Scenario: StoreClosedWithVfs

- **GIVEN** a VFS over a SQLite, Postgres, or MongoDB metadata store
- **WHEN** `VFS.close()` completes
- **THEN** the metadata store's `close()` ran once

#### Scenario: OptionalArgumentIsKeywordOnly

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store and a file F with three versions
- **WHEN** `get_version(F.id, 2)` is called with the version number as a positional argument, and then `get_version(F.id, version_number=2)` is called
- **THEN** the first call raises `TypeError`, and the second returns version 2

#### Scenario: ArtifactUpdateKeepsOtherProviderKeys

- **GIVEN** a version whose `search_meta` holds artifacts under provider keys A and B
- **WHEN** the artifact under A is updated
- **THEN** the version holds the new artifact under A and the unchanged artifact under B

### Requirement: BlobStoreProtocol

> Previously: the protocol did not declare `close()`; the VFS closed a blob store only when the adapter happened to define `close()`, and reached inside the cache layer to close the store it wraps.

The system SHALL define a BlobStore protocol with put, get, delete, exists methods for whole-object operations, put_stream, get_stream methods for streaming (initially raising NotImplementedError), and a `close()` method.
`close()` SHALL release the connections and other resources that the store holds; an adapter that holds none SHALL provide a `close()` that has no effect.
Closing a blob store that wraps another blob store (`BlobCaching`) SHALL close the wrapped store.
When the VFS is closed, it SHALL close its blob store.
Only the leading identity arguments of a protocol method SHALL be positional; an optional argument, and an argument that a caller can exchange with an adjacent argument without an error, SHALL be keyword-only.
The protocol SHALL be satisfied by the local FS and S3 adapters, each storing and returning blob bytes verbatim under content-hash keys.

Serves: backend-works-on-first-run

#### Scenario: LocalFSAdapter

- **GIVEN** blob_store_uri="file:///./aifs_blobs/"
- **WHEN** the VFS is initialized
- **THEN** a LocalBlobStore is instantiated with the specified base path

#### Scenario: S3AdapterRoundTrip

- **GIVEN** an S3BlobStore initialized against blob_store_uri="s3://my-bucket/aifs"
- **WHEN** `put(content_hash, data)` is called and then `get(content_hash)`
- **THEN** the returned bytes equal `data`, and a second `put` of the same hash is a no-op

#### Scenario: LocalStoreCloseHasNoEffect

- **GIVEN** a VFS over blob_store_uri="file:///./aifs_blobs/" with the cache disabled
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

### Requirement: MetadataTransactions

> Previously: a serialization failure or a deadlock reached the VFS as the database driver's error, and the VFS read Postgres error codes to decide whether to retry a move, so a store on another database got no retry.

The MetadataStore protocol SHALL include an optional `transaction()` async context manager for atomic multi-step operations.

When a transaction, or a lock taken inside a transaction, fails because of a serialization failure or a deadlock — a failure that a new attempt of the whole transaction can resolve — the store SHALL raise `RetryableTransactionError`, a subclass of `ConflictError`, and SHALL NOT let the driver's error reach the caller.
A store SHALL NOT raise `RetryableTransactionError` for any other failure.
`RetryableTransactionError` is the only signal from which a caller decides to retry a transaction (file-operations `MoveRetriesRetryableTransactionError`).

**Contract floor (weakest common denominator).**
Multi-document atomicity is NOT part of the protocol contract — it is a relational-family bonus, not a document-family guarantee.
Relational exemplars (SQLite, Postgres) implement true transactions via `BEGIN`/`COMMIT`/`ROLLBACK`.
Document stores provide it only conditionally — MongoDB only on replica-set deployments, and Azure Cosmos DB for MongoDB only within tier/version-specific limits — so on a standalone MongoDB (or any document store lacking it) `transaction()` is a documented best-effort no-op.
Because the floor excludes multi-document atomicity, callers performing multi-document mutations SHALL NOT rely on `transaction()` rollback for non-destructiveness; they SHALL order writes so partial failure is non-destructive (see file-operations `MoveFile`).

> **Pre-implementation gate (document family):** before implementing or certifying a document-store adapter, verify the target deployment's actual transaction support, Mongo wire-protocol version, and indexing/throughput behavior (e.g. Cosmos RU limits and required field indexes) against current vendor documentation — the Mongo-wire compatibility surface differs across MongoDB replica sets and Cosmos tiers.

Serves: backend-works-on-first-run

#### Scenario: TransactionRollbackOnError

- **GIVEN** a transaction is active on a SQL store
- **WHEN** an exception occurs during the transaction
- **THEN** all operations within the transaction are rolled back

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

### Requirement: PydanticSettingsConfig

> Previously: `VFSConfig` accepted `search_providers` and `execution_providers`, and no operation read either setting.

The system SHALL use pydantic-settings for configuration, with environment variable support (AIFS\_ prefix) and sensible local defaults.
Every setting that `VFSConfig` accepts SHALL change the behavior of the VFS under some configuration.
The settings `search_providers` and `execution_providers` are removed.
A set `AIFS_SEARCH_PROVIDERS` or `AIFS_EXECUTION_PROVIDERS` environment variable, or a `search_providers` or `execution_providers` constructor argument, SHALL fail `VFSConfig` construction with an error naming the removed setting, so a removed setting is never silently ignored.

Serves: settings-mean-what-they-say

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

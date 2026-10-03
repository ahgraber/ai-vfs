# Delta for storage

## ADDED Requirements

### Requirement: JournalStorage

The MetadataStore protocol SHALL persist journal entries as a header plus one effect record per file identity, keyed by the entry.
It SHALL provide: allocation of a namespace order key; appending an entry with its effects; reading a namespace's entries in order-key order with `after`, `until`, `principal`, and `invocation` filters, a page bound, and read-rule pruning inside the query so the bound counts visible entries; reading the entries after a given order key whose effects name a given file identity; and reading and setting the namespace coverage marker.
On a store with multi-document transactions, allocation and append SHALL take part in the caller's transaction.
On a store without them, allocation SHALL be atomic, and append SHALL persist effects before the header.
Every entry SHALL carry a payload format version, and a reader SHALL reject an entry whose format version it does not support rather than misread it.

Serves: undo-an-operation, undo-an-agents-work, account-for-what-happened

#### Scenario: AppendRollsBackWithTransaction

- **GIVEN** a SQLite or Postgres store and a transaction in which a version and its entry were appended
- **WHEN** the transaction is rolled back
- **THEN** neither the version nor the entry nor its effects exist

#### Scenario: OrderKeyUniquePerNamespace

- **GIVEN** two namespaces
- **WHEN** entries are appended to each concurrently
- **THEN** keys are unique within each namespace, and each namespace's keys are independent of the other's

#### Scenario: EffectsStoredPerIdentity

- **GIVEN** a move entry with 3,000 effects
- **WHEN** it is appended on any backend
- **THEN** the append succeeds and the entry's effects are read back complete

#### Scenario: EntriesForIdentityAfterKey

- **GIVEN** entries 5, 7, and 9 touching file F and entries 6 and 8 touching other files
- **WHEN** the store is asked for entries after key 5 naming F
- **THEN** entries 7 and 9 are returned in order

#### Scenario: HeaderLastOnDocumentFloor

- **GIVEN** a MongoDB store
- **WHEN** an append fails after its effects were written and before its header
- **THEN** no reader returns the entry, and the effects are not reachable through history

#### Scenario: UnsupportedFormatVersionRejected

- **GIVEN** an entry whose format version is newer than the installed package supports
- **WHEN** it is read
- **THEN** the read fails with an error naming the version rather than returning a partial entry

### Requirement: JournalSchemaUpgrade

A database created by an earlier release SHALL be usable after upgrade without loss of file, version, or audit data.
The Postgres adapter SHALL require the migration that adds the journal tables, following `MetadataStoreProtocol`.
The SQLite adapter SHALL bring a database created by an earlier release to the required schema at initialization, retaining its audit events as legacy entries.
The MongoDB adapter SHALL retain legacy audit documents and SHALL index order keys so that legacy documents without one do not collide.

Serves: account-for-what-happened

#### Scenario: PostgresRequiresJournalRevision

- **GIVEN** a Postgres database at the previous required revision
- **WHEN** the store initializes
- **THEN** it refuses to start naming the found and required revisions, and `ai-vfs-migrate` brings it to the required revision

#### Scenario: SQLiteLegacyDatabaseUpgraded

- **GIVEN** a SQLite database created by an earlier release holding files, versions, and audit events
- **WHEN** the store initializes
- **THEN** the files and versions are unchanged, the audit events are readable as legacy entries, and new writes produce entries with order keys

#### Scenario: MongoLegacyEventsRetained

- **GIVEN** a MongoDB database holding audit documents without order keys
- **WHEN** the store initializes and a new write occurs
- **THEN** the legacy documents remain, and the new entry has an order key

### Requirement: PublishConditionedOnPathOwnership

A version publish SHALL accept the path the caller resolved and SHALL advance the file's current-version pointer only while the file still owns that path, in the same compare-and-swap as the version-number condition (`MetadataCASSemantics`).
A path mismatch SHALL be reported as `VersionCollisionError`, so the VFS retry loop re-resolves the path; no version row SHALL be left behind.

Serves: undo-an-operation

#### Scenario: PathMismatchRejectsPublish

- **GIVEN** file F resolved at `/a.md` at version 2, then renamed to `/b.md`
- **WHEN** a version is published for F with observed version 2 and observed path `/a.md`
- **THEN** `VersionCollisionError` is raised, F stays at version 2, and no version row exists for the attempt

#### Scenario: MongoPathMismatchRejectsPublish

- **GIVEN** the same state in a MongoMetadataStore
- **WHEN** the same publish is attempted
- **THEN** `VersionCollisionError` is raised and no version document remains

## MODIFIED Requirements

### Requirement: MetadataStoreProtocol

> Previously: the protocol listed "audit event persistence" among its responsibilities, as a single append method.

The system SHALL define a MetadataStore protocol with methods for file CRUD, version CRUD, permission checks, journal persistence (`JournalStorage`), name resolution, search metadata updates, GC queries, the blob reference registry, the GC sweep lease, and the index-profile record.
All adapters SHALL implement this protocol.
The protocol spans two backend families — **relational** (SQLite, Postgres, and any other RDBMS) and **document** (MongoDB-wire stores, including Azure Cosmos DB for MongoDB) — and is defined at the **weakest common denominator** of the two, so any backend in either family is substitutable behind it (see `MetadataTransactions`, `MetadataCASSemantics`).
The shipped exemplar adapters are SQLite, Postgres, and MongoDB; each round-trips files and versions identically and persists the extensible `search_meta` and `detail` fields as backend-native structures (JSON for SQLite, JSONB for Postgres, subdocuments for document stores).

Every file SHALL have a stable identity (`File.id`) that does not change when the file's path changes.
Version records SHALL be keyed by the owning file's identity; the file's path is a mutable attribute of the file record.
Within a namespace, at most one file — live or tombstoned — SHALL own a given path at a time.
`list_dir` SHALL accept a page bound and an opaque cursor, SHALL return entries in a stable path order, and SHALL report whether more entries follow the page.
An adapter whose schema is managed by migrations rather than created at startup SHALL refuse to start unless the schema is at the revision the installed package requires — including a database that was never migrated — with an error naming the found and required revisions and the migration command; its startup SHALL NOT create or alter schema.
The installed package SHALL ship those migrations and a migration command that upgrades the configured metadata database to the required revision, reading the database from the store's own configuration; the command SHALL refuse, without changing the schema, a database that holds the store's tables but records no migration revision.

Serves: account-for-what-happened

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

### Requirement: PydanticSettingsConfig

> Previously: `audit_log_enabled` was a configuration field defaulting to true, and the defaults scenario asserted "audit is enabled".

The system SHALL use pydantic-settings for configuration, with environment variable support (AIFS\_ prefix) and sensible local defaults.
The journal has no configuration switch.
A set `AIFS_AUDIT_LOG_ENABLED` environment variable SHALL fail `VFSConfig` construction with an error naming the removed setting, so the old switch is never silently ignored.

Serves: account-for-what-happened

#### Scenario: EnvironmentOverride

- **GIVEN** AIFS_BLOB_STORE_URI is set to "file:///tmp/custom_blobs/"
- **WHEN** VFSConfig is constructed without arguments
- **THEN** the custom blob path is used

#### Scenario: SensibleDefaults

- **GIVEN** no environment variables or arguments
- **WHEN** VFSConfig is constructed
- **THEN** metadata uses SQLite, blobs use local FS, and OTel is enabled

#### Scenario: RemovedAuditSettingFailsConstruction

- **GIVEN** AIFS_AUDIT_LOG_ENABLED is set to any value
- **WHEN** VFSConfig is constructed
- **THEN** construction fails with an error naming `audit_log_enabled` as removed

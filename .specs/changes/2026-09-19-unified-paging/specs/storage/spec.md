# Delta for Storage

## MODIFIED Requirements

### Requirement: MetadataStoreProtocol

> Previously: only `list_dir` accepted a page bound and a cursor; `list_versions` took a `before` version number and reported no continuation, and search enumerated its scope through an unpaged `list_dir`.

The system SHALL define a MetadataStore protocol with methods for file CRUD, version CRUD, permission checks, audit event persistence, name resolution, search metadata updates, GC queries, the blob reference registry, the GC sweep lease, and the index-profile record.
All adapters SHALL implement this protocol.
The protocol spans two backend families — **relational** (SQLite, Postgres, and any other RDBMS) and **document** (MongoDB-wire stores, including Azure Cosmos DB for MongoDB) — and is defined at the **weakest common denominator** of the two, so any backend in either family is substitutable behind it (see `MetadataTransactions`, `MetadataCASSemantics`).
The shipped exemplar adapters are SQLite, Postgres, and MongoDB; each round-trips files and versions identically and persists the extensible `search_meta` and `detail` fields as backend-native structures (JSON for SQLite, JSONB for Postgres, subdocuments for document stores).

Every file SHALL have a stable identity (`File.id`) that does not change when the file's path changes.
Version records SHALL be keyed by the owning file's identity; the file's path is a mutable attribute of the file record.
Within a namespace, at most one file — live or tombstoned — SHALL own a given path at a time.
Every collection query in the protocol — the recursive and non-recursive file listing, the immediate-children listing, the version history of a file, the files a GLOB or FIND search selects, and the visible occurrences of a set of content hashes — SHALL accept a page bound and an opaque position, SHALL return entries in a stable order from that position, and SHALL report whether more entries follow the page.
When the caller supplies a principal's read rules, each such query SHALL return only entries visible under those rules (access-control `InvisiblePruning`), and the page bound SHALL count visible entries, so pruning never shortens a page that is not the last.
Every adapter in both families SHALL answer these queries; none is an optional capability.
An adapter whose schema is managed by migrations rather than created at startup SHALL refuse to start unless the schema is at the revision the installed package requires — including a database that was never migrated — with an error naming the found and required revisions and the migration command; its startup SHALL NOT create or alter schema.
The installed package SHALL ship those migrations and a migration command that upgrades the configured metadata database to the required revision, reading the database from the store's own configuration; the command SHALL refuse, without changing the schema, a database that holds the store's tables but records no migration revision.

Serves: one-paging-contract, work-bound-search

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

### Requirement: NativeTextSearchStorage

> Previously: the capability matched and returned every candidate for a query in one call, with no page bound and no position.

The SQLite and Postgres metadata stores SHALL implement the `NativeTextSearch` capability, persisting the raw decoded text in a content-addressed `search_text_artifacts` table keyed by `(provider_key, params_hash, content_hash)`.
From that stored text each store SHALL derive **two representations**, one per search modality:

- a **trigram** representation for REGEX/substring matching (SQLite FTS5 trigram table;
  Postgres `pg_trgm` GIN index on `raw_text`), and
- a **word-token** representation for FULLTEXT matching (SQLite FTS5 `unicode61` table;
  Postgres `tsvector` computed via the `'simple'` configuration).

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

Serves: work-bound-search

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
- **THEN** a single `search_text_artifacts` row holds the text, referenced by both versions' artifacts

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

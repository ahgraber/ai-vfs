# Delta for Storage

## MODIFIED Requirements

### Requirement: MetadataTransactions

> Previously: the requirement named the SQL statements the relational exemplars use for transactions.

The MetadataStore protocol SHALL include an optional `transaction()` async context manager for atomic multi-step operations.

When a transaction, or a lock taken inside a transaction, fails because of a serialization failure or a deadlock — a failure that a new attempt of the whole transaction can resolve — the store SHALL raise `RetryableTransactionError`, a subclass of `ConflictError`, and SHALL NOT let the driver's error reach the caller.
A store SHALL NOT raise `RetryableTransactionError` for any other failure.
`RetryableTransactionError` is the only signal from which a caller decides to retry a transaction (file-operations `MoveRetriesRetryableTransactionError`).

**Contract floor (weakest common denominator).**
Multi-document atomicity is NOT part of the protocol contract — it is a relational-family bonus, not a document-family guarantee.
Relational exemplars (SQLite, Postgres) commit or roll back the writes made inside a transaction as one unit.
Document stores provide it only conditionally — MongoDB only on replica-set deployments, and Azure Cosmos DB for MongoDB only within tier/version-specific limits — so on a standalone MongoDB (or any document store lacking it) `transaction()` is a documented best-effort no-op.
Because the floor excludes multi-document atomicity, callers performing multi-document mutations SHALL NOT rely on `transaction()` rollback for non-destructiveness; they SHALL order writes so partial failure is non-destructive (see file-operations `MoveFile`).

> **Pre-implementation gate (document family):** before implementing or certifying a document-store adapter, verify the target deployment's actual transaction support, Mongo wire-protocol version, and indexing/throughput behavior (e.g. Cosmos RU limits and required field indexes) against current vendor documentation — the Mongo-wire compatibility surface differs across MongoDB replica sets and Cosmos tiers.

Serves: specs-survive-refactors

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

### Requirement: MetadataCASSemantics

> Previously: the requirement prescribed the query technique each adapter family uses for compare-and-swap, and a scenario asserted the MongoDB driver call.

The MetadataStore SHALL implement compare-and-swap semantics for version mutations.
When a call supplies an expected version, every adapter SHALL advance the file's current-version pointer only while the file's stored version number equals it, as one atomic step, and SHALL raise `ConflictError` otherwise.

> **In the contract floor:** unlike multi-document transactions, **single-document CAS is part of the floor** — every adapter in both families provides it. It is the coordination primitive the VFS relies on (CAS writes plus destination-before-source ordering) precisely because multi-document atomicity is not guaranteed.

When two concurrent writers both attempt to insert the same `version_number` without an `expected_version` (no-CAS write), the store SHALL translate the resulting unique-constraint violation (`IntegrityError` for SQL, `DuplicateKeyError` for MongoDB) into a `VersionCollisionError` — distinct from `ConflictError`.
The VFS layer retries on `VersionCollisionError`; `ConflictError` from a CAS mismatch continues to propagate un-retried.

A rename SHALL be a compare-and-swap on the file's path: it SHALL succeed only while the file's current path equals the source path the caller observed, and SHALL fail with `ConflictError` otherwise.
A rename whose destination path is owned by another file SHALL fail with `DestinationExistsError`, distinct from `ConflictError`, unless the caller displaces the occupant (file-operations `MoveFile`).

Serves: specs-survive-refactors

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

#### Scenario: RenameOntoOwnedPathIsDistinctError

- **GIVEN** file F at `/a.md` and a live file G at `/b.md`
- **WHEN** a rename of F to `/b.md` is attempted without displacement
- **THEN** DestinationExistsError is raised, not ConflictError, and both files are unchanged

### Requirement: PrefixQueryLiteralMatching

> Previously: the requirement named the escaping technique for SQL `LIKE` and MongoDB `$regex` queries.

The system SHALL treat path-prefix arguments to storage queries as **literal strings**, not as SQL LIKE patterns or regex expressions.
A `%`, `_`, or `\` character in a path prefix SHALL match only itself.

A file at path `/my_dir/report.txt` SHALL be returned when listing the prefix
`/my_dir/`, and SHALL NOT be returned when listing `/myXdir/` (where `X` is any single
character), even though the SQL LIKE pattern `/my_dir/%` would match `/myXdir/` if `_`
were treated as a wildcard.

Serves: specs-survive-refactors

#### Scenario: UnderscoreInPrefixMatchesLiterally

- **GIVEN** a file exists at `/my_dir/report.txt`
- **WHEN** the prefix `/my_dir/` is used to list files
- **THEN** `/my_dir/report.txt` is returned and `/myXdir/report.txt` is NOT returned

#### Scenario: PercentInPrefixMatchesLiterally

- **GIVEN** a file exists at `/data%2F/file.txt`
- **WHEN** the prefix `/data%2F/` is used to list files
- **THEN** `/data%2F/file.txt` is returned and only files under that exact prefix are returned

### Requirement: NativeTextSearchStorage

> Previously: the requirement named the table that holds the stored text and the index structure each exemplar store uses for each representation.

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

Serves: specs-survive-refactors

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

> Previously: a scenario asserted that a blob store method was not called.

The metadata store SHALL hold a registry of content hashes.
A content hash SHALL be present in the registry before its bytes are stored in the blob store, and SHALL remain present while any retained version references it or any write that registered it has neither published a version nor abandoned the write.
The registry SHALL be able to enumerate hashes that no retained version references and that no in-progress write holds, without enumerating the blob store.

Serves: specs-survive-refactors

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

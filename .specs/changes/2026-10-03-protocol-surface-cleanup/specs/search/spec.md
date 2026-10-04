# Delta for Search

## ADDED Requirements

### Requirement: SearchDispatchByCapability

The system SHALL dispatch each search by capability.
Glob and find (metadata-only) SHALL always be served by the built-in search of the VFS.
For regex and fulltext, when the active metadata store exposes the `NativeTextSearch` capability the VFS SHALL use it.
When the store does not expose `NativeTextSearch`:

- **REGEX**: falls back to the built-in brute-force search via the guarded reader; `max_content_reads` is enforced per page rather than issuing unbounded blob reads: a page that spends the budget before it finds a result fails loud (`ReadBudgetExceededError`), and a page that spends it after a result ends with a `next_cursor` (`SearchResultPaging`).
- **FULLTEXT**: raises `SearchTypeUnsupportedError` — no brute-force equivalent exists for unranked full-text search.
  The error message SHALL name the missing `NativeTextSearch` capability and SHALL NOT name a store class or a backend.

The built-in search is internal to the VFS: it is not a public protocol, and no setting or argument selects a search implementation by name.
The metadata store's `NativeTextSearch` capability is the only extension point for REGEX and FULLTEXT search.

The availability and representation per backend SHALL be:

| Search type  | SQLite                                       | PostgreSQL                                | MongoDB                                         |
| ------------ | -------------------------------------------- | ----------------------------------------- | ----------------------------------------------- |
| **GLOB**     | metadata-only (built-in search)              | metadata-only                             | metadata-only                                   |
| **FIND**     | metadata-only                                | metadata-only                             | metadata-only                                   |
| **REGEX**    | native — trigram FTS5 (`search_fts`)         | native — `pg_trgm` GIN                    | brute-force via guarded reader (budget-bounded) |
| **FULLTEXT** | native — `unicode61` word index, `ALL`/`ANY` | native — `'simple'` tsvector, `ALL`/`ANY` | unsupported (`SearchTypeUnsupportedError`)      |
| **SEMANTIC** | unsupported (`ValueError`, future)           | unsupported (future)                      | unsupported (future)                            |

GLOB and FIND never read the blob store on any backend.
Native REGEX/FULLTEXT serve fresh artifacts with zero blob reads and fail loud (`ReindexRequiredError`) over a stale index rather than degrade (see `ColdIndexFailsLoud`).
FULLTEXT `match_mode` (default `ALL`) applies only where FULLTEXT is supported (see `FulltextMatchMode`).
The MongoDB column is the general "no `NativeTextSearch` capability" behavior; any store lacking the capability dispatches identically.

> **Deferred:** Semantic search is deferred to a future change.

Serves: backend-works-on-first-run, settings-mean-what-they-say

#### Scenario: NativeCapabilityServesRegex

- **GIVEN** a metadata store exposing `NativeTextSearch`
- **WHEN** a regex search is requested
- **THEN** the VFS serves it through the store's `NativeTextSearch` capability (verification against stored text, no blob reads for fresh artifacts)

#### Scenario: GlobFindAlwaysAvailable

- **GIVEN** any metadata backend (with or without `NativeTextSearch`)
- **WHEN** a glob or find search is requested
- **THEN** the built-in search serves it from metadata, with no blob reads

#### Scenario: RegexFallbackToBruteForce

- **GIVEN** a metadata store without `NativeTextSearch` (e.g. MongoDB standalone)
- **WHEN** a regex search is requested
- **THEN** the VFS serves it via bounded brute-force through the built-in search and the guarded reader; `max_content_reads` is enforced so a page that spends the budget before it finds a result fails loud (`ReadBudgetExceededError`)

#### Scenario: FulltextUnsupportedWithoutNativeCapability

- **GIVEN** a metadata store without `NativeTextSearch` (e.g. MongoDB)
- **WHEN** a fulltext search is requested
- **THEN** the search raises `SearchTypeUnsupportedError` whose message names `NativeTextSearch` and names no store class and no backend (no `MongoMetadataStore`, SQLite, or PostgreSQL)

#### Scenario: UnknownCapabilityRejected

- **GIVEN** any metadata store
- **WHEN** a principal requests a semantic search
- **THEN** a `ValueError` is raised that names the search types the VFS serves

## MODIFIED Requirements

### Requirement: NativeTextSearchCapability

> Previously: the visible-occurrence query and the straggler count were mandatory `MetadataStore` methods, so every store implemented them although only native text search calls them; capability operations took several same-type arguments by position.

The metadata store MAY expose an optional `NativeTextSearch` capability (obtained via `native_text_search()`, returning the capability or `None`) with `index_text`, a REGEX candidate query, a FULLTEXT candidate query, a visible-occurrence query, a straggler count, an accepted-profile query (`accepted_params_hashes`), and `delete_text_artifacts` operations.
These operations SHALL belong to the capability only; the mandatory MetadataStore protocol SHALL NOT require them (storage `MetadataStoreProtocol`).
Only the leading identity argument of a capability operation SHALL be positional (the version for `index_text`, the namespace for the candidate and occurrence queries); every other argument SHALL be keyword-only, so that two arguments of the same type cannot be exchanged without an error.
The capability SHALL store searchable text keyed by `(provider_key, params_hash, content_hash)` — content is the searchable document; a file version is an occurrence of that content at a path.
The capability SHALL match content using the representation appropriate to the search type — **trigram** for REGEX, **word tokens** for FULLTEXT (see `FulltextWordRepresentation`) — and, for FULLTEXT, according to the `match_mode` of the search (see `FulltextMatchMode`).
The candidate queries SHALL return only content that has at least one visible, current occurrence in the search's scope, a bounded batch or page at a time (storage `NativeTextSearchStorage`).
The visible-occurrence query SHALL return, for a set of content hashes, the visible live files in the search's scope whose current version holds one of those hashes; it SHALL accept a page bound and an opaque position, SHALL return entries in a stable order from that position, SHALL report whether more entries follow the page, and its page bound SHALL count visible entries (access-control `InvisiblePruning`).
The straggler count SHALL equal the number of visible live files in the search's scope whose current version is a straggler (`SearchArtifactEnvelope`).
The VFS SHALL expand each matching content through the visible current versions that reference it (the visible-occurrence query), emitting one result per visible occurrence with the occurrence's path and version number; result identity SHALL come from the visible version, never from fields stored on the text record.
For fresh artifacts (`ready`, current, record present), verification SHALL run against the stored text and SHALL NOT read the blob store.
The stored text read to serve a query SHALL be bounded by the candidate set the query selects from the derived representation, not by the number of files in scope: a query whose pattern selects few candidates reads few text records regardless of scope size.
For the same exact REGEX query and mode, the capability SHALL return the same set of matching paths as the brute-force baseline.
The SQLite and Postgres implementations SHALL present a **coherent FULLTEXT capability model** — non-stemming word-token matching, `ALL`/`ANY` modes, and valid sub-trigram terms — so the same query behaves consistently across backends.
Result sets are NOT guaranteed byte-identical: where tokenizer implementations differ (diacritic folding, URL/email/host segmentation), matching paths MAY differ.
For portable terms over fresh-indexed content (whole words both tokenizers segment identically) the implementations SHOULD agree, and tests MAY assert agreement for such corpora as a sanity check, not as a guaranteed contract.

Serves: backend-works-on-first-run

#### Scenario: IndexOnWriteProducesExternalArtifact

- **GIVEN** a metadata store with `NativeTextSearch` active
- **WHEN** a text file is written
- **THEN** a content-addressed text record is upserted and a `ready` `external`
  `SearchArtifact` is stored at the provider key, within the version's write transaction

#### Scenario: AcceleratedRegexAvoidsBlobReads

- **GIVEN** 1000 fresh-indexed files where the query matches 5
- **WHEN** a regex search runs
- **THEN** the 5 matching files are returned and the guarded reader performs zero blob
  reads (verification used the stored text)

#### Scenario: StoredTextReadsBoundedByCandidates

- **GIVEN** 10,000 fresh-indexed files where a regex with a mandatory literal matches 5
- **WHEN** the regex search runs on SQLite or Postgres
- **THEN** the number of text records read for verification is on the order of the candidates the literal selects, not 10,000

#### Scenario: RankedFulltextAllMode

- **GIVEN** indexed files of varying relevance to a fulltext query, searched with mode=ALL
  (or with no mode supplied, which defaults to ALL)
- **WHEN** a principal searches with type=FULLTEXT
- **THEN** only documents containing every query term are returned, ranked by lexical
  relevance

#### Scenario: RankedFulltextAnyMode

- **GIVEN** indexed files where some match all query terms and others match only a subset,
  searched with mode=ANY
- **WHEN** a principal searches with type=FULLTEXT
- **THEN** all documents matching at least one query term are returned, ordered by descending
  backend relevance score (BM25 / `ts_rank`); on this controlled corpus the document matching
  more (or rarer) terms ranks ahead of one matching fewer (the ordering is asserted on the
  corpus, not as a universal monotonic guarantee across arbitrary corpora)

#### Scenario: ContentMatchExpandsToVisibleOccurrences

- **GIVEN** identical content at /a.py and /b.py (same `content_hash`), both visible and
  indexed
- **WHEN** a regex matching that content runs
- **THEN** both /a.py and /b.py are returned (one content match → all visible occurrences)

#### Scenario: IdentityFromVisibleVersionAfterRollback

- **GIVEN** version N+1 created by rollback reuses version 3's `content_hash` and copied
  its `external` artifact
- **WHEN** a search matches that content
- **THEN** the result reports version N+1's path and version number (the visible
  occurrence), not version 3's

#### Scenario: ResultSetEquivalentToBruteForce

- **GIVEN** the same corpus indexed by the SQLite and Postgres `NativeTextSearch`
  implementations and searched by the brute-force baseline
- **WHEN** the same exact regex query runs against each in mode=ALL
- **THEN** all three return the identical set of matching paths

#### Scenario: AllModeCoherentAcrossBackends

- **GIVEN** the same corpus indexed by the SQLite and Postgres `NativeTextSearch`
  implementations, using portable terms (whole words both tokenizers segment identically)
- **WHEN** the same exact FULLTEXT query runs against each in mode=ALL
- **THEN** both backends apply the same word-token ALL semantics; for the portable-term
  corpus they return the same set of matching paths (asserted as a sanity check, not as a
  guaranteed-identical contract for arbitrary input)

#### Scenario: AnyModeCoherentAcrossBackends

- **GIVEN** the same corpus indexed by the SQLite and Postgres `NativeTextSearch`
  implementations, using portable terms
- **WHEN** the same exact FULLTEXT query runs against each in mode=ANY
- **THEN** both backends apply the same word-token ANY (ranked-union) semantics; for the
  portable-term corpus they return the same set of matching paths, and each backend
  independently ranks a document matching more query terms above one matching fewer (set
  membership for the portable corpus and per-backend monotonic ordering are asserted; exact
  scores, which differ between BM25 and `ts_rank`, are not)

#### Scenario: CandidatesLimitedToVisibleScope

- **GIVEN** content that a REGEX literal matches, held only by files in another namespace and by files under a prefix the principal may not read
- **WHEN** the principal runs the REGEX search over its own scope
- **THEN** the candidate query returns none of that content, and the search returns no results

#### Scenario: VisibleOccurrencesPaged

- **GIVEN** identical content at 250 visible paths and at 50 paths the principal may not read, on SQLite and on Postgres, and a page bound of 100
- **WHEN** the visible occurrences of that content are read page by page, each page starting at the position the previous page returned
- **THEN** the pages hold 100, 100, and 50 visible occurrences with no duplicates or gaps and no hidden path, and only the last page reports that no more entries follow

#### Scenario: StragglerCountMatchesFreshness

- **GIVEN** visible live files in scope of which two have fresh `ready` artifacts, one has no artifact, one has an artifact whose `content_hash` has drifted, one has an artifact under a profile that is not accepted, and one has an identity-current `unsupported` artifact, on SQLite and on Postgres
- **WHEN** the stragglers in that scope are counted
- **THEN** the count is 3

#### Scenario: StoreWithoutCapabilityNeedsNoNativeOperations

- **GIVEN** a metadata store that implements the MetadataStore protocol, implements none of the `NativeTextSearch` operations, and whose `native_text_search()` returns `None`
- **WHEN** a principal runs GLOB, FIND, and REGEX searches over it and pages each to its last page
- **THEN** every search completes, and the REGEX search is served by the built-in brute-force search

### Requirement: SearchMetadataExtensible

> Previously: a search provider could return an artifact for `search_meta` on write, and the empty-manifest case was stated for "only the default provider".

The system SHALL store search artifacts per version in a standard manifest field (JSON/JSONB in SQL, subdocument in NoSQL) mapping provider keys to `SearchArtifact` envelopes.
Native text search SHALL store its searchable text in a content-addressed index record and reference it via an `external` artifact rather than embedding text in `search_meta`.
On a store without `NativeTextSearch`, the `search_meta` of every version that a write, copy, or rollback publishes SHALL be empty.

Serves: backend-works-on-first-run

#### Scenario: ManifestReferencesExternalTextRecord

- **GIVEN** a metadata store with `NativeTextSearch` active
- **WHEN** a file is written
- **THEN** `search_meta` contains an entry at the provider key whose value is a `SearchArtifact` with `storage="external"` referencing the content-addressed text record

#### Scenario: EmptySearchMetaByDefault

- **GIVEN** a metadata store without `NativeTextSearch`
- **WHEN** a file is written, copied, and rolled back
- **THEN** the `search_meta` of each published version is an empty dict `{}`

## REMOVED Requirements

### Requirement: PluggableSearchProviders

Removed because: search implementations are no longer pluggable by name, so the name misled readers; the dispatch rule continues, revised, as `SearchDispatchByCapability`, and the scenario `ProviderNeverReceivesWholeScope` is dropped with the `SearchProvider` protocol.
Migration: none in code; references to `PluggableSearchProviders` read `SearchDispatchByCapability`.

### Requirement: SearchProviderProtocol

Removed because: a native index answers candidate queries over a whole scope without a file list, so it cannot satisfy a protocol that filters a batch of files the caller lists; the only implementation, `DefaultSearchProvider`, became internal to the search package, and `SearchProvider.index()` returned `None` in every shipped implementation.
Migration: code that imported `SearchProvider`, `DefaultSearchProvider`, `SearchRequest`, or `SearchResponse` from `vfs.protocols.search` or `vfs.search` calls `VFS.search` or `Session.search` instead; a storage backend that serves REGEX or FULLTEXT from its own index implements the `NativeTextSearch` capability (`NativeTextSearchCapability`).

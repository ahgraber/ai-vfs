# Delta for Search

## MODIFIED Requirements

### Requirement: SearchDispatchByCapability

> Previously: the availability table named the SQLite index table `search_fts`.

The system SHALL dispatch each search by capability.
Glob and find (metadata-only) SHALL always be served by the built-in search of the VFS.
For regex and fulltext, when the active metadata store exposes the `NativeTextSearch` capability the VFS SHALL use it.
When the store does not expose `NativeTextSearch`:

- **REGEX**: falls back to the built-in brute-force search; `max_content_reads` is enforced per page rather than issuing unbounded blob reads: a page that spends the budget before it finds a result fails loud (`ReadBudgetExceededError`), and a page that spends it after a result ends with a `next_cursor` (`SearchResultPaging`).
- **FULLTEXT**: raises `SearchTypeUnsupportedError` — no brute-force equivalent exists for unranked full-text search.
  The error message SHALL name the missing `NativeTextSearch` capability and SHALL NOT name a store class or a backend.

The built-in search is internal to the VFS: it is not a public protocol, and no setting or argument selects a search implementation by name.
The metadata store's `NativeTextSearch` capability is the only extension point for REGEX and FULLTEXT search.

The availability and representation per backend SHALL be:

| Search type  | SQLite                                       | PostgreSQL                                | MongoDB                                    |
| ------------ | -------------------------------------------- | ----------------------------------------- | ------------------------------------------ |
| **GLOB**     | metadata-only (built-in search)              | metadata-only                             | metadata-only                              |
| **FIND**     | metadata-only                                | metadata-only                             | metadata-only                              |
| **REGEX**    | native — trigram FTS5                        | native — `pg_trgm` GIN                    | brute-force (budget-bounded)               |
| **FULLTEXT** | native — `unicode61` word index, `ALL`/`ANY` | native — `'simple'` tsvector, `ALL`/`ANY` | unsupported (`SearchTypeUnsupportedError`) |
| **SEMANTIC** | unsupported (`ValueError`, future)           | unsupported (future)                      | unsupported (future)                       |

GLOB and FIND never read the blob store on any backend.
Native REGEX/FULLTEXT serve fresh artifacts with zero blob reads and fail loud (`ReindexRequiredError`) over a stale index rather than degrade (see `ColdIndexFailsLoud`).
FULLTEXT `match_mode` (default `ALL`) applies only where FULLTEXT is supported (see `FulltextMatchMode`).
The MongoDB column is the general "no `NativeTextSearch` capability" behavior; any store lacking the capability dispatches identically.

> **Deferred:** Semantic search is deferred to a future change.

Serves: specs-survive-refactors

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
- **THEN** the VFS serves it via bounded brute-force through the built-in search; `max_content_reads` is enforced so a page that spends the budget before it finds a result fails loud (`ReadBudgetExceededError`)

#### Scenario: FulltextUnsupportedWithoutNativeCapability

- **GIVEN** a metadata store without `NativeTextSearch` (e.g. MongoDB)
- **WHEN** a fulltext search is requested
- **THEN** the search raises `SearchTypeUnsupportedError` whose message names `NativeTextSearch` and names no store class and no backend (no `MongoMetadataStore`, SQLite, or PostgreSQL)

#### Scenario: UnknownCapabilityRejected

- **GIVEN** any metadata store
- **WHEN** a principal requests a semantic search
- **THEN** a `ValueError` is raised that names the search types the VFS serves

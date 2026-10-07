# Delta for Search

## MODIFIED Requirements

### Requirement: GlobSearch

> Previously: a pattern without `**` matched only files directly under the scope, so a pattern naming a directory, such as `tests/*.py`, matched nothing; a scope without a trailing slash matched no pattern without `**`.

The system SHALL support glob pattern matching against file paths within a scoped directory, with optional recursion.
A pattern SHALL match a file's whole path relative to the scope, one pattern segment per path segment: `*`, `?`, and `[...]` match within one segment, and `**` matches zero or more whole segments.
A pattern without `**` therefore matches only files at the depth its segments name.

Serves: posix-order-expectations

#### Scenario: NonRecursiveGlob

- **GIVEN** files /src/main.py, /src/utils.py, /src/tests/test_main.py
- **WHEN** a principal searches with glob pattern "\*.py" in scope /src/
- **THEN** /src/main.py and /src/utils.py are returned (not the nested file)

#### Scenario: RecursiveGlob

- **GIVEN** files /src/main.py, /src/tests/test_main.py
- **WHEN** a principal searches with glob pattern "\*\*/\*.py" in scope /src/
- **THEN** both files are returned

#### Scenario: DirectoryQualifiedGlob

- **GIVEN** files /src/tests/test_main.py, /src/tests/unit/test_deep.py, and /src/main.py
- **WHEN** a principal searches with glob pattern "tests/\*.py" in scope /src/
- **THEN** only /src/tests/test_main.py is returned

#### Scenario: GlobInUnslashedScope

- **GIVEN** files /src/main.py and /srcfoo/other.py
- **WHEN** a principal searches with glob pattern "\*.py" in scope /src, and again with "\*\*/\*.py"
- **THEN** each search returns only /src/main.py

### Requirement: SearchResultPaging

> Previously: `search` returned a bare list without `limit` or `cursor` and a tuple with them; every call evaluated the whole scope and returned a window over the full result; REGEX paged in ascending path order; a scope was a path prefix, so scope /src also searched /srcfoo/.

`vfs.search` SHALL page per file-operations `CollectionPaging`.
`vfs.search` SHALL accept `recursive` (default true); when it is false, only files directly under the scope SHALL be searched.
A scope SHALL name a directory: a scope without a trailing slash SHALL be searched as the same path with one, for every search type.
A scope without a trailing slash that names a file the principal may read SHALL be refused with `ValueError` naming the file and its directory, even when files also exist under that path as a directory.
A scope that names a file the principal may not read SHALL be answered as a scope that holds nothing visible would be (access-control `InvisiblePruning`).
A scope with a trailing slash SHALL NOT be refused for naming a file.
Results SHALL be ordered by search type:

- GLOB and FIND results SHALL be in ascending path order, as `ls` orders them.
- REGEX results SHALL be in `grep -r` order: the order across files is unspecified, all matches for one path are contiguous, and the matches for one path are in ascending line order.
- FULLTEXT results SHALL be in descending rank order.

Work bound: a search SHALL NOT enumerate the scope in the application, and SHALL NOT read the current version or stored text of a file that is not a candidate for the page.
The files or candidates a page examines SHALL be those from the cursor position up to the first result after the page (the look-ahead that decides whether more results follow), or to the end of the scope when none follows; a sparse query can therefore examine the rest of its scope to prove a page is the last.
A page MAY also examine at most one internal batch past the look-ahead; the batch size depends only on the page limit, never on the size of the scope.
Two costs are outside this bound and grow with the scope: the freshness check of `ColdIndexFailsLoud`, and the ranking of FULLTEXT candidates by the store.
GLOB and FIND SHALL serve every page from metadata alone, on every store.
REGEX and FULLTEXT SHALL meet the work bound on a store that exposes `NativeTextSearch`.
On a store without `NativeTextSearch`, REGEX SHALL use the guarded brute-force path, reading visible files in path order within a read budget of `SearchLimits.max_content_reads` per page (`GuardedContentReader`):

- when the budget runs out before the page holds any result, the search SHALL fail with `ReadBudgetExceededError`;
- when the budget runs out during the look-ahead, after the page holds at least one result, the page SHALL be returned with a `next_cursor`, and the following page MAY be empty and last (file-operations `CollectionPaging`).

On a store without `NativeTextSearch`, FULLTEXT SHALL fail with `SearchTypeUnsupportedError`.
The freshness check SHALL cover the files the search examines (the visible scope, or only its direct files when `recursive` is false) and SHALL run on every page, so a straggler that appears while a caller pages SHALL fail the next page with `ReindexRequiredError`.
A FULLTEXT cursor SHALL be accepted only while the index profile that served its page is still serving; after a profile change it SHALL be refused with `ValueError`.

Serves: one-paging-contract, work-bound-search, posix-order-expectations

#### Scenario: RegexResultsPaged

- **GIVEN** a regex query that matches 250 visible files and a page size of 100
- **WHEN** a principal searches three times, passing each page's cursor to the next call
- **THEN** pages of 100, 100, and 50 results are returned, every match appears exactly once, the matches for each path are contiguous and in ascending line order, and only the last page has a `next_cursor` of `None`

#### Scenario: RankedResultsPageInRankOrder

- **GIVEN** a FULLTEXT ANY query whose matches span two pages
- **WHEN** the two pages are fetched
- **THEN** every result on the first page ranks at or above every result on the second page

#### Scenario: GlobAndFindPageInPathOrder

- **GIVEN** 250 visible files that a GLOB pattern and a FIND predicate both select, on a store with and on a store without `NativeTextSearch`
- **WHEN** a principal pages each search with a page size of 100
- **THEN** each search returns 100, 100, and 50 results in ascending path order, each file exactly once

#### Scenario: GlobPageWorkBounded

- **GIVEN** 10,000 visible files under `/data/` that a GLOB pattern selects
- **WHEN** a principal requests the first page with `limit=10`
- **THEN** 10 results are returned, no file content is read, and the files examined to serve the page number on the order of the page, not 10,000

#### Scenario: SparseGlobLastPageScansRest

- **GIVEN** 10,000 visible files under `/data/` of which a GLOB pattern selects the first 10 in path order
- **WHEN** a principal requests the first page with `limit=10`
- **THEN** 10 results are returned with a `next_cursor` of `None`, and no file content is read

#### Scenario: NonRecursiveFreshnessIgnoresDescendants

- **GIVEN** fresh-indexed files directly under `/src/` and a straggler at `/src/sub/b.py`
- **WHEN** a principal runs a REGEX search of `/src/` with `recursive=False`, and then with `recursive=True`
- **THEN** the non-recursive search succeeds and the recursive search fails with `ReindexRequiredError`

#### Scenario: RegexPageWorkBoundedByCandidates

- **GIVEN** 10,000 fresh-indexed files, of which a regex with a mandatory literal admits 5 as candidates, on SQLite and on Postgres
- **WHEN** a principal requests the first page with `limit=2`
- **THEN** 2 results are returned, no blob is read, and the candidates examined and version records read to serve the page number on the order of the 5 candidates, not 10,000

#### Scenario: RegexWithNoMatchEndsAtOnce

- **GIVEN** fresh-indexed files none of which match a regex
- **WHEN** a principal searches with that regex
- **THEN** one page with no items and a `next_cursor` of `None` is returned

#### Scenario: RegexMatchesSharedContentAcrossPages

- **GIVEN** identical content at `/a.py` and `/b.py` that holds 3 matching lines, fresh-indexed, and a page size of 4
- **WHEN** a principal pages a regex search that matches those lines
- **THEN** the 6 matches are returned exactly once across two pages, and the matches for each path are contiguous and in ascending line order

#### Scenario: NonRecursiveSearchLimitedToDirectFiles

- **GIVEN** matching files at `/src/a.py` and `/src/sub/b.py`, on a store with and on a store without `NativeTextSearch`
- **WHEN** a principal runs GLOB and REGEX searches of `/src/` with `recursive=False`
- **THEN** only `/src/a.py` is returned

#### Scenario: StragglerBetweenPagesFailsLoud

- **GIVEN** a caller holding the `next_cursor` of the first page of a REGEX search, after which a version in scope becomes a straggler
- **WHEN** the caller requests the next page
- **THEN** the call fails with `ReindexRequiredError` and returns no partial page

#### Scenario: FulltextSharedContentAcrossPages

- **GIVEN** identical content at `/a.md`, `/b.md`, and `/c.md` that a FULLTEXT query matches, fresh-indexed, and a page size of 1
- **WHEN** a principal pages the search to the end
- **THEN** `/a.md`, `/b.md`, and `/c.md` are each returned exactly once, and the last page's `next_cursor` is `None`

#### Scenario: RankedCursorRefusedAfterProfileChange

- **GIVEN** a `next_cursor` from the first page of a FULLTEXT search served under profile P1
- **WHEN** the serving profile changes to P2 and the cursor is passed to the next call
- **THEN** the call raises `ValueError`

#### Scenario: BruteForceRegexPageWithinBudget

- **GIVEN** a store without `NativeTextSearch`, `max_content_reads` of 10, and 12 files in scope of which only the first in path order matches, on 5 lines
- **WHEN** a principal runs a REGEX search with `limit=5` and then passes the returned `next_cursor`
- **THEN** the first page holds the 5 matches and a non-`None` `next_cursor` after no more than 10 content reads, and the second page is empty with a `next_cursor` of `None`

#### Scenario: BruteForceLookAheadFindsNextResult

- **GIVEN** a store without `NativeTextSearch`, `max_content_reads` of 10, and 8 files in scope of which the first and the third in path order each match on one line
- **WHEN** a principal runs a REGEX search with `limit=1` and pages it to the end
- **THEN** the pages hold the first file's match and then the third file's match, and the second page's `next_cursor` is `None`

#### Scenario: BruteForceRegexBudgetExceeded

- **GIVEN** a store without `NativeTextSearch` and more than `SearchLimits.max_content_reads` files in scope, none of which match
- **WHEN** a principal runs a REGEX search
- **THEN** it fails with `ReadBudgetExceededError`

#### Scenario: UnslashedScopeIsADirectory

- **GIVEN** files /src/a.py and /srcfoo/b.py that every search type matches
- **WHEN** a principal searches scope /src with each search type
- **THEN** each search returns /src/a.py and not /srcfoo/b.py, the same results as scope /src/

#### Scenario: ScopeNamingReadableFileRefused

- **GIVEN** a file /src/a.py the principal may read
- **WHEN** the principal searches scope /src/a.py
- **THEN** `ValueError` is raised, naming /src/a.py and its directory /src/

#### Scenario: ScopeNamingHiddenFileLooksMissing

- **GIVEN** a file /secret/plan.py the principal may not read
- **WHEN** the principal searches scope /secret/plan.py, and separately scope /secret/nothing.py, which no file holds
- **THEN** both searches return an empty last page, and neither raises

### Requirement: PluggableSearchProviders

> Previously: every search enumerated the whole visible scope and handed it to the serving provider in one call.

The system SHALL dispatch each search by capability.
Glob and find (metadata-only) SHALL always be served by the `DefaultSearchProvider`.
For regex and fulltext, when the active metadata store exposes the `NativeTextSearch` capability the VFS SHALL use it.
When the store does not expose `NativeTextSearch`:

- **REGEX**: falls back to `DefaultSearchProvider` brute-force via the guarded reader; `max_content_reads` is enforced per page rather than issuing unbounded blob reads: a page that spends the budget before it finds a result fails loud (`ReadBudgetExceededError`), and a page that spends it after a result ends with a `next_cursor` (`SearchResultPaging`).
- **FULLTEXT**: raises `SearchTypeUnsupportedError` — no brute-force equivalent exists for unranked full-text search.

The availability and representation per backend SHALL be:

| Search type  | SQLite                                       | PostgreSQL                                | MongoDB                                         |
| ------------ | -------------------------------------------- | ----------------------------------------- | ----------------------------------------------- |
| **GLOB**     | metadata-only (`DefaultSearchProvider`)      | metadata-only                             | metadata-only                                   |
| **FIND**     | metadata-only                                | metadata-only                             | metadata-only                                   |
| **REGEX**    | native — trigram FTS5 (`search_fts`)         | native — `pg_trgm` GIN                    | brute-force via guarded reader (budget-bounded) |
| **FULLTEXT** | native — `unicode61` word index, `ALL`/`ANY` | native — `'simple'` tsvector, `ALL`/`ANY` | unsupported (`SearchTypeUnsupportedError`)      |
| **SEMANTIC** | unsupported (`ValueError`, future)           | unsupported (future)                      | unsupported (future)                            |

GLOB and FIND never read the blob store on any backend.
Native REGEX/FULLTEXT serve fresh artifacts with zero blob reads and fail loud (`ReindexRequiredError`) over a stale index rather than degrade (see `ColdIndexFailsLoud`).
FULLTEXT `match_mode` (default `ALL`) applies only where FULLTEXT is supported (see `FulltextMatchMode`).
The MongoDB column is the general "no `NativeTextSearch` capability" behavior; any store lacking the capability dispatches identically.
A provider SHALL be handed the visible files of a search a bounded batch at a time, never the whole scope in one call (`SearchResultPaging`).

> **Deferred:** Semantic search is deferred to a future change.

Serves: work-bound-search

#### Scenario: NativeCapabilityServesRegex

- **GIVEN** a metadata store exposing `NativeTextSearch`
- **WHEN** a regex search is requested
- **THEN** the VFS serves it through the store's `NativeTextSearch` capability (verification against stored text, no blob reads for fresh artifacts)

#### Scenario: GlobFindAlwaysAvailable

- **GIVEN** any metadata backend (with or without `NativeTextSearch`)
- **WHEN** a glob or find search is requested
- **THEN** the `DefaultSearchProvider` serves it from metadata, with no blob reads

#### Scenario: RegexFallbackToBruteForce

- **GIVEN** a metadata store without `NativeTextSearch` (e.g. MongoDB standalone)
- **WHEN** a regex search is requested
- **THEN** the VFS serves it via bounded brute-force through the `DefaultSearchProvider` + guarded reader; `max_content_reads` is enforced so a page that spends the budget before it finds a result fails loud (`ReadBudgetExceededError`)

#### Scenario: FulltextUnsupportedWithoutNativeCapability

- **GIVEN** a metadata store without `NativeTextSearch` (e.g. MongoDB)
- **WHEN** a fulltext search is requested
- **THEN** the search raises `SearchTypeUnsupportedError`

#### Scenario: UnknownCapabilityRejected

- **GIVEN** the active provider does not declare the SEMANTIC capability
- **WHEN** a principal requests a semantic search
- **THEN** a `ValueError` is raised indicating no provider supports the requested search type

#### Scenario: ProviderNeverReceivesWholeScope

- **GIVEN** 10,000 visible files in scope on a store without `NativeTextSearch`
- **WHEN** a GLOB search requests one page with `limit=10`
- **THEN** no single provider call receives more than a bounded batch of the visible files

### Requirement: SearchProviderProtocol

> Previously: `search_metas` held the current-version entries for every visible file in scope.

The `SearchProvider.search()` method SHALL accept a `SearchRequest` and return a
`SearchResponse`. `SearchRequest` SHALL carry the query, scope, search type, permission-pruned
`search_metas` (current-version entries for one batch of visible files in scope, in path order), a guarded `read_content` reader,
`SearchLimits` (the `max_content_reads` ceiling), a `find_predicates` value, and an optional
`match_mode` (`FullTextMatchMode`, default `ALL`) that applies only to FULLTEXT and is ignored
for other search types (see `FulltextMatchMode`).
`SearchProvider.search()` SHALL return the results for the files in `search_metas` only.
`SearchProvider.index()` SHALL return a `SearchArtifact | None` (None for no-op providers).

Serves: work-bound-search

#### Scenario: DefaultProviderMigratedToRequest

- **GIVEN** the default provider (glob, find)
- **WHEN** `search` is called with a `SearchRequest`
- **THEN** it serves glob/find from `search_metas` (metadata only) and returns a `SearchResponse`

#### Scenario: IndexReturnsArtifactOrNone

- **GIVEN** a metadata store exposing `NativeTextSearch` and the default provider
- **WHEN** a file is written
- **THEN** native indexing produces a `ready` `SearchArtifact` and the default provider's `index` returns `None`

### Requirement: NativeTextSearchCapability

> Previously: the capability exposed one `search_text` operation that matched and expanded every candidate for a query in one call.

The metadata store MAY expose an optional `NativeTextSearch` capability (obtained via `native_text_search()`, returning the capability or `None`) with `index_text`, a REGEX candidate query, a FULLTEXT candidate query, an accepted-profile query (`accepted_params_hashes`), and `delete_text_artifacts` operations.
The capability SHALL store searchable text keyed by `(provider_key, params_hash, content_hash)` — content is the searchable document; a file version is an occurrence of that content at a path.
The capability SHALL match content using the representation appropriate to the search type — **trigram** for REGEX, **word tokens** for FULLTEXT (see `FulltextWordRepresentation`) — and, for FULLTEXT, according to the `match_mode` of the search (see `FulltextMatchMode`).
The candidate queries SHALL return only content that has at least one visible, current occurrence in the search's scope, a bounded batch or page at a time (storage `NativeTextSearchStorage`).
The VFS SHALL expand each matching content through the visible current versions that reference it (storage `MetadataStoreProtocol`), emitting one result per visible occurrence with the occurrence's path and version number; result identity SHALL come from the visible version, never from fields stored on the text record.
For fresh artifacts (`ready`, current, record present), verification SHALL run against the stored text and SHALL NOT read the blob store.
The stored text read to serve a query SHALL be bounded by the candidate set the query selects from the derived representation, not by the number of files in scope: a query whose pattern selects few candidates reads few text records regardless of scope size.
For the same exact REGEX query and mode, the capability SHALL return the same set of matching paths as the brute-force baseline.
The SQLite and Postgres implementations SHALL present a **coherent FULLTEXT capability model** — non-stemming word-token matching, `ALL`/`ANY` modes, and valid sub-trigram terms — so the same query behaves consistently across backends.
Result sets are NOT guaranteed byte-identical: where tokenizer implementations differ (diacritic folding, URL/email/host segmentation), matching paths MAY differ.
For portable terms over fresh-indexed content (whole words both tokenizers segment identically) the implementations SHOULD agree, and tests MAY assert agreement for such corpora as a sanity check, not as a guaranteed contract.

Serves: work-bound-search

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

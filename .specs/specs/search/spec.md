# Search — Spec

## Purpose

Agents find files by name, by metadata, and by content, and a search must never reveal a file the principal may not read.
This capability covers the GLOB, FIND, REGEX, and FULLTEXT search types, the optional native text index and dispatch by store capability, bounded content reads where no index exists, failing loud on a stale index, the per-version search artifact, and result paging.

## Requirements

### Requirement: GlobSearch

The system SHALL support glob pattern matching against file paths within a scoped directory, with optional recursion.
A pattern SHALL match a file's whole path relative to the scope, one pattern segment per path segment: `*`, `?`, and `[...]` match within one segment, and `**` matches zero or more whole segments.
A pattern without `**` therefore matches only files at the depth its segments name.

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

### Requirement: FindSearchPredicates

The system SHALL support predicate-based metadata search matching on file name pattern, size range, modification time, and live/tombstone type.
Predicates are carried by the typed `find_predicates` argument of `VFS.search`, whose fields are independently optional and combined conjunctively.
A modification-time bound SHALL be timezone-aware (storage `TimestampsAreUtc`); a bound with no timezone SHALL raise `ValueError` before the search reads any file.
Richer typing (mime / content classification) is out of scope.

#### Scenario: FindByNamePattern

- **GIVEN** files /src/main.py and /src/config.yaml
- **WHEN** a principal searches with find predicate name="\*.py"
- **THEN** only /src/main.py is returned

#### Scenario: FindBySizeRange

- **GIVEN** files with sizes 100, 5_000, and 50_000 bytes
- **WHEN** a principal calls find with `size_min=1_000` and `size_max=10_000`
- **THEN** only the 5_000-byte file is returned

#### Scenario: FindByModifiedTime

- **GIVEN** files written at t-2h, t-1d, and t-30d (t = now)
- **WHEN** a principal calls find with `mtime_after = t-24h`
- **THEN** only the t-2h file is returned

#### Scenario: FindByType

- **GIVEN** an existing live file and a tombstoned file
- **WHEN** a principal calls find with `type="file"`
- **THEN** only the live file is returned; the tombstone is excluded

#### Scenario: FindConjunctivePredicates

- **GIVEN** files /src/a.py (small, recent), /src/b.py (large, old), /data/c.txt (small, recent)
- **WHEN** a principal calls find with `name="*.py"` AND `size_max=10_000`
- **THEN** only /src/a.py is returned

#### Scenario: NaiveTimeBoundRefused

- **GIVEN** files under `/src/`
- **WHEN** a principal calls find with an `mtime_after` that has no timezone
- **THEN** `ValueError` is raised and no result is returned

#### Scenario: OffsetTimeBoundCompared

- **GIVEN** a file written at 10:00 UTC
- **WHEN** a principal calls find with `mtime_after` of 11:30 at offset +02:00 (09:30 UTC)
- **THEN** the file is returned

### Requirement: RegexContentSearch

The system SHALL support regex pattern matching against file content,
returning matching paths with context (matched line and line number).

Patterns SHALL be matched line-by-line with a **linear-time** engine (RE2), so `^`/`$` anchor to line bounds and no pattern can exhibit catastrophic (super-linear) backtracking — regex content search is reachable by untrusted sandboxed code via `grep`, so an adversarial pattern MUST NOT be able to wedge the host event loop.
Consequently, patterns using features RE2 does not implement (backreferences, lookaround) SHALL be treated as unusable and yield an empty result set rather than raising or falling back to a backtracking engine.
This engine SHALL be used uniformly across every backend's in-process verification, so REGEX results are identical across backends (no backend applies a whole-document anchor-sensitive prune that could differ from per-line matching).

#### Scenario: GrepMatchesContent

- **GIVEN** file /src/main.py contains "# TODO: fix this" on line 3
- **WHEN** a principal searches with regex "TODO" in scope /src/
- **THEN** a result with path=/src/main.py, line_number=3, and match_context containing "fix this" is returned

#### Scenario: GrepNoMatch

- **GIVEN** no files in scope contain the pattern
- **WHEN** a principal searches with regex "NONEXISTENT"
- **THEN** an empty result list is returned

#### Scenario: RegexIsLinearTime

- **GIVEN** an adversarial catastrophic-backtracking pattern such as `(a+)+$` and content that does not match it
- **WHEN** a principal (or sandboxed `grep`) searches with that pattern
- **THEN** the search completes in linear time without blocking, returning no match — it does not hang

### Requirement: SearchMetadataExtensible

The system SHALL store search artifacts per version in a standard manifest field (JSON/JSONB in SQL, subdocument in NoSQL) mapping provider keys to `SearchArtifact` envelopes.
Native text search SHALL store its searchable text in a content-addressed index record and reference it via an `external` artifact rather than embedding text in `search_meta`.
On a store without `NativeTextSearch`, the `search_meta` of every version that a write, copy, or rollback publishes SHALL be empty.

#### Scenario: ManifestReferencesExternalTextRecord

- **GIVEN** a metadata store with `NativeTextSearch` active
- **WHEN** a file is written
- **THEN** `search_meta` contains an entry at the provider key whose value is a `SearchArtifact` with `storage="external"` referencing the content-addressed text record

#### Scenario: EmptySearchMetaByDefault

- **GIVEN** a metadata store without `NativeTextSearch`
- **WHEN** a file is written, copied, and rolled back
- **THEN** the `search_meta` of each published version is an empty dict `{}`

### Requirement: SearchArtifactEnvelope

The system SHALL represent every search artifact as a `SearchArtifact` envelope carrying common lifecycle and freshness fields — `status` (one of `ready`, `failed`, `unsupported`), `schema_version`, `provider_key`, `provider_version`, `params_hash`, `content_hash`, `created_at`, `storage` (one of `inline`, `blob`, `external`), `error_code`, and `error_message` — and either an inline `payload` or an `artifact_ref`.
An artifact SHALL be usable (answerable directly from the index) only when its `status` is `ready`, its `content_hash` equals the version's `content_hash`, and its `params_hash` is **accepted**: equal to the provider's serving `params_hash` or a member of the provider's accepted previous profiles (storage `IndexProfileRecord`).
An identity-current artifact (matching `content_hash` and accepted `params_hash`) is **decided**: a `ready` artifact answers from the stored text, while an `unsupported` or `failed` artifact is a confirmed non-match (binary or un-indexable content cannot satisfy a text predicate) and is excluded without further work.
An artifact that is absent, or whose `content_hash` has drifted, or whose `params_hash` is not accepted is a **straggler**: the index cannot vouch for the version, so the native search fails loud (see `ColdIndexFailsLoud`).
Because the native text record lives in the metadata store and is content-addressed, an identity-current artifact's record is always present — there is no separate external-record readability check.
The provider owns the `payload`/`artifact_ref` contents; the VFS reasons only over the common fields.

#### Scenario: ReadyArtifactUsable

- **GIVEN** a `ready` artifact whose `content_hash` matches the version and whose `params_hash` is the serving profile
- **WHEN** a search consults it
- **THEN** the artifact is used to answer from the index

#### Scenario: ContentHashMismatchIsStale

- **GIVEN** an artifact whose `content_hash` differs from its version's `content_hash`
- **WHEN** a search consults it
- **THEN** the artifact is treated as a straggler (the native search fails loud per `ColdIndexFailsLoud`), not as a non-match

#### Scenario: AcceptedPreviousProfileIsFresh

- **GIVEN** a provider migrating from P1 to P2 with P1 accepted, and a `ready` artifact under P1 whose `content_hash` matches its version
- **WHEN** a search consults it
- **THEN** the artifact is used to answer from the index; no `ReindexRequiredError` is raised

#### Scenario: RetiredProfileIsStale

- **GIVEN** a provider serving P2 with no accepted previous profiles, and a `ready` artifact under P1
- **WHEN** a search consults it
- **THEN** the artifact is treated as a straggler (the native search fails loud per `ColdIndexFailsLoud`), not as a non-match

### Requirement: GuardedContentReader

Only the brute-force search path (REGEX on a store without `NativeTextSearch`) SHALL read file content; a search served by the native capability SHALL read no blob.
A brute-force search SHALL read the content of the version it enumerated for a path, never a later version, so its results are not affected by writes after enumeration.
It SHALL read at most 10 file contents per page (`max_content_reads`), and SHALL raise `ReadBudgetExceededError` when a page needs more before it holds a result (`SearchResultPaging`); no caller or setting changes the budget.
It SHALL read only files the principal may read within the search scope.

#### Scenario: ReadsEnumeratedVersionNotLatest

- **GIVEN** a file enumerated for a brute-force search at version 5 (content_hash X)
- **WHEN** a concurrent write creates version 6 (content_hash Y) and the path is then read for verification
- **THEN** the search reads version 5's content (X), not version 6's

#### Scenario: BudgetCeilingEnforced

- **GIVEN** the read budget `max_content_reads` of 10
- **WHEN** a page needs an 11th content read before it holds a result
- **THEN** the search raises `ReadBudgetExceededError`

#### Scenario: OutOfScopePathRefused

- **GIVEN** a file in the search scope that the principal may not read, and a REGEX search on a store without `NativeTextSearch`
- **WHEN** the search runs
- **THEN** that file's content is never read and it appears in no result

### Requirement: NativeTextSearchCapability

The metadata store MAY expose an optional `NativeTextSearch` capability (obtained via `native_text_search()`, returning the capability or `None`) with `index_text`, a REGEX candidate query, a FULLTEXT candidate query, a visible-occurrence query, a straggler count, an accepted-profile query (`accepted_params_hashes`), and `delete_text_artifacts` operations.
These operations SHALL belong to the capability only; the mandatory MetadataStore protocol SHALL NOT require them (storage `MetadataStoreProtocol`).
Every capability operation SHALL take its arguments as file-operations `KeywordOnlyArguments` states.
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

#### Scenario: IndexOnWriteProducesExternalArtifact

- **GIVEN** a metadata store with `NativeTextSearch` active
- **WHEN** a text file is written
- **THEN** a content-addressed text record is upserted and a `ready` `external`
  `SearchArtifact` is stored at the provider key, within the version's write transaction

#### Scenario: AcceleratedRegexAvoidsBlobReads

- **GIVEN** 1000 fresh-indexed files where the query matches 5
- **WHEN** a regex search runs
- **THEN** the 5 matching files are returned and the search reads no blob
  (verification used the stored text)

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

### Requirement: ColdIndexFailsLoud

The system SHALL serve searches over a fresh native index with complete results and no blob reads.
A fresh native index is **authoritative**: every in-scope version is decided (a `ready` artifact under an accepted profile answers from stored text; an identity-current `unsupported`/`failed` artifact is a confirmed non-match), so results are complete without reading the blob store.
**Confirmed non-match**: a file whose `unsupported` or `failed` artifact has the same `content_hash` as the current version and an accepted `params_hash` cannot satisfy a text predicate (binary or otherwise un-indexable content); it SHALL be excluded from results without further work.
**Any straggler fails loud**: if any in-scope version is a straggler — its artifact is absent, its `content_hash` has drifted, or its `params_hash` is not accepted — the native search SHALL fail loud with `ReindexRequiredError`, naming an actionable (path-scoped) `reindex`.
The native search SHALL NOT verify stragglers by reading the blob store, approximate them, or return partial results; a fresh index is authoritative and a stale one is repaired by `reindex`, not at query time.
During a profile migration (serving profile P2, accepted previous profile P1), versions indexed under either profile SHALL be served; no query fails because of the migration alone.
When the index store itself errors during the capability call, the search SHALL fail loud with `IndexUnavailableError`.
During `index_text`, content-level errors (undecodable, oversized) SHALL produce a `failed`/`unsupported` artifact within the write transaction (the write succeeds); infrastructure errors SHALL abort the write transaction.

#### Scenario: FreshIndexCompleteNoBlobReads

- **GIVEN** every file in scope has a fresh native artifact
- **WHEN** a regex search runs
- **THEN** results are complete and no blob reads occur

#### Scenario: AnyStragglerFailsLoud

- **GIVEN** at least one in-scope version whose artifact is missing or identity-drifted while the rest are fresh
- **WHEN** a search runs (REGEX or FULLTEXT)
- **THEN** it fails with `ReindexRequiredError` naming a path-scoped `reindex` — no blob reads, no partial results, no approximation

#### Scenario: DecidedNonMatchExcluded

- **GIVEN** an in-scope version with an identity-current `unsupported` or `failed` artifact (binary or un-indexable content) alongside fresh files
- **WHEN** a search runs
- **THEN** the decided non-match is excluded from results and does NOT trigger fail-loud; the fresh files are served with no blob reads

#### Scenario: MigrationInProgressServesBothProfiles

- **GIVEN** a namespace where some versions are indexed under P1 and some under P2, with P2 serving and P1 accepted
- **WHEN** a regex search over the whole namespace runs
- **THEN** results are complete across both profiles, no blob reads occur, and no `ReindexRequiredError` is raised

#### Scenario: IndexUnavailableFailsLoud

- **GIVEN** the native index store errors during the capability search call
- **WHEN** a search runs
- **THEN** it fails with `IndexUnavailableError` — not a silent partial result and not a fallback blob-read storm

#### Scenario: UndecodableContentIsUnsupported

- **GIVEN** a file with non-UTF-8 content
- **WHEN** native indexing runs on write
- **THEN** an `unsupported` `SearchArtifact` is stored within the write transaction, the write succeeds, and a warning is logged

### Requirement: FulltextWordRepresentation

The system SHALL maintain a **word-tokenized** representation for FULLTEXT search, distinct from the **trigram** representation used for REGEX.
FULLTEXT matching SHALL use non-stemming word tokens (SQLite FTS5 `unicode61`; PostgreSQL `'simple'` text-search config), so per-term presence is exact — there SHALL be no minimum token length, and a term such as `s3` SHALL be representable.
REGEX SHALL continue to use the trigram representation unchanged.
The word-tokenized representation SHALL be derived from the stored searchable text (`raw_text`) and SHALL NOT require reading the blob store to build.
These word-token semantics are defined over fresh (`ready`) records; content lacking a fresh index is a straggler, and the native search fails loud (`ReindexRequiredError`) rather than approximating it in-process — there is no in-process FULLTEXT approximation (see `ColdIndexFailsLoud`).

#### Scenario: ShortTermFulltextIsRepresentable

- **GIVEN** an indexed corpus with one document "deploy to s3" and one "deploy to archive"
- **WHEN** a FULLTEXT search is run with query "s3" (mode=ALL or ANY)
- **THEN** only the "deploy to s3" document is returned; the two-character term `s3` matches
  exactly rather than degenerating to an empty constraint

#### Scenario: FulltextMatchesWholeWordsNotSubstrings

- **GIVEN** a fresh-indexed document containing the word "category"
- **WHEN** a FULLTEXT search is run with query "cat"
- **THEN** the document is NOT returned (fulltext matches whole word tokens, not substrings)

#### Scenario: RegexStillMatchesSubstrings

- **GIVEN** an indexed document containing the word "category"
- **WHEN** a REGEX search is run with pattern "cat"
- **THEN** the document IS returned (regex retains substring matching via the unchanged
  trigram representation)

### Requirement: FulltextMatchMode

The system SHALL support a `FullTextMatchMode` that callers may supply on a FULLTEXT search to select between strict-AND matching (`ALL`: every query term must appear in a document) and ranked-OR matching (`ANY`: at least one query term must appear, ranked by descending relevance).
The default mode SHALL be `ALL`, preserving the existing match-mode behavior for all callers that do not supply a mode.
The mode SHALL be ignored for non-FULLTEXT search types (GLOB, FIND, REGEX); specifying it for those types SHALL NOT raise an error.

The system SHALL reject a FULLTEXT query whose whitespace-split term count exceeds a fixed maximum (128) at the public search boundary (`vfs.VFS.search`), raising a clear error rather than constructing unbounded backend queries.
The bound is well below the PostgreSQL bind-parameter ceiling (~32767) that ANY's per-term `plainto_tsquery` construction would otherwise approach.

#### Scenario: FulltextMatchAllRequiresEveryTerm

- **GIVEN** an indexed corpus containing one document with text "hello world" and another
  with text "hello s3 bucket"
- **WHEN** a FULLTEXT search is run with query "hello s3" and mode=ALL
- **THEN** only the "hello s3 bucket" document is returned; the "hello world" document (which
  lacks the term "s3") is absent

#### Scenario: FulltextMatchAnyRanksUnion

- **GIVEN** an indexed corpus containing one document with text "hello world" (matches one
  term) and one with text "hello s3 bucket" (matches both terms)
- **WHEN** a FULLTEXT search is run with query "hello s3" and mode=ANY
- **THEN** both documents are returned; the document matching both terms ranks above the
  document matching only one term

#### Scenario: FulltextMatchModeDefaultIsAll

- **GIVEN** a caller that invokes FULLTEXT search without supplying a match mode
- **WHEN** a query is run where strict-AND and ranked-OR would return different result sets
- **THEN** only documents containing every query term are returned (ALL semantics)

#### Scenario: MatchModeIgnoredForNonFulltext

- **GIVEN** a caller supplies mode=ANY alongside a GLOB, FIND, or REGEX search type
- **WHEN** the search runs
- **THEN** no error is raised and results are identical to the same search without a mode
  argument

#### Scenario: FulltextRejectsTooManyTerms

- **GIVEN** a FULLTEXT query whose whitespace-split term count exceeds the maximum (128)
- **WHEN** the search runs
- **THEN** a clear error is raised at the public boundary before any backend query is built;
  a query at or below the maximum succeeds

> **Migration / index build** is specified in the versioning and storage deltas, not here, to
> keep the lifecycle concern in one place: the word index is (re)built from the stored
> `raw_text` at init via an idempotent, crash-resumable anti-join with **no** `params_hash`
> change and **no** blob reads (versioning `DerivedIndexRebuild`); the two-representation
> storage model is in storage `NativeTextSearchStorage`. On Postgres there is no migration —
> the `tsvector` is computed inline, so `'english'`→`'simple'` is a query-only change.

### Requirement: SearchResultPaging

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
On a store without `NativeTextSearch`, REGEX SHALL use the brute-force path, reading visible files in path order within the read budget `max_content_reads` per page (`GuardedContentReader`):

- when the budget runs out before the page holds any result, the search SHALL fail with `ReadBudgetExceededError`;
- when the budget runs out during the look-ahead, after the page holds at least one result, the page SHALL be returned with a `next_cursor`, and the following page MAY be empty and last (file-operations `CollectionPaging`).

On a store without `NativeTextSearch`, FULLTEXT SHALL fail with `SearchTypeUnsupportedError`.
The freshness check SHALL cover the files the search examines (the visible scope, or only its direct files when `recursive` is false) and SHALL run on every page, so a straggler that appears while a caller pages SHALL fail the next page with `ReindexRequiredError`.
A FULLTEXT cursor SHALL be accepted only while the index profile that served its page is still serving; after a profile change it SHALL be refused with `ValueError`.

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

- **GIVEN** a store without `NativeTextSearch` and more than `max_content_reads` files in scope, none of which match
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

### Requirement: SearchDispatchByCapability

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

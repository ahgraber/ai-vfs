# Delta for File Operations

## ADDED Requirements

### Requirement: CollectionPaging

Every collection-returning operation — `list`, `list_children`, `versions`, and `search`, on `VFS` and on `Session` — SHALL accept `limit` and `cursor` and SHALL return a `Page` with the fields `items`, `next_cursor`, and `truncated_by`.
`limit` SHALL be a maximum: a page SHALL hold at most `limit` items.
A caller that supplies no `limit` SHALL get the operation's configured default page size, never the whole collection.
A `limit` below 1 or above the configured maximum SHALL be refused with `ValueError`.
`next_cursor` SHALL be `None` if and only if the page is the last page, and a page that is not the last SHALL hold at least one item.
The one exception is brute-force REGEX search (search `SearchResultPaging`): when its read budget ends the look-ahead, a page MAY carry a `next_cursor` whose following page is empty and last.
`truncated_by` SHALL name the ceiling that reduced the page below the caller's `limit` (execution `ResourceLimits.max_result_items`), and SHALL be `None` when no ceiling reduced it.
A cursor SHALL be opaque and SHALL NOT disclose a path the principal cannot read.
A cursor SHALL be accepted only by the operation that minted it, called with the same namespace, principal, and arguments other than `limit`; any other use SHALL be refused with `ValueError` naming the operation and the arguments the cursor was minted for.
A cursor SHALL NOT expire: it records a position in the operation's order, not a snapshot of the collection, so it stays valid across writes.
For an item whose visibility and position do not change during the paging, paging SHALL return that item exactly once across the sequence of pages.
An item created, removed, or moved during the paging MAY be returned or omitted; a moved item is a removal at its old position and a creation at its new one.

Serves: one-paging-contract

#### Scenario: LimitIsAMaximum

- **GIVEN** 7 visible files under `/data/`
- **WHEN** a principal lists `/data/` with `limit=10`
- **THEN** the page holds the 7 files and `next_cursor` is `None`

#### Scenario: DefaultPageSizeApplies

- **GIVEN** more visible files under `/data/` than the configured default page size
- **WHEN** a principal lists `/data/` without `limit`
- **THEN** the page holds exactly the default page size of files and `next_cursor` is not `None`

#### Scenario: LimitOutOfRangeRefused

- **GIVEN** any collection
- **WHEN** a principal calls `list`, `list_children`, `versions`, or `search` with `limit=0` or with a `limit` above the configured maximum
- **THEN** each call raises `ValueError`

#### Scenario: ExactMultipleHasNoEmptyFinalPage

- **GIVEN** exactly 200 visible files under `/data/`
- **WHEN** a principal lists `/data/` recursively with `limit=100` and follows `next_cursor`
- **THEN** the second page holds 100 files and its `next_cursor` is `None`; no third, empty page is returned

#### Scenario: CursorRefusedForOtherArguments

- **GIVEN** a `next_cursor` minted by `list("/data/", recursive=True)`
- **WHEN** it is passed to `list("/other/", recursive=True)`, to `list("/data/", recursive=False)`, to `list` in another namespace, or to `search`
- **THEN** each call raises `ValueError` naming `list` and the scope `/data/` the cursor was minted for

#### Scenario: CursorRefusedForOtherPrincipal

- **GIVEN** a `next_cursor` minted for principal A
- **WHEN** principal B passes it to the same operation with the same arguments
- **THEN** the call raises `ValueError`

#### Scenario: CursorSurvivesWrites

- **GIVEN** a `next_cursor` from the first page of a recursive listing of `/data/`, after which a file that sorts after the cursor position is written and an unrelated file is deleted
- **WHEN** the cursor is passed to the next call
- **THEN** the call succeeds, returns the remaining files in order, and every file that existed and stayed visible throughout appears exactly once across the pages

#### Scenario: CursorDoesNotDiscloseHiddenPath

- **GIVEN** a principal who may not read `/data/secret/`, and files under `/data/` and `/data/secret/`
- **WHEN** the principal pages `/data/` recursively and decodes each `next_cursor` it receives
- **THEN** no decoded cursor contains a path under `/data/secret/`

## MODIFIED Requirements

### Requirement: ListDirectoryContents

> Previously: `list` returned an `(entries, next_cursor)` tuple, and its cursor was bound to nothing.

The system SHALL list files under a path prefix, with optional recursion.
`list` SHALL page per `CollectionPaging`, returning entries in ascending path order.
Path order SHALL compare paths by byte on every metadata store, independent of any database locale, so the same files list in the same order on every backend.
The cursor SHALL be opaque, so it never discloses a path the principal cannot read.

> **Note:** Glob/pattern-based listing (e.g., `*.py` under `/src/`) is intentionally excluded here; it is expected to be handled by the search layer (`GlobSearch` in the search spec).

Serves: one-paging-contract

#### Scenario: NonRecursiveList

- **GIVEN** files at /src/a.py, /src/b.py, and /src/sub/c.py
- **WHEN** a principal lists /src/ non-recursively
- **THEN** only /src/a.py and /src/b.py are returned

#### Scenario: RecursiveList

- **GIVEN** files at /src/a.py, /src/b.py, and /src/sub/c.py
- **WHEN** a principal lists /src/ recursively
- **THEN** all three files are returned

#### Scenario: ListExcludesDeleted

- **GIVEN** a deleted file and a live file under the same prefix
- **WHEN** a principal lists that prefix
- **THEN** only the live file appears

#### Scenario: ListPaged

- **GIVEN** 250 visible files under `/data/` and a page size of 100
- **WHEN** a principal lists `/data/` recursively, passing each page's cursor to the next call
- **THEN** three pages of 100, 100, and 50 entries are returned in ascending path order, every file appears exactly once, and only the last page reports that no more entries follow

#### Scenario: PathOrderIsByteOrder

- **GIVEN** files `/d/a.txt`, `/d/B.txt`, and `/d/_x.txt` on the SQLite, Postgres, and MongoDB stores, the Postgres database using a non-C locale
- **WHEN** a principal lists `/d/` on each store
- **THEN** each store returns `/d/B.txt`, `/d/_x.txt`, `/d/a.txt` in that order

### Requirement: ListDirectoryChildren

> Previously: the listing returned two unpaged sets (direct files and child prefixes), and a caller that bounded it reported truncation on its own.

The system SHALL list the immediate children of a path prefix as one sequence of entries, each either a file directly under the prefix or a distinct child directory prefix beneath it.
Entries SHALL be ordered by name in byte order, as `LC_ALL=C ls` orders them, with files and child directories interleaved and a child directory ordered by its name without the trailing `/`; when a file and a child directory have the same name, the file SHALL come first.
`list_children` SHALL page per `CollectionPaging`.
Each page SHALL cost one metadata listing query whatever the depth of the subtree, and the entries returned to the caller SHALL be bounded by the page — the listing SHALL NOT transfer the subtree to the application to synthesize directory entries.
The database work for one page MAY grow with the number of entries under the prefix.
A child prefix SHALL appear only when at least one entry beneath it is visible to the principal (`InvisiblePruning`), and a file that is not visible SHALL NOT be returned.

Serves: one-paging-contract, posix-order-expectations, bounded-sandbox-output

#### Scenario: ChildListingDoesNotScanSubtree

- **GIVEN** a three-level tree under `/src/`
- **WHEN** a principal lists the children of `/src/`
- **THEN** the files directly under `/src/` and the distinct child prefixes are returned, and exactly one metadata listing query is issued

#### Scenario: ChildPrefixesFollowVisibility

- **GIVEN** a principal with read on `/`, no operations on `/private/`, and read on `/private/public/`, with files at `/a.txt`, `/private/hidden.txt`, and `/private/public/readable.txt`
- **WHEN** the principal lists the children of `/`
- **THEN** the entries are `/a.txt` and the child prefix `/private/` — the prefix appears because it holds a visible descendant, while `/private/hidden.txt` itself is not returned

#### Scenario: ChildrenInterleaveByName

- **GIVEN** files `/p/b.txt` and `/p/a.txt`, and files under `/p/a/` and `/p/c/`
- **WHEN** a principal lists the children of `/p/`
- **THEN** the entries are, in order, `/p/a/`, `/p/a.txt`, `/p/b.txt`, `/p/c/`

#### Scenario: ChildrenNameTieFileFirst

- **GIVEN** a file `/p/x` and a file `/p/x/y`, so `x` is both a file and a child directory of `/p/`
- **WHEN** a principal lists the children of `/p/`
- **THEN** the entries are the file `/p/x` followed by the child prefix `/p/x/`

#### Scenario: ChildrenUnicodeByteOrder

- **GIVEN** files `/p/é.txt`, `/p/z.txt`, and `/p/Z.txt` on the SQLite, Postgres, and MongoDB stores
- **WHEN** a principal lists the children of `/p/` on each store
- **THEN** each store returns `/p/Z.txt`, `/p/z.txt`, `/p/é.txt` in that order

#### Scenario: ChildrenPaged

- **GIVEN** 150 files directly under `/p/` and 100 child directories beneath it, and a page size of 100
- **WHEN** a principal lists the children of `/p/` and follows `next_cursor`
- **THEN** three pages of 100, 100, and 50 entries are returned in name order, every file and child prefix appears exactly once, and each page costs one metadata query

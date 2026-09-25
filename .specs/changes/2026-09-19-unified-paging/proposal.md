# Proposal: Unified paging and work-bound search

> Depends on `2026-09-19-scale-hardening` (file identity, `parent_path`, compiled visibility predicate, whole-scope straggler count, index-profile record) being synced first.

## Intent

Four collection-returning surfaces return four shapes: `list` returns a tuple, `search` returns a bare list or a tuple depending on whether the caller passed `limit`, `versions` returns a list with its own `before` argument, and the sandbox verbs return a dict with a `truncated` flag.
An agent learns paging four times, and a type checker cannot describe `search`'s return.

Behind the shapes the costs differ without saying so.
`list` pushes `limit` into the store query, so work scales with the page.
`search` evaluates its whole scope on every call (scope enumeration, permission pruning, current-version fetch, a full provider pass) and then slices a window, so `limit` bounds the response and not the work.
Identical signatures with different cost is the invisible failure this change removes.

Inside the sandbox, `ls`, `grep`, and `find` have no default ceiling, so an agent's `ls /` on a large namespace lands unbounded in its context window.

This change gives every collection operation one page shape, one vocabulary, one cursor contract, POSIX-shaped ordering, a bounded sandbox default, and a search pipeline whose cost scales with the page and the query's selectivity rather than the scope.

## User Stories

### Story: one-paging-contract

As a builder embedding agents into a product, I want every collection-returning operation to take the same two paging arguments and return the same page shape, so that an agent (and a type checker) learns paging once and a cursor handed to the wrong operation is refused with an error that names what it was minted for.

### Story: work-bound-search

As a builder, I want `grep` and `search` over a namespace of 10^5–10^6 files to cost in proportion to the page and the query's selectivity, not the scope, so that agents can search an enterprise corpus without a per-query full scan.

### Story: posix-order-expectations

As a builder running code-mode agents, I want `ls`, `find`, and `grep` over the VFS to order their output the way the POSIX verbs do, so that an agent's shell habits (`| head`, `| sort`, narrowing the path) work without relearning.

### Story: bounded-sandbox-output

As an operator, I want sandbox verbs to return a bounded number of items by default and to say when and why they truncated, so that a broad `ls` or `grep` does not flood an agent's context window and the agent knows to narrow or continue.

### Story: stream-when-you-mean-all

As a builder, I want an iterate-all form of every collection operation in the SDK, so that code that wants the whole result streams it without writing a cursor loop, the way `grep -r` streams until it is done.

## Scope

Capabilities are listed in build-dependency order; `design.md` and `tasks.md` use the same order.

**In scope:**

- **storage** — `MetadataStoreProtocol`: `list_versions` takes an opaque keyset position and a `version_before` filter instead of `before`; a set-based candidate query for GLOB/FIND that applies the compiled visibility predicate, path order, keyset, and page bound in the store; a visible-occurrence expansion for a set of content hashes.
  `NativeTextSearchCapability` (storage side): REGEX candidates enumerable in `content_hash` keyset order in bounded batches; FULLTEXT candidates ranked in the store with a `(score, content_hash)` keyset and page bound.
- **file-operations** — `ListDirectoryContents` and the `Page` shape: `items`, `next_cursor`, `truncated_by`; `limit` is a maximum; `next_cursor` is `None` exactly on the last page; no empty non-final pages.
  Cursor contract: live keyset, opaque, bound to the operation and its arguments, no expiry, `readdir` change semantics stated.
- **versioning** — `VersionHistoryQuery`: returns `Page`; `version_before` filter replaces `before`; the seek by version number is preserved.
- **search** — `SearchResultPaging` becomes a work bound: results cost in proportion to the page and the query's selectivity for stores exposing `NativeTextSearch`; result order contract per type (`ls` order for GLOB and FIND, `grep -r` order for REGEX, rank for FULLTEXT); ranked-search cursors carry the serving index profile and are refused after a profile change; `ColdIndexFailsLoud` unchanged in meaning, evaluated as one whole-scope aggregate per call.
  Contract floor: on a store without `NativeTextSearch`, GLOB and FIND are work-bound (metadata only) and REGEX remains the guarded brute-force path with its read budget; FULLTEXT remains unsupported.
- **session** — `Session.list`, `search`, `versions` return `Page`; `iter_list`, `iter_search`, `iter_versions` on `VFS` and `Session`.
- **execution** — `ResourceLimits.max_result_items` gains a bounded default; the injected `ls`/`grep`/`find`/`glob` verbs return the `Page` dict; the effective page is `min(limit, max_result_items)` with `truncated_by` naming the ceiling; the just-bash `ls`/`grep`/`find` builtins emit up to the ceiling and one stderr line naming the ceiling and how to narrow, exit status 0, no paging flags.
- **observability** — the `search_candidates` metric records candidates scanned for the page, not the pruned scope size.
- Migration note: no schema change is expected; `MINOR` bump for the public API change (`Page` return type, `version_before`, `iter_*`).

**Out of scope:**

- Snapshot or offset cursors; random access by page number.
- `--limit` / `--cursor` flags on the POSIX builtins in the bash sandbox.
- `iter_*` inside the sandbox.
- Any change to what counts as a straggler or to fail-loud semantics.
- A CLI or MCP surface (TODO item); it inherits the `Page` contract when it exists.
- Document-family native search (audit A1, undecided).
- Semantic search.

## Approach

Mechanism parking lot; formalized in `design.md`.

**Page and cursor.**
`Page[T]` is a frozen dataclass: `items: list[T]`, `next_cursor: str | None`, `truncated_by: str | None`.
The cursor is base64 of a small JSON document: a fingerprint (`operation`, `namespace_id`, scope or path, query, search type, order, and for ranked searches the serving `params_hash`) plus the keyset key.
Decoding checks the fingerprint against the current call and raises `ValueError` listing the operation and arguments the cursor was minted for.
No signing: a tampered key moves the position inside the caller's own permission-filtered query.

**Keyset per operation.**
`list` and GLOB/FIND: `path`.
`versions`: `version_number` descending; `version_before` is a `WHERE version_number < :n` filter applied before the keyset.
REGEX: `(content_hash, path, line_number)`.
FULLTEXT: `(score DESC, content_hash, path)`.

**Work-bound pipeline.**
Every search call first runs the whole-scope straggler aggregate (already one query) and fails loud if non-zero.
Then, by type:

- GLOB/FIND: one store query joining `files` to the compiled visibility predicate, ordered by `path`, seeking from the cursor key, `LIMIT k+1`.
  Glob and find predicates that the store can express are pushed down; the rest are evaluated in process on the fetched rows with the loop continuing until `k` survive.
- FULLTEXT: one store query over `search_text_artifacts` matching the terms, ranked in the store, keyset `(score, content_hash)`, joined to visible occurrences, `LIMIT` on occurrences.
  Rank is computed per page over the term-match candidates; that cost is stated.
- REGEX: a fetch-verify loop.
  Fetch a batch of trigram-pruned candidate hashes after the cursor key (batch size N), fetch their text, verify each with RE2 line by line, expand survivors to visible occurrences via one query with the compiled predicate, emit `(path, line)` results in key order, stop when `k` are emitted; the cursor is the last emitted key.
  A page may end inside a content group; the next page re-verifies that one content.
  Worst case (no matches) scans every candidate the prune admits once and returns an empty page with `next_cursor=None`.

**Permission pruning inside the query.**
The compiled visibility predicate from `src/vfs/access/` is the `WHERE` fragment on every candidate and occurrence query; no in-memory pruning over an enumerated scope remains on the search path.
The equivalence contract (`InvisiblePruning`) is what makes this verifiable.

**Iterate-all.**
`iter_*` are async generators that call the page form with a page size and follow `next_cursor`.
They live on `VFS` and `Session` only.

**Sandbox.**
`max_result_items` default 200.
`fs_ops` verbs: `limit` argument, effective page `min(limit, max_result_items)`, `Page` dict out, `truncated_by="max_result_items"` when the ceiling clamped.
just-bash `ls`/`grep`/`find`: text output up to the ceiling; on truncation, one stderr line: `<verb>: output truncated after <n> results; narrow the pattern or path`; exit 0.

**Order contract wording.**
Written as the POSIX expectation, not as an absence: "REGEX results are ordered as `grep -r` orders them: the order across files is unspecified; all matches for one path are contiguous and in ascending line order."

## Open Questions

- Sandbox ceiling default: 200 is a guess scaled from agent-CLI practice; a config value, cheap to tune after the first agent runs.
- Whether `iter_*` accept an optional total cap, or leave bounding to the consumer as `grep -r | head` does.
- FULLTEXT per-page re-rank over the term-match candidate set: accept as stated, or cache ranks per cursor (rejected in discussion: it would make the cursor server state).
- Name of the history filter: `version_before` (matches `FindPredicates.mtime_before`) vs `max_version`.

# Proposal: Unified paging and work-bound search

> Builds on `2026-09-19-scale-hardening` (archived): file identity, `parent_path`, the compiled visibility predicate, the whole-scope straggler count, and the index-profile record.

## Intent

Four collection-returning surfaces return four shapes: `list` returns a tuple, `search` returns a bare list or a tuple depending on whether the caller passed `limit`, `versions` returns a list with its own `before` argument, and the sandbox verbs return a dict with a `truncated` flag.
An agent learns paging four times, and a type checker cannot describe `search`'s return.
`versions` gives no signal that more history exists, although the versioning spec promises cursor-based pagination.
No cursor is bound to the call that minted it: a `list` cursor passed to another directory or namespace silently skips every path up to its key.

Behind the shapes the costs differ without saying so.
`list` pushes `limit` into the store query, so work scales with the page.
`search` evaluates its whole scope on every call (scope enumeration, permission pruning, current-version fetch, a full provider pass) and then slices a window, so `limit` bounds the response and not the work.
The store-side visibility predicate is used by `list` and the straggler count, but not by search candidate enumeration.
The native text search protocol has no batch or keyset method: SQLite FTS matches across the provider's whole corpus and filters in process, and PostgreSQL FULLTEXT sends every visible hash in one parameter.
Identical signatures with different cost is the invisible failure this change removes.

Inside the sandbox, `ls`, `grep`, and `find` have no default ceiling, so an agent's `ls /` on a large namespace lands unbounded in its context window.
The just-bash `grep` and `find` builtins drop the `truncated` flag, so a truncated result reaches the agent as a complete one.
The just-bash `ls` and Monty `iterdir` read through `SessionFsPort.list`, which returns only files whose `parent_path` is the directory and omits child directories; a directory that holds only subdirectories lists as empty.

This change gives every collection operation one page shape, one vocabulary, one cursor contract, POSIX-shaped ordering, a bounded sandbox default, and a search pipeline whose cost scales with the page and the query's selectivity rather than the scope.

## User Stories

### Story: one-paging-contract

As a builder embedding agents into a product, I want every collection-returning operation to take the same two paging arguments and return the same page shape, so that an agent (and a type checker) learns paging once and a cursor handed to the wrong operation is refused with an error that names what it was minted for.

Ladders to `NORTH-STAR.md` principle 3, "A filesystem interface, driven by code": code that composes operations learns one page shape.

### Story: work-bound-search

As a builder, I want `grep` and `search` over a namespace of 10^5–10^6 files to cost in proportion to the page and the query's selectivity, not the scope, so that agents can search an enterprise corpus without a per-query full scan.

Ladders to `NORTH-STAR.md` principle 4, "Portable and embeddable": one contract holds from local development to enterprise-scale backends.

### Story: posix-order-expectations

As a builder running code-mode agents, I want `ls`, `find`, and `grep` over the VFS to order their output the way the POSIX verbs do, so that an agent's shell habits (`| head`, `| sort`, narrowing the path) work without relearning.

Ladders to `NORTH-STAR.md` principle 3, "A filesystem interface, driven by code": agents keep their shell habits.

### Story: bounded-sandbox-output

As an operator, I want sandbox verbs to return a bounded number of items by default and to say when and why they truncated, so that a broad `ls` or `grep` does not flood an agent's context window and the agent knows to narrow or continue.

Ladders to `NORTH-STAR.md` principle 3, "A filesystem interface, driven by code": the sandbox shell verbs stay usable inside an agent's context.

### Story: metrics-mean-one-thing

As an operator, I want each metric the library emits to measure one defined quantity, whatever operation or search type produced it, so that a dashboard compares like with like and does not report a page's work wrongly.

Ladders to `NORTH-STAR.md` principle 4, "Portable and embeddable": an operator runs the library on enterprise backends and reads its metrics.

### Story: stream-when-you-mean-all

As a builder, I want an iterate-all form of every collection operation in the SDK, so that code that wants the whole result streams it without writing a cursor loop, the way `grep -r` streams until it is done.

Ladders to `NORTH-STAR.md` principle 3, "A filesystem interface, driven by code": code streams a whole result without a cursor loop.

## Scope

Capabilities are listed in build-dependency order; `design.md` and `tasks.md` use the same order.

**In scope:**

- **storage** — `MetadataStoreProtocol`: `list_versions` takes an opaque keyset position instead of `before`; a set-based candidate query for GLOB/FIND that applies the compiled visibility predicate, path order, keyset, and page bound in the store; a visible-occurrence expansion for a set of content hashes.
  `NativeTextSearchCapability` (storage side): REGEX candidates enumerable in `content_hash` keyset order in bounded batches; FULLTEXT candidates ranked in the store with a `(score, content_hash)` keyset and page bound.
- **access-control** — `InvisiblePruning` is unchanged in meaning; its equivalence scenarios extend to the store-side candidate and occurrence queries.
- **file-operations** — `ListDirectoryContents` and the `Page` shape: `items`, `next_cursor`, `truncated_by`; `limit` is a maximum; `next_cursor` is `None` exactly on the last page; no empty non-final pages.
  Cursor contract: live keyset, opaque, bound to the operation and its arguments, no expiry, `readdir` change semantics stated.
  `ListDirectoryChildren` gains a page bound and cursor so the sandbox `ls` path is bounded; it keeps returning child directory prefixes, interleaved with files in name order.
- **versioning** — `VersionHistoryQuery`: returns `Page`; the cursor replaces `before`.
- **search** — `SearchResultPaging` becomes a work bound: results cost in proportion to the page and the query's selectivity for stores exposing `NativeTextSearch`.
  This reverses the current clause "the maximum result count bounds the response, not the work".
  Result order contract per type: `ls` order for GLOB and FIND, `grep -r` order for REGEX, rank for FULLTEXT.
  REGEX order loosens from ascending path order (`RegexResultsPaged`) to `grep -r` order on purpose: path order forces finding every match before the first page, which is the whole-scope work this change removes.
  Ranked-search cursors carry the serving index profile and are refused after a profile change; `ColdIndexFailsLoud` unchanged in meaning, evaluated as one whole-scope aggregate per call.
  Contract floor: on a store without `NativeTextSearch`, GLOB and FIND are work-bound (metadata only) and REGEX remains the guarded brute-force path with its read budget; FULLTEXT remains unsupported.
  Brute-force REGEX stops once a page is full, so its read budget (10 content reads) applies per page: a page whose matches need more than 10 reads fails with `ReadBudgetExceededError` on such a store (today: the document family).
  `PluggableSearchProviders` and `SearchProviderProtocol`: a provider receives the visible files one bounded batch at a time, never the whole scope.
- **session** — `Session.list`, `list_children`, `search`, `versions` return `Page`; `iter_list`, `iter_children`, `iter_search`, `iter_versions` on `VFS` and `Session`.
  `iter_list` replaces `Session.list_all` (`SessionListAll` is removed).
- **execution** — `ResourceLimits.max_result_items` gains a bounded default; the injected `ls`/`grep`/`find`/`glob` verbs take `limit` and `cursor` and return the `Page` dict; the effective page is `min(limit, max_result_items)` with `truncated_by` naming the ceiling.
  Each continued call counts against `max_operations`, so a cursor loop stays bounded.
  The just-bash `ls`/`grep`/`find` builtins emit up to the ceiling and one stderr line naming the ceiling and how to narrow, keep their normal exit status, and take no paging flags.
  `ExecutionResult` gains `stderr` and `output_truncated`, so truncation reaches the caller through pipelines and zero exit statuses; a listing refusal that a builtin swallows still fails the run.
  The replaced builtins accept a stated option set (some as no-ops) and reject any other option with exit 2.
  `ls` shows dot-named files, and `ls` of a missing path fails as POSIX `ls` does.
  The just-bash `ls` and Monty `Path.iterdir` list child directories as well as files (`readdir` reads through `ListDirectoryChildren`).
- **observability** — the `vfs.search.candidates` metric is removed (see Resolved Questions).
- Migration note: no table or column changes; one PostgreSQL index migration adds byte-order (`COLLATE "C"`) path indexes so path order is byte order on every backend.
  `MINOR` bump (pre-1.0) for the public API change (`Page` return type, removal of the `versions` `before` argument, `iter_*`, removal of `Session.list_all`, sandbox verb page dict).
  Cursors minted before the upgrade are refused with `ValueError`.

**Out of scope:**

- Snapshot or offset cursors; random access by page number.
- `--limit` / `--cursor` flags on the POSIX builtins in the bash sandbox.
- `iter_*` inside the sandbox.
- Any change to what counts as a straggler or to fail-loud semantics.
- A CLI or MCP surface (TODO item); it inherits the `Page` contract when it exists.
- Document-family native search (audit A1, undecided).
- Semantic search.

## Approach

Mechanism is formalized in `design.md`.
In short: every collection query pages in the store with a byte-order keyset, a `limit + 1` look-ahead, and the compiled visibility predicate; native search walks candidates in content order (REGEX) or rank order (FULLTEXT) and expands them to visible occurrences; cursors are base64 JSON bound to the call that minted them.

## Resolved Questions

Resolved with the user on 2026-09-25.

- Sandbox ceiling default: 100, the same `DEFAULT_PAGE_SIZE` as the library page (revised with the user on 2026-09-27).
  It is a config value, cheap to tune after the first agent runs.
- `iter_*` take no total cap.
  An async generator stops when the consumer stops, as `grep -r | head` does.
- FULLTEXT re-ranks the term-match candidate set on each page, and the spec states that cost.
  Caching ranks per cursor would make the cursor server state and add expiry, which the no-expiry cursor contract excludes.
- `versions` has no history filter; the cursor is its only position (decided with the user on 2026-09-28, after a review; see `design.md` `VersionHistoryPaging`).
- A paged `ls` interleaves files and directories in name order, as POSIX `ls` does.
  A single path keyset cannot page a directories-first order without a second pass.

Resolved after an external design review (Codex `gpt-6-astra`, report `._scratch/astra-review-unified-paging.md`), 2026-09-25:

- Truncation reaches the caller outside the exit status: `ExecutionResult.stderr` and `output_truncated`; a swallowed listing refusal fails the run.
  A non-zero truncation status was rejected: the last command of a pipeline hides it, and `set -e` scripts would stop on an ordinary broad `grep`.
- Brute-force REGEX returns a found page with a `next_cursor` when its read budget ends the look-ahead; the following page may be empty and last.
  Failing the whole page was rejected: it discards results already found.
- The replaced builtins reject unsupported options with exit 2 and accept a stated set of no-op options; richer options are later, additive work.
- `ls` shows dot-named files by default (`-a`/`-A` accepted as no-ops, no `.`/`..` entries), and `ls` of a missing path exits 2 as POSIX `ls` does.

Ratified with the user on 2026-10-03, after implementation:

- The sandbox `grep` follows GNU `grep`: with no path operand it filters piped input, `-r`/`-R` search the current directory, and a file operand matches only that file's lines.
  It diverges from GNU in one case: a directory operand is searched recursively without `-r` (see `design.md` `GrepFileOperandAndPipedInput`).
- `list_reclaimable_versions` requires `limit` and returns one page shape (see `design.md` `ReclaimablePagesOnly`).
- `versions` of a path no file owns raises `NotFoundError`, including a cursor replayed after its file moved away (decided with the user on 2026-10-03; see `design.md` `VersionsOfMissingPathNotFound`).
- A search scope names a directory: scope `/src` searches `/src/` for every search type, and a scope that names a file the caller may read raises `ValueError` (decided with the user on 2026-10-04; see `design.md` `SearchScopeIsADirectory`).
- The `vfs.search.candidates` metric is removed: nothing reads it, and its unit differs by search type (decided with the user on 2026-10-05; see `design.md` `SearchCandidatesMetricDropped`).

Ratified with the user on 2026-10-06, after verification:

- A GLOB pattern matches the whole path relative to the scope, segment by segment, with `**` matching zero or more segments (see `design.md` `GlobWholePathMatch`).
- The sandbox `glob` is one of the builtins the `max_result_items` ceiling and its truncation notice govern (see `design.md` `BashListingBuiltins`).
- A search page may examine at most one internal batch past its look-ahead, whose size depends only on the page limit (see `design.md` `SearchPageBatchOvershoot`).
- A failed sandbox run keeps the `stderr` it wrote before the failure; a run its timeout cancels keeps only its truncation notices (see `design.md` `FailedRunKeepsItsOutput`).
- A run that a VFS error ended reports that error even when its timeout fires afterward, and the unsupported operations keep the run's `stderr` (decided with the user on 2026-10-07, after a code review; see `design.md` `FailedRunKeepsItsOutput`).
- Text that the sandbox shell discards before it reaches the run's standard error is not part of `stderr`; just-bash discards it for command substitutions and non-final pipeline stages (decided with the user on 2026-10-07; see `design.md` `FailedRunKeepsItsOutput`, known limitation).
- A missing or inaccessible file fails only the bash command that used it, and other VFS errors still end the run (decided with the user on 2026-10-07, after verification found that `stat` and `rg` stopped recovering from a missing file; see `design.md` `BashFileErrorsFailTheCommand`).
- Every bash builtin contains a missing, denied, or unsupported file operation to its own command; a denied input redirect ends the run as `permission_denied` with only the denial and notices in `stderr`, and a denial is never reported as a missing file (decided with the user on 2026-10-07, after verification found that a denied file crashed about 30 builtins; see `design.md` `BashFileErrorsFailTheCommand`).
- A denied append target (`>> file`) fails only its command, as other per-file errors do; only a denied input redirect ends the run (decided with the user on 2026-10-09, after verification found that the run-ending clause for `>>` did not match the code; see `design.md` `BashFileErrorsFailTheCommand`).
- `touch` creates missing files and leaves existing ones unchanged, and `cp` copies content (decided with the user on 2026-10-07, after a test audit found both ended every run; see `design.md` `SandboxTouchAndCopy`).
- A VFS error a sandbox script observes names neither the principal nor the namespace (decided with the user on 2026-10-07; see `design.md` `SandboxErrorsNameNoIdentity`).
- `vfs.execute` reports `UnsupportedOperationError` and `SearchTypeUnsupportedError` as `error_type="unsupported"`, and every VFS error class has a translation row (decided with the user on 2026-10-07; see `design.md` `UnsupportedErrorType`).
- The sandbox shell verbs follow POSIX where they were found to differ: the Monty `glob` verb takes a `path`, `--` ends the options, `grep`, `find`, and `ls` process every path operand in turn, and relative operands resolve against the shell's current directory (ratified with the user on 2026-10-09 under the standing rule to prefer POSIX behavior, then GNU; see `design.md` `GrepFileOperandAndPipedInput`).

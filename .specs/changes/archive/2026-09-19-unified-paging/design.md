# Design: Unified paging and work-bound search

## Context

`2026-09-19-scale-hardening` (archived) left these pieces in place:

- `list_dir` pages with a path keyset and applies the compiled visibility predicate (`src/vfs/access/predicate.py`) inside the store query.
- `count_search_stragglers` is one whole-scope aggregate query on every relational store and on MongoDB.
- The index-profile record holds the serving `params_hash` and the accepted set.
- `files.parent_path` exists and is indexed (`idx_files_ns_parent`).

What HEAD still does, and this change removes:

- `VFS.search` lists the whole scope through the legacy unpaged `list_dir` mode (an internal limit of 10,000,000 rows), prunes permissions in process, fetches the current version of every file in scope, runs the provider or the native capability over all of it, sorts, and slices.
- `NativeTextSearch.search_text` takes every visible hash; SQLite matches across the whole provider corpus and filters in process; PostgreSQL FULLTEXT sends every visible hash in one parameter.
- `list` returns a tuple, `search` a union, `versions` a bare list with `before`; no cursor is bound to its call.
- The sandbox has no default ceiling; bash `grep`/`find` drop the `truncated` flag; bash `ls` and Monty `iterdir` omit child directories (`SessionFsPort.list` → `list_all(recursive=False)` → `parent_path =` only).
- PostgreSQL orders `path` by the database collation; SQLite (`BINARY`) and MongoDB (simple collation) order by byte.

The project is pre-1.0 (`0.1.0`), so the public API change is a `MINOR` bump.

## Decisions

Decisions are in build-dependency order: storage, access-control, file-operations, versioning, search, session, execution, observability.

### Decision: ByteOrderPaths

**Chosen:** Every path order and path keyset comparison uses byte order.
PostgreSQL queries apply `COLLATE "C"` to `path` in `ORDER BY` and in keyset predicates.
Migration `0006` adds `idx_files_ns_path_c ON files (namespace_id, path COLLATE "C")` and `idx_files_ns_parent_path_c ON files (namespace_id, parent_path, path COLLATE "C")`, and `REQUIRED_SCHEMA_REVISION` moves to `0006`.
SQLite and MongoDB need no change: `BINARY` and the simple collation compare UTF-8 by byte, which equals code-point order.

**Rationale:** A cursor is a position in an order, so the order is part of the cursor contract.
Locale order differs between databases and between PostgreSQL installs, so the same files would page differently per backend.
Byte order is what `LC_ALL=C ls` prints, which is what agents see in most containers.
The existing `text_pattern_ops` index serves `LIKE` prefixes but not a `COLLATE "C"` `ORDER BY`, so an index is needed to keep keyset seeks cheap.
A `COLLATE "C"` btree also serves `LIKE 'prefix%'` as an index range, so `0006` drops the `text_pattern_ops` index (`idx_files_ns_path_pattern`) instead of keeping two indexes on the same columns.

**Alternatives considered:**

- Database collation: rejected; order would differ across backends and installs.
- Case-insensitive order (`ls` in `en_US`): rejected; no backend implements it the same way, and it needs a sort key per path.

### Decision: StoreCollectionQueries

**Chosen:** `MetadataStoreProtocol` collection methods all take `after` (an opaque key tuple, or `None`), `limit`, and optional `read_rules`, and return `(items, has_more)` from a `LIMIT limit + 1` query:

| Method                | Items                                                                                      | Key                    | Order                                |
| --------------------- | ------------------------------------------------------------------------------------------ | ---------------------- | ------------------------------------ |
| `list_dir`            | `FileMeta`                                                                                 | `path`                 | path                                 |
| `list_children`       | `FileMeta \| DirectoryEntry`                                                               | `(name, is_dir)`       | name, file before directory on a tie |
| `list_versions`       | `VersionMeta`                                                                              | `version_number`       | descending                           |
| `list_search_files`   | `(FileMeta, VersionMeta)` for live files whose current version is not a tombstone          | `path`                 | path                                 |
| `visible_occurrences` | `(FileMeta, VersionMeta)` whose current version has one of the given `content_hash` values | `(content_hash, path)` | content hash, then path              |

`list_search_files` and `visible_occurrences` also take `scope` and an optional `parent_path` (for non-recursive `grep`).
`count_search_stragglers` gains the same optional `parent_path`, so a non-recursive search checks the freshness of the direct files only; the store normalizes `/src/` to the stored parent key `/src`, as non-recursive `list_dir` already does.
The legacy unpaged `list_dir` mode, its 10,000,000 cap, and the unpaged `include_child_prefixes` mode are removed.
`list_children` keeps the current single-query shape (a CTE that ranks each child segment once) and adds the key predicate and `LIMIT`.
MongoDB implements every method, including `visible_occurrences`, which no shipped MongoDB path calls yet; the protocol is at the family floor.

**Rationale:** One return shape and one key convention per method lets the VFS build every `Page` the same way.
Joining the current version inside `list_search_files` replaces the whole-scope `get_current_versions` call.

**Alternatives considered:**

- Keep `get_current_versions` and call it per batch: rejected; two round trips per batch for no gain.
- Loose index scan (recursive CTE skip-scan) for `list_children`: deferred; see Risks.

### Decision: NativeCandidateQueries

**Chosen:** `NativeTextSearch.search_text` is replaced by two methods:

- `regex_candidates(namespace_id, scope, literal, *, read_rules, parent_path, start_at, batch) -> list[(content_hash, raw_text)]`: content the trigram representation admits for the mandatory literal (all content when there is none), in `content_hash` order, starting at `start_at` (inclusive, so the VFS can resume inside a content group).
- `fulltext_candidates(namespace_id, scope, query, mode, *, read_rules, parent_path, start_at, limit) -> list[(content_hash, score)]`: content that matches the terms, ranked in the store, in `(score DESC, content_hash)` order starting at `start_at` (inclusive, for the same reason: several paths can share one content, and a page can end between them).

The inclusive start is the seek method's index-friendly form: the result key is `(content_hash, path, line)`, the candidate query sees only its leading column, so it seeks with `>=` on that column and the VFS drops the results at or before the cursor key.
Within one call the VFS resumes a batch walk the same way, at the last content of the previous batch.
The parameter is named `start_at`, not `after`, because every other store collection query uses `after` as an exclusive position.

Both queries semi-join the text artifacts to the current, non-tombstone versions of visible files in scope, under accepted profiles, and prefer the serving profile's row for a content hash.
`accepted_params_hashes`, `index_text`, and `delete_text_artifacts` are unchanged.

**Rationale:** The semi-join makes the query's selectivity mean "in this scope, visible to this principal", so another namespace's content never costs a page anything.
Returning the text with the hash lets the VFS verify with RE2 without a second round trip.

**Alternatives considered:**

- Enumerate candidates across the provider corpus and filter by occurrence afterwards: rejected; a common literal in another namespace makes every page scan it.
- Push RE2 verification into the database: rejected; `RegexContentSearch` requires one engine for every backend.

### Decision: InvisiblePruningInStoreQueries

**Chosen:** Every store query in `StoreCollectionQueries` and `NativeCandidateQueries` applies the compiled visibility predicate over the permission path (`former_path` for trash rows).
No search path prunes an enumerated scope in process.

**Rationale:** `InvisiblePruning` defines the equivalence, and the existing property test (visible set equals per-path `check_permission`) extends to each new query.

### Decision: PageAndCursor

**Chosen:** `vfs.paging` holds `Page[T]` (frozen dataclass: `items: list[T]`, `next_cursor: str | None`, `truncated_by: str | None`) and a cursor codec.
A cursor is URL-safe base64 of JSON `{"v": 1, "op": ..., "bind": {...}, "key": [...]}`.
`bind` holds the namespace, the principal, and every argument other than `limit` and `cursor`, in plain form, so a refusal can name them; for FULLTEXT it also holds the serving `params_hash`.
`key` is the store key of the last item returned, or, for brute-force REGEX stopped by its read budget, the scan position (the last file read).
Decoding checks `v`, `op`, and `bind` against the call and raises `ValueError("cursor was minted for <op>(<args>)")` on any difference.
A cursor minted before this change (base64 of a bare path) fails decoding and raises `ValueError`.
There is no signature.

**Rationale:** `bind` in plain form makes the error actionable.
A tampered cursor moves the position inside the caller's own permission-filtered query and can change nothing else, so a signature would guard nothing.
The key is always a path the principal may read (an item it was shown, or a visible file the search read), so the cursor discloses no hidden path.

**Alternatives considered:**

- Hash of the binding: rejected; the error could not name the arguments.
- HMAC-signed cursor: rejected; it adds key management and protects no boundary.

### Decision: PageSizeConfig

**Chosen:** `VFSConfig.list_page_size` and `list_page_max` become `page_size` (default `DEFAULT_PAGE_SIZE`, 100) and `page_max` (default 10,000), applied to every collection operation.
`versions` uses the same default.

**Rationale:** One contract, one pair of settings.
The rename is a breaking config change, accepted pre-1.0 and listed in the README.

### Decision: SizeConstants

**Chosen:** One size, `vfs.paging.DEFAULT_PAGE_SIZE = 100`, serves every place that sets how many items or rows one step handles:

- the default `page_size` of every collection operation;
- the default sandbox ceiling `ResourceLimits.max_result_items`;
- the demo tools' output cut;
- the rows per internal store query when the VFS or a store walks a collection: GLOB and FIND batches (`max(limit + 1, DEFAULT_PAGE_SIZE)`), reindex batches, the GC per-file version walk, and the store GC version pages.

Five other sizes stay, each because its constraint is different:

| Constant                         | Value  | Constraint                                                                                                                    |
| -------------------------------- | ------ | ----------------------------------------------------------------------------------------------------------------------------- |
| `page_max`                       | 10,000 | Largest page a program may ask for explicitly                                                                                 |
| `_REGEX_CANDIDATE_BATCH`         | 64     | Each native REGEX candidate carries its whole indexed text; the batch bounds the texts held in memory                         |
| `SearchLimits.max_content_reads` | 10     | Blob reads per brute-force REGEX page, which bounds page latency; the brute-force file batch is the remaining budget plus one |
| `_ID_CHUNK` (SQL stores)         | 500    | One bind parameter per id in an `IN (...)` list; SQLite before 3.32 accepts 999 per statement                                 |
| `gc_batch_size` (config)         | 1000   | Versions GC reads per unit of work between progress saves; an operator setting, not a query size                              |

MongoDB takes the whole id list in one `$in`: it has no bind-parameter limit, and one page of ids (at most `page_max`) is far below its 16 MB query limit.

**Rationale:** A page is read by a model as well as by code.
At 100 items, a page of paths costs about 1,000 tokens and a page of grep hits about 3,500, so one tool call stays a small part of a model's context.
For code, the smaller page costs round trips, not work: each page is one index-served query.
Internal batches trade only round trips, so they share the same value instead of carrying unrelated numbers.

**Alternatives considered:**

- Separate sizes for code (1,000) and for agents (100): rejected by the user; one size is one rule to explain.
- A GLOB and FIND batch floor of 256: rejected; it saves round trips only on sparse matches, and a second number costs more to explain than the queries cost to run.

### Decision: SearchPageBatchOvershoot

**Chosen:** A search page MAY examine at most one internal batch past its look-ahead result.
The batch size depends only on the page limit, never on the size of the scope: GLOB and FIND read `max(limit + 1, DEFAULT_PAGE_SIZE)` files per batch, and native REGEX fetches `_REGEX_CANDIDATE_BATCH` stored texts per batch (`SizeConstants`).

**Rationale:** Decided with the user on 2026-10-06, after verification found the `SearchResultPaging` work bound ("up to the first result after the page") stricter than the batched reads `SizeConstants` chose.
The property `work-bound-search` needs is a page cost that does not grow with the scope, and a bounded overshoot keeps it.
Stating the bound without the numbers keeps the batch sizes tunable, and lets each backend pick its own.

**Alternatives considered:**

- Read one candidate at a time so a page stops exactly at its look-ahead: rejected; one store query per candidate.
- Write the sizes into the spec: rejected; they would become contract and stop being tunable.

### Decision: ChildEntries

**Chosen:** `list_children` items are `FileMeta | DirectoryEntry`, where `DirectoryEntry` is a frozen model with `path` (ending in `/`) and a `name` property.
The name key is the basename for a file and the child segment for a directory, so files and directories interleave by name.

**Rationale:** A tagged union keeps one sequence that a type checker can narrow; a bare `str` for directories would make `isinstance` the only discriminator.

### Decision: VersionHistoryPaging

**Chosen:** `versions(path, *, limit=None, cursor=None) -> Page[VersionMeta]`, newest first.
The store applies `version_number < key` from the cursor.
There is no history filter.

**Rationale:** The cursor does the paging.
The uses a filter would serve are covered without one:

- A known version: `read(path, version_number=N)`.
- The version k steps back: `versions(path, limit=k + 1).items[k]`.
  GC leaves gaps in version numbers, and delete and rollback add versions of their own, so position, not arithmetic, finds it.
- A repair or undo: the version it needs is recent, so the first page holds it.

**Alternatives considered:**

- Keep an exclusive `version_before` filter: rejected.
  The one case left is a history viewer that opens at an old version N and shows N's older neighbors in one indexed query; without a filter it pages down from the newest version.
  No caller needs this today.
- An inclusive `up_to`, a rename to `before`, or a range: rejected for the same reason.

**Revisit when** a history viewer or audit tool needs to open history at an old version.
Adding a seek then breaks no caller and can serve newer neighbors too, which a `version_before` filter cannot.
Histories are not bounded today: GC never reclaims tombstones, so a file deleted and recreated many times keeps a long history.
If long histories matter, a tombstone retention rule fixes the cause.

### Decision: ReclaimablePagesOnly

**Chosen:** `MetadataStore.list_reclaimable_versions(policy, namespace_id=None, *, after=None, limit)` requires `limit` and always returns one page, `(versions, next_cursor)`, with `next_cursor` `None` on the last page.
Neither store keeps a no-limit form that drains every page into one list.

**Rationale:** Ratified by the user (2026-10-03); the move came from the refactor audit of 2026-10-01.
Two return shapes, chosen by whether `limit` was passed, made every caller branch on its own argument.
The no-limit form held every reclaimable version of a namespace in memory, which the paging contract exists to prevent, and its only caller, GC, already pages with the cursor.

**Alternatives considered:**

- Keep the no-limit form as a convenience: rejected; it has no caller and two return shapes.

### Decision: VersionsOfMissingPathNotFound

**Chosen:** `versions` and `iter_versions` raise `NotFoundError` when no file owns the path.
A history cursor replayed after its file moved away raises the same error.

**Rationale:** Decided with the user (2026-10-03).
A file always has at least one version, and a delete keeps its history, so an empty history arises only when no file owns the path: the path never existed, or the file moved away.
Callers read an empty page as "this file has little history": the demo's `undo` told the agent "nothing to undo (only one version)" for a mistyped or moved path.
`versions` asks about one file, as `stat`, `read`, and `rollback` do, and each of those raises `NotFoundError` for a path no file owns.
The permission check runs first, so the error discloses nothing that `stat` does not.

**Alternatives considered:**

- Keep the empty page, as `git log -- <path>` prints nothing for an unknown path: rejected; history here follows file identity, not a path filter, and the empty page misleads callers.

### Decision: SearchScopeIsADirectory

**Chosen:** `vfs.search` adds the trailing slash to a scope that lacks one, for every search type, so scope `/src` searches `/src/` and never `/srcfoo/`.
Before that, when the scope lacked the slash, it looks up the file at exactly that path: a live file the principal may read raises `ValueError` naming the file and its directory, even when files also exist under that path as a directory.
A file the principal may not read is not refused, so the search answers as it would for a path that holds nothing.
A scope with a trailing slash is never refused.
Every argument check runs before the file check: a non-canonical scope, a bad `limit`, a search type this VFS cannot serve (including FULLTEXT without native search, or with too many terms), and a malformed or foreign cursor.
The file check runs on every page, including a page reached by cursor.
The sandbox `find` of a file tests that file's own metadata against the predicates, with the FIND provider's matching function: one `stat` and one version lookup, never a scan of the file's directory.

**Rationale:** Decided with the user (2026-10-04).
The baseline spec says a glob searches "within a scoped directory", while the code treated the scope as a text prefix: scope `/src` returned `/srcfoo/` files from FIND and REGEX, and GLOB without `**` matched nothing.
An agent that omits the slash expects the directory, as `ls` and `find` read it.
Refusing a readable file tells the caller the scope was a mistake; a hidden file must not differ from a missing one, so it is not refused.
The check is one indexed lookup, and only for a scope without the slash.

**Alternatives considered:**

- Keep the scope a text prefix and fix only the GLOB segment split: rejected; scope `/src` keeps returning `/srcfoo/` from every search type.
- Refuse every scope without a trailing slash: rejected; it makes the common mistake an error instead of the result the caller meant.
- Search the directory when files exist under a readable file's path: rejected; the caller named a file, and one rule is easier to predict.

### Decision: WorkBoundSearchPipeline

**Chosen:** `VFS.search(..., recursive=True, limit=None, cursor=None) -> Page[SearchResult]` runs, per call:

1. Decode the cursor against the binding.
2. For REGEX and FULLTEXT on a native store, run `count_search_stragglers` over the visible scope (direct files only when `recursive=False`); fail loud if non-zero.
   The Python classification loop that repeated this check is removed.
3. Collect up to `limit + 1` results by type (below), return the first `limit`, and set `next_cursor` from the key of the last returned item when the `limit + 1`th exists.

By type:

- **GLOB / FIND:** loop over `list_search_files` batches of `max(limit + 1, DEFAULT_PAGE_SIZE)` from the cursor path; hand each batch to `DefaultSearchProvider` as `search_metas`; keep results until `limit + 1`.
  Key: `path`.
- **REGEX, brute force:** loop over `list_search_files` in path order, in batches of the remaining read budget plus one, and hand the provider one file per call, so the loop can stop as soon as it holds `limit + 1` results.
  One read counter spans the call: each provider call gets a `ContentReader` scoped to its one enumerated version, drawing on the shared counter of `max_content_reads`.
  When the counter runs out with no result, `ReadBudgetExceededError` propagates.
  When it runs out during the look-ahead (at least one result held), the page returns with a `next_cursor` whose key is the scan position — the last file read, past all its lines — so the next page starts after the files already read and never repeats them.
  Key: `(path, line_number)`; a page may end inside a file, and the next page re-reads that file.
- **REGEX, native:** loop over `regex_candidates` batches of 64 from the cursor's content hash; verify each text with RE2 line by line; expand the matching hashes with `visible_occurrences`; emit `(path, line)` results ordered by `(content_hash, path, line_number)`, skipping those at or before the cursor key.
  Key: `(content_hash, path, line_number)`.
- **FULLTEXT:** loop over `fulltext_candidates` pages of `limit + 1`, starting at the cursor's `(score, content_hash)`; expand each with `visible_occurrences`; emit in `(score DESC, content_hash, path)` order, skipping occurrences at or before the cursor key.
  Key: `(score, content_hash, path)`.

`recursive=False` passes `parent_path=scope` to every store query.
`SearchLimits()` stays a per-call default (`max_content_reads=10`).

**Rationale:** Each loop stops at `limit + 1`, so the work is the page plus the candidates skipped to fill it.
The `limit + 1` look-ahead is what makes `next_cursor is None` exact and forbids empty non-final pages.
Keying REGEX by content hash is what allows a batch walk; it is why REGEX order is `grep -r` order and not path order.

**Alternatives considered:**

- Keep path order for REGEX: rejected with the user (2026-09-25); it forces finding every match before the first page.
- Allow empty non-final pages to skip the look-ahead: rejected; the page contract would stop meaning "more results exist".
  The single exception is brute-force REGEX when the read budget ends the look-ahead (user decision, 2026-09-25): failing the page would discard results already found.
- Fail brute-force REGEX when the look-ahead exhausts the budget: rejected with the user for the same reason.
- Cache FULLTEXT ranks per cursor: rejected with the user; it makes the cursor server state.

### Decision: FreshnessPerPage

**Chosen:** The straggler count runs on every page, not only the first.

**Rationale:** A page served over a stale index is a partial result, which `ColdIndexFailsLoud` forbids; a caller mid-paging must learn about a straggler on the next page.

### Decision: IterateAllGenerators

**Chosen:** `iter_list`, `iter_children`, `iter_search`, `iter_versions` are async generators on `VFS` that call the page form with the default page size and follow `next_cursor`; `Session` delegates after resolving paths.
`Session.list_all` is removed.
Its callers move: `SessionFsPort.list` → `list_children`; `demo/backend/agent.py` and `demo/backend/introspect.py` → `iter_list`.

### Decision: SandboxPageDict

**Chosen:** `ResourceLimits.max_result_items` defaults to `DEFAULT_PAGE_SIZE` (100).
`fs_ops` verbs compute `effective = min(limit or ceiling, ceiling)`, call the session operation with `limit=effective` and the caller's `cursor`, and return `{"items", "next_cursor", "truncated_by"}`, with `truncated_by="max_result_items"` only when `limit > ceiling` and more results follow the page (the ceiling cut the page below the caller's `limit`).
`ls` calls `session.list_children`; `ls(long=True)` looks up sizes for the files on the page with one `get_current_versions` call.
`grep(recursive=False)` passes `recursive=False` to `search`.
A cursor passed back to a verb goes to the session operation unchanged, so the binding check covers it.

**Rationale:** The verb is a thin view over `Page`; one call is one operation against `max_operations`.

### Decision: FsPortListRefusesOverCeiling

**Chosen:** `SessionFsPort.list(path)` calls `list_children` with `limit = max_result_items` and raises `ResourceLimitExceededError("directory has more than <n> entries (max_result_items); use ls() with a cursor")` when `next_cursor` is not `None`.
Without a ceiling it consumes `iter_children`.
It returns paths; directories end in `/`.
Monty `Path.iterdir` and just-bash `readdir` (used by glob expansion, `cd`, and builtins such as `du`) inherit this.
The pinned Monty (0.0.18) has no `os.listdir`; Monty 1.x routes `os.listdir` to the same `path_iterdir` callback, so the rule carries over when the `monty-v1-upgrade` change (TODO) lands.
When the FS-port refuses, it also records the refusal on the run's diagnostics (`ExecutionDiagnostics`).

**Rationale:** Approved by the user (2026-09-25).
A native listing returns a plain list and cannot carry a truncation flag, so the only non-silent choice is to refuse.

### Decision: BashListingBuiltins

**Chosen:** The just-bash provider registers `_LsCommand` alongside the existing `grep`/`find`/`glob` replacements.
All four share one option parser, `_parse_options(args, supported, no_ops, valued)`, which expands combined short flags (`-la`), consumes the values of valued options (`find -name PATTERN`), and returns an exit-2 `ExecResult` naming the first unsupported option and the supported list.
`_LsCommand` calls `fs_ops.ls` and prints one name per line (`-l`: `<d|-> <size> <name>`), dot-named files included.
When the first page is empty, it calls `stat` on the path: a visible file prints its path; a `NotFoundError` prints `ls: cannot access '<path>': No such file or directory` and exits 2.
`ls`, `grep`, `find`, and `glob` share one `max_result_items` ceiling per command across their path operands, and read each operand page by page, following its cursor, until it ends or the ceiling is filled.
Past the ceiling they write one `<verb>: output truncated after <n> results; narrow the pattern or path` line to stderr, set the run's `output_truncated`, and keep their normal exit status.
A truncation already found is recorded before an error or a timeout from a later operand ends the run, so the failed run still sets `output_truncated`.

**Rationale:** Approved by the user (2026-09-25).
The builtin `ls` cannot show implicit directories or report truncation; a replacement matches how `grep` and `find` already work.
Rejecting unknown options turns a silent wrong answer (`grep -i` running case-sensitive, `find -type d` returning files) into an error an agent can act on; each supported option added later is additive.

**Alternatives considered:**

- Keep the library `ls` over a truncating `readdir`: rejected; `readdir` has no channel for the notice.
- Implement `grep -i -l -c`, `find -type` now: deferred; `-i` needs case-insensitive trigram matching in both native backends, and `-c` would count only the page.
- Hide dot-named files unless `-a`: rejected; an agent that omits `-a` would miss `.env`-style files with no signal.

### Decision: GrepFileOperandAndPipedInput

**Chosen:** `fs_ops.grep` stats a path without a trailing `/`; when it names a visible file, it reads that file (after the `max_read_bytes` check `cat` uses) and matches its lines with the same RE2 line regex the search uses.
Its page holds the matches after the cursor's line number, and its cursor is `encode_cursor("grep", {namespace, principal, path, pattern}, [line])`, so a directory-search cursor and a file cursor refuse each other.
The just-bash `grep` follows GNU `grep`: with no path operand it filters `ctx.stdin` (empty when nothing was piped), capping the output at `max_result_items` with the usual notice, and `-r`/`-R` make it search the current directory instead; `grep`, `find`, and `ls` run once per path operand and resolve operands against the shell's `cwd`; `glob` passes the shell's `cwd` as the new `path` argument.

**Rationale:** just-bash gives a command no signal for whether a pipe exists, so "filter the input when there is any, else search the directory" answered an empty pipe with the whole directory; GNU's rule has no such case (POSIX is silent on `-r`).
A search scope is a directory, so it cannot select exactly one file (`SearchScopeIsADirectory`); one file is small enough to read directly.
The shell's `cwd` changes with `cd` while the session's does not, so every builtin resolves against the shell's.
Ratified by the user (2026-10-03) after implementation, including the divergence from GNU `grep`: a directory operand is searched recursively without `-r`.

**Alternatives considered:**

- Filter a prefix search down to the one path: rejected; sibling paths use page slots, which yields empty non-final pages.
- Call `session.cd` whenever the shell's `cwd` changes: rejected; it charges an operation and a permission check before every builtin.

### Decision: GlobWholePathMatch

**Chosen:** `DefaultSearchProvider` matches a GLOB pattern against the path relative to the scope segment by segment: `fnmatch.fnmatchcase` per segment, and `**` matches zero or more segments.

**Rationale:** Ratified with the user on 2026-10-06, after the code was found to reject a pattern that names a directory.
A GLOB pattern addresses a path the way a shell glob does, so each segment of the pattern matches one segment of the path.

**Alternatives considered:**

- `PurePosixPath.match`: rejected; it anchors at the right, so the provider rejected every nested path for a pattern without `**`, which also rejected `tests/*.py`.
- `PurePosixPath.full_match`: rejected; it does whole-path matching but needs Python 3.13, and the project supports 3.11.

### Decision: ExecutionDiagnostics

**Chosen:** `vfs.execute` creates one `RunDiagnostics` per run (`output_truncated: bool`, `listing_refused: bool`) and hands it to `fs_operations_for` and the FS-port with the shared `OperationCounter`.
The just-bash builtins set `output_truncated`; the FS-port sets `listing_refused` when it raises `ResourceLimitExceededError` for a listing.
After the provider returns, `vfs.execute` builds the final `ExecutionResult`: `stderr` from the provider, `output_truncated` from the diagnostics, and, when `listing_refused` is set on a just-bash run, `success=False, error_type="budget_exceeded"` whatever the exit status.
The just-bash provider returns `stderr` on success as well as on failure.
The demo's `run_bash` and `run_python` tools render `stderr` and a truncation line to the model.
The demo's `run_code` runs its own Monty interpreter outside `vfs.execute` and produces no `ExecutionResult`; the file tools it calls (`list_dir`, `search_content`, `find_files`) add a line when they cut their output.
The demo also cuts every tool result to 30,000 characters, keeping the head and the tail, and puts a failed run's error line first so the cut never hides it; it cuts each line of file text or search hit to 2,000 characters around the match.
The library returns whole lines and whole files; the cut belongs at the model boundary, where Claude Code and Codex also put it, so `SearchResult` and the sandbox `grep` keep GNU output.

**Rationale:** Approved by the user (Q1, 2026-09-25).
Exit statuses cannot carry truncation through a pipeline; a side channel on the result can.
Monty runs keep an ordinary Python contract: code that catches the listing error handled it on purpose, so only just-bash runs escalate a swallowed refusal.

**Alternatives considered:**

- A non-zero truncation exit status: rejected; the last command of a pipeline hides it, and `set -e` scripts would stop on an ordinary broad `grep`.
- Put the notice on stdout: rejected; it corrupts counts and data.

### Decision: FailedRunKeepsItsOutput

**Chosen:** A VFS error that ends a just-bash run is recorded on the run's `RunDiagnostics` and raised as just-bash's `ExitError`.
`ExitError` carries the shell's stdout and stderr out of `Bash.exec`; the provider then re-raises the recorded error, and `vfs.execute` reports it with its usual `error_type` and the `stderr` the run wrote.
`ExitError` ends only a pipeline stage, a subshell, or a command substitution, so once a failure is recorded every later VFS call in the run refuses at once, and no VFS work runs after a failure.
A run that its timeout cancels returns the truncation notices it recorded, because the cancellation discards the shell's collected output.
A recorded failure stops the run's VFS work but not its other commands (`echo`, `sleep`), which run until the script ends; when the timeout fires after a recorded failure, `vfs.execute` reports the recorded failure.
The unsupported operations (`chmod`, `symlink`, `readlink`, `utimes`) go through the same path, so their runs keep their `stderr` too.

**Known limitation (upstream, just-bash 0.2.1):** just-bash discards the standard error of a command substitution (`interpreter/expansion.py`, which returns only the substitution's stdout) and of every pipeline stage but the last (`interpreter/interpreter.py` `execute_pipeline`, unless the stage uses `|&`), whether or not the run fails.
That text never reaches the provider, so `stderr` omits it; `_with_lost_notices` restores the truncation notices lost this way.
No upstream issue reports it as of 2026-10-07 (repository `dbreunig/just-bash-py`; 0.2.1 is the latest release).

**Rationale:** Decided with the user on 2026-10-06, after verification found that a failed run returned an empty `stderr`.
The just-bash shell keeps output only for its own control-flow exceptions; a foreign exception that escapes a command drops what the shell had collected.
Recording the error keeps the structured `error_type` that callers branch on.
`ExitError` is imported from `just_bash.interpreter.errors`, an internal module of the pinned just-bash release; an upgrade that moves it breaks the import, not the behavior.

**Alternatives considered:**

- Return only the recorded truncation notices for every failed run: rejected; it drops the rest of the run's diagnostics, which the `stderr` clause requires.
- Raise POSIX `FileNotFoundError`/`PermissionError` so builtins report per-file errors and continue: chosen for per-file errors in `BashFileErrorsFailTheCommand`; the public error hierarchy stays deferred to `2026-07-18-posix-filesystem-semantics`.

### Decision: BashFileErrorsFailTheCommand

**Chosen:** Per-file errors are contained at the command boundary.
The just-bash filesystem adapter raises `FileNotFoundError("No such file or directory")` for a VFS `NotFoundError`, a private `PermissionError` subclass for a VFS `PermissionDeniedError`, and a private `OSError` (`Operation not supported`) for an operation with no VFS equivalent (`chmod`, `symlink`, `link`, `readlink`, `utimes`).
The provider wraps every registered builtin; a denial or an unsupported operation that the builtin does not catch becomes `<command>: <path>: <reason>` on stderr and exit 1, and the script continues.
A builtin that catches the error itself writes its own message (`cat: <path>: Permission denied`, GNU's `chmod: changing permissions of '<path>': Operation not supported`).
The just-bash interpreter reads an input redirection outside any command, so a denial there escapes the shell with its output lost; the provider reports it as `PermissionDeniedError`, with `stderr` holding `bash: <path>: Permission denied` and the truncation notices.
A denied append target (`>> file`) does not end the run: just-bash's output-redirection handling catches the error, writes `bash: <path>: Permission denied`, and fails only that command (corrected with the user on 2026-10-09, after verification found that the spec's run-ending clause for `>>` did not match the code).
Every other VFS error (budget, size limit, search index) still ends the run through `FailedRunKeepsItsOutput`.
The provider's own `mv` and `touch` write fixed messages, because the VFS messages name the namespace.

A denial is deliberately not a `FileNotFoundError`.
The just-bash interpreter and builtins read that error as an absent file, and some of them then write: the `>>` redirect reads the file, treats `FileNotFoundError` as empty content, and writes the empty content plus the new text (`interpreter.py`), and `tee -a` and `touch` do the same.
For a principal that may write a path but not read it, a denial reported as "missing" would replace the file; a test that makes the denial a `FileNotFoundError` fails on `>>` and `tee -a`.

**Known limitations (upstream, just-bash 0.2.1):**

- A builtin that stops at a denied operand loses the output of its later operands (`wc a /secret/x b` prints only the denial), where bash goes on; upstream PR #11 has the same per-command granularity.
  Builtins that catch the error themselves (`cat`) go on, as bash does.
- `rg` skips a missing operand without a message and exits 1, where ripgrep prints `No such file or directory`.
- `cp` words a failed write as `cp: cannot copy '<src>': <reason>`, naming the source, where GNU `cp` prints `cannot create regular file '<dest>'`; just-bash's `cp` catches every `OSError` from the copy and writes that text itself.
- `echo data > /secret/x.txt` is refused, and so is the same append with `>>`, but just-bash runs `echo` before it opens the target, so `data` reaches stdout; bash opens the target first and never runs the command.
  Only the script's own text appears.
- A compound command's input redirection (`while read l; do ...; done < file`) reads empty input, silently, when the file is missing or denied, because just-bash catches every exception there.

**Rationale:** Decided with the user on 2026-10-07, in two steps: verification found that `FailedRunKeepsItsOutput` ended the run on errors that `stat` and `rg` used to catch; a second verification found that a denied file ended the run as `internal_error` in about 30 builtins (`head`, `tail`, `wc`, `sort`, ...) and in `cat <`, because those catch only `FileNotFoundError`.
A per-file error is the script's to handle, as it is in bash; a run-level error is the caller's.
Containment at the command boundary covers every builtin, including builtins a just-bash upgrade adds, and matches the message format of upstream PR #11, so the wrapper can be removed when that lands.
The tests run every registered builtin on a missing file and on a denied file, and fail when an upgrade adds a builtin without a case.

**Alternatives considered:**

- Report a denial as `FileNotFoundError`, alone or through a class that subclasses both Python errors: rejected; every builtin would contain it, but the `>>`, `tee -a`, and `touch` sites would replace a write-only file, and the agent could not tell a missing file from one it may not read.
- Add `PermissionError` and `FileNotFoundError` rows to the `vfs.execute` translation table: rejected; a denied file would end the run in some builtins and not others, and the run's output would be lost.
- Make the denial also an `ExitError`, so a denied redirect keeps its output: rejected; `[ -f denied ]` handles the error inside the interpreter, outside any wrapper, so a recorded failure would end runs that handled it.
- Patch or vendor just-bash: rejected; a fork to maintain for a gap the wrapper closes.
- Subclass the public `NotFoundError` and `PermissionDeniedError` from the Python errors: deferred to `2026-07-18-posix-filesystem-semantics`; it changes the public error hierarchy for library callers.
- Revert `FailedRunKeepsItsOutput`: rejected; a failed run would lose its `stderr` again.

### Decision: SandboxTouchAndCopy

**Chosen:** The provider replaces `touch`: it creates each missing file empty, leaves an existing file unchanged, accepts `-c`, `-a`, and `-m`, and refuses `-d`, `-t`, and `-r`.
The adapter implements `cp` as a content copy (read, then write a new file; `-r` walks the directory) and `lstat` as `stat`.

**Rationale:** Decided with the user on 2026-10-07, after a test audit found that `touch` and `cp` ended every run as `internal_error`: just-bash's `touch` calls `utimes`, which the VFS cannot honor, and the adapter had no `cp`, `link`, or `lstat`.
The VFS derives a file's modification time from its versions, so there is no time to set; leaving an existing file unchanged avoids a new identical version on every `touch`.
POSIX `cp` copies content; the copy charges the read and the write against the run's budget like any other access.

**Alternatives considered:**

- Support `utimes` with a stored modification time: rejected; a new metadata field and migration, and a time that could contradict the version history.
- Report `touch` as unsupported: rejected; just-bash's `touch` creates the file before calling `utimes`, so `touch new` would create the file and then exit 1.
- Write an identical version so `touch` updates the time: rejected; it adds a version per `touch`.

### Decision: SandboxErrorsNameNoIdentity

**Chosen:** A VFS error that crosses into a sandbox script carries a fixed message (`Permission denied`, `No such file or directory`, `Destination already exists`, `Conflict; re-read and retry`) instead of its own, which names the namespace and, for a denial, the principal.
One table in `vfs.execution.sandbox_errors` holds these messages; the bash `mv` override and the Monty provider both use it.
The Monty provider raises this view into the sandbox and keeps the original error for `vfs.execute`; it recognizes the script's terminating error by the view's message.

**Rationale:** Decided with the user on 2026-10-07, after the decision review found that a Monty script catching a denied read saw `Principal '<id>' lacks 'read' on <namespace>:<path>`, and the test audit's identity check found that the bash `mv` override printed the namespace the same way.
The script already knows the path it used; the identities are host-side detail.

**Alternatives considered:**

- Remove the identities from the VFS error messages themselves: rejected; library callers and operator logs use them.

### Decision: UnsupportedErrorType

**Chosen:** `vfs.execute` translates `UnsupportedOperationError` and `SearchTypeUnsupportedError` to `error_type="unsupported"`, and the spec lists the `DestinationExistsError` row that `vfs.execute` already applied.
A test fails when a VFS error class has no row.

**Rationale:** Decided with the user on 2026-10-07.
A class without a row reported `"internal_error"`, which tells the caller that ai-vfs failed and writes a stack trace to the operator log, for a script's own mistake (a Monty `os.symlink`, a search type the backend does not offer).

**Alternatives considered:**

- Map them to an existing label (`"not_found"`, `"permission_denied"`): rejected; a caller would retry or ask for a grant that cannot help.
- Defer to `2026-07-18-posix-filesystem-semantics` with the error hierarchy: rejected; the label is independent of how the classes inherit.

### Decision: SearchCandidatesMetricDropped

**Chosen:** The `vfs.search.candidates` metric is removed; search records no work metric.
The work bound is enforced by tests that count store rows and blob reads directly.

**Rationale:** Decided with the user (2026-10-05).
Nothing outside the test suite reads the metric: the library uses only the OTel API, no `MeterProvider` is configured in the repo, and the demo exports traces only.
Its unit differs by search type: files examined for GLOB, FIND, and brute-force REGEX; contents verified for native REGEX; contents fetched for FULLTEXT.
It also omits the occurrence expansion, so 1,000 files that share one content record 1.
A metric whose meaning changes with the search type cannot be compared across searches.

**Alternatives considered:**

- Keep the metric and state its per-type units in the spec: rejected; a reader still cannot compare two searches, and the omitted occurrence rows understate the work.
- Replace it now with work counters that have fixed units: deferred to a later observability change.

## Architecture

```text
Session ── resolves cwd ──► VFS.list / list_children / versions / search ──► Page[T]
   │                            │  cursor codec (vfs.paging): bind check, key
   └─ iter_* ──► page loop      ▼
                           MetadataStore (every family)
                             list_dir · list_children · list_versions
                             list_search_files · visible_occurrences
                             count_search_stragglers
                             (visibility predicate + byte-order keyset + LIMIT k+1)
                                │
                                └─ NativeTextSearch (SQLite, PostgreSQL)
                                     regex_candidates (content_hash order, batches)
                                     fulltext_candidates (rank order, page bound)

vfs.execute ── RunDiagnostics (output_truncated, listing_refused) ──► ExecutionResult(stderr, output_truncated)
  fs_ops.ls/grep/find/glob ── min(limit, max_result_items) ──► Session ──► page dict
  SessionFsPort.list ── list_children(limit=ceiling) ── over ceiling ──► ResourceLimitExceededError + listing_refused
     ├─ Monty Path.iterdir
     └─ just-bash readdir (glob expansion, cd, du)
  just-bash ls/grep/find ── option parser ── one fs_ops call ──► stdout + notice on stderr + output_truncated
```

Native REGEX page:

```text
decode cursor ─► stragglers? ─yes─► ReindexRequiredError
                     │ no
                     ▼
   regex_candidates(after=key.hash, batch=64) ─► RE2 per line ─► matched hashes
                     ▲                                               │
                     └──── fewer than limit+1 results ◄── visible_occurrences(hashes)
                                                                     │ limit+1 reached
                                                                     ▼
                                          Page(items[:limit], next_cursor=key(items[limit-1]))
```

## Migration Plan

- **Release:** every breaking change in this change lands in one `MINOR` release (pre-1.0) with no deprecation window.
  The old shapes are removed, not deprecated: the `(entries, next_cursor)` tuple from `list`, the bare result list from `search` and `versions`, `Session.list_all`, and the `list_page_size`/`list_page_max` settings.
  Pre-1.0 Semantic Versioning allows a breaking `MINOR` release, and a compatibility shim would keep two contracts alive.
  The changelog lists each removal; the README documents the current API.
- **Database:** operators run `ai-vfs-migrate` to apply `0006` before they start the new release; the PostgreSQL store refuses to start until the schema is at `0006`.
  `0006` changes indexes only, not data.
  Its plain `CREATE INDEX` blocks writes to `files` while it builds.
  SQLite and MongoDB need no migration.
- **Cursors:** a cursor minted before the upgrade raises `ValueError` after it; a client restarts that listing without a cursor.

## Risks

- **Byte-order path queries on PostgreSQL:** `COLLATE "C"` comparisons cannot use a default-collation index.
  Mitigation: migration `0006` adds the `*_c` indexes.
  Measured 2026-09-25 on 10^5 files in 100 directories, page 50: the recursive page and its keyset seek use an index scan on `idx_files_ns_path_c`, with the `LIKE` prefix turned into an index range; the non-recursive keyset seek uses `idx_files_ns_parent_path_c`.
  Each page reads 51 rows and runs in under 0.2 ms. With `idx_files_ns_path_pattern` present, every other path-prefix query (`rename_prefix`, the child listing, `list_files_for_reindex`, `count_search_stragglers`) also chose `idx_files_ns_path_c`, and dropping the pattern index changed no plan.
- **Whole-scope freshness count on every page:** `count_search_stragglers` is one aggregate, but its database cost grows with the scope.
  Mitigation: it is one indexed query, not a transfer of rows; a per-namespace freshness watermark is a possible later change.
- **`list_children` scans the subtree in the database:** each page ranks every row under the prefix.
  Mitigation: acceptable for directory-shaped trees; a skip-scan (recursive CTE) is the upgrade path and needs no contract change.
- **PostgreSQL plans for the candidate semi-join:** the planner estimates the visible scope from the permission predicate, a `CASE` expression it gives a default selectivity, so it expects about 1% of the scope's rows and may drive the semi-join from the scope.
  Mitigation: the visible-content subquery and `visible_occurrences` join a version to its file through `files.id = versions.file_id` as well as the current-version pointer, so a plan can start from the candidates and reach each file by primary key.
  Measured 2026-09-25 on 10^5 visible files (plus 10^5 in another namespace), per batch: a literal held by 1 file in 1,000 takes 1.5 ms for `regex_candidates` (trigram GIN, then a nested-loop semi-join) and 3.9 ms for `fulltext_candidates` (tsvector GIN); `visible_occurrences` for 64 hashes takes 0.5 ms (version hash index, then file primary key).
  Before the join change the same queries scanned the whole scope: 146 ms, 358 ms, and 13 ms. A literal that every file holds costs about 340 ms for REGEX and 590 ms for FULLTEXT, proportional to the matches in scope; `SearchResultPaging` allows this, since work follows the query's selectivity and FULLTEXT ranks every match on each page.
- **Look-ahead cost on sparse matches:** proving that a page is the last can examine the rest of the scope, and the next page repeats the scan up to the result the look-ahead found.
  Mitigation: the work-bound contract states this cost; the repeat is at most the previous look-ahead.
- **FULLTEXT rank drift under writes:** BM25 corpus statistics change as content is written, so an item's rank position can move between pages and it can repeat or be skipped.
  Mitigation: `CollectionPaging` allows this for an item whose position changes; the same drift exists across the SQLite corpus of all namespaces (pre-existing).
- **Batch text memory:** a native REGEX batch holds up to 64 texts in memory.
  Mitigation: indexed text is bounded by the indexer's size limit; the batch size is a constant that can be lowered.
- **Breaking callers:** the demo, `fs_ops`, `fs_port`, and about 200 test call sites use the old shapes.
  Mitigation: tasks migrate each caller; the README lists the changes.
- **Deep trees on bash glob expansion:** `*` over a directory with more than 100 children now fails.
  Mitigation: the error names `max_result_items` and the `ls()` verb; the ceiling is configurable per run.
- **Truncation visibility depends on the agent harness:** `output_truncated` and `stderr` reach the model only if the tool wrapper renders them.
  Mitigation: a task updates the demo tools; the README states the obligation for other integrations.
- **Unsupported-option errors on common commands:** agents that habitually pass `grep -i` or `find -type f` will see exit 2 until those options are added.
  Mitigation: the error names the supported set, so one retry succeeds; adding an option later is additive.

## Spec Notes

- `ListDirectoryContents` loses its page-bound, exactly-once, and truncation sentences because `CollectionPaging` now states them for every operation.
- `PluggableSearchProviders` drops "whole-scope brute-force scope management" from its deferred note: this change bounds brute force per page.
- `SessionListAll` is removed (user decision B, 2026-09-25).
- `CollectionPaging` carries one named exception (brute-force REGEX budget stop); `SearchResultPaging` defines it.
- `NativeTextSearchCapability` is modified to name the candidate queries in place of `search_text`; occurrence expansion moves to the VFS over `visible_occurrences`.
- `MontyNativeFilesystemMount` promises `Path.iterdir` only, matching the pinned interpreter.
- An external review (Codex `gpt-6-astra`, `._scratch/astra-review-unified-paging.md`, 2026-09-25) found the shared-content FULLTEXT skip, the non-recursive freshness gap, the brute-force look-ahead conflict, the lost stderr, the swallowed `du` refusal, the missing `os.listdir`, and the silently ignored options; each is resolved above.

## Baseline Errors

Each entry is baseline text that was wrong before this change began: the code already behaved as the delta says.
The delta carries the corrected text; sync lists these fixes apart from the change's own edits (recorded with the user on 2026-10-09).

- execution `ShellOperationsLayer`, the injected `write` verb: the baseline says it returns `{"version_number": int, "size": int}`.
  The verb also returns `"error": None`, and refuses a payload over `max_write_bytes` with `{"version_number": None, "size": 0, "error": {"code": "oversized_write", ...}}`, as the baseline's own `ExecutionProtocol` promises ("a structured error for the injected verbs").
- execution `ShellOperationsLayer`, the verb signatures: the baseline shows `grep(pattern, path, recursive=True)`, `ls(path)`, and `glob(pattern)` with positional options.
  The options after `path` were already keyword-only for `ls` and `grep`, and `find` takes keyword predicates only; the `limit` and `cursor` options this change adds follow the same rule (`SandboxPageDict`).
- file-operations `ListDirectoryChildren`: the baseline says a page costs "one metadata query".
  `list_children` has always read the principal's permission rules in a second query, whose cost does not depend on the subtree, and the baseline's own scenario says "exactly one metadata listing query".
  The delta says "one metadata listing query"; the story's property, that a listing never scans the subtree, is unchanged.
- versioning `TierBasedRetention`: the baseline gives `iter_versions_for_gc(namespace_id, file_path)` returning a file's versions.
  The store protocol has always been `iter_versions_for_gc(namespace_id, file_id, *, after=None)`, and it yields only versions that are not tombstones.
- execution `VfsExecuteErrorTranslation`: the table has no `DestinationExistsError` row, though `vfs.execute` has always reported it as `"destination_exists"`; `UnsupportedErrorType` records the correction.

# ai-vfs

A virtual filesystem library for AI agents.
Provides filesystem semantics (read, write, list, search, execute) over pluggable storage backends, with per-file versioning, path-based access control, and sandboxed code execution.

## Overview

ai-vfs separates concerns into two storage layers:

- **Blob store** (S3-compatible) — immutable, content-addressed file storage (BLAKE3 hashes)
- **Metadata store** (pluggable SQL/NoSQL) — paths, versions, permissions, audit log, search artifact manifests

Agents interact through a VFS layer that orchestrates these stores behind a simple API: `read`, `write`, `move`, `list`, `stat`, `search`, `versions`, and `rollback`.
The VFS enforces permissions, manages versioning, and emits OpenTelemetry traces.

### Key features

- **Per-file versioning** with undo/rollback and Time Machine-style retention
- **Content-addressed deduplication** — identical files share one blob
- **Path-based access control** with invisible pruning (default-deny)
- **Pluggable search** — built-in GLOB, FIND, REGEX, and FULLTEXT, with native full-text and trigram indexes on SQLite and PostgreSQL
- **Sandboxed execution** — [Monty](https://github.com/pydantic/monty) and [just-bash](https://github.com/vercel-labs/just-bash) providers, with VFS operations injected as callbacks
- **Coordinated concurrency** — version CAS, ordered row locks for relational moves, and durable GC leases and fences
- **Self-hostable** — sensible local defaults (SQLite + local filesystem), scales to S3 + Postgres

### Storage adapters

| Layer     | Adapters                                                              |
| --------- | --------------------------------------------------------------------- |
| Metadata  | SQLite, PostgreSQL, MongoDB                                           |
| Blobs     | Local filesystem, S3-compatible                                       |
| Search    | GLOB, FIND, REGEX, FULLTEXT (native indexes on SQLite and PostgreSQL) |
| Execution | Monty, just-bash                                                      |

The PostgreSQL adapter does not create or change its schema.
Alembic migrations own it, and the store refuses to start until the database is at the revision the installed package requires.
The migrations ship with the package.
Run `ai-vfs-migrate` before first use and after every upgrade, before starting the application.
It migrates the database named by `AIFS_METADATA_STORE_URI`, the same setting the store reads, and fails if that variable is unset:

```bash
export AIFS_METADATA_STORE_URI=postgresql://user:password@host:5432/aifs
ai-vfs-migrate
```

The command takes no URL argument, so the password stays out of the process list and shell history.
A database that has ai-vfs tables but no Alembic version record is refused unchanged; the error lists the manual steps to verify and stamp it.
The MongoDB backend has no schema migrations.

On PostgreSQL, migration `0006` builds byte-order path indexes on the `files` table with a plain `CREATE INDEX`, which blocks writes to `files` until the build finishes.
On a large database, run it in a maintenance window.

## File operations at scale

`move(src=..., dst=..., replace=False)` keeps the file identity and version history.
It creates no version.
By default, a live destination raises `DestinationExistsError`.
With `replace=True`, the destination owner moves to `/.trash/<file_id>/<basename>` and retains its history.
Applications cannot write, copy, roll back, or choose a move destination under `/.trash/`, grant permissions on it, or run code with a working directory in it; they can read a trash entry or move it out to restore it.
A trash entry keeps the access of the path it was deleted from, so access to it changes when the rules on that path change.

### Paging

Every collection operation returns one `Page` (`from vfs.paging import Page`): `list`, `list_children`, `search`, and `versions`.
A `Page` has `items`, `next_cursor`, and `truncated_by`; `next_cursor` is `None` exactly on the last page.
Pass `next_cursor` back as `cursor` to fetch the next page.
A call without `limit` gets a page of `page_size` items, not the whole scope, so a partial result is never mistaken for a complete one.
A `limit` outside 1 to `page_max` raises `ValueError`.
Both settings are in the table below.
The work of a `list`, `versions`, GLOB, or FIND page follows the page size, not the size of the scope; the work of a REGEX or FULLTEXT page also follows how many files match the query.

Cursors are opaque.
Each cursor is bound to the principal, the operation, and the arguments of the call that minted it.
A cursor passed to a different call, or whose cursor version is not the current one, raises `ValueError`; start again without a cursor.

`list(directory)` returns the files directly under the directory; pass `recursive=True` for the whole subtree.
`list_children` returns the direct files and the child directories (paths ending in `/`).
`versions(path)` returns history newest first; to read a known version, pass `version_number=N` to `read`.
`list` and `list_children` order paths by byte order (what `LC_ALL=C ls` prints) on every backend.

To consume every page, use `iter_list`, `iter_children`, `iter_search`, or `iter_versions` on `VFS` or `Session`.
Each fetches one page at a time as you consume it.

### Sandbox listings

Inside `execute`, listing and search results are capped at `ResourceLimits.max_result_items` (default 100) per call.

- The Monty functions `ls`, `grep`, `find`, and `glob` return a page dict (`items`, `next_cursor`, `truncated_by`) and accept `cursor=`.
  A `next_cursor` marks more pages.
  `truncated_by` is `"max_result_items"` when the call asked for a `limit` above the cap, the cap lowered it, and more results follow.
- A Monty directory listing through `os` or `pathlib` over the cap raises `ResourceLimitExceededError` instead of returning a partial list.
- The just-bash `ls`, `grep`, `find`, and `glob` builtins print at most the cap, then write a truncation notice to stderr.
  Shell path expansion (`*`) over a directory with more entries than the cap fails the run with `error_type="budget_exceeded"`.
  The builtins reject options outside this table with exit status 2:

| Builtin | Supported       | Accepted as no-ops |
| ------- | --------------- | ------------------ |
| `ls`    | `-l`            | `-1`, `-a`, `-A`   |
| `grep`  | `-r`, `-R`      | `-n`, `-H`, `-E`   |
| `find`  | `-name PATTERN` | none               |
| `glob`  | none            | none               |

`ExecutionResult.stderr` holds the run's standard error on success as well as on failure.
`ExecutionResult.output_truncated` is `True` when a just-bash builtin in the run printed fewer results than exist because of the cap.
A truncated builtin can still exit 0, and a pipeline hides its stderr, so in a just-bash run these two fields are the only signal of missing results.
A tool that passes execution results to a model must show both to the model.

The library does not cut output text: a file read returns the whole file, and `SearchResult.match_context` holds the whole matched line, however long.
A tool that passes results to a model should cut them first.
The demo keeps the head and the tail of any tool result over 30,000 characters, and cuts each line of file text or each search hit to 2,000 characters around the match.

Garbage collection uses a durable lease, bounded batches, restart cursors, and a grace period for newly published blobs.
These settings use the `AIFS_` environment-variable prefix:

| Setting                          | Default | Purpose                                          |
| -------------------------------- | ------: | ------------------------------------------------ |
| `metadata_pool_size`             |    `10` | Base PostgreSQL pool size and overflow limit     |
| `page_size`                      |   `100` | Page size when a collection call omits `limit`   |
| `page_max`                       | `10000` | Maximum accepted `limit` for any collection call |
| `gc_batch_size`                  |  `1000` | Candidate and deletion batch size                |
| `gc_blob_grace_seconds`          | `86400` | Minimum blob age before orphan reclamation       |
| `gc_claim_ttl_seconds`           |   `300` | Reclamation fence and sweep-lease lifetime       |
| `gc_blob_delete_timeout_seconds` |    `10` | Timeout for one blob-store deletion              |

When a native text index changes its extraction or tokenization parameters, migrate it in this order:

1. Call `index_profile_migrate(provider_key, new_params_hash=...)` to serve new writes under the new profile while accepting existing artifacts.
2. Call `reindex(namespace_id, scope=...)`.
   Reindexing records its cursor and resumes after interruption.
3. After reindexing all required namespaces, call `index_profile_retire(provider_key, params_hash=old_params_hash)` to stop accepting the old profile and delete its derived text artifacts.

## References

### Inspiration

- [How we built a virtual filesystem for our Assistant](https://www.mintlify.com/blog/how-we-built-a-virtual-filesystem-for-our-assistant)
- [Implementing a virtual filesystem over Elasticsearch – Leonie Monigatti](https://leoniemonigatti.com/blog/virtual-filesystem-elasticsearch.html)
- [Backends - Docs by LangChain](https://docs.langchain.com/oss/python/deepagents/backends#use-a-virtual-filesystem)
- [Litestream Writable VFS · The Fly Blog](https://fly.io/blog/litestream-writable-vfs/)
- [Everything is Context: Agentic File System Abstraction for Context Engineering - 2512.05470v1.pdf](https://export.arxiv.org/pdf/2512.05470)
- [Code Mode: the better way to use MCP](https://blog.cloudflare.com/code-mode/)
- [Code execution with MCP: building more efficient AI agents \\ Anthropic](https://www.anthropic.com/engineering/code-execution-with-mcp)
- [Introducing smolagents: simple agents that write actions in code.](https://huggingface.co/blog/smolagents)
- [Forget MCP, Bash Is All You Need - Dead Neurons](https://deadneurons.substack.com/p/forget-mcp-bash-is-all-you-need)
- [I Improved 15 LLMs at Coding in One Afternoon.
  Only the Harness Changed. | Can.ac](https://blog.can.ac/2026/02/12/the-harness-problem/) and [Hash anchors + Myers diff + single-token anchors: 60% cheaper AI code edits - Dirac](https://dirac.run/posts/hash-anchors-myers-diff-single-token#token-efficiency)
- [Introducing bash-tool for filesystem-based context retrieval - Vercel](https://vercel.com/changelog/introducing-bash-tool-for-filesystem-based-context-retrieval) and [Testing if "bash is all you need" - Vercel](https://vercel.com/blog/testing-if-bash-is-all-you-need)
- [strukto-ai/mirage: A Unified Virtual Filesystem For AI Agents](https://github.com/strukto-ai/mirage)

### Prior Art / Possible Dependencies / Integrations

- [fsspec/filesystem_spec: A specification that python filesystems should adhere to.](https://github.com/fsspec/filesystem_spec)
- [juicedata/juicefs: JuiceFS is a distributed POSIX file system built on top of Redis and S3.](https://github.com/juicedata/juicefs)
- [vercel-labs/just-bash: Bash for Agents](https://github.com/vercel-labs/just-bash)
- [Introducing bash-tool for filesystem-based context retrieval - Vercel](https://vercel.com/changelog/introducing-bash-tool-for-filesystem-based-context-retrieval)
- [everruns/bashkit: Rust virtual bash with Python and JS/TS bindings](https://github.com/everruns/bashkit)
- [Bashkit architecture docs](https://www.mintlify.com/everruns/bashkit/concepts/architecture)
- [bashkit/crates/bashkit-python/README.md at main · everruns/bashkit](https://github.com/everruns/bashkit/blob/main/crates/bashkit-python/README.md)
- [pydantic/monty: A minimal, secure Python interpreter written in Rust for use by AI](https://github.com/pydantic/monty)
- [timescale/tigerfs: Mount PostgreSQL as a filesystem. Build apps with files, explore databases with ls and cat.](https://github.com/timescale/tigerfs)
- [eryx-org/eryx: A Python sandbox using Wasmtime](https://github.com/eryx-org/eryx)
- [inducer/starlark-pyo3: A Python wrapper for starlark-rust](https://github.com/inducer/starlark-pyo3)
- [mickael-kerjean/filestash: :file_folder: File Management Platform / Universal Data Access Layer (without FUSE)](https://github.com/mickael-kerjean/filestash)
- [c4pt0r/agfs: Aggregated File System (AGFS), a modern tribute to the spirit of Plan 9](https://github.com/c4pt0r/agfs)
- [vstorm-co/pydantic-deepagents: Build Claude Code–style deep agents with Pydantic AI.](https://github.com/vstorm-co/pydantic-deepagents) and [vstorm-co/pydantic-ai-backend: File Storage & Sandbox Backends for Pydantic AI](https://github.com/vstorm-co/pydantic-ai-backend)

### Collaborative editing?

- [yjs/yjs: Shared data types for building collaborative software](https://github.com/yjs/yjs)
- [prosemirror/prosemirror-collab: Collaborative editing for ProseMirror - code.haverbeke.berlin](https://code.haverbeke.berlin/prosemirror/prosemirror-collab)
- [Lies I was Told About Collaborative Editing, Part 2: Why we don't use Yjs / Moment devlog](https://www.moment.dev/blog/lies-i-was-told-pt-2)

## Documentation

For user-facing docs and API reference, this project uses [great-docs](https://posit-dev.github.io/great-docs/), configured in `great-docs.yml`.
The `docs` dependency group installs great-docs and the [Quarto](https://quarto.org) CLI (`quarto-cli`, with its own pandoc), so no system install is needed; `uv run --group docs` installs the group on first use.

Run a local docs server:

```bash
uv run --group docs great-docs preview
```

Build static docs:

```bash
uv run --group docs great-docs build
```

Build output is written to `great-docs/_site/`.

For self-hosted Docat packaging and upload handoff, see `docs/docat-handoff.md`.

## AI Disclosure

This project uses spec-driven development to allow AI coding assistance to work on well-specified features.
See the `sdd-*` family of [ahgraber/skills: Agent skills](https://github.com/ahgraber/skills).

## Contributing

Contributions and fixes are welcome.
Please open issues or pull requests with clear descriptions and tests where appropriate.

### Releasing

This project uses [uv-ship](https://github.com/floRaths/uv-ship) to manage releases.
Install it as a uv tool:

```bash
uv tool install uv-ship
```

To cut a release:

```bash
# do a dry run first!
uv-ship --dry-run next <major | minor | patch>

# if everything looks good, ship it
uv-ship next <major | minor | patch>
```

This bumps the version in `pyproject.toml`, updates `CHANGELOG`, commits, tags, and pushes.
See `[tool.uv-ship]` in `pyproject.toml` for configuration.

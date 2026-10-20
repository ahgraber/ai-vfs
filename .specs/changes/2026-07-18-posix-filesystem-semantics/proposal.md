# Proposal: Broader POSIX filesystem semantics — DRAFT / UNRESOLVED

> Status: **parking lot**, not scoped, not ready to implement. Captured so the idea isn't lost;
> it is "a whole 'nother discussion for a different time." Do not implement from this document —
> it enumerates the gap and the option space, and records one decided direction (Decision 1,
> 2026-10-04) with its implications Q1 through Q5, decided the same day. Symlinks and modes stay open.
>
> Priority raised by the user on 2026-10-11: a path can be both a file and a directory today (writing `/a`, then `/a/b`, succeeds), and preventing that needs the directory records this proposal designs.
> The protocol-surface-cleanup change added `VFS.lookup` and `Session.lookup`, which return a `FileStat`, a `DirectoryEntry`, or `None`.
> With directory records, this change revises `lookup`: a directory exists because it was created, not because a visible file lies beneath it; the rule that a file wins over a directory at the same path retires; and `DirectoryEntry` can carry the directory record's fields, so its name should be revisited (a `DirectoryStat` beside `FileStat`), which is free only before the first release.
> When this change makes a path either a file or a directory, never both, remove the test `test_denied_file_over_a_readable_directory_reports_the_directory` in `tests/unit/test_lookup.py`: it pins `lookup`'s answer for a path that is both a file the principal may not read and a directory the principal may read beneath.

## Intent

The VFS deliberately exposes a **whole-file, path-based** interface (`FsPort`: `read`/`write`/`list`/`stat`/`exists`/`delete`/`mkdir`).
Several POSIX filesystem operations are therefore absent or degraded.
Code-mode (Monty over the VFS via `MontyVfsOS`) makes this visible: an agent writing ordinary Python can call `Path.rename`, `Path.mkdir`, `os.chmod`, etc., and hit operations the VFS doesn't fully support.
This proposal is to **decide, as its own change, which POSIX semantics to add** — not to add them now.

Related driver: the code-mode direction (`.specs/changes/…`/demo) surfaced these divergences during the `pydantic-ai-harness` `CodeMode(os_access=MontyVfsOS)` integration.
Existing `TODO.md` already lists a subset (mkdir/rmdir, file modes / executable bit, symlinks) and points at `._scratch/vfs-git-hosting-feasibility.md`.

## User stories

> Stories ladder to `.specs/NORTH-STAR.md`.
> The story below was added with Decision 1 and **needs user confirmation** before any delta spec cites it.

- **typed-directories** (needs user confirmation).
  As an agent working through shell verbs or code, I can `mkdir` a directory and have `ls`, `cd`, `exists`, and `is_dir` agree that it exists, and I never meet a path that is both a file and a directory, so the workspace behaves like the filesystems my tooling was written for.
  Ladders to principle 3, "A filesystem interface, driven by code", and to the job "build and reorganize a knowledge base".
  The rule that a hidden directory is indistinguishable from a missing one ladders to principle 2, "Trust is built in" (contained), through the existing `InvisiblePruning` contract and needs no new story.

## Current state (what's missing or degraded)

Observed against `src/vfs/execution/monty_os.py` (`MontyVfsOS`) and `src/vfs/execution/fs_port.py` (`SessionFsPort`):

| Operation                                     | Today                                                                                                                                                                                                                                                | Why                                                                                                                                                                                                                            |
| --------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `move` / `rename`                             | supported via `FsPort.move`                                                                                                                                                                                                                          | every sandbox rename verb refuses an occupied destination; `mv -f` replaces. See `2026-09-19-scale-hardening`.                                                                                                                 |
| `mkdir`                                       | no-op (`src/vfs/execution/fs_port.py:181-183`). `mkdir out && ls out` exits 2 in just-bash (`src/vfs/execution/just_bash_provider.py:235-239`); in Monty `Path("out").exists()` is False and `iterdir()` is empty.                                   | a directory exists only while some file path starts with it; `stat` and `exists` probe the subtree for one row (`fs_port.py:139-149`). Replaced by Decision 1.                                                                 |
| `rmdir`                                       | no-op (`src/vfs/execution/monty_os.py:171-172`)                                                                                                                                                                                                      | same; replaced by Decision 1                                                                                                                                                                                                   |
| one path as both file and directory           | allowed: `/p/x` and `/p/x/inner.txt` coexist (`tests/unit/test_pagination.py:730-744`); `write` checks only the exact path (`src/vfs/vfs.py:655-662`); the unified-paging delta even specifies the listing order for it (`ChildrenNameTieFileFirst`) | the unique key `(namespace_id, path)` covers file rows only (`src/vfs/stores/schema.py:203`, `src/vfs/stores/mongo_metadata.py:154`). POSIX forbids it: an entry is a file or a directory, never both. Replaced by Decision 1. |
| symlinks (`symlink`/`readlink`, `is_symlink`) | unsupported / always `False`                                                                                                                                                                                                                         | VFS has no link concept                                                                                                                                                                                                        |
| `chmod` / file modes / executable bit         | unsupported (`NoReturn`); both adapters report a fixed mode                                                                                                                                                                                          | no permission-bit metadata on files. See the metadata survey.                                                                                                                                                                  |
| `utime` (mtime/atime)                         | setting unsupported (`NoReturn`); reporting is wrong: Monty gets the wall clock, just-bash gets 0                                                                                                                                                    | timestamps are version metadata, not mutable file attrs. See the metadata survey: reporting is reassessed as a need, setting stays rejected.                                                                                   |
| `append`                                      | works via read-modify-write                                                                                                                                                                                                                          | no native append primitive                                                                                                                                                                                                     |

## Decisions

> to be translated to specs / moved to decisions.md during sdd flesh-out

### Decision 1: typed file and directory entries

Decided with the user on 2026-10-04.

**Chosen.**
Files and directories are typed entries in the metadata store.
Both kinds live in one table (one collection on MongoDB) and share one unique key on `(namespace_id, path)`, so the database itself enforces that a path is a file or a directory, never both.
A directory row exists independently of its children, so an empty directory exists.
`mkdir` creates a row; `rmdir` removes one.

**Rationale.**

- The invariant rides on the unique key every store already has (`schema.py:203`, `mongo_metadata.py:154`), so it holds race-free on every declared backend and stays inside the contract floor: single-document uniqueness is in the floor, multi-document transactions are not (`.specs/specs/storage/spec.md:183-191, 201-207`).
- "One table" is load-bearing.
  A separate directory table could not share the key, and MongoDB cannot enforce uniqueness across collections.
- Empty directories fall out for free, and `stat`/`exists` stop probing the subtree (`fs_port.py:139-149`).
- `parent_path` is already stored and indexed on every file row (`schema.py:196, 259`; `mongo_metadata.py:156`), so directory rows fit the existing child-listing shape.

**Alternatives.**

- Keep implicit directories and add two checks to every write path: no ancestor of the path is a file, and nothing exists under a path written as a file.
  Rejected: both checks are check-then-act races between concurrent writers.
  Closing the race takes a lock or a serializable transaction, which SQLite and Postgres have and MongoDB has only on replica sets (`storage/spec.md:190`).
  The invariant would hold on some backends and not others, which breaks the contract floor.
- Do nothing and document the divergence.
  Rejected: `mkdir out && ls out` failing is exactly the code-mode friction this proposal exists to remove, and the `typed-directories` story is unmet.

### Implications of Decision 1

Every item below was decided with the user on 2026-10-04.
Each states the decision and its tradeoff.

#### Q1. Parent directories on write

Today any write creates its prefixes implicitly: `vfs.write` checks nothing about ancestors (`vfs.py:655-662`).
POSIX requires the parent to exist and fails with `ENOENT` otherwise.

Options: (a) implicit `mkdir -p` on every write, or (b) require the parent to exist.

Decided: (b), POSIX-like.
`vfs.write`, `vfs.move`, and `vfs.copy` take `parents: bool = False`, modeled on `mkdir -p` and `Path.mkdir(parents=True)`.
With `parents=False`, a destination whose parent directory does not exist fails with `NotFoundError` (`ENOENT`); with `parents=True`, the missing ancestors are created.
The sandbox mounts (just-bash, Monty) expose no such option and enforce `ENOENT`, as a POSIX filesystem does; agents already run `mkdir -p` before writing into a new tree.

Rejected: (a) keeps today's `vfs.write` contract, but it departs from POSIX in the one place agents' shell habits rely on a failure.

Tradeoff: a breaking change for library callers.
Every caller that writes into a new tree in one call (the demo, the notebooks, many tests) must pass `parents=True` or call `mkdir` first.
The first write with `parents=True` under a new path costs one insert per missing ancestor (insert-if-absent, in the write's transaction where the store has one), and every write pays an existence probe on its parent unless the session caches known parents.
Directory rows carry no mtime updated on child change (see the survey, row `st_mtime`), so parents never become hot rows under concurrent writers.
A write racing an `rmdir` of its parent fails with `ENOENT`, as in POSIX, unless the writer passed `parents=True`.

#### Q2. Directory lifetime

POSIX: a directory survives the deletion of its last file; `rmdir` of a non-empty directory fails with `ENOTEMPTY`; `rm -r` removes the tree.

Decided: both POSIX behaviors.
"Empty" means no live child row, file or directory.
Tombstoned files still own their paths (`file-operations/spec.md:90-91`), so a tombstoned child under a removed directory needs a home: directory rows carry `is_deleted` like files, `rmdir` tombstones the directory row, a write beneath it revives it (mirroring `WriteRevivesTombstonedFile`, `file-operations/spec.md:43-47`), and tombstoned children do not block `rmdir`.

Tradeoff: tombstoned directory rows accumulate with no GC rule (GC iterates files, `src/vfs/protocols/metadata.py:307-315`), and `rm -r` becomes N file tombstones plus one directory tombstone per directory, partial on MongoDB like a subtree move (`file-operations/spec.md:186`).
A recursive delete is also new VFS surface: `vfs.delete` is per file (`vfs.py:776`), and just-bash `rm -r dir` reaches `_JustBashFs.rm`, which calls the single-file `delete` (`just_bash_provider.py:99-100`).

#### Q3. Directories under move, copy, trash, versioning, and permissions

- **Move.**
  Today a directory-style move renames the live files under a prefix (`file-operations/spec.md:173`; `rename_prefix`, `metadata.py:58-60`).
  With rows, the directory row and every descendant row move together.
  POSIX refuses a rename onto a non-empty directory (`ENOTEMPTY`), a file onto a directory (`EISDIR`), and a directory onto a file (`ENOTDIR`); GNU `mv a b` with `b` an existing directory moves `a` into `b/`.
  Decided: a move whose destination is a directory row is refused with or without `replace`; `replace` keeps its file-only meaning; "move into" is not offered.
  A directory move carries every file beneath the source, including files the caller cannot read, or it is refused; leaving hidden files behind would split the directory.
  Tradeoff: `mv -f a/ b/` fails where a shell user expects "into".
- **Copy.**
  `copy` is per file today (`file-operations/spec.md:145-149`).
  Decided: directory copy ships with directory move.
  Blobs are content-addressed, so a directory copy duplicates no file data: it adds one file row and one version row per copied file, plus the directory rows.
  Its cost scales with the subtree, as a move's does, and on MongoDB it can stop partway, the same accepted risk a subtree move carries.
  Rules:
  - Identity and history: each copy is a new file with a fresh history starting at version 1, and the source keeps its own; this matches single-file `copy`.
  - Files the caller cannot read beneath the source are skipped silently, so the copy holds only what the caller can see; raising would reveal that hidden files exist (`InvisiblePruning`).
    This is the deliberate difference from move.
  - An existing destination is refused, as single-file `copy` without `replace` is and as a directory move is; "copy into" (`cp -r src dst` creating `dst/src`) is not offered.
    Whether just-bash `cp -r` reaches the native directory copy or walks the tree through per-file adapter calls is unverified; either must produce the result above.
- **Trash.**
  Trash paths are `/.trash/<file_id>/<basename>` for files (`file-operations/spec.md:414-417`).
  Decided: directories never enter the trash, and the trash prefix gets no directory rows; its `<file_id>/` level stays synthesized for listings as today.
  `rm -rf dir` sends every file beneath `dir` to the trash, each with its history, and removes the directory rows; the structure is recoverable from the trashed files' former paths.
  Restore is a move out of the trash to a destination the caller names (`RestoreFromTrash`, `file-operations/spec.md:219-223`) and follows Q1: it fails with `ENOENT` when the destination's parent is missing, unless the caller passes `parents=True`.
  An undo that puts a deleted file back at its former path (the operation-journal change) recreates missing parents, because it rebuilds a state that existed before.
  Tradeoff: two listing code paths, one for rows and one for the trash.
- **Versioning.**
  Decided: directory rows are not versioned: no `VersionMeta`, no `versions("/dir/")`, no rollback.
  `mkdir` and `rmdir` become audited operations (today's operation names are write, copy, move, delete, execute; `.specs/specs/observability/spec.md:91-139`).
  Tradeoff: undoing `rmdir` of an empty directory depends on the operation journal, not on versions; undoing a tree deletion is per file.
- **Permissions and invisible pruning.**
  Permission rules are path-prefix rules with segment-boundary matching (`.specs/specs/access-control/spec.md:17-30`).
  Decided: a directory row is visible to a principal when the principal has read on the directory path, or when some visible entry lies beneath it (keeps `ChildPrefixesFollowVisibility`, `file-operations/spec.md:473-477`).
  "Hidden" means not visible to the principal under these rules; it has nothing to do with dot-named directories, which are ordinary entries.
  A hidden directory must behave like a missing one on `stat`, `exists`, `list`, `cd`, and `rmdir`, as `HiddenTrashEntryIndistinguishableFromMissing` already requires for the trash (`access-control/spec.md:95-100`).
  The hard case is `mkdir` on a path the principal may write but not read, where a hidden directory already exists: `EEXIST` would reveal it.
  Decided: `mkdir` at the VFS level is "ensure exists" (idempotent), and the `Path.mkdir(exist_ok=False)` `EEXIST` is raised only when the directory is visible to the principal.
  Tradeoff: a write-only principal cannot tell whether its `mkdir` created anything; it could not read the result anyway.

#### Q4. Listing, search scope, and the tie scenario

- `list_children` today synthesizes directories with a window function over file rows (`src/vfs/stores/sql_metadata.py:439-489`; `mongo_metadata.py:344-384`).
  With rows, the direct children of a prefix are the rows with `parent_path = prefix`, a plain keyset page over the existing `(namespace_id, parent_path)` index (`schema.py:259`).
  The visibility rule in Q3 still needs a subtree `EXISTS` for directories the principal cannot read directly.
  The paging key `(name, is_dir)` (`metadata.py:105-107`) can stay as a harmless total order or collapse to `name`.
- `list` (recursive) returns files (`file-operations/spec.md:113`).
  Decided: keep it files-only; an empty directory is then invisible to recursive `list` and to `find`.
  Tradeoff: `find -type d` (the `FindPredicates.type` field exists; `CHANGELOG.md`, Unreleased) cannot be served without a directory-aware enumeration; defer.
- Search enumerates files (`metadata.py:111-127`); directories have no content and never match.
  No change.
- `ChildrenNameTieFileFirst` becomes impossible.
  It lives in the baseline (`.specs/specs/file-operations/spec.md`, requirement `ListDirectoryChildren`, synced from `2026-09-19-unified-paging`; evidence `tests/unit/test_pagination.py::test_children_name_tie_file_first` and the store contract's `check_list_children_order`).
  Decided: this change retires the scenario and the "file first on a tie" sentence and adds two scenarios in their place: writing `/p/x/y` while `/p/x` is a file is refused (`ENOTDIR`), and writing `/p/x` while `/p/x/` is a directory is refused (`EISDIR`).
  Both need new error classes, mapped by `vfs.execute`'s translation table and by both mounts.
  Coordinate with the unified-paging sync so the edit lands wherever the scenario is at the time.

#### Q5. Migration of existing data

`CLAUDE.md` requires a migration and test plan plus a version bump for any schema change, and a deprecation schedule after the first MINOR release (`pyproject.toml:8` is `0.1.0`).

1. **Detect collisions.**
   Per namespace, every path P owned by a file row (live or tombstoned) such that another row's path starts with `P + "/"`.
   One self-join on the files table (SQL) or an aggregation over `parent_path` ancestors (Mongo).
2. **Resolve each collision.**
   Options: (a) fail closed: the migration refuses to run and lists the collisions; the operator moves each file away with `vfs.move`, which can displace to the trash with history kept (`TrashPrefix`); or (b) the migration displaces the file at P to `/.trash/<file_id>/<basename>` itself, recording `former_path` as a `replace` move does (`file-operations/spec.md:181`).
   Decided: (a).
   A migration that mutates user data on its own is the wrong default under "correctness and safety at external boundaries", collisions should be rare (an agent must have written both `/x` and `/x/y`), and (b) has no principal for the audit event a move otherwise records.
   Tradeoff: (a) blocks the upgrade until an operator acts; ship the detection query as a command the operator can run before upgrading.
3. **Backfill directory rows.**
   One row per distinct proper ancestor of every file row's path, live and tombstoned alike (tombstoned files still own paths and can be revived), excluding `/.trash/` and below (Q3) and excluding `/` if root stays implicit (decided: root has no row and cannot be removed).
   Timestamps of a backfilled row: the earliest descendant `created_at`, so `ls -l` after migration is not one uniform time.
   The backfill must be idempotent.
4. **Per backend.**
   SQLite creates its schema at startup with `metadata.create_all` (`sql_metadata.py:184-193`) and has no revision gate; whether existing SQLite databases run the Alembic migrations under `src/vfs/migrations/` is unverified, so the backfill must be safe to run at startup.
   Postgres: a new Alembic revision after `0006_byte_order_path_indexes`, and bump `REQUIRED_SCHEMA_REVISION` (`src/vfs/stores/postgres_metadata.py:33`); `initialize()` already refuses an unmigrated schema (`storage/spec.md:16`).
   MongoDB: `initialize()` creates indexes only (`mongo_metadata.py:148-174`) and there is no migration framework, so the backfill is a one-off command; the existing unique index on `(namespace_id, path)` enforces the invariant once directory rows share the `files` collection with a `kind` field.
5. **Version bump and deprecation note.**
   MINOR bump, marked BREAKING CHANGE: the `FsPort` contract changes (`mkdir` is no longer a no-op; `FsPortMkdirIsNoOp` is removed, `.specs/specs/execution/spec.md:73-78`), the `MetadataStore` protocol changes (directory rows in `put_file`, `list_children`, and the GC and reindex iterators), and the `list_children` tie rule is removed.
   Changelog entries under Changed and Removed.
   Deprecation note: a file at `/x` beside files under `/x/` is removed with no compatibility period, because it cannot coexist with the invariant; the fail-closed migration gate is the schedule.

## POSIX object metadata survey

**What ai-vfs stores.**
`FileMeta` (`src/vfs/models.py:63-74`): `id`, `namespace_id`, `path`, `current_version_id`, `current_version_number`, `created_at`, `updated_at`, `is_deleted`, `former_path`.
`VersionMeta` (`models.py:101-114`): `version_number`, `content_hash`, `size`, `created_at`, `created_by`, `is_tombstone`, `search_meta`, `parent_version_id`.
The files table adds `parent_path` (`schema.py:196`).
`DirectoryEntry` is a path only (`models.py:77-98`).

**What a sandbox sees.**
`FsStat(size, is_dir, version_number)` (`src/vfs/protocols/fs_port.py:22-31`).
Monty gets `StatResult.dir_stat()` or `file_stat(size)` (`monty_os.py:92-95`), which fill mode `0o040755` or `0o100644`, mtime = wall clock at call time, uid, gid, ino, dev = 0, nlink 2 or 1 (`pydantic_monty/os_access.py:56-93`; pydantic-monty 0.0.18). just-bash gets `FsStat(is_file, is_directory, size, mode=0o644)` with library defaults `mtime=0.0`, `nlink=1` (`just_bash_provider.py:102-104`; `just_bash/types.py:146-155`; just-bash 0.2.1).

**Test for "need": does an agent's tooling depend on it?**
Verified in this session:

- Monty 0.0.18 routes exactly the `OsFunction` list (`os_access.py:25-49`); `Path.is_dir`/`is_file` call the boolean callbacks, not `st_mode`.
  Probe: `Path.stat()` works and reports `0o100644`; `import stat`, `import shutil`, `import subprocess` fail with `ModuleNotFoundError`; `os.access`/`os.X_OK`, `os.chmod`, `os.stat`, `os.listdir`, `os.makedirs` are absent.
  No Monty code path consults a mode bit, sandboxed Python cannot call `stat.S_ISDIR`, and Monty cannot execute a file at all.
- just-bash 0.2.1: `cd`, `test -d`/`-f`, `rm`, and `rmdir` use the `is_directory` boolean (`interpreter/builtins/cd.py:101-115`, `builtins/test.py:394-398`, `commands/rm/rm.py:84`, `commands/rmdir/rmdir.py:119-131`), never `S_ISDIR`.
  `test -x` returns "exists" (`builtins/test.py:405-407`).
  Running a script by path or PATH lookup checks `st.mode & S_IXUSR` and otherwise exits 126 "Permission denied" (`interpreter/interpreter.py:1632-1639`); `which` and `command -v`/`type` with a path check `0o111` (`commands/which/which.py:57`, `builtins/misc.py:266-272`).
  With the adapter's fixed `0o644`, `./script.sh` always exits 126 today; `bash script.sh` and `source script.sh` only read the file (`commands/bash/bash.py:81`, `builtins/source.py:58`).
  Stock `ls -l`, `find -mtime`/`-newer`/`-perm`, and `stat` read `mode` and `mtime` (`commands/ls/ls.py:219-227`, `commands/find/find.py:479-521`, `commands/stat/stat.py:99-145`), but ai-vfs replaces `ls`, `find`, `grep`, and `glob` (`just_bash_provider.py:392-397`); the `ls` override prints no mode or time (`:241-243`) and the `find` override accepts only `-name` (`:301`).
  Only stock `stat` (and `tar`, `du`, unverified) see the raw fields.

| POSIX item                                     | ai-vfs today                                                                                                                                                                           | Who depends on it                                                                                                                                                                                                                                                                                         | Class                      | Reason                                                                                                                                                                                                                                    |
| ---------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `st_mode` file type (`S_IFREG`, `S_IFDIR`)     | derived from `FsStat.is_dir`; Monty fills correct type bits from it (`os_access.py:70-71, 91-92`)                                                                                      | sandboxed Python reading `st_mode`; neither sandbox decodes it itself                                                                                                                                                                                                                                     | already have               | Decision 1 makes the kind authoritative instead of inferred. Keep reporting type bits.                                                                                                                                                    |
| `st_mode` permission bits (`rwx` x 3), `chmod` | not stored; `chmod` raises (`fs_port.py:195-197`, `just_bash_provider.py:114-115`)                                                                                                     | none in Monty; just-bash reads only `S_IXUSR` (next row)                                                                                                                                                                                                                                                  | reject permanently (store) | path-prefix permissions are the access model (`access-control/spec.md:17-30`); a second model would conflict. Keep a fixed synthesized mode so type decoding works.                                                                       |
| executable bit                                 | fixed off (`0o644`)                                                                                                                                                                    | just-bash `./script`, PATH lookup, `which`                                                                                                                                                                                                                                                                | defer                      | unnecessary when agents run `bash script.sh`; Monty cannot execute files. If `./script` becomes real friction, report `0o755` for every file in the adapter and store nothing; the `ls` override prints no mode, so nothing else changes. |
| setuid, setgid, sticky                         | none                                                                                                                                                                                   | none                                                                                                                                                                                                                                                                                                      | reject permanently         | no process model, no uid                                                                                                                                                                                                                  |
| `st_uid`, `st_gid`                             | none; Monty reports 0; just-bash `FsStat` has no field                                                                                                                                 | none (`whoami` output unverified)                                                                                                                                                                                                                                                                         | reject permanently         | identity is the principal (`VersionMeta.created_by`, `models.py:111`); no numeric ids. Report 0.                                                                                                                                          |
| `st_size`                                      | `VersionMeta.size` (`models.py:109`) via `FsStat.size`; directory 0 at the port, 4096 from Monty's helper                                                                              | `wc`, `test -s`, the `ls -l` override                                                                                                                                                                                                                                                                     | already have               |                                                                                                                                                                                                                                           |
| `st_mtime` (report)                            | data exists: `FileMeta.updated_at` (`models.py:72`), current `VersionMeta.created_at` (`models.py:110`); not reported: Monty gets the wall clock (`os_access.py:72-73`), just-bash 0.0 | just-bash stock `stat`, `tar`; `find -newer`/`-mtime` once the override grows; sandboxed Python comparing `st_mtime` (make-style staleness). The VFS `find` verb already compares `updated_at` (`src/vfs/search/default.py:108-110`) and the `ls` verb returns it (`src/vfs/execution/fs_ops.py:319-342`) | need                       | add `mtime` to `FsStat` and pass it to both adapters; read-only. For a directory row: whether a child change updates it is Q1 (recommend no).                                                                                             |
| `st_mtime` (set: `utime`, `touch -d`)          | raises (`fs_port.py:199-201`, `just_bash_provider.py:123-124`)                                                                                                                         | just-bash `touch` on an existing file (which adapter call it makes is unverified)                                                                                                                                                                                                                         | reject permanently         | `VersionMeta.created_at` is immutable (`.specs/specs/versioning/spec.md:9-11`). `touch` of a missing path should still create an empty file through the write path; verify.                                                               |
| `st_ctime`                                     | none                                                                                                                                                                                   | none                                                                                                                                                                                                                                                                                                      | defer                      | report = mtime. A move changes the path without a version; whether `updated_at` moves with it is unverified.                                                                                                                              |
| birth time                                     | `FileMeta.created_at` (`models.py:71`)                                                                                                                                                 | none; Monty `StatResult` has no `st_birthtime` (`os_access.py:97-122`)                                                                                                                                                                                                                                    | already have               | nothing to report through either adapter                                                                                                                                                                                                  |
| `st_atime`                                     | none; reads write nothing                                                                                                                                                              | none; just-bash `stat` substitutes mtime (`stat.py:119-120`)                                                                                                                                                                                                                                              | reject permanently         | tracking reads would make every read a write. Report = mtime.                                                                                                                                                                             |
| `st_nlink`                                     | none; Monty 1 or 2, just-bash 1                                                                                                                                                        | none                                                                                                                                                                                                                                                                                                      | reject permanently         | no hard links; symlinks are a separate option                                                                                                                                                                                             |
| `st_ino`, `st_dev`                             | `FileMeta.id` is a stable identity (`models.py:66`; `storage/spec.md:12`); namespace is the device analog; both reported 0                                                             | none; whether Monty exposes `Path.samefile` is unverified                                                                                                                                                                                                                                                 | defer                      | a stable integer could be derived from `FileMeta.id` later; nothing needs it                                                                                                                                                              |
| `st_blocks`, `st_blksize`                      | none                                                                                                                                                                                   | none                                                                                                                                                                                                                                                                                                      | reject permanently         | content-addressed blobs have no block layout                                                                                                                                                                                              |
| extended attributes                            | none; `search_meta` is an internal per-version manifest (`models.py:113`)                                                                                                              | none                                                                                                                                                                                                                                                                                                      | reject permanently         | no tooling consumer; user tagging would be its own feature, not an xattr emulation                                                                                                                                                        |
| POSIX ACLs                                     | none                                                                                                                                                                                   | none                                                                                                                                                                                                                                                                                                      | reject permanently         | path-prefix permissions are the ACL                                                                                                                                                                                                       |

Notes:

- The only metadata change the survey asks for is additive: an `mtime` field on `FsStat`, fed from existing columns.
  It can ship independently of Decision 1.
- Unverified: whether `FileMeta.updated_at` changes on move; what just-bash `touch` calls on the adapter; `whoami`, `tar`, `du`, and `cp -r` over the adapter; whether Monty exposes `Path.samefile`; whether SQLite databases run the Alembic migrations.

## Option space (to resolve later)

- **Real directories** — decided: typed file and directory entries (Decision 1), with its implications Q1 through Q5.
- **Symlinks** — a link node type + resolution rules + cycle handling.
  Interacts with permissions and audit.
- **File modes / executable bit / `chmod`** — per the survey, stored modes are rejected (path-prefix permissions are the model) and the executable bit is deferred with a no-storage path (report `0o755`).
  just-bash `./script` is the only consumer; Monty cannot execute files.
- **`utime`** — setting stays rejected permanently (timestamps are derived version metadata); document it as intentionally unsupported rather than a gap.
  Reporting `st_mtime` from version metadata is a need (survey) and is additive.

## Open questions

- Which of these does the VFS's north star actually want, vs. deliberately reject?
  (Objects-vs-files boundary — cf. the S3 "Files" note in `TODO.md`.) Typed directories are answered by Decision 1; symlinks and modes are still open.
- Any change here touches data schemas/contracts → migration plan + artifact version bump per governance; Q5 drafts the plan for Decision 1.
- Scope against real need: rename landed in `2026-09-19-scale-hardening`; `mkdir`/`rmdir` are decided; symlinks and stored modes may not justify a slice.
- The error hierarchy (deferred here by the user on 2026-10-06): should `NotFoundError` and `PermissionDeniedError` also subclass Python's `FileNotFoundError` and `PermissionError`?
  Today they derive only from `VFSError`.
  The just-bash adapter already translates them into the Python errors, so `cat /missing; echo after` exits 1 and continues (`2026-09-19-unified-paging`, `BashFileErrorsFailTheCommand`); the open question is the public classes.
  Subclassing would let library callers write `except FileNotFoundError`.
  Removing such a parent class later breaks callers that rely on it.
- The sandbox error mapping: in the bash sandbox an operation with no VFS equivalent now fails only its command with `Operation not supported` (`2026-09-19-unified-paging`, `BashFileErrorsFailTheCommand`).
  `UnsupportedOperationError` reaching `vfs.execute` from elsewhere (a Monty script) reports `error_type="unsupported"` (`2026-09-19-unified-paging`, `UnsupportedErrorType`).
- Task carried over (decided with the user on 2026-10-09): re-parent the `Serves:` backlink of execution `VfsExecuteErrorTranslation`.
  `2026-09-19-unified-paging` tagged it `Serves: bounded-sandbox-output`, a weak fit kept for now; when this change defines its stories, point the requirement at the story that covers how sandbox errors reach callers.
- **Directory access.**
  "Access to a directory" means different things at different entry points.
  With a principal whose only grant is read on `/d/a/` and files at `/d/a/x.txt` and `/d/b/y.txt`, `lookup("/d/")` reports a directory and `list_children("/d/")` shows `/d/a/`, but `cd /d/` and `require_permission("/d/", read)` raise `PermissionDeniedError`.
  State one requirement for directory access, with these clauses:
  1. A directory exists for a principal when it is `/` or `/.trash/`, or (until directory records) when a live file the principal may read lies beneath it; with directory records, when its record exists and is visible.
  2. A principal may read a directory (`cd`, list, a `read` check) when its rules give read on the directory's path, or when the directory exists for it (the user's lean of 2026-10-12, and Q3's visibility rule); a directory it may not read looks missing (Q3: `NotFoundError` everywhere, so retire `CdPermissionDenied`).
  3. An operation over a directory (a directory move) needs the operation on every path beneath; grants alone decide, so a refusal names no path beneath.
     Directory copy follows Q3 instead: hidden files are skipped.
  4. Any other operation at a directory path (`mkdir`, `rmdir`, `write`, `execute` on `cwd`, `admin` for a grant) is decided by the rules on that path, as for a file; `rmdir`'s emptiness and the `parents=False` missing-parent check are checks on data inside the operation, beside the existing refusal of a directory move whose members would land in the trash.
- Questions the directory-access rule raises:
  - After clause 2, a hidden directory is `None` from `lookup` while a denied file at a bare path still raises `PermissionDeniedError` (`LookupDeniedFileRaises`), so `lookup` on a denied path tells the caller whether a file is there; decide whether a denied file should also look missing.
  - `stat` raises `PermissionDeniedError` on a denied path while `stat_many` omits it (`BatchedStatOmitsHiddenAndMissing`), and access-control `InvisiblePruning` says to "exclude unauthorized paths from list and stat results"; settle which reading holds once hidden directories look missing.
  - The user's `mkdir` case: creating a directory before any file exists in it.
    Directory records answer it; confirm that a directory created by `mkdir` is visible to its creator under clause 2.
  - The new error classes for a file/directory mismatch need rows in the execute error table and in both sandbox adapters' per-command containment.
- Upstream to track: just-bash issue #9 and its fix PR #11 (`dbreunig/just-bash-py`, both open as of 2026-10-07) report that commands catch only `FileNotFoundError`, `IsADirectoryError`, and `PermissionError`, so any other backend exception escapes `Bash.exec`.
  PR #11 adds one `except OSError` at the command boundary; if it lands, subclassing the VFS errors from `OSError` types would make every per-file VFS error an ordinary command failure.
- Property tests for directory moves (assigned here by the user on 2026-10-14, from spec-outcomes-not-call-paths).
  This change rewrites how `move` treats directories, so test it on generated trees: every moved file keeps its identity and versions, no file outside the source moves, and a refused move changes nothing.
  `tests/prefix_literal_contract.py` and `tests/paging_properties.py` show the Hypothesis pattern on every backend.
- **Locking a directory row in a directory move** (from sqlite-transaction-isolation, 2026-10-14).
  Today a subtree move locks the file rows it changes, and a file created under the source during the move stays at its path, which equals the create running after the move.
  With directory records, a move or `rmdir` of a directory must lock the directory's row, so a concurrent create in that directory waits or fails instead of landing in a directory that is moving or gone.
- **Paths that start with `//`** (assigned here by the user on 2026-10-14, from spec-outcomes-not-call-paths).
  The file-operations requirement `AbsolutePathsOnly` defines a canonical path as one equal to `posixpath.normpath(path)`, which keeps exactly two leading slashes, and in the next sentence rejects every path with repeated slashes; execution `ShellOperationsLayer` says a path beginning with `//` is accepted as canonical.
  The code follows the first reading: `vfs.write` stores `//x.txt` as a file distinct from `/x.txt`, `Session` resolves `//` to `///`, and a grant or rule on `/docs/` does not cover `//docs/`.
  POSIX leaves a leading `//` implementation-defined; decide whether the VFS treats it as `/` (collapse it in `Session` and reject it in the VFS) or as an ordinary path, state one rule in all three places, and plan for `//` paths already stored.
  Evidence: a write to `//x.txt` by a principal with write on `/` succeeds and a recursive listing of `/` returns it.
- **A trailing slash on any path** (assigned here by the user on 2026-10-20, from boundary-and-correctness-fixes).
  The boundary-and-correctness-fixes change makes `/src` and `/src/` the same directory only where an operation reads its argument as a directory (`list`, `list_children`, `reindex`, `cd`, `execute`'s working directory), and refuses a trailing slash on an argument that only ever names a file.
  `lookup`, the `move` source and destination, the `read` permission check, the sandbox `grep` and `find`, and grant path prefixes still use the slash to choose between a file and a directory at the same path, and a search scope without a slash that names a file is refused.
  Once a path is a file or a directory, never both, the slash no longer has to choose, so decide for each of these whether the two forms become equal.
  POSIX requires a path ending in `/` to resolve to a directory, so decide whether a trailing slash on a file raises an `ENOTDIR`-style error.

## Resolved questions

- Directory model: typed file and directory entries sharing one unique key on `(namespace_id, path)`, in one table.
  See Decision 1.
  Decided with the user on 2026-10-04.
- Parents: `write`, `move`, and `copy` take `parents=False`; a missing parent fails with `ENOENT`; the sandboxes always enforce it (Q1).
  Decided with the user on 2026-10-04.
- Directory lifetime: a directory survives its last file, and `rmdir` of a non-empty directory fails with `ENOTEMPTY` (Q2).
  Decided with the user on 2026-10-04.
- Move, copy, trash, versioning, and permissions as stated in Q3, including directory copy alongside directory move, restore as a move to a named destination under the Q1 parents rule, and undo to the former path recreating parents.
  Decided with the user on 2026-10-04.
- Listing and the retired tie scenario as stated in Q4, and the fail-closed migration as stated in Q5.
  Decided with the user on 2026-10-04.

## Non-goals (for now)

Implementing any of the above.
This is an option map with recorded decisions; it is not yet a proposal ready to implement (no delta specs, design, or tasks).

# Delta for File Operations

## MODIFIED Requirements

### Requirement: DeleteCreatesTombstone

> Previously: deleting a file that was already deleted appended another tombstone.

The system SHALL mark a file as deleted by creating a tombstone version, preserving all prior versions for potential rollback.
A tombstoned file SHALL keep its identity and SHALL continue to own its path until it is revived by a write or displaced by a move.
Deleting a file that is already deleted SHALL raise `NotFoundError` and create no version, as a read of that file does.

Serves: vfs-errors-at-the-boundary

#### Scenario: DeleteFile

- **GIVEN** a file at version N
- **WHEN** a principal deletes the file
- **THEN** a tombstone version N+1 is created, the file is marked is_deleted=True, and subsequent reads raise NotFoundError

#### Scenario: DeletedFileVersionsAccessible

- **GIVEN** a deleted file
- **WHEN** a principal lists versions of that file
- **THEN** all versions including the tombstone are returned

#### Scenario: DeletedFileKeepsIdentity

- **GIVEN** file F at `/x.md` is deleted
- **WHEN** F's record is inspected
- **THEN** F's identity is unchanged and F still owns `/x.md`

#### Scenario: DeleteOfDeletedFileRefused

- **GIVEN** a file whose current version N is a tombstone
- **WHEN** a principal with delete permission deletes the file
- **THEN** `NotFoundError` is raised and the file's current version is still N

### Requirement: ListDirectoryContents

> Previously: a recursive list matched the directory as a raw string prefix, so `/src` also listed `/src2/a.py`, and a recursive list of the trash also listed `/.trashed/x`.

The system SHALL list files under a path prefix, with optional recursion.
Whenever an operation reads an argument as a directory, the argument SHALL select only the files beneath that directory by whole path segments (`/src` selects `/src/a.py` and never `/src2/a.py`), and its forms with and without a trailing slash SHALL select the same files.
`list`, `list_children`, `reindex`, `cd`, and `execute`'s working directory and its `execute` permission check SHALL always read their path argument as a directory.
Elsewhere, the operation's own requirement decides which reading applies: a `lookup` path, a `move` source and destination, and a `read` permission check read a path without a trailing slash as a file and with one as a directory (`PathLookup`, `MoveFile`, access-control `PermissionCheck`), and a search scope without a trailing slash that names a file the principal may read is refused (search `SearchResultPaging`).
An argument that only ever names a file is governed by `AbsolutePathsOnly`.
`list` SHALL page per `CollectionPaging`, returning entries in ascending path order.
Path order SHALL compare paths by byte on every metadata store, independent of any database locale, so the same files list in the same order on every backend.
The cursor SHALL be opaque, so it never discloses a path the principal cannot read.

> **Note:** Glob/pattern-based listing (e.g., `*.py` under `/src/`) is intentionally excluded here; it is expected to be handled by the search layer (`GlobSearch` in the search spec).

Serves: one-store-contract, vfs-errors-at-the-boundary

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

#### Scenario: RecursiveListMatchesWholeSegments

- **GIVEN** files `/src/a.py`, `/src/sub/b.py`, and `/src2/c.py` on the SQLite, Postgres, and MongoDB stores
- **WHEN** a principal lists `/src` recursively, and then `/src/` recursively
- **THEN** both calls return `/src/a.py` and `/src/sub/b.py`, and neither returns `/src2/c.py`

#### Scenario: NonRecursiveListSlashFormsEqual

- **GIVEN** files `/src/a.py` and `/src2/c.py`
- **WHEN** a principal lists `/src` non-recursively, and then `/src/` non-recursively
- **THEN** both calls return only `/src/a.py`

#### Scenario: RecursiveTrashListExcludesLookalikeDirectory

- **GIVEN** a file in the trash and a live file at `/.trashed/x.md`, and a principal who may read both
- **WHEN** the principal lists `/.trash` recursively
- **THEN** the result holds the trash entry and not `/.trashed/x.md`

#### Scenario: SlashStillSelectsFileOrDirectory

- **GIVEN** a file at `/src` and a file at `/src/a.py`, and a principal with read and delete on `/src` and `/src/`, and write on `/moved` and `/moved/`
- **WHEN** the principal moves `/src` to `/moved`
- **THEN** the file `/src` is now at `/moved`, and `/src/a.py` has not moved

#### Scenario: DirectorySlashLeavesSameNamedFile

- **GIVEN** a file at `/src` and a file at `/src/a.py`, and a principal with read and delete on `/src` and `/src/`, and write on `/moved` and `/moved/`
- **WHEN** the principal moves `/src/` to `/moved/`
- **THEN** `/src/a.py` is now at `/moved/a.py`, and the file `/src` has not moved

### Requirement: AbsolutePathsOnly

> Previously: a trailing slash was accepted on every path argument, so `write("/x/")` created a file whose path ends in a slash, which `lookup` then reported as a directory.

The VFS SHALL reject any path argument that is not **canonical**: it must begin with `"/"` and, after stripping at most one trailing `"/"` (the root `"/"` is exempt from stripping), it must equal `posixpath.normpath(path)`.
Any path containing `..`, `.` segments, or repeated slashes SHALL be rejected with `ValueError` immediately, before any permission check or storage access.

A single trailing `"/"` is permitted on an argument that can name a directory (`ListDirectoryContents`), so that directory-style arguments forwarded by `Session` (e.g. `cd` always appends `"/"`) are accepted.
An argument that only ever names a file (the path of `read`, `write`, `stat`, `delete`, `versions`, and `rollback`, each path of `stat_many`, and the source and destination of `copy`) SHALL reject a trailing `"/"` with `ValueError` before any permission check or storage access, so no file's path ends in a slash.

Relative path resolution remains the responsibility of the caller (e.g. `Session`).

Serves: vfs-errors-at-the-boundary

#### Scenario: RelativePathRejected

- **GIVEN** a VFS instance
- **WHEN** any operation is called with a path that does not begin with `"/"`
- **THEN** a `ValueError` is raised with a message indicating the path must be absolute

#### Scenario: DotDotPathRejected

- **GIVEN** a VFS instance
- **WHEN** any operation is called with a path containing `..` (e.g. `/public/../secret/x`)
- **THEN** a `ValueError` is raised before any permission check or storage access

#### Scenario: DoubleSlashRejected

- **GIVEN** a VFS instance
- **WHEN** any operation is called with a path containing repeated slashes (e.g. `/foo//bar`)
- **THEN** a `ValueError` is raised before any permission check or storage access

#### Scenario: TrailingSlashDirectoryArgAccepted

- **GIVEN** a VFS instance
- **WHEN** `list` or `search` is called with a directory-style path like `/src/`
- **THEN** the operation proceeds normally (a single trailing slash is not rejected)

#### Scenario: TrailingSlashFileArgRejected

- **GIVEN** a principal with write on `/`
- **WHEN** the principal writes to `/x/`
- **THEN** a `ValueError` is raised before any permission check or storage access, and no file exists at `/x/`

#### Scenario: AbsolutePathAccepted

- **GIVEN** a VFS instance
- **WHEN** any operation is called with a clean absolute path beginning with `"/"`
- **THEN** the operation proceeds normally (path is not rejected at the boundary)

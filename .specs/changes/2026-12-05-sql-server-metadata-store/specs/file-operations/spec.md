# Delta for File Operations

## MODIFIED Requirements

### Requirement: AbsolutePathsOnly

> Previously: a canonical path could hold NUL, a control character, a character that cannot be encoded as UTF-8, or a segment that ends with a space.

The VFS SHALL reject any path argument that is not **canonical**: it must begin with `"/"` and, after stripping at most one trailing `"/"` (the root `"/"` is exempt from stripping), it must equal `posixpath.normpath(path)`.
Any path containing `..`, `.` segments, or repeated slashes SHALL be rejected with `ValueError` immediately, before any permission check or storage access.
A path that holds the NUL character, or a character that cannot be encoded as UTF-8 (a lone surrogate), SHALL be rejected the same way, on every store, as POSIX forbids NUL in a path.
A path that holds a control character (U+0001 to U+001F) anywhere, or that has a segment ending with a space, SHALL raise `PathRefusedError` (`PathRefusedErrorClass`) before any permission check or storage access, on every store, as Windows forbids control characters in a file name and strips a trailing space from it.
POSIX allows these names, so the VFS refuses them as well-formed paths and does not reject them as malformed.
A single trailing `"/"` is not part of a segment, so `/src /` is rejected and `/src/` is not.

A single trailing `"/"` is permitted on an argument that can name a directory (`ListDirectoryContents`), so that directory-style arguments forwarded by `Session` (e.g. `cd` always appends `"/"`) are accepted.
An argument that only ever names a file (the path of `read`, `write`, `stat`, `delete`, `versions`, and `rollback`, each path of `stat_many`, and the source and destination of `copy`) SHALL reject a trailing `"/"` with `ValueError` before any permission check or storage access, so no file's path ends in a slash.

Relative path resolution remains the responsibility of the caller (e.g. `Session`).

Serves: run-on-approved-database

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

#### Scenario: NulInPathRejected

- **GIVEN** a principal with write on `/` over a SQLite, Postgres, SQL Server, or MongoDB metadata store
- **WHEN** the principal writes to `/a` followed by NUL and `b`
- **THEN** a `ValueError` that is not a `VFSError` is raised before any permission check or storage access, and no file exists

#### Scenario: UnencodablePathRejected

- **GIVEN** a principal with write on `/` over a SQLite, Postgres, SQL Server, or MongoDB metadata store
- **WHEN** the principal writes to `/a` followed by the lone surrogate U+D800
- **THEN** a `ValueError` that is not a `VFSError` is raised before any permission check or storage access, and no file exists

#### Scenario: ControlCharacterInPathRefused

- **GIVEN** a principal with write on `/` over a SQLite, Postgres, SQL Server, or MongoDB metadata store
- **WHEN** the principal writes to `/a` followed by a tab and `b`, and then to `/a` followed by a newline and `b`
- **THEN** each write raises `PathRefusedError` before any permission check or storage access, and no file exists

#### Scenario: SegmentEndingInSpaceRefused

- **GIVEN** a principal with write on `/` over a SQLite, Postgres, SQL Server, or MongoDB metadata store
- **WHEN** the principal writes to `/notes` (one trailing space), and then to `/d /a` (the directory segment `d` ends with a space)
- **THEN** each write raises `PathRefusedError` before any permission check or storage access, and no file exists

#### Scenario: GrantPrefixEndingInSpaceRefused

- **GIVEN** an admin principal A on `/` and a principal P, over a SQLite, Postgres, SQL Server, or MongoDB metadata store
- **WHEN** A grants P `read` on `/notes` (one trailing space)
- **THEN** `PathRefusedError` is raised before any permission check or storage access, and P holds no grant

#### Scenario: InnerSpaceAccepted

- **GIVEN** a principal with write on `/` over a SQLite, Postgres, SQL Server, or MongoDB metadata store
- **WHEN** the principal writes content X to `/my notes/a b.md`
- **THEN** the write creates the file, and a read of `/my notes/a b.md` returns X

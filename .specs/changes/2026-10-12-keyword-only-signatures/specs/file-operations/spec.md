# Delta for File Operations

## MODIFIED Requirements

### Requirement: BatchedStat

> Previously: the requirement restated the signature `VFS.stat_many(namespace_id, paths, *, principal_id)`.

`VFS.stat_many` and `Session.stat_many` SHALL return a mapping from path to `FileStat` that holds, for each requested path, exactly what `stat` returns for that path (`StatReportsCurrentSize`).
A requested path for which `stat` would raise `NotFoundError` or `PermissionDeniedError` SHALL be absent from the mapping and SHALL NOT make the call fail, so the result reveals nothing about a path the principal cannot read (access-control `InvisiblePruning`).
`Session.stat_many` SHALL resolve each path through `cwd`, and its mapping SHALL be keyed by the resolved paths.
A call with more paths than the configured maximum page size (`VFSConfig.page_max`) SHALL be refused with `ValueError` before any storage access.
`stat_many` SHALL NOT read the blob store.
Each `stat_many` call SHALL be one VFS operation (observability `OTelSpansOnAllOperations`).

Serves: calls-name-their-values

#### Scenario: BatchedStatMatchesStat

- **GIVEN** three files the principal may read
- **WHEN** the principal calls `stat_many` with their three paths
- **THEN** the mapping holds three entries, each equal to what `stat` returns for that path, and no blob store access occurs

#### Scenario: BatchedStatOmitsHiddenAndMissing

- **GIVEN** a readable file `/a.md`, a file `/secret/b.md` the principal may not read, and no file at `/missing.md`
- **WHEN** the principal calls `stat_many(["/a.md", "/secret/b.md", "/missing.md"])`
- **THEN** the call succeeds and the mapping holds only `/a.md`, the same mapping it returns when `/secret/b.md` does not exist

#### Scenario: BatchedStatIncludesTombstonedFile

- **GIVEN** a readable live file `/a.md` and a readable tombstoned file `/gone.md`
- **WHEN** the principal calls `stat_many(["/a.md", "/gone.md"])`
- **THEN** the mapping holds both, and `/gone.md` has `is_deleted` true and `size` 0, as `stat` reports it

#### Scenario: SessionBatchedStatResolvesPaths

- **GIVEN** a `Session` whose `cwd` is `/w/`, and readable files `/w/a.txt` and `/b.txt`
- **WHEN** `session.stat_many(["a.txt", "../b.txt"])` is called
- **THEN** the mapping is keyed by `/w/a.txt` and `/b.txt`

#### Scenario: BatchedStatTooManyPathsRefused

- **GIVEN** `VFSConfig.page_max` of 100
- **WHEN** `stat_many` is called with 101 paths, and separately with 100 paths
- **THEN** the first call raises `ValueError` with no storage access, and the second succeeds

### Requirement: PathLookup

> Previously: the requirement restated the signature `VFS.lookup(namespace_id, path, *, principal_id)`.

`VFS.lookup` and `Session.lookup` SHALL report what is at `path` for the principal, without raising for absence: a `FileStat` when a live file is there, a `DirectoryEntry` when a directory is there, and `None` when nothing the principal may see is there, except where `stat`'s permission denial applies (below).
A directory is at `path` when a live file's path lies beneath `path` in directory form; directories have no records of their own.
A path without a trailing `/` SHALL report the file when a live file holds that path, and otherwise the directory when one is there; a path with a trailing `/` SHALL report only a directory.
A file result SHALL follow `stat`: the same `FileStat`, and `PermissionDeniedError` where `stat` raises it; where `stat` raises `NotFoundError`, including a trash path the principal may not use, `lookup` SHALL return `None`.
Where `stat` raises `PermissionDeniedError` for a path without a trailing `/`, whether or not a file holds the path, `lookup` SHALL report the directory when the principal may read one at that path, and otherwise SHALL raise that error rather than return `None`.
A deleted file, whose current version is a tombstone, SHALL be reported as nothing, as `list` omits it.
A directory SHALL be reported only when the principal may read at least one live file beneath it (access-control `InvisiblePruning`), so a directory that holds only files the principal may not read looks missing; the root `/` and the trash root `/.trash/` are directories for every principal (`TrashPrefix`).
A non-canonical path SHALL raise `ValueError` before any permission check or storage access.
`lookup` SHALL need no metadata store method beyond the required members of the `MetadataStore` protocol (storage `MetadataStoreProtocol`), and SHALL NOT read the blob store.

Serves: calls-name-their-values

#### Scenario: LookupReportsFile

- **GIVEN** a file `/docs/a.md` whose current version holds 12 bytes, and a principal with read permission on `/docs/`
- **WHEN** the principal calls `lookup("/docs/a.md")`
- **THEN** the result is a `FileStat` equal to what `stat("/docs/a.md")` returns, with `size` 12

#### Scenario: LookupReportsDirectory

- **GIVEN** the file above
- **WHEN** the principal calls `lookup("/docs")` and `lookup("/docs/")`
- **THEN** each result is a `DirectoryEntry` with path `/docs/`

#### Scenario: LookupReportsNothing

- **GIVEN** no file at or beneath `/missing`, and a principal with read permission on `/`
- **WHEN** the principal calls `lookup("/missing")`
- **THEN** the result is `None` and no error is raised

#### Scenario: LookupDeletedFileIsNothing

- **GIVEN** a file `/d/x.txt` that was deleted, and no other file beneath `/d/`
- **WHEN** a principal with read permission calls `lookup("/d/x.txt")` and `lookup("/d/")`
- **THEN** both results are `None`

#### Scenario: LookupDeniedFileRaises

- **GIVEN** a file `/secret/a.md` and a principal with read permission on `/` and a rule on `/secret/` that holds no operations
- **WHEN** the principal calls `lookup("/secret/a.md")`
- **THEN** it raises `PermissionDeniedError`, as `stat` does

#### Scenario: LookupHiddenDirectoryIsNothing

- **GIVEN** the principal and file above, and no other file beneath `/secret/`
- **WHEN** the principal calls `lookup("/secret/")`
- **THEN** the result is `None`, the same as for a directory that does not exist

#### Scenario: LookupDeniedPathWithReadableDirectory

- **GIVEN** a file `/proj/a.txt`, and a principal whose only rule grants read on `/proj/`
- **WHEN** the principal calls `lookup("/proj")` and `lookup("/elsewhere")`
- **THEN** `lookup("/proj")` is a `DirectoryEntry` with path `/proj/`, and `lookup("/elsewhere")` raises `PermissionDeniedError`, as `stat` does

#### Scenario: LookupHiddenTrashEntryIsNothing

- **GIVEN** a file displaced from `/secret/plan.md` to `/.trash/<id>/plan.md`, and the principal above
- **WHEN** the principal calls `lookup` on `/.trash/<id>/plan.md`, on `/.trash/<id>/`, and on a trash path that does not exist
- **THEN** every result is `None`, and `lookup("/.trash/")` is a `DirectoryEntry`

#### Scenario: LookupFileWinsWithoutSlash

- **GIVEN** a file at `/a` and a file at `/a/b`
- **WHEN** a principal with read permission calls `lookup("/a")` and `lookup("/a/")`
- **THEN** `lookup("/a")` is the `FileStat` of `/a` and `lookup("/a/")` is a `DirectoryEntry` with path `/a/`

#### Scenario: LookupSlashMeansDirectory

- **GIVEN** a file at `/b` and nothing beneath `/b/`
- **WHEN** a principal with read permission calls `lookup("/b/")`
- **THEN** the result is `None`

#### Scenario: LookupRootIsADirectory

- **GIVEN** a namespace that holds no live file
- **WHEN** a principal calls `lookup("/")`
- **THEN** the result is a `DirectoryEntry` with path `/`

#### Scenario: LookupNonCanonicalPathRefused

- **GIVEN** any principal and namespace
- **WHEN** a principal calls `lookup("/docs/../a.md")`
- **THEN** `ValueError` is raised before any permission check or storage access

### Requirement: KeywordOnlyArguments

> Previously: only the optional arguments of a public `VFS` or `Session` method were keyword-only, and `VFS` methods took the namespace first and the path second, both by position.

A function or method of the public surface of the `vfs` package SHALL accept at most one argument by position, for its first parameter; every other parameter SHALL be keyword-only, so a caller names every value after the first.
The public surface is every function, method, and class constructor that the `vfs` package exports, and every method of the protocols that third-party stores and providers implement: `MetadataStore`, `BlobStore`, and `NativeTextSearch` (storage `MetadataStoreProtocol`, `BlobStoreProtocol`; search `NativeTextSearchCapability`), `ExecutionProvider` (execution `ExecutionProtocol`), and the FS-port (execution `FsPortContract`).
A `VFS` method that a `Session` method mirrors (session `SessionProxiesVFS`) SHALL take by position the same parameter as the `Session` method, if any, and SHALL take `namespace_id` and `principal_id` by keyword, so the two calls have the same form.
`copy` and `move` on `VFS` and `Session` SHALL take both `src` and `dst` by keyword.
Every method of a protocol that stores and providers implement SHALL take every parameter by keyword.
The injected verbs that sandboxed code calls (execution `ShellOperationsLayer`) are outside this rule: each keeps the positional arguments of the shell command it replicates.

Serves: calls-name-their-values, store-contract-by-name

#### Scenario: LeadingArgumentByPosition

- **GIVEN** a `Session` whose principal may write `/a.md`
- **WHEN** the principal calls `session.write("/a.md", data=b"text")`
- **THEN** the call writes a new version of `/a.md`

#### Scenario: PositionalOptionalArgumentRefused

- **GIVEN** a `Session` whose principal may read `/a.md`, which has two versions
- **WHEN** the principal calls `session.read("/a.md", 1)` with the optional `version_number` passed positionally
- **THEN** the call raises `TypeError` and reads nothing

#### Scenario: SecondArgumentRefusedByPosition

- **GIVEN** a VFS and a principal with read and write permission on `/`, and a file `/a.md`
- **WHEN** the principal calls `vfs.move("/a.md", "/b.md", namespace_id=namespace_id, principal_id=principal_id)` with the destination positional
- **THEN** the call raises `TypeError`, `/a.md` is unchanged, nothing is at `/b.md`, and no audit event is recorded

#### Scenario: VfsAndSessionShareLeadingArgument

- **GIVEN** a `Session` over a VFS, and a file `/a.md` that the session's principal may read
- **WHEN** the principal calls `vfs.read("/a.md", namespace_id=namespace_id, principal_id=principal_id)` and `session.read("/a.md")`
- **THEN** both calls return the same content

#### Scenario: NamespaceRefusedByPosition

- **GIVEN** a VFS and a principal with read permission on `/a.md`
- **WHEN** the principal calls `vfs.read(namespace_id, "/a.md", principal_id=principal_id)` with the namespace first and positional
- **THEN** the call raises `TypeError` and reads nothing

#### Scenario: ConstructorArgumentsByName

- **GIVEN** a VFS, a namespace, and a principal
- **WHEN** `Session(vfs, namespace_id, principal_id)` is called with three positional arguments, and then `Session(vfs, namespace_id=namespace_id, principal_id=principal_id)` is called
- **THEN** the first call raises `TypeError`, and the second returns a session whose `cwd` is `/`

# Delta for File Operations

## ADDED Requirements

### Requirement: PathRefusedErrorClass

A call whose paths are well-formed, but which the VFS refuses because of where a path lies or what it names, SHALL raise `PathRefusedError`.
Examples are a write into the trash prefix, a `cwd` in the trash prefix, a move of a directory into itself, a file argument that ends in `/`, and a search scope that names a file.
`PathRefusedError` SHALL be a subclass of both `VFSError` and `ValueError`, and the `vfs` package SHALL export it, so a caller can catch a refusal as either.
A malformed path or argument SHALL raise a `ValueError` that is not a `VFSError`.

Serves: operator-reads-standard-telemetry

#### Scenario: RefusalIsVfsErrorAndValueError

- **GIVEN** a principal with write on `/`
- **WHEN** the principal writes to `/.trash/a.md`
- **THEN** the call raises `vfs.PathRefusedError`, and the error is an instance of both `VFSError` and `ValueError`

#### Scenario: MalformedPathIsNotRefusal

- **GIVEN** a principal with read on `/`
- **WHEN** the principal reads `/a/../b.md`
- **THEN** the call raises a `ValueError` that is neither a `PathRefusedError` nor a `VFSError`

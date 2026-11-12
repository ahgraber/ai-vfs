# Delta for file-operations

## MODIFIED Requirements

### Requirement: KeywordOnlyArguments

> Previously: a `VFS` method that a `Session` method mirrored took `namespace_id` and `principal_id` by keyword, and a `Session` was constructed from a `VFS`, a namespace id, and a principal id.

A function or method of the public surface of the `vfs` package SHALL accept at most one argument by position, for its first parameter; every other parameter SHALL be keyword-only, so a caller names every value after the first.
The public surface is every function, method, and class constructor that the `vfs` package exports, and every method of the protocols that third-party stores and providers implement: `MetadataStore`, `BlobStore`, and `NativeTextSearch` (storage `MetadataStoreProtocol`, `BlobStoreProtocol`; search `NativeTextSearchCapability`), `ExecutionProvider` (execution `ExecutionProtocol`), and the FS-port (execution `FsPortContract`).
A call on a `Session` or an `AccessManager` SHALL take neither a namespace id nor a principal id for its caller: the object it is made on supplies both (access-control `HandleSeparation`).
`VFS.namespace` SHALL take the namespace id by keyword, and `Namespace.session` and `Namespace.access_manager` SHALL take the principal id by keyword.
`copy` and `move` SHALL take both `src` and `dst` by keyword.
Every method of a protocol that stores and providers implement SHALL take every parameter by keyword.
The injected verbs that sandboxed code calls (execution `ShellOperationsLayer`) are outside this rule: each keeps the positional arguments of the shell command it replicates.

Serves: identity-enters-at-one-point

<!-- modified-removes: VfsAndSessionShareLeadingArgument, NamespaceRefusedByPosition, ConstructorArgumentsByName -->

#### Scenario: LeadingArgumentByPosition

- **GIVEN** a `Session` whose principal may write `/a.md`
- **WHEN** the principal calls `session.write("/a.md", data=b"text")`
- **THEN** the call writes a new version of `/a.md`

#### Scenario: PositionalOptionalArgumentRefused

- **GIVEN** a `Session` whose principal may read `/a.md`, which has two versions
- **WHEN** the principal calls `session.read("/a.md", 1)` with the optional `version_number` passed positionally
- **THEN** the call raises `TypeError` and reads nothing

#### Scenario: SecondArgumentRefusedByPosition

- **GIVEN** a `Session` whose principal has read and write permission on `/`, and a file `/a.md`
- **WHEN** the principal calls `session.move("/a.md", "/b.md")` with both paths positional
- **THEN** the call raises `TypeError`, `/a.md` is unchanged, nothing is at `/b.md`, and no audit event is recorded

#### Scenario: OpenCallsTakeIdByName

- **GIVEN** an initialized `VFS`, a namespace, and a principal
- **WHEN** `vfs.namespace(namespace_id)` and `namespace.session(principal_id)` are called with the id positional, and then each is called with the id by keyword
- **THEN** each positional call raises `TypeError`, and the keyword calls return a `Namespace` and a `Session` whose `cwd` is `/`

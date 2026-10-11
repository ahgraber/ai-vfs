# Delta for Access Control

## MODIFIED Requirements

### Requirement: OperationGranularity

> Previously: the requirement and a scenario named the internal objects that `vfs.execute` does not construct when it refuses a run.

The system SHALL support the following operation types: read, write, delete, execute, and admin.
The admin operation SHALL grant permission management on the associated subtree.
The system SHALL enforce the `execute` permission at the `vfs.execute` entry point.
A principal that does not have `execute` permission on the provided `cwd` SHALL cause `vfs.execute` to raise `PermissionDeniedError` before the provider is resolved and before any code runs or any file is touched, consistent with every other VFS operation.
All other operation types (`read`, `write`, `delete`, `admin`) are unchanged.

Serves: specs-survive-refactors

#### Scenario: ReadOnlyPrincipal

- **GIVEN** a principal with only {read} operations
- **WHEN** the principal attempts a write
- **THEN** a PermissionDeniedError is raised

#### Scenario: ExecutePermissionEnforced

- **GIVEN** a principal with `{read, write}` but not `{execute}` on `/workspace/`
- **WHEN** `vfs.execute(code, namespace_id, principal_id=principal_id, provider_name="monty", cwd="/workspace/")` is called
- **THEN** `PermissionDeniedError` is raised, no code runs, and no file is touched

#### Scenario: ExecutePermissionStorable

- **GIVEN** an admin grants {execute} on /workspace/ to a principal
- **WHEN** the permission is persisted and queried
- **THEN** the {execute} operation is present in the stored operations set

### Requirement: InvisiblePruning

> Previously: the requirement and two scenarios used the metadata store's `check_permission` as the per-path reference decision.

The system SHALL exclude unauthorized paths from list and stat results.
An agent SHALL NOT be able to discover or reference paths it cannot read.
For any principal and any set of candidate paths, the visible subset produced by pruning SHALL equal the set of candidates for which the principal's read permission check passes (`PermissionCheck`).
The same rules, evaluated once for the whole candidate set or once per candidate, SHALL yield the same visible set.
The equivalence SHALL hold wherever pruning is evaluated, including inside a metadata store query that selects a page of list entries, child entries, search candidates, or search occurrences.
A file in the trash prefix (file-operations `TrashPrefix`) SHALL be visible to a principal if and only if the principal currently has read permission on the path the file owned before displacement, so a later change to the rules on that path applies to the file in the trash.
A permission rule whose path prefix lies in the trash prefix, which the VFS does not create, SHALL NOT affect the visibility of any file or the permission decision of any file operation, including a directory move.
Because that decision depends on the entry itself, an operation addressed to a trash path that the principal may not use SHALL fail exactly as one addressed to a trash path that does not exist, with `NotFoundError`, so the outcome never reveals which trash entries exist.

Serves: specs-survive-refactors

#### Scenario: ListExcludesUnauthorized

- **GIVEN** files /public/a.txt and /secret/b.txt exist
- **WHEN** a principal with read permission only on /public/ lists /
- **THEN** only /public/a.txt appears; /secret/b.txt is invisible

#### Scenario: SearchScopedToPermissions

- **GIVEN** files matching a search query exist in both /public/ and /secret/
- **WHEN** a principal with read permission only on /public/ searches
- **THEN** only matches in /public/ are returned

#### Scenario: AggregatePruningMatchesPerPathCheck

- **GIVEN** a principal with read on `/`, no operations on `/secret/`, and read on `/secret/shared/`, and 1000 candidate paths spread across those prefixes
- **WHEN** the candidates are pruned for a list or search
- **THEN** the visible set equals the set of candidates for which the read permission check individually passes, including `/secret/shared/*` and excluding every other `/secret/*`

#### Scenario: StorePrunedSearchMatchesPerPathCheck

- **GIVEN** the principal and grants above, and identical content at 1000 paths spread across those prefixes, on a store with and on a store without `NativeTextSearch`
- **WHEN** the principal runs GLOB and REGEX searches that match every path on both stores, and a FULLTEXT search that matches every path on the store with `NativeTextSearch`, and pages each to its last page
- **THEN** for each search the set of result paths equals the set of paths for which the read permission check individually passes

#### Scenario: TrashVisibilityFollowsFormerPath

- **GIVEN** a file displaced from `/secret/plan.md` to `/.trash/<id>/plan.md`, principal A with read on `/secret/`, and principal B with read on `/` and a rule on `/secret/` that holds no operations
- **WHEN** each principal lists `/.trash/` recursively
- **THEN** A sees `/.trash/<id>/plan.md` and B does not

#### Scenario: TrashSearchVisibilityFollowsFormerPath

- **GIVEN** the displaced file and principals above, with content that a REGEX query matches
- **WHEN** each principal searches `/.trash/` with that query
- **THEN** A receives the match at `/.trash/<id>/plan.md` and B receives no result for it

#### Scenario: HiddenTrashEntryIndistinguishableFromMissing

- **GIVEN** the displaced file and principal B above, and a trash path `/.trash/<other-id>/plan.md` that no file holds
- **WHEN** B stats, reads, lists versions of, or moves out each of the two trash paths
- **THEN** both attempts raise `NotFoundError` with the same message apart from the path

#### Scenario: StoredTrashRuleExposesNothing

- **GIVEN** the displaced file and principal B above, and a rule written directly to the metadata store that gives B read on `/.trash/`
- **WHEN** B searches `/.trash/` and stats `/.trash/<id>/plan.md`
- **THEN** the search returns no result for the entry and the stat raises `NotFoundError`

#### Scenario: TrashRootSpellingsDecideAlike

- **GIVEN** a principal holding every operation through rules written directly to the metadata store on `/.trash` and on `/.trash/`
- **WHEN** `require_permission` is called on `/.trash` and on `/.trash/` with each operation type
- **THEN** both paths get the same decision: `read` passes, and every other operation raises the same error

#### Scenario: TrashRuleIgnoredByDirectoryMove

- **GIVEN** a principal with read, write, and delete on `/`, a file at `/a/f.md`, and a rule written directly to the metadata store that gives the principal only read on `/.trash/`
- **WHEN** the principal moves `/a/` to `/`
- **THEN** the move succeeds and the file is at `/f.md`

# Delta for Access Control

## MODIFIED Requirements

### Requirement: InvisiblePruning

> Previously: the equivalence was stated for candidates pruned in memory; search pruned its whole scope in process before matching.

The system SHALL exclude unauthorized paths from list and stat results.
An agent SHALL NOT be able to discover or reference paths it cannot read.
For any principal and any set of candidate paths, the visible subset produced by pruning SHALL equal the set of candidates for which `check_permission(principal, namespace, path, "read")` is true — the same rules, evaluated once for the whole candidate set or once per candidate, SHALL yield the same visible set.
The equivalence SHALL hold wherever pruning is evaluated, including inside a metadata store query that selects a page of list entries, child entries, search candidates, or search occurrences.
A file in the trash prefix (file-operations `TrashPrefix`) SHALL be visible to a principal if and only if the principal has read permission on the path the file owned before displacement; a grant on `/.trash/` itself SHALL NOT make trash entries visible.
Because that decision depends on the entry itself, an operation addressed to a trash path that the principal may not use SHALL fail exactly as one addressed to a trash path that does not exist, with `NotFoundError`, so the outcome never reveals which trash entries exist.

Serves: work-bound-search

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
- **THEN** the visible set equals the set of candidates for which `check_permission` individually returns true, including `/secret/shared/*` and excluding every other `/secret/*`

#### Scenario: StorePrunedSearchMatchesPerPathCheck

- **GIVEN** the principal and grants above, and identical content at 1000 paths spread across those prefixes, on a store with and on a store without `NativeTextSearch`
- **WHEN** the principal runs GLOB and REGEX searches that match every path on both stores, and a FULLTEXT search that matches every path on the store with `NativeTextSearch`, and pages each to its last page
- **THEN** for each search the set of result paths equals the set of paths for which `check_permission` individually returns true

#### Scenario: TrashVisibilityFollowsFormerPath

- **GIVEN** a file displaced from `/secret/plan.md` to `/.trash/<id>/plan.md`, principal A with read on `/secret/`, and principal B with read on `/.trash/` but not on `/secret/`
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

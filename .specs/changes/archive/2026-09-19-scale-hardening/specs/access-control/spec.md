# Access Control — Delta Spec

> Change: `2026-09-19-scale-hardening`
> Date: 2026-09-19

## MODIFIED Requirements

### Requirement: InvisiblePruning

> Previously: carried a "Deferred (perf)" note that pruning called `check_permission` once per path; no equivalence contract existed for evaluating a principal's rules once over many candidates.

The system SHALL exclude unauthorized paths from list and stat results.
An agent SHALL NOT be able to discover or reference paths it cannot read.
For any principal and any set of candidate paths, the visible subset produced by pruning SHALL equal the set of candidates for which `check_permission(principal, namespace, path, "read")` is true — the same rules, evaluated once for the whole candidate set or once per candidate, SHALL yield the same visible set.
A file in the trash prefix (file-operations `TrashPrefix`) SHALL be visible to a principal if and only if the principal has read permission on the path the file owned before displacement; a grant on `/.trash/` itself SHALL NOT make trash entries visible.
Because that decision depends on the entry itself, an operation addressed to a trash path that the principal may not use SHALL fail exactly as one addressed to a trash path that does not exist, with `NotFoundError`, so the outcome never reveals which trash entries exist.

Serves: enterprise-scale-listing-and-search, no-accidental-clobber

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

#### Scenario: TrashVisibilityFollowsFormerPath

- **GIVEN** a file displaced from `/secret/plan.md` to `/.trash/<id>/plan.md`, principal A with read on `/secret/`, and principal B with read on `/.trash/` but not on `/secret/`
- **WHEN** each principal lists `/.trash/` recursively
- **THEN** A sees `/.trash/<id>/plan.md` and B does not

#### Scenario: HiddenTrashEntryIndistinguishableFromMissing

- **GIVEN** the displaced file and principal B above, and a trash path `/.trash/<other-id>/plan.md` that no file holds
- **WHEN** B stats, reads, lists versions of, or moves out each of the two trash paths
- **THEN** both attempts raise `NotFoundError` with the same message apart from the path

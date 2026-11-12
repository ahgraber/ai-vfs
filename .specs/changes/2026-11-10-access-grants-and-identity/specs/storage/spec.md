# Delta for storage

## ADDED Requirements

### Requirement: GrantRecordAndQueries

A stored grant SHALL hold, besides its principal, namespace, path prefix, and operations, its manager limit (the control right, the ceiling, and the self-grant setting of access-control `GrantManagerLimit`) and its grantor (access-control `RuleGrantor`), and every adapter SHALL return them as they were written.
The MetadataStore protocol SHALL remove one grant, named by its principal, namespace, and path prefix; it SHALL report whether a grant was removed, and it SHALL change nothing when no such grant is stored.
A caller SHALL be able to put a condition on storing or removing a grant: that no grant is stored for its principal, namespace, and path prefix, or that the stored grant is still the one the caller read.
A store or a removal whose condition does not hold SHALL change nothing and SHALL raise `ConflictError`.
The check of the condition and the write SHALL be one atomic step on every adapter, as `MetadataCASSemantics` states for a file's current version, so of two conditional callers that read the same grant, at most one succeeds.
The protocol SHALL list the grants of one namespace, selected by any combination of: a path prefix that the grant's prefix lies at or under, a path that the grant's prefix covers, a principal, and a grantor.
The listing SHALL be a collection query as `MetadataStoreProtocol` states for the others: it SHALL accept a page bound and an opaque position, return grants in a stable order from that position, and report whether more follow.
The protocol SHALL report whether a principal id names a stored principal and whether a namespace id names a stored namespace.
Every adapter in both backend families SHALL provide these; none is an optional capability.

Serves: bounded-grant-delegation, review-and-revoke-access, operator-manages-rules, identity-enters-at-one-point

#### Scenario: GrantLimitAndGrantorRoundTrip

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store
- **WHEN** a grant is written with operations `read`, the control right, a ceiling of `read` and `write`, self-grant allowed, and a grantor, and the principal's grants are read back
- **THEN** the grant read back holds the same operations, limit, and grantor

#### Scenario: GrantWithoutLimitOrGrantorRoundTrip

- **GIVEN** a SQLite, Postgres, or MongoDB metadata store
- **WHEN** a grant is written with operations `read`, no manager limit, and no grantor, and is read back
- **THEN** the grant read back holds no limit and no grantor

#### Scenario: GrantRemoved

- **GIVEN** stored grants for principal P on `/a/` and on `/a/b/` on each store
- **WHEN** the grant for P on `/a/b/` is removed
- **THEN** the removal is reported, the grant on `/a/` is still stored, and P's grants no longer include `/a/b/`

#### Scenario: RemoveAbsentGrantChangesNothing

- **GIVEN** a stored grant for principal P on `/a/` on each store
- **WHEN** a grant for P on `/b/` is removed
- **THEN** the store reports that nothing was removed, and the grant on `/a/` is unchanged

#### Scenario: ConditionalGrantWriteOneWins

- **GIVEN** a stored grant for principal P on `/a/` on each store, read by two callers
- **WHEN** both callers store a new grant for P on `/a/` at the same time, each on the condition that the stored grant is the one it read
- **THEN** one call succeeds, the other raises `ConflictError`, and the stored grant is that of the call that succeeded

#### Scenario: ConditionalGrantRemovalRefusedAfterChange

- **GIVEN** a stored grant for principal P on `/a/` on each store, read by a caller, and then replaced by another writer
- **WHEN** the caller removes the grant on the condition that the stored grant is the one it read
- **THEN** `ConflictError` is raised, and the replacing grant is still stored

#### Scenario: StoreOnlyWhileAbsent

- **GIVEN** no grant for principal P on `/a/` on each store
- **WHEN** two callers store a grant for P on `/a/` at the same time, each on the condition that none is stored
- **THEN** one call succeeds and the other raises `ConflictError`

#### Scenario: GrantsListedByPrefixAndGrantor

- **GIVEN** grants in namespace N on `/`, `/team/`, `/team/docs/`, and `/other/`, of which the one on `/team/docs/` has grantor M, and a grant on `/team/` in namespace O, on each store
- **WHEN** the grants of N are listed at or under `/team/`, then covering the path `/team/docs/a.md`, then with grantor M
- **THEN** the first listing holds the grants on `/team/` and `/team/docs/` of N only, the second holds those on `/`, `/team/`, and `/team/docs/`, and the third holds the grant on `/team/docs/`

#### Scenario: GrantListingPaged

- **GIVEN** 250 grants at or under `/team/` in one namespace on each store, and a page bound of 100
- **WHEN** the listing is paged to its end
- **THEN** the pages hold 100, 100, and 50 grants, each grant appears once, and only the last page reports that no more follow

#### Scenario: PrincipalAndNamespaceExistence

- **GIVEN** a stored principal P and a stored namespace N on each store
- **WHEN** the store is asked whether P, N, an unused principal id, and an unused namespace id exist
- **THEN** it reports that P and N exist and that the two unused ids do not

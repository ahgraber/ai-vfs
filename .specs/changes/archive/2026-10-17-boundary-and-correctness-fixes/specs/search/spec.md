# Delta for Search

## MODIFIED Requirements

### Requirement: FindSearchPredicates

> Previously: a modification-time bound with no timezone raised `TypeError` during the search.

The system SHALL support predicate-based metadata search matching on file name pattern, size range, modification time, and live/tombstone type.
Predicates are carried by the typed `find_predicates` argument of `VFS.search`, whose fields are independently optional and combined conjunctively.
A modification-time bound SHALL be timezone-aware (storage `TimestampsAreUtc`); a bound with no timezone SHALL raise `ValueError` before the search reads any file.
Richer typing (mime / content classification) is out of scope.

Serves: vfs-errors-at-the-boundary

#### Scenario: FindByNamePattern

- **GIVEN** files /src/main.py and /src/config.yaml
- **WHEN** a principal searches with find predicate name="\*.py"
- **THEN** only /src/main.py is returned

#### Scenario: FindBySizeRange

- **GIVEN** files with sizes 100, 5_000, and 50_000 bytes
- **WHEN** a principal calls find with `size_min=1_000` and `size_max=10_000`
- **THEN** only the 5_000-byte file is returned

#### Scenario: FindByModifiedTime

- **GIVEN** files written at t-2h, t-1d, and t-30d (t = now)
- **WHEN** a principal calls find with `mtime_after = t-24h`
- **THEN** only the t-2h file is returned

#### Scenario: FindByType

- **GIVEN** an existing live file and a tombstoned file
- **WHEN** a principal calls find with `type="file"`
- **THEN** only the live file is returned; the tombstone is excluded

#### Scenario: FindConjunctivePredicates

- **GIVEN** files /src/a.py (small, recent), /src/b.py (large, old), /data/c.txt (small, recent)
- **WHEN** a principal calls find with `name="*.py"` AND `size_max=10_000`
- **THEN** only /src/a.py is returned

#### Scenario: NaiveTimeBoundRefused

- **GIVEN** files under `/src/`
- **WHEN** a principal calls find with an `mtime_after` that has no timezone
- **THEN** `ValueError` is raised and no result is returned

#### Scenario: OffsetTimeBoundCompared

- **GIVEN** a file written at 10:00 UTC
- **WHEN** a principal calls find with `mtime_after` of 11:30 at offset +02:00 (09:30 UTC)
- **THEN** the file is returned

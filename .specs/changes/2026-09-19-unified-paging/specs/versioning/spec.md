# Delta for Versioning

## MODIFIED Requirements

### Requirement: VersionHistoryQuery

> Previously: `versions` returned a bare list, paged with a `before` version number, and gave no signal that older versions remained.

The system SHALL return version history newest-first, paged per file-operations `CollectionPaging`.
The history returned for a path SHALL be the complete history of the file that currently owns that path, including versions created while the file was at earlier paths.

Serves: one-paging-contract

#### Scenario: ListVersionsNewestFirst

- **GIVEN** a file with 5 versions
- **WHEN** a principal queries versions with limit=3
- **THEN** versions 5, 4, 3 are returned in that order

#### Scenario: HistoryVisibleUnderNewPath

- **GIVEN** a file with versions 1 through 4 written at `/a.md`, then moved to `/b.md`, then written once more
- **WHEN** a principal queries versions of `/b.md`
- **THEN** versions 5 through 1 are returned, and version 5 is the write made after the move

#### Scenario: HistoryPagedToEnd

- **GIVEN** a file with 5 versions
- **WHEN** a principal queries versions with limit=3 and then passes `next_cursor`
- **THEN** the first page holds versions 5, 4, 3 with a non-`None` `next_cursor`, and the second page holds versions 2, 1 with `next_cursor` `None`

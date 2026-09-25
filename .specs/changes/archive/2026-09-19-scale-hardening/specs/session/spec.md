# Session — Delta Spec

> Change: `2026-09-19-scale-hardening`
> Date: 2026-09-23

## ADDED Requirements

### Requirement: SessionListAll

`Session.list_all(path_prefix, recursive=False)` SHALL return every entry under `path_prefix` (resolved through `cwd`) that the principal may read, by following `list` cursors until the last page.
It SHALL return the same entries, in the same path order, as concatenating every page of `list` over the same scope, each exactly once, whatever the configured page size.
Its work is proportional to the scope, not to one page; callers that can act on a page SHALL use `list`.

Serves: enterprise-scale-listing-and-search

#### Scenario: ListAllSpansPages

- **GIVEN** five readable files under `/data/` and a list page size of 2
- **WHEN** a principal calls `session.list_all("/data/", recursive=True)`
- **THEN** all five files are returned once each, in path order

#### Scenario: ListAllExcludesUnreadable

- **GIVEN** files under `/data/public/` and `/data/secret/`, and a principal with read permission only on `/data/public/`
- **WHEN** the principal calls `session.list_all("/data/", recursive=True)`
- **THEN** only the `/data/public/` files are returned

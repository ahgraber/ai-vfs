# Proposal: Search work accounting

> Status: **parked**. Do not implement yet.
> Start this change when a deployment collects OpenTelemetry metrics from ai-vfs and an operator has a question this metric answers.
> Until then, the test suite's store spies enforce the search work bound, and `vfs.operation.duration` reports search cost in time.

## Intent

The unified-paging change makes search cost scale with the page and the query's selectivity, not with the scope (`work-bound-search`).
Its `vfs.search.candidates` metric was meant to show that in production, and was dropped on 2026-10-05 for three reasons:

- No deployment reads it: the library uses only the OpenTelemetry API, and nothing in the repository configures a `MeterProvider`.
- Its unit differs by search type: files examined for GLOB, FIND, and brute-force REGEX; contents verified for native REGEX; contents fetched for FULLTEXT.
  Values cannot be compared or added across search types.
- It misses real work: one content held by 1,000 files records 1, while the page reads up to 1,000 occurrence rows.

An operator who runs ai-vfs at scale needs to know which searches are expensive, why, and which resource they use.
Duration says how long a page took, but not whether the time went to metadata rows, stored text, occurrence expansion, or blob reads.

## User Stories

### Story: see-what-a-search-page-reads

As an operator running ai-vfs on a production stack, I want each search page to report the resources it read, in fixed units that mean the same thing for every search type, so that I can find expensive agent searches, tell a poorly selective query from shared content, and plan database capacity.

Ladders to `NORTH-STAR.md`: the operator who must answer what the agent did (who it's for), and one contract from local development to enterprise backends (principle 4, "Portable and embeddable").

## Scope

**In scope:**

- **observability** — `OTelMetrics`: per-page search work metrics with fixed units, labeled by search type.
  Each unit is recorded only on the paths that perform that work, so every backend reports every unit it uses (contract floor: a store without `NativeTextSearch` never reports stored text records).
  Candidate units, one histogram instrument each:
  - metadata rows read (file and version rows the page selects);
  - stored text records fetched (native REGEX and FULLTEXT);
  - occurrence rows read (expansion of a matching content to its visible files);
  - blob reads (brute-force REGEX).
- **observability** — `OTelSpansOnAllOperations`: the same per-page counts are attributes on the `vfs.search` span, so one slow search can be diagnosed from its trace.
- **search** — instrumentation points in the search pipeline; no change to search behavior or result contracts.

**Out of scope:**

- Search behavior, ordering, or paging.
- Configuring an exporter or `MeterProvider`; that stays the host application's choice.
- Metrics for other operations.

## Approach

Count at the store boundary, where the rows are read, not in the pipeline loops, so a later store or pipeline change cannot silently skip a unit.
Record once per page, after the page is assembled, with the attributes `vfs.namespace` and `vfs.search_type`, plus `error.type` on a page that fails.
Follow the conventions that `2026-10-11-operation-telemetry` sets for ai-vfs metrics: a failed page is recorded and classified by `error.type`, not by an outcome attribute, and units follow the OpenTelemetry semantic conventions.

## Open Questions

- Should the per-page freshness check (`count_search_stragglers`) be reported as its own unit?

## Resolved Questions

Decided with the user on 2026-10-05.

- Metric labels include `vfs.namespace`, as `vfs.operation.duration` already does.
  Removing a label later breaks the dashboards and alerts that group by it, so revisit before a deployment builds on it if namespace counts make the series too many.
- One histogram instrument per unit, not one histogram with a unit attribute.
  Each unit gets bucket boundaries that fit its range (blob reads per page are capped at 10; occurrence rows can reach thousands), and no query can add values of different units.
  The per-page counts are also span attributes, because a histogram aggregates across pages and cannot show which resources one slow page read.
- Native REGEX counts the stored text records the store fetched, not only those it verified: the metric measures cost, and the store reads each fetched record's full text.
  Results per fetched record still show how selective the index was.

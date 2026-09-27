# Delta for Observability

## MODIFIED Requirements

### Requirement: OTelMetrics

> Previously: the search candidate count recorded the size of the permission-pruned scope.

The system SHOULD emit OTel metrics: operation count (by operation, namespace), operation duration histogram, blob size histogram, and search candidate count.
The search candidate count SHOULD record, for each search page, the number of candidates examined to serve that page, so it measures the work of the page and not the size of the scope.

Serves: work-bound-search

#### Scenario: OperationCountMetric

- **GIVEN** 5 read operations and 3 write operations occur
- **WHEN** metrics are collected
- **THEN** vfs.operation.count shows 5 for read and 3 for write

#### Scenario: SearchCandidatesMeasurePageWork

- **GIVEN** 10,000 visible files of which a GLOB pattern selects all, and OTel enabled
- **WHEN** a principal requests one search page with `limit=10`
- **THEN** the recorded search candidate count for that page is at most one batch (100) and does not grow with the 10,000 files in scope

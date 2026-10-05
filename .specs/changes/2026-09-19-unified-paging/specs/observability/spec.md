# Delta for Observability

## MODIFIED Requirements

### Requirement: OTelMetrics

> Previously: the system also emitted a search candidate count, which recorded the size of the permission-pruned scope.

The system SHOULD emit OTel metrics: operation count (by operation, namespace), operation duration histogram, and blob size histogram.

Serves: metrics-mean-one-thing

#### Scenario: OperationCountMetric

- **GIVEN** 5 read operations and 3 write operations occur
- **WHEN** metrics are collected
- **THEN** vfs.operation.count shows 5 for read and 3 for write

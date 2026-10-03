# Delta for observability

## REMOVED Requirements

### Requirement: AuditLogStateChanges

Removed because: relocated to the `journal` capability as `JournalRecordsEveryStateChange`, which adds per-identity effects and the invocation identity.

### Requirement: AuditLogAppendOnly

Removed because: relocated to the `journal` capability as `JournalEntriesImmutable`.

### Requirement: AuditOTelCorrelation

Removed because: relocated to the `journal` capability as scenarios of `JournalRecordsEveryStateChange`.

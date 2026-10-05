# Proposal: Close the observability gaps

> Depends on `2026-09-19-unified-paging`, which modifies `OTelMetrics` and adds `list_children` paging. Apply this change after unified-paging is synced and archived; this change does not modify `OTelMetrics`.

## Intent

An operator who embeds ai-vfs must be able to answer what an agent did and where the time went.
The observability spec promises a trace span for every file operation, an audit event for every state change, and child spans inside a write.
The code falls short in five places:

- `VFS.list_children` creates no span and records no operation metric.
  Both sandboxes run `ls` through it, so an `execute` trace shows no entry for a listing, and dashboards do not count listings.
- `VFS.versions` on a path that no file owns returns an empty page before it records the operation metric, so history lookups of missing files are not counted.
  Superseded by unified-paging decision `VersionsOfMissingPathNotFound` (decided with the user on 2026-10-03): `versions` of a path no file owns raises `NotFoundError`, and a failed operation records no metric (`test_failure_records_no_metric[versions]`).
- The `vfs.write` span carries only the namespace, path, and principal.
  The `WriteSpanAttributes` scenario requires the version number, content hash, and blob size, and names the namespace attribute `vfs.namespace_id`, while every other scenario and the code use `vfs.namespace`.
- No store or provider creates a span, so the `ChildSpans` scenario (metadata, blob, and index steps as children of `vfs.write`) is not met.
  An operator cannot tell which backend makes a write slow.
- `run_gc` and `reindex` can run for minutes but create no span and record no metric.
- `create_namespace` writes no audit event, so the creation of a data boundary is not attributable.

## User Stories

### Story: trace-every-operation

As an operator embedding agents into a product, I want every VFS operation, including directory listings and maintenance runs, to appear in traces and operation metrics with the attributes the spec names, so that I can see what an agent did and where its time went.

Ladders to `NORTH-STAR.md` principle 2 (trust: every change is attributable) and principle 4 (one contract from local dev to enterprise backends).

### Story: see-inside-a-write

As an operator diagnosing a slow agent, I want the metadata, blob, and index steps of an operation to appear as child spans, so that I can tell which backend causes the delay.

Ladders to `NORTH-STAR.md` principle 4 (one contract across backends, so the same trace shape on every backend).

### Story: audited-namespace-creation

As an auditor of a shared deployment, I want the creation of each namespace recorded in the audit log with its creator, so that every new data boundary is attributable.

Ladders to `NORTH-STAR.md` principle 2 (trust: attributable, contained).

## Scope

In scope, in build order:

- **observability** — `OTelSpansOnAllOperations`: `list_children`, `run_gc`, and `reindex` spans; the corrected write-span attributes; child spans for store and provider calls. `AuditLogStateChanges`: namespace creation is audited.
- **implementation without a spec edit** — the operation metric for `list_children`, under the existing `OTelMetrics` requirement ("operation count by operation").
  The `versions` missing-path metric is superseded (see Intent).

Out of scope:

- Auditing principal creation.
  `create_principal` takes no acting principal, and a principal belongs to no namespace, while every audit event requires both.
  Recording it needs an API decision (an acting-principal parameter) and a schema decision (a namespace-less event); it is left for a later change.
- Spans for the short administrative calls (`grant`, `bootstrap_admin`, `create_namespace`, `create_principal`, `resolve_name`, `index_profile_migrate`, `index_profile_retire`, `repair_blob_registry`).
- Audit archival (`AuditLogAppendOnly` deferral).

## Approach

Add `list_children`, `run_gc`, and `reindex` spans with the same helper the other operations use.
Set the write-span attributes after the version is published.
Create child spans by instrumenting the store and provider instances the VFS holds, when OTel is enabled, so every backend produces the same span names without backend code.
Audit `create_namespace` with its `created_by` principal.

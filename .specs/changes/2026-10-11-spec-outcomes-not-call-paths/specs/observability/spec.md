# Delta for Observability

## MODIFIED Requirements

### Requirement: OTelSpansOnAllOperations

> Previously: the scenarios required a write to make a `metadata.get_file` call, `ls` to make a `vfs.list_children` call, and `ls -l` to make `vfs.list_children` and `vfs.stat_many` calls.

The system SHALL create an OTel span for every VFS operation (read, write, delete, stat, stat_many, lookup, require_permission, list, list_children, search, versions, rollback, copy, move, execute) and for every maintenance run (gc, reindex).
Operation spans SHALL carry the attributes vfs.namespace, vfs.path, and vfs.principal_id.
A stat_many span SHALL carry vfs.path as the common directory prefix of the requested paths.
A gc span SHALL carry vfs.namespace when the run is limited to one namespace; a reindex span SHALL carry vfs.namespace and vfs.path (the reindexed scope).
The `vfs.execute` span SHALL be the parent of the spans created by the file operations the executed code performs, so the invocation and its inner operations form one trace.
Each call an operation makes to the metadata store, the blob store, or the metadata store's `NativeTextSearch` capability while its span is open SHALL create a child span of that span, named `metadata.<method>`, `blob.<method>`, or `search.<method>`, so that every backend produces the same trace shape.
A maintenance run SHALL create no child spans, so that a run over many files stays one span.
A store or capability call made outside any operation or maintenance span SHALL create no span.

Serves: specs-survive-refactors

#### Scenario: WriteSpanAttributes

- **GIVEN** OTel is configured
- **WHEN** a write operation completes
- **THEN** a span named "vfs.write" exists with attributes vfs.path, vfs.namespace, vfs.principal_id, vfs.version_number, vfs.content_hash, vfs.blob_size_bytes

#### Scenario: ChildSpans

- **GIVEN** a write operation executes on a metadata store that exposes `NativeTextSearch`
- **WHEN** sub-operations occur (metadata store calls, blob.put, and the search indexing call search.index_text)
- **THEN** each sub-operation is a child span of the vfs.write span, or of the store call span that made it

#### Scenario: ChildSpansSameOnEveryBackend

- **GIVEN** OTel is configured and the metadata store is SQLite, PostgreSQL, or MongoDB
- **WHEN** a write operation completes
- **THEN** a child span whose name starts with "metadata." and a child span named "blob.put" exist under the "vfs.write" span, backends with the same optional capabilities produce the same "metadata.\*" child span names, and a backend without an optional capability produces no "metadata.\*" child span name that the others do not

#### Scenario: WriteWithoutCapabilityHasNoSearchSpan

- **GIVEN** OTel is configured and a metadata store without `NativeTextSearch`
- **WHEN** a write operation completes
- **THEN** no child span of the "vfs.write" span has a name that starts with "search."

#### Scenario: CopySpan

- **GIVEN** OTel is configured
- **WHEN** a copy operation completes
- **THEN** a span named "vfs.copy" exists carrying vfs.namespace, vfs.path, and vfs.principal_id attributes

#### Scenario: MoveSpan

- **GIVEN** OTel is configured
- **WHEN** a move operation completes
- **THEN** a span named "vfs.move" exists carrying vfs.namespace, vfs.path, and vfs.principal_id attributes

#### Scenario: ListChildrenSpan

- **GIVEN** OTel is configured
- **WHEN** a list_children call returns a page
- **THEN** a span named "vfs.list_children" exists carrying vfs.namespace, vfs.path (the listed directory), and vfs.principal_id attributes

#### Scenario: WriteIsOneTrace

- **GIVEN** OTel is configured and no parent span is active
- **WHEN** a write operation completes
- **THEN** every span it created, the permission check's store calls included, belongs to one trace whose only root is "vfs.write"

#### Scenario: CallsOutsideOperationsUntraced

- **GIVEN** OTel is configured
- **WHEN** a namespace and a principal are created
- **THEN** no span is created

#### Scenario: GcRunSpan

- **GIVEN** OTel is configured
- **WHEN** a gc run limited to namespace N completes
- **THEN** a span named "vfs.gc" exists carrying vfs.namespace = N, and it has no child spans

#### Scenario: ReindexSpan

- **GIVEN** OTel is configured
- **WHEN** a reindex of scope /docs/ in namespace N completes
- **THEN** a span named "vfs.reindex" exists carrying vfs.namespace = N and vfs.path = "/docs/", and it has no child spans

#### Scenario: ExecuteSpan

- **GIVEN** OTel is configured and the principal has execute permission on cwd
- **WHEN** an execute operation dispatches to a provider
- **THEN** a span named "vfs.execute" exists carrying vfs.namespace, vfs.path, and vfs.principal_id attributes

#### Scenario: ExecuteSpanParentsInnerOperations

- **GIVEN** OTel is configured and executed code performs a write
- **WHEN** the execution completes
- **THEN** the inner "vfs.write" span is a descendant of the "vfs.execute" span (same trace)

#### Scenario: ExecuteListingSpan

- **GIVEN** OTel is configured and executed bash code runs `ls /docs/`
- **WHEN** the execution completes
- **THEN** every "metadata.\*" span of the listing is made inside a VFS operation span that descends from the "vfs.execute" span

#### Scenario: ExecuteLongListingSpans

- **GIVEN** OTel is configured and executed bash code runs `ls -l /docs/` over a directory with files
- **WHEN** the execution completes
- **THEN** each "metadata.\*" span of the listing is made inside a VFS operation span that descends from the "vfs.execute" span

#### Scenario: StatManySpan

- **GIVEN** OTel is configured
- **WHEN** a stat_many call for `/docs/a.md` and `/docs/sub/b.md` completes
- **THEN** a span named "vfs.stat_many" exists carrying vfs.namespace, vfs.path = "/docs/", and vfs.principal_id attributes

#### Scenario: RequirePermissionSpan

- **GIVEN** OTel is configured
- **WHEN** a require_permission call for `/workspace/` completes
- **THEN** a span named "vfs.require_permission" exists carrying vfs.namespace, vfs.path = "/workspace/", and vfs.principal_id attributes, and the permission lookup is its child span

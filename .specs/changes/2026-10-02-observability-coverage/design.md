# Design: Close the observability gaps

## Context

- `vfs.observability.tracing` provides `vfs_span(operation, attrs, otel_enabled=...)`, which opens a span named `vfs.<operation>` with the given attributes, and `record_op(...)`, which adds to `vfs.operation.count` and `vfs.operation.duration`.
  Every traced `VFS` method uses both; `list_children`, `run_gc`, and `reindex` use neither.
- `otel_enabled` defaults to `True`.
  With no OTel SDK configured, the API tracer creates non-recording spans, so the per-call cost is small.
- The VFS holds one metadata store (`self._meta`), one blob store (`self._blob`, possibly a `CachedBlobStore` wrapper), and one search provider (`self._search`).
  The native text search capability is an object the metadata store returns from `native_text_search()`; SQLite and PostgreSQL build it once and return the same object.
- Code reaches the stores by type in two places: `isinstance(self._blob, CachedBlobStore)` in `VFS.close`/`repair_blob_registry`, and `type(self._meta).__name__` in a search error message.
  Tests also check store types and patch store methods on classes and instances.
- `AuditEvent.namespace_id` and `principal_id` are required (non-null columns).
  `create_namespace(display_name, created_by)` has both; `create_principal` has neither.

## Decisions

### MissingSpans

`list_children` opens `vfs_span("list_children", {namespace, path, principal})` around its body and records `record_op("list_children", ...)`.
`run_gc` opens `vfs_span("gc", ...)` with `vfs.namespace` only when a namespace is given, and records `record_op("gc", ...)`.
`reindex` opens `vfs_span("reindex", {namespace, path=scope})` and records `record_op("reindex", ...)`.
`versions` has no missing-path return: unified-paging `VersionsOfMissingPathNotFound` makes it raise `NotFoundError`, and a failed operation records no metric.

### WriteSpanAttributes

After `write` publishes its version, it sets `vfs.version_number`, `vfs.content_hash`, and `vfs.blob_size_bytes` on the span it holds (`span.set_attributes`); the span is `None` when OTel is disabled, so the call is guarded.
The spec scenario adopts the attribute name the code and the other scenarios already use (`vfs.namespace`).

### ChildSpansByInstanceInstrumentation

When `otel_enabled` is true, the VFS instruments the stores it holds at construction:

- For each coroutine method that the store's protocol declares (`MetadataStore`, `BlobStore`, and for the provider `SearchProvider.index`/`search`), the VFS sets an instance attribute that opens a span named `<prefix>.<method>` and awaits the method.
- The wrapper looks the method up on the store's class at call time (`inspect.getattr_static`, so a static method binds correctly), so a test that patches the class method still takes effect; a test that patches the instance attribute replaces the wrapper, which only loses the span.
- `VFS.initialize()` instruments the native text search capability, under the prefix `search`, after the store builds it.
- A call gets a span only inside a `vfs_span` that allows child spans (a context variable the span sets).
  Calls outside any operation (the administrative calls, `initialize`, `close`) start no trace of their own, and maintenance runs (`gc`, `reindex`) open their span with child spans off, so a run over many files stays one span.
- A `CachedBlobStore` is instrumented as the outer object; its inner store is not, so one blob call creates one span.

Because the VFS sets attributes on the existing objects instead of wrapping them in a proxy, `isinstance` checks, `type(...)` names, and attribute access keep working unchanged.
Only coroutine methods are wrapped; context managers (`transaction()`), async generators, and sync methods pass through.

- **Rationale:** one mechanism gives every backend the same span names, with no backend code, and keeps the store objects' identity.
- **Alternative rejected:** a proxy object around each store; it breaks `isinstance` and `type(...)` at the call sites and in tests.
- **Alternative rejected:** spans inside each backend; three implementations of the same instrumentation.
- **Alternative rejected:** explicit spans at each call site in `vfs.py`; the call sites number in the dozens and new ones would be missed.

`write` checks the permission inside its span, as the other file operations do, so the permission lookup is part of the write's trace.
`execute` keeps its permission check before the span: a denied execute runs no code and creates no span, as `ExecuteSpan` states.

### NamespaceCreationAudit

`create_namespace` appends one `AuditEvent(operation="create_namespace", namespace_id=ns.id, principal_id=created_by, detail={"display_name": ...})` after the namespace is stored, inside the same `transaction()` block, so a refused duplicate name (the `set_name` `ConflictError`) writes no event.
A dedicated helper `audit_namespace_creation` in `vfs.observability.audit` matches the other audit helpers.

## Risks

- **Span volume.**
  A traced deployment gets several child spans per operation (a write makes about six store calls), and a store method that calls another store method through `self` nests a second span (a subtree move adds one `metadata.rename_file` span per file).
  Mitigation: names are stable and low-cardinality; maintenance runs record no child spans; operators sample whole traces with the OTel SDK.
- **Instrumentation surprises in tests.**
  Tests that replace `vfs._meta` after construction get an uninstrumented store.
  Most unit fixtures run with `otel_enabled=False`, so only the observability, GC, and tier-retention suites and some PostgreSQL tests run instrumented.
  Mitigation: the observability suite covers SQLite, the blob cache wrapper, and the native index path; the integration suite covers PostgreSQL and MongoDB.
- **Half-created namespace on MongoDB.**
  MongoDB's `transaction()` is a no-op, so a failure of the audit append after `put_namespace` leaves the name and the namespace stored, as a failure of `put_namespace` after `set_name` already leaves the name.
  SQLite and PostgreSQL roll all three writes back together.
- **Event-loop overhead.**
  One extra coroutine frame per store call.
  Mitigation: measure suite time before and after; record it in the commit if it moves more than a few percent.

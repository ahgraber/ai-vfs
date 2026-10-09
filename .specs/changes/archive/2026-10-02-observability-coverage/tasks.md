# Tasks: Close the observability gaps

Apply after `2026-09-19-unified-paging` is synced and archived, or on top of it in the working tree; this change does not modify `OTelMetrics`.
Follow TDD inside each group: write the named test, see it fail, then make the implementation task pass it.
Tests live in `tests/unit/test_observability.py` unless named otherwise.

## 1. Missing spans and metrics

- [x] Test `test_list_children_span_and_metric` — evidence for `ListChildrenSpan` and `OperationCountMetric` (list_children is counted).
- [x] Test `test_versions_of_missing_path_records_metric` — evidence for `OperationCountMetric` on the missing-path return.
  Superseded and deleted by unified-paging `38b65d7`: `versions` of a missing path raises `NotFoundError`, and `test_failure_records_no_metric[versions]` covers the metric.
- [x] Test `test_gc_run_span` (namespace-limited and all-namespace runs) — evidence for `GcRunSpan`.
- [x] Test `test_reindex_span` — evidence for `ReindexSpan`.
- [x] Test `test_execute_listing_span_is_descendant` (just-bash `ls`) — evidence for `ExecuteListingSpan`.
- [x] Add the spans and metrics to `list_children`, `run_gc`, `reindex`, and the `versions` missing-path return.
  The `versions` missing-path return is superseded by unified-paging `38b65d7`.

## 2. Write-span attributes

- [x] Test `test_write_span_attributes` — evidence for `WriteSpanAttributes` (all six attributes).
- [x] Set the version number, content hash, and blob size on the write span after publish.

## 3. Child spans

- [x] Test `test_write_child_spans` — evidence for `ChildSpans` (metadata.get_file, blob.put, and a `search.*` indexing span under vfs.write).
- [x] Test `test_child_spans_on_native_index_write` — write-site: the native `index_text` path creates a `search.index_text` child span.
- [x] Test `test_child_spans_keep_store_types` — `isinstance` on the held stores and a class-level `patch.object` of a store method both still work when instrumented.
- [x] Test `test_no_child_spans_when_otel_disabled` — evidence for `NoOpWhenDisabled` (stores are not instrumented).
- [x] Integration test `tests/integration/test_observability_backends.py::test_write_child_spans_on_backend` parametrized over the PostgreSQL and MongoDB stores — evidence for `ChildSpansSameOnEveryBackend` (SQLite is covered by the unit test).
- [x] Implement instance instrumentation per design `ChildSpansByInstanceInstrumentation`.
- [x] Test `test_write_is_one_trace_with_one_root` — evidence for `WriteIsOneTrace` (the permission check runs inside the write span).
- [x] Test `test_calls_outside_an_operation_start_no_trace` — evidence for `CallsOutsideOperationsUntraced`.
- [x] Test `test_cached_blob_store_child_span` — write-site: the blob cache wrapper creates one `blob.put` span and still reads back.
- [x] Extend `test_gc_run_span` and `test_reindex_span` to assert no child spans — evidence for the maintenance-run clause.

## 4. Namespace-creation audit

- [x] Test `test_namespace_creation_audited` — evidence for `NamespaceCreationAudited`.
- [x] Test `test_refused_namespace_creation_not_audited` — evidence for `RefusedNamespaceCreationNotAudited`.
- [x] Add `audit_namespace_creation` and call it from `create_namespace` inside the transaction.

## 5. Verification

- [x] Run the full suite (`uv run pytest -n auto`), the integration legs, and `prek` on changed files; compare suite time with the pre-change baseline (37.7 s before, 39.8 s after; 1297 passed, 5 skipped; integration 236 passed).
- [x] Record the `list` metric before encoding its cursor, as `list_children`, `versions`, and `search` do (the 2026-10-07 test audit): `tests/unit/test_observability.py::TestOperationMetric::test_metric_recorded_before_the_cursor_is_encoded` over every operation `vfs.py` encodes a cursor for.

"""Tests for OTel tracing helpers and audit log."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from tests.otel_capture import captured_metrics, captured_spans, children_of, histogram_points, spans_named
from tests.vfs_world import admin_and_agent, self_admin

from vfs.models import AuditEvent
from vfs.observability.audit import audit, audit_execute, audit_write
from vfs.observability.tracing import (
    blob_histogram,
    op_counter,
    op_histogram,
    record_blob_size,
    record_op,
    record_search_candidates,
    search_candidate_histogram,
    vfs_span,
)
from vfs.paging import DEFAULT_PAGE_SIZE


class TestOTelTracing:
    """OTel tracing helpers."""

    def test_span_created_when_enabled(self):
        with patch("vfs.observability.tracing._tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)
            with vfs_span("write", {"path": "/a"}, otel_enabled=True) as span:
                assert span is not None
            mock_tracer.start_as_current_span.assert_called_once()
            assert mock_tracer.start_as_current_span.call_args[0][0] == "vfs.write"

    def test_no_span_when_disabled(self):
        with patch("vfs.observability.tracing._tracer") as mock_tracer:
            with vfs_span("write", {"path": "/a"}, otel_enabled=False) as span:
                assert span is None
            mock_tracer.start_as_current_span.assert_not_called()

    def test_metrics_counter_incremented(self):
        with patch.object(op_counter, "add") as mock_add:
            record_op("write", 10.0, {}, otel_enabled=True)
            mock_add.assert_called_once()
            args = mock_add.call_args[0]
            assert args[0] == 1
            assert args[1].get("vfs.operation") == "write"

    def test_metrics_duration_histogram_recorded(self):
        with patch.object(op_histogram, "record") as mock_record:
            record_op("write", 15.5, {}, otel_enabled=True)
            mock_record.assert_called_once()
            assert mock_record.call_args[0][0] == 15.5

    def test_metrics_blob_size_histogram_recorded(self):
        with patch.object(blob_histogram, "record") as mock_record:
            record_blob_size(1024, otel_enabled=True)
            mock_record.assert_called_once_with(1024)

    def test_search_candidate_count_recorded(self):
        with patch.object(search_candidate_histogram, "record") as mock_record:
            record_search_candidates(7, {"vfs.namespace": "ns1"}, otel_enabled=True)
            mock_record.assert_called_once()
            args = mock_record.call_args[0]
            assert args[0] == 7
            assert args[1].get("vfs.namespace") == "ns1"

    def test_search_candidate_count_no_op_when_disabled(self):
        with patch.object(search_candidate_histogram, "record") as mock_record:
            record_search_candidates(7, {"vfs.namespace": "ns1"}, otel_enabled=False)
            mock_record.assert_not_called()

    @pytest.mark.asyncio
    async def test_search_emits_candidate_count_metric(self, otel_vfs_instance):
        """End-to-end: VFS.search records the candidate histogram."""
        vfs = otel_vfs_instance
        ns, principal = await _agent_with(vfs, "metric", {"read", "write"})
        await vfs.write(ns.id, "/a.py", b"x", principal_id=principal.id)
        await vfs.write(ns.id, "/b.py", b"x", principal_id=principal.id)

        from vfs.models import SearchType

        with patch.object(search_candidate_histogram, "record") as mock_record:
            await vfs.search(ns.id, "*.py", scope="/", search_type=SearchType.GLOB, principal_id=principal.id)
        mock_record.assert_called_once()
        count, attrs = mock_record.call_args[0]
        assert count == 2
        assert attrs.get("vfs.namespace") == ns.id
        assert attrs.get("vfs.search_type") == "glob"

    @pytest.mark.asyncio
    async def test_search_candidates_measure_page_work(self, otel_vfs_instance):
        """SearchCandidatesMeasurePageWork: one GLOB page records at most one batch, whatever the scope size."""
        from tests.bulk_seed import seed_files

        from vfs.models import SearchType

        vfs = otel_vfs_instance
        ns, admin = await self_admin(vfs, {"read"}, admin_name="admin-page-work", namespace_name="ws-page-work")

        def search():
            return vfs.search(ns.id, "*.py", scope="/", search_type=SearchType.GLOB, principal_id=admin.id, limit=10)

        await seed_files(vfs._meta, ns.id, {f"/a-{i:05}.py": "h" for i in range(10_000)}, indexed=False)
        small_page, [small_scope] = await _page_and_candidate_points(search)
        await seed_files(vfs._meta, ns.id, {f"/b-{i:05}.py": "h" for i in range(10_000)}, indexed=False)
        large_page, [large_scope] = await _page_and_candidate_points(search)

        assert len(small_page.items) == len(large_page.items) == 10
        assert small_scope.count == large_scope.count == 1
        assert small_scope.sum <= DEFAULT_PAGE_SIZE
        assert large_scope.sum == small_scope.sum

    @pytest.mark.asyncio
    async def test_brute_force_regex_candidates_count_files_examined(self, otel_vfs_instance, monkeypatch):
        """SearchCandidatesMetric: a brute-force REGEX page records the files it examined, not the scope."""
        from tests.bulk_seed import seed_files

        from vfs.models import SearchType

        vfs = otel_vfs_instance
        monkeypatch.setattr(vfs._meta, "native_text_search", lambda: None)
        ns, admin = await self_admin(
            vfs, {"read", "write"}, admin_name="admin-brute-work", namespace_name="ws-brute-work"
        )
        written = await vfs.write(ns.id, "/a-0000.txt", b"needle\n", principal_id=admin.id)

        def search():
            return vfs.search(ns.id, "needle", scope="/", search_type=SearchType.REGEX, principal_id=admin.id, limit=2)

        await seed_files(
            vfs._meta, ns.id, {f"/a-{i:04}.txt": written.content_hash for i in range(1, 50)}, indexed=False
        )
        small_page, [small_scope] = await _page_and_candidate_points(search)
        await seed_files(vfs._meta, ns.id, {f"/b-{i:04}.txt": written.content_hash for i in range(500)}, indexed=False)
        large_page, [large_scope] = await _page_and_candidate_points(search)

        assert len(small_page.items) == len(large_page.items) == 2
        assert small_scope.count == large_scope.count == 1
        assert small_scope.sum <= DEFAULT_PAGE_SIZE
        assert large_scope.sum == small_scope.sum

    @pytest.mark.asyncio
    async def test_fulltext_candidates_count_contents_fetched(self, otel_vfs_instance):
        """SearchCandidatesMetric: a FULLTEXT page records the candidate contents it fetched, not the scope."""
        from tests.bulk_seed import seed_files
        from ulid import ULID

        from vfs.models import SearchType

        vfs = otel_vfs_instance
        nts = vfs._meta.native_text_search()
        if nts is None:
            pytest.skip("SQLite native text search unavailable")
        ns, admin = await self_admin(
            vfs, {"read"}, admin_name="admin-fulltext-work", namespace_name="ws-fulltext-work"
        )

        async def seed(prefix: str, count: int) -> None:
            contents = {f"/{prefix}-{i:03}.txt": f"{prefix}-hash-{i:03}" for i in range(count)}
            for i, content_hash in enumerate(contents.values()):
                await nts.index_text(str(ULID()), content_hash, nts.params_hash, f"xyzzy {prefix} {i}")
            await seed_files(vfs._meta, ns.id, contents, indexed=True)

        def search():
            return vfs.search(
                ns.id, "xyzzy", scope="/", search_type=SearchType.FULLTEXT, principal_id=admin.id, limit=2
            )

        await seed("a", 50)
        small_page, [small_scope] = await _page_and_candidate_points(search)
        await seed("b", 500)
        large_page, [large_scope] = await _page_and_candidate_points(search)

        assert len(small_page.items) == len(large_page.items) == 2
        assert small_scope.count == large_scope.count == 1
        assert small_scope.sum <= DEFAULT_PAGE_SIZE
        assert large_scope.sum == small_scope.sum

    @pytest.mark.asyncio
    async def test_native_regex_candidates_count_verified_not_fetched(self, otel_vfs_instance):
        """A native REGEX page records the candidates it verified, not the whole batch it fetched."""
        from tests.bulk_seed import seed_files
        from ulid import ULID

        from vfs.models import SearchType

        vfs = otel_vfs_instance
        nts = vfs._meta.native_text_search()
        if nts is None:
            pytest.skip("SQLite native text search unavailable")
        ns, admin = await self_admin(vfs, {"read"}, admin_name="admin-regex-work", namespace_name="ws-regex-work")
        contents = {f"/m-{i:03}.txt": f"hash-{i:03}" for i in range(100)}
        for i, content_hash in enumerate(contents.values()):
            await nts.index_text(str(ULID()), content_hash, nts.params_hash, f"xyzzy {i}")
        await seed_files(vfs._meta, ns.id, contents, indexed=True)

        page, [point] = await _page_and_candidate_points(
            lambda: vfs.search(ns.id, "xyzzy", scope="/", search_type=SearchType.REGEX, principal_id=admin.id, limit=2)
        )

        assert len(page.items) == 2
        # One matching line per content: the 2 results plus the look-ahead take 3 contents.
        assert point.count == 1
        assert point.sum == 3


async def _page_and_candidate_points(search):
    """Await ``search()`` with metrics captured; return its page and the candidate-count histogram points."""
    with captured_metrics() as reader:
        page = await search()
    return page, histogram_points(reader, "vfs.search.candidates")


class TestContextPropagation:
    """OTelContextPropagation: vfs spans inherit an active parent span's context.

    Uses the OTel SDK's `InMemorySpanExporter` so the parent-child relationship can be
    observed on finished spans. The proxy tracer created at `tracing.py` import time
    dispatches to whatever global provider is active, so installing a real SDK provider
    here is sufficient.
    """

    @pytest.mark.asyncio
    async def test_vfs_span_links_to_parent_span(self, otel_vfs_instance):
        from opentelemetry import trace as otel_trace

        vfs = otel_vfs_instance
        ns, principal = await _agent_with(vfs, "trace", {"read", "write"})

        with (
            captured_spans() as exporter,
            otel_trace.get_tracer("test").start_as_current_span("parent-span") as parent,
        ):
            parent_ctx = parent.get_span_context()
            assert parent_ctx.trace_id != 0, "parent span should have a real SDK trace_id"
            await vfs.write(ns.id, "/a.py", b"data", principal_id=principal.id)

        write_spans = spans_named(exporter, "vfs.write")
        assert write_spans, f"no vfs.write span captured; saw: {[s.name for s in exporter.get_finished_spans()]}"
        for s in write_spans:
            assert s.context.trace_id == parent_ctx.trace_id, (
                f"vfs.write trace_id={s.context.trace_id:x} != parent {parent_ctx.trace_id:x}"
            )
            assert s.parent is not None, "vfs.write should have a parent context"
            assert s.parent.span_id == parent_ctx.span_id, "vfs.write parent span_id should match the outer span"

    def test_no_error_when_otel_not_configured(self):
        # Should not raise even without an SDK
        with vfs_span("read", {}, otel_enabled=True):
            pass
        record_op("read", 1.0, {}, otel_enabled=True)
        record_blob_size(100, otel_enabled=True)


class TestAuditLog:
    """Audit log helper."""

    @pytest.mark.asyncio
    async def test_audit_write_creates_event(self):
        mock_store = AsyncMock()
        await audit_write(
            mock_store,
            namespace_id="ns1",
            principal_id="p1",
            path="/a.py",
            version_id="v1",
            content_hash="h1",
            size=1,
            audit_log_enabled=True,
        )
        mock_store.append_audit_event.assert_awaited_once()
        event = mock_store.append_audit_event.call_args[0][0]
        assert event.operation == "write"

    def test_no_audit_read_helper(self):
        """Reads are not audited — no audit_read function exists."""
        import vfs.observability.audit as audit_mod

        assert not hasattr(audit_mod, "audit_read")

    @pytest.mark.asyncio
    async def test_audit_execute_records_success(self):
        mock_store = AsyncMock()
        await audit_execute(
            mock_store,
            namespace_id="ns1",
            principal_id="p1",
            path="/",
            provider="monty",
            success=True,
            audit_log_enabled=True,
        )
        event = mock_store.append_audit_event.call_args[0][0]
        assert event.operation == "execute"
        assert event.path == "/"
        assert event.detail["provider"] == "monty"
        assert event.detail["outcome"] == "success"
        assert "error_type" not in event.detail

    @pytest.mark.asyncio
    async def test_audit_execute_records_failure_with_error_type(self):
        mock_store = AsyncMock()
        await audit_execute(
            mock_store,
            namespace_id="ns1",
            principal_id="p1",
            path="/work",
            provider="just-bash",
            success=False,
            error_type="nonzero_exit",
            audit_log_enabled=True,
        )
        event = mock_store.append_audit_event.call_args[0][0]
        assert event.operation == "execute"
        assert event.detail["outcome"] == "failure"
        assert event.detail["error_type"] == "nonzero_exit"

    @pytest.mark.asyncio
    async def test_trace_id_in_audit(self):
        """Active OTel span → trace_id populated."""
        mock_store = AsyncMock()
        event = AuditEvent(
            event_id="e1",
            timestamp=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
            namespace_id="ns1",
            principal_id="p1",
            operation="write",
        )
        with patch("vfs.observability.audit._current_trace_id", return_value="abc123"):
            await audit(mock_store, event, audit_log_enabled=True)
        stored = mock_store.append_audit_event.call_args[0][0]
        assert stored.trace_id == "abc123"

    @pytest.mark.asyncio
    async def test_no_trace_id_without_context(self):
        mock_store = AsyncMock()
        event = AuditEvent(
            event_id="e1",
            timestamp=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
            namespace_id="ns1",
            principal_id="p1",
            operation="write",
        )
        # No span active → trace_id from _current_trace_id is None
        await audit(mock_store, event, audit_log_enabled=True)
        stored = mock_store.append_audit_event.call_args[0][0]
        assert stored.trace_id is None

    @pytest.mark.asyncio
    async def test_audit_disabled(self):
        mock_store = AsyncMock()
        await audit_write(
            mock_store,
            namespace_id="ns1",
            principal_id="p1",
            path="/a.py",
            version_id="v1",
            content_hash="h1",
            size=1,
            audit_log_enabled=False,
        )
        mock_store.append_audit_event.assert_not_awaited()


class TestSpanAttributes:
    """Verify every VFS public method opens a span carrying namespace, path, and principal_id."""

    @pytest.mark.asyncio
    async def test_all_vfs_operations_carry_principal_id_on_spans(self, otel_vfs_instance):
        from collections import defaultdict

        vfs = otel_vfs_instance
        ns, principal = await _agent_with(vfs, "span", {"read", "write", "delete", "execute"})
        # Pre-populate state required by read/list/stat/delete/copy/move/versions/rollback/search.
        await vfs.write(ns.id, "/a.py", b"v1", principal_id=principal.id)
        await vfs.write(ns.id, "/a.py", b"v2", principal_id=principal.id)

        captured: list[tuple[str, dict]] = []

        def _capture(name, attributes=None, **kwargs):
            captured.append((name, dict(attributes or {})))
            from unittest.mock import MagicMock

            cm = MagicMock()
            cm.__enter__ = MagicMock(return_value=MagicMock())
            cm.__exit__ = MagicMock(return_value=False)
            return cm

        with patch("vfs.observability.tracing._tracer.start_as_current_span", side_effect=_capture):
            # Drive every public VFS method that opens a span.
            await vfs.stat(ns.id, "/a.py", principal_id=principal.id)
            await vfs.list(ns.id, "/", principal_id=principal.id, recursive=True)
            await vfs.write(ns.id, "/b.py", b"new", principal_id=principal.id)
            await vfs.read(ns.id, "/a.py", principal_id=principal.id)
            await vfs.copy(ns.id, "/a.py", "/copy_dst.py", principal_id=principal.id)
            await vfs.move(ns.id, "/b.py", "/move_dst.py", principal_id=principal.id)
            await vfs.versions(ns.id, "/a.py", principal_id=principal.id)
            await vfs.rollback(ns.id, "/a.py", 1, principal_id=principal.id)
            await vfs.delete(ns.id, "/a.py", principal_id=principal.id)
            from vfs.models import SearchType

            await vfs.search(ns.id, "*.py", scope="/", search_type=SearchType.GLOB, principal_id=principal.id)

            # Drive vfs.execute with a fake provider so no optional extra is needed.
            from vfs.execution import registry
            from vfs.protocols.execution import ExecutionResult

            class _FakeProvider:
                async def execute(self, code, fs_ops, fs_port, resource_limits):  # noqa: ARG002
                    return ExecutionResult(success=True, output=None)

            with patch.object(registry, "resolve_execution_provider", return_value=_FakeProvider()):
                await vfs.execute("noop", ns.id, principal_id=principal.id, provider_name="fake", cwd="/")

        # Group captured spans by operation name.
        by_op: dict[str, list[dict]] = defaultdict(list)
        for name, attrs in captured:
            by_op[name].append(attrs)

        expected_ops = {
            "vfs.stat",
            "vfs.list",
            "vfs.write",
            "vfs.read",
            "vfs.copy",
            "vfs.move",
            "vfs.versions",
            "vfs.rollback",
            "vfs.delete",
            "vfs.search",
            "vfs.execute",
        }
        missing = expected_ops - set(by_op)
        assert not missing, f"VFS ops missing span coverage: {missing}"

        for op in expected_ops:
            for attrs in by_op[op]:
                assert attrs.get("vfs.namespace") == ns.id, f"{op} missing/wrong namespace attr"
                assert "vfs.path" in attrs, f"{op} missing path attr"
                assert attrs.get("vfs.principal_id") == principal.id, (
                    f"{op} missing or wrong principal_id attr: {attrs}"
                )


class _FakeExecProvider:
    """Minimal ExecutionProvider for observability tests (no optional extra needed).

    When ``inner_write`` is set, ``execute`` performs a write through the injected
    ``FsOperations`` so an inner ``vfs.write`` span/audit event is produced.
    """

    def __init__(self, inner_write: str | None = None):
        self._inner_write = inner_write

    async def execute(self, code, fs_ops, fs_port, resource_limits):  # noqa: ARG002
        from vfs.protocols.execution import ExecutionResult

        if self._inner_write is not None:
            await fs_ops.write(self._inner_write, b"data")
        return ExecutionResult(success=True, output=None)


def _spy_audit(vfs):
    """Wrap the store's append_audit_event with a capturing spy; return the events list."""
    events: list = []
    original = vfs._meta.append_audit_event

    async def _spy(event):
        events.append(event)
        return await original(event)

    vfs._meta.append_audit_event = _spy
    return events


async def _agent_with(vfs, ns_name, perms):
    """Create namespace ``ns_name`` whose agent holds ``perms`` on ``/``; return ``(ns, agent)``."""
    ns, _, agent = await admin_and_agent(
        vfs, perms, namespace_name=ns_name, admin_name=f"admin-{ns_name}", agent_name=f"agent-{ns_name}"
    )
    return ns, agent


@pytest.mark.asyncio
async def test_write_audit_event_records_content_hash_and_size(vfs_instance):
    """WriteAudited: the event carries path, version_id, and content_hash and size in detail."""
    ns, agent = await _agent_with(vfs_instance, "writeaudit", {"read", "write"})
    events = _spy_audit(vfs_instance)

    version = await vfs_instance.write(ns.id, "/a.txt", b"hello", principal_id=agent.id)

    [event] = [e for e in events if e.operation == "write"]
    assert (event.path, event.version_id) == ("/a.txt", version.id)
    assert event.detail == {"content_hash": version.content_hash, "size": 5}


class TestExecuteObservabilityContract:
    """OTelSpansOnAllOperations + AuditLogStateChanges for vfs.execute."""

    @pytest.mark.asyncio
    async def test_execute_span_parents_inner_write(self, otel_vfs_instance):
        """ExecuteSpanParentsInnerOperations: the inner vfs.write span is a descendant."""
        from vfs.execution import registry

        with captured_spans() as exporter:
            vfs = otel_vfs_instance
            ns, agent = await _agent_with(vfs, "exectrace", {"read", "write", "execute"})
            with patch.object(
                registry, "resolve_execution_provider", return_value=_FakeExecProvider(inner_write="/inner.txt")
            ):
                await vfs.execute("noop", ns.id, principal_id=agent.id, provider_name="fake", cwd="/")

            finished = exporter.get_finished_spans()
            exec_spans = [s for s in finished if s.name == "vfs.execute"]
            write_spans = [s for s in finished if s.name == "vfs.write"]
            assert exec_spans and write_spans
            exec_span = exec_spans[0]
            assert any(w.context.trace_id == exec_span.context.trace_id for w in write_spans)
            assert any(w.parent is not None and w.parent.span_id == exec_span.context.span_id for w in write_spans), (
                "inner vfs.write should be a child of the vfs.execute span"
            )

    @pytest.mark.asyncio
    async def test_execute_creates_no_span_when_otel_disabled(self, otel_vfs_instance):
        """NoOpWhenDisabled for execute: no span, no error."""
        from vfs.execution import registry

        vfs = otel_vfs_instance
        vfs._config.otel_enabled = False
        ns, agent = await _agent_with(vfs, "execnoop", {"read", "write", "execute"})

        captured: list[str] = []

        def _capture(name, attributes=None, **kwargs):
            captured.append(name)
            from unittest.mock import MagicMock

            cm = MagicMock()
            cm.__enter__ = MagicMock(return_value=MagicMock())
            cm.__exit__ = MagicMock(return_value=False)
            return cm

        with (
            patch("vfs.observability.tracing._tracer.start_as_current_span", side_effect=_capture),
            patch.object(registry, "resolve_execution_provider", return_value=_FakeExecProvider()),
        ):
            result = await vfs.execute("noop", ns.id, principal_id=agent.id, provider_name="fake", cwd="/")

        assert result.success is True
        assert "vfs.execute" not in captured

    @pytest.mark.asyncio
    async def test_execute_and_inner_write_share_trace_and_both_audited(self, otel_vfs_instance):
        """ExecuteInnerWritesIndependentlyAudited: write + execute events, one shared trace_id."""
        from vfs.execution import registry

        with captured_spans():
            vfs = otel_vfs_instance
            ns, agent = await _agent_with(vfs, "execaudit", {"read", "write", "execute"})
            events = _spy_audit(vfs)
            with patch.object(
                registry, "resolve_execution_provider", return_value=_FakeExecProvider(inner_write="/inner.txt")
            ):
                await vfs.execute("noop", ns.id, principal_id=agent.id, provider_name="fake", cwd="/")

            exec_events = [e for e in events if e.operation == "execute"]
            write_events = [e for e in events if e.operation == "write"]
            assert len(exec_events) == 1
            assert write_events, "the inner write must be audited independently"
            assert exec_events[0].trace_id is not None
            assert write_events[0].trace_id == exec_events[0].trace_id

    @pytest.mark.asyncio
    async def test_execute_permission_denial_not_audited(self, otel_vfs_instance):
        """An execute-permission denial raises and audits nothing (no code ran)."""
        from vfs.errors import PermissionDeniedError
        from vfs.execution import registry

        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "execdeny", {"read", "write"})  # no execute
        events = _spy_audit(vfs)
        with (
            patch.object(registry, "resolve_execution_provider", return_value=_FakeExecProvider()),
            pytest.raises(PermissionDeniedError),
        ):
            await vfs.execute("noop", ns.id, principal_id=agent.id, provider_name="fake", cwd="/")
        assert not [e for e in events if e.operation == "execute"]

    @pytest.mark.asyncio
    async def test_execute_not_audited_when_disabled(self, otel_vfs_instance):
        """No execute audit event is persisted when audit_log_enabled is False."""
        from vfs.execution import registry

        vfs = otel_vfs_instance
        vfs._config.audit_log_enabled = False
        ns, agent = await _agent_with(vfs, "execauditoff", {"read", "write", "execute"})
        events = _spy_audit(vfs)
        with patch.object(registry, "resolve_execution_provider", return_value=_FakeExecProvider()):
            await vfs.execute("noop", ns.id, principal_id=agent.id, provider_name="fake", cwd="/")
        assert not [e for e in events if e.operation == "execute"]


class TestCopyMoveAudit:
    """Copy and move emit audit events."""

    @pytest.mark.asyncio
    async def test_copy_audited(self, otel_vfs_instance):
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "copyaud", {"read", "write", "delete"})
        await vfs.write(ns.id, "/src.txt", b"x", principal_id=agent.id)
        events = _spy_audit(vfs)
        new_ver = await vfs.copy(ns.id, "/src.txt", "/dst.txt", principal_id=agent.id)
        copy_events = [e for e in events if e.operation == "copy"]
        assert len(copy_events) == 1
        assert copy_events[0].path == "/dst.txt"
        assert copy_events[0].version_id == new_ver.id
        assert copy_events[0].detail.get("src_path") == "/src.txt"

    @pytest.mark.asyncio
    async def test_single_file_move_audited(self, otel_vfs_instance):
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "moveaud", {"read", "write", "delete"})
        await vfs.write(ns.id, "/src.txt", b"x", principal_id=agent.id)
        source = await vfs.stat(ns.id, "/src.txt", principal_id=agent.id)
        events = _spy_audit(vfs)
        await vfs.move(ns.id, "/src.txt", "/dst.txt", principal_id=agent.id)
        move_events = [e for e in events if e.operation == "move"]
        assert len(move_events) == 1
        assert move_events[0].path == "/dst.txt"
        assert move_events[0].version_id is None
        assert move_events[0].detail == {
            "moved": [{"file_id": source.id, "src": "/src.txt", "dst": "/dst.txt"}],
            "displaced": [],
            "replace": False,
        }

    @pytest.mark.asyncio
    async def test_replace_move_audits_displaced_occupant(self, otel_vfs_instance):
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "moveaudreplace", {"read", "write", "delete"})
        await vfs.write(ns.id, "/src.txt", b"source", principal_id=agent.id)
        await vfs.write(ns.id, "/dst.txt", b"occupant", principal_id=agent.id)
        source = await vfs.stat(ns.id, "/src.txt", principal_id=agent.id)
        occupant = await vfs.stat(ns.id, "/dst.txt", principal_id=agent.id)
        events = _spy_audit(vfs)

        await vfs.move(ns.id, "/src.txt", "/dst.txt", principal_id=agent.id, replace=True)

        move_events = [e for e in events if e.operation == "move"]
        assert len(move_events) == 1
        assert move_events[0].detail == {
            "moved": [{"file_id": source.id, "src": "/src.txt", "dst": "/dst.txt"}],
            "displaced": [
                {
                    "file_id": occupant.id,
                    "former_path": "/dst.txt",
                    "trash_path": f"/.trash/{occupant.id}/dst.txt",
                }
            ],
            "replace": True,
        }

    @pytest.mark.asyncio
    async def test_subtree_move_single_event_lists_all_files(self, otel_vfs_instance):
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "moveaudtree", {"read", "write", "delete"})
        await vfs.write(ns.id, "/src/a.txt", b"a", principal_id=agent.id)
        await vfs.write(ns.id, "/src/nested/b.txt", b"b", principal_id=agent.id)
        source_a = await vfs.stat(ns.id, "/src/a.txt", principal_id=agent.id)
        source_b = await vfs.stat(ns.id, "/src/nested/b.txt", principal_id=agent.id)
        events = _spy_audit(vfs)

        await vfs.move(ns.id, "/src/", "/dst/", principal_id=agent.id)

        move_events = [e for e in events if e.operation == "move"]
        assert len(move_events) == 1
        assert move_events[0].path == "/dst/"
        assert sorted(move_events[0].detail["moved"], key=lambda item: item["src"]) == [
            {"file_id": source_a.id, "src": "/src/a.txt", "dst": "/dst/a.txt"},
            {
                "file_id": source_b.id,
                "src": "/src/nested/b.txt",
                "dst": "/dst/nested/b.txt",
            },
        ]
        assert move_events[0].detail["displaced"] == []
        assert move_events[0].detail["replace"] is False

    @pytest.mark.asyncio
    async def test_subtree_replace_move_audits_every_displaced_occupant(self, otel_vfs_instance):
        """AuditLogStateChanges: one subtree move event lists each moved file and each displaced occupant.

        The live occupant needs ``replace``; the tombstoned occupant is displaced without it,
        and both appear in the same event with their former and trash paths.
        """
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "moveaudtreereplace", {"read", "write", "delete"})
        await vfs.write(ns.id, "/src/a.txt", b"a", principal_id=agent.id)
        await vfs.write(ns.id, "/src/b.txt", b"b", principal_id=agent.id)
        await vfs.write(ns.id, "/dst/a.txt", b"live occupant", principal_id=agent.id)
        await vfs.write(ns.id, "/dst/b.txt", b"tombstoned occupant", principal_id=agent.id)
        await vfs.delete(ns.id, "/dst/b.txt", principal_id=agent.id)
        source_a = await vfs.stat(ns.id, "/src/a.txt", principal_id=agent.id)
        source_b = await vfs.stat(ns.id, "/src/b.txt", principal_id=agent.id)
        live = await vfs._meta.get_file(ns.id, "/dst/a.txt")
        tombstoned = await vfs._meta.get_file(ns.id, "/dst/b.txt")
        events = _spy_audit(vfs)

        await vfs.move(ns.id, "/src/", "/dst/", principal_id=agent.id, replace=True)

        [event] = [e for e in events if e.operation == "move"]
        assert event.path == "/dst/"
        assert sorted(event.detail["moved"], key=lambda item: item["src"]) == [
            {"file_id": source_a.id, "src": "/src/a.txt", "dst": "/dst/a.txt"},
            {"file_id": source_b.id, "src": "/src/b.txt", "dst": "/dst/b.txt"},
        ]
        assert sorted(event.detail["displaced"], key=lambda item: item["former_path"]) == [
            {"file_id": live.id, "former_path": "/dst/a.txt", "trash_path": f"/.trash/{live.id}/a.txt"},
            {
                "file_id": tombstoned.id,
                "former_path": "/dst/b.txt",
                "trash_path": f"/.trash/{tombstoned.id}/b.txt",
            },
        ]
        assert event.detail["replace"] is True

    @pytest.mark.asyncio
    async def test_restore_from_trash_audited_as_a_move(self, otel_vfs_instance):
        """AuditLogStateChanges: restoring a trash entry is one move event from its trash path."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "moveaudrestore", {"read", "write", "delete"})
        await vfs.write(ns.id, "/src.txt", b"source", principal_id=agent.id)
        await vfs.write(ns.id, "/dst.txt", b"occupant", principal_id=agent.id)
        occupant = await vfs.stat(ns.id, "/dst.txt", principal_id=agent.id)
        await vfs.move(ns.id, "/src.txt", "/dst.txt", principal_id=agent.id, replace=True)
        trash_path = f"/.trash/{occupant.id}/dst.txt"
        events = _spy_audit(vfs)

        await vfs.move(ns.id, trash_path, "/restored.txt", principal_id=agent.id)

        move_events = [e for e in events if e.operation == "move"]
        assert len(move_events) == 1
        assert move_events[0].path == "/restored.txt"
        assert move_events[0].detail == {
            "moved": [{"file_id": occupant.id, "src": trash_path, "dst": "/restored.txt"}],
            "displaced": [],
            "replace": False,
        }

    @pytest.mark.asyncio
    async def test_partially_applied_replace_move_audits_what_completed(self, otel_vfs_instance, monkeypatch):
        """On a best-effort store the audit event lists what completed.

        ``transaction()`` is a no-op here, as on standalone MongoDB, so the occupant's
        displacement persists when the source rename then fails.
        """
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "moveaudpartial", {"read", "write", "delete"})
        await vfs.write(ns.id, "/src.txt", b"source", principal_id=agent.id)
        await vfs.write(ns.id, "/dst.txt", b"occupant", principal_id=agent.id)
        occupant = await vfs.stat(ns.id, "/dst.txt", principal_id=agent.id)

        @asynccontextmanager
        async def best_effort_transaction():
            yield

        async def failing_rename(file_id, src_path, dst_path):
            raise RuntimeError("store failed mid-move")

        monkeypatch.setattr(vfs._meta, "transaction", best_effort_transaction)
        monkeypatch.setattr(vfs._meta, "rename_file", failing_rename)
        events = _spy_audit(vfs)

        with pytest.raises(RuntimeError, match="mid-move"):
            await vfs.move(ns.id, "/src.txt", "/dst.txt", principal_id=agent.id, replace=True)

        move_events = [e for e in events if e.operation == "move"]
        assert len(move_events) == 1
        assert move_events[0].detail == {
            "moved": [],
            "displaced": [
                {
                    "file_id": occupant.id,
                    "former_path": "/dst.txt",
                    "trash_path": f"/.trash/{occupant.id}/dst.txt",
                }
            ],
            "replace": True,
            "partial": True,
        }

    @pytest.mark.asyncio
    async def test_failed_transactional_move_writes_no_audit_event(self, otel_vfs_instance, monkeypatch):
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "moveaudrollback", {"read", "write", "delete"})
        await vfs.write(ns.id, "/src/a.txt", b"a", principal_id=agent.id)
        await vfs.write(ns.id, "/src/b.txt", b"b", principal_id=agent.id)
        original_rename = vfs._meta.rename_file

        async def fail_second_rename(file_id, src_path, dst_path):
            if src_path == "/src/b.txt":
                raise RuntimeError("store failed mid-move")
            await original_rename(file_id, src_path, dst_path)

        monkeypatch.setattr(vfs._meta, "rename_file", fail_second_rename)
        events = _spy_audit(vfs)

        with pytest.raises(RuntimeError, match="mid-move"):
            await vfs.move(ns.id, "/src/", "/dst/", principal_id=agent.id)

        assert [e for e in events if e.operation == "move"] == []
        assert await vfs.read(ns.id, "/src/a.txt", principal_id=agent.id) == b"a"


def _counted_operations(counter_mock):
    return [c.args[1]["vfs.operation"] for c in counter_mock.call_args_list]


class TestOperationCoverage:
    """OTelSpansOnAllOperations and OperationCountMetric for listing, history, GC, and reindex."""

    @pytest.mark.asyncio
    async def test_list_children_span_and_metric(self, otel_vfs_instance):
        """ListChildrenSpan: list_children opens a span and counts as an operation."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "lschildren", {"read", "write"})
        await vfs.write(ns.id, "/docs/a.txt", b"a", principal_id=agent.id)
        with captured_spans() as exporter, patch.object(op_counter, "add") as counted:
            await vfs.list_children(ns.id, "/docs/", principal_id=agent.id)
        [span] = spans_named(exporter, "vfs.list_children")
        assert dict(span.attributes) == {"vfs.namespace": ns.id, "vfs.path": "/docs/", "vfs.principal_id": agent.id}
        assert _counted_operations(counted) == ["list_children"]

    @pytest.mark.asyncio
    async def test_versions_of_missing_path_records_metric(self, otel_vfs_instance):
        """OperationCountMetric: a history lookup of a path no file owns is counted."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "versmissing", {"read"})
        with patch.object(op_counter, "add") as counted:
            page = await vfs.versions(ns.id, "/nothing.txt", principal_id=agent.id)
        assert page.items == []
        assert _counted_operations(counted) == ["versions"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limited", [True, False], ids=["one-namespace", "all-namespaces"])
    async def test_gc_run_span(self, otel_vfs_instance, limited):
        """GcRunSpan: a GC run opens vfs.gc, carrying the namespace only when limited to one."""
        vfs = otel_vfs_instance
        ns, _ = await _agent_with(vfs, "gcspan", {"read"})
        with captured_spans() as exporter, patch.object(op_counter, "add") as counted:
            await vfs.run_gc(namespace_id=ns.id if limited else None)
        [span] = spans_named(exporter, "vfs.gc")
        assert dict(span.attributes) == ({"vfs.namespace": ns.id} if limited else {})
        assert children_of(exporter, span) == []
        assert _counted_operations(counted) == ["gc"]

    @pytest.mark.asyncio
    async def test_reindex_span(self, otel_vfs_instance):
        """ReindexSpan: reindex opens vfs.reindex carrying the namespace and the scope."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "reindexspan", {"read", "write"})
        await vfs.write(ns.id, "/docs/a.txt", b"a", principal_id=agent.id)
        with captured_spans() as exporter, patch.object(op_counter, "add") as counted:
            await vfs.reindex(ns.id, scope="/docs/")
        [span] = spans_named(exporter, "vfs.reindex")
        assert dict(span.attributes) == {"vfs.namespace": ns.id, "vfs.path": "/docs/"}
        assert children_of(exporter, span) == []
        assert _counted_operations(counted) == ["reindex"]

    @pytest.mark.asyncio
    async def test_execute_listing_span_is_descendant(self, otel_vfs_instance):
        """ExecuteListingSpan: a bash `ls` inside execute traces as vfs.list_children under vfs.execute."""
        pytest.importorskip("just_bash")
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "execls", {"read", "write", "execute"})
        await vfs.write(ns.id, "/docs/a.txt", b"a", principal_id=agent.id)
        with captured_spans() as exporter:
            result = await vfs.execute("ls /docs/", ns.id, principal_id=agent.id, provider_name="just-bash")
        assert result.success, result
        [execute_span] = spans_named(exporter, "vfs.execute")
        listing_spans = spans_named(exporter, "vfs.list_children")
        assert listing_spans
        by_id = {s.context.span_id: s for s in exporter.get_finished_spans()}

        def ancestors(span):
            while span.parent is not None and span.parent.span_id in by_id:
                span = by_id[span.parent.span_id]
                yield span

        assert all(execute_span in ancestors(s) for s in listing_spans)


# Each traced operation, the call that drives it, and a store method it awaits inside its span.
_OPERATION_CASES = {
    "stat": (lambda vfs, ns, who: vfs.stat(ns, "/a.py", principal_id=who), "get_file"),
    "list": (lambda vfs, ns, who: vfs.list(ns, "/", principal_id=who, recursive=True), "list_dir"),
    "list_children": (lambda vfs, ns, who: vfs.list_children(ns, "/", principal_id=who), "list_children"),
    "write": (lambda vfs, ns, who: vfs.write(ns, "/new.py", b"new", principal_id=who), "get_file"),
    "read": (lambda vfs, ns, who: vfs.read(ns, "/a.py", principal_id=who), "get_file"),
    "delete": (lambda vfs, ns, who: vfs.delete(ns, "/a.py", principal_id=who), "get_file"),
    "copy": (lambda vfs, ns, who: vfs.copy(ns, "/a.py", "/c.py", principal_id=who), "get_file"),
    "move": (lambda vfs, ns, who: vfs.move(ns, "/a.py", "/m.py", principal_id=who), "get_file"),
    "versions": (lambda vfs, ns, who: vfs.versions(ns, "/a.py", principal_id=who), "get_file"),
    "rollback": (lambda vfs, ns, who: vfs.rollback(ns, "/a.py", 1, principal_id=who), "get_file"),
    "search": (
        lambda vfs, ns, who: vfs.search(ns, "*.py", scope="/", search_type=_search_type("GLOB"), principal_id=who),
        "list_search_files",
    ),
    "execute": (
        lambda vfs, ns, who: vfs.execute("noop", ns, principal_id=who, provider_name="fake", cwd="/"),
        "append_audit_event",
    ),
    "gc": (lambda vfs, ns, who: vfs.run_gc(namespace_id=ns), "acquire_gc_lease"),
    "reindex": (lambda vfs, ns, who: vfs.reindex(ns), "get_reindex_cursor"),
}


def _search_type(name):
    from vfs.models import SearchType

    return SearchType[name]


class TestOperationMetric:
    """OperationCountMetric: each traced operation records its metric once on success, never on failure."""

    async def _world(self, vfs):
        ns, agent = await _agent_with(vfs, "opmetric", {"read", "write", "delete", "execute"})
        await vfs.write(ns.id, "/a.py", b"v1", principal_id=agent.id)
        await vfs.write(ns.id, "/a.py", b"v2", principal_id=agent.id)
        return ns, agent

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", list(_OPERATION_CASES))
    async def test_success_records_metric_once(self, otel_vfs_instance, operation):
        from vfs.execution import registry

        vfs = otel_vfs_instance
        ns, agent = await self._world(vfs)
        call, _ = _OPERATION_CASES[operation]
        with (
            patch.object(registry, "resolve_execution_provider", return_value=_FakeExecProvider()),
            patch.object(op_counter, "add") as counted,
            patch.object(op_histogram, "record") as timed,
        ):
            await call(vfs, ns.id, agent.id)
        assert [c.args for c in counted.call_args_list] == [(1, {"vfs.operation": operation, "vfs.namespace": ns.id})]
        assert [c.args[1] for c in timed.call_args_list] == [{"vfs.operation": operation, "vfs.namespace": ns.id}]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", list(_OPERATION_CASES))
    async def test_failure_records_no_metric(self, otel_vfs_instance, operation, monkeypatch):
        from vfs.execution import registry

        vfs = otel_vfs_instance
        ns, agent = await self._world(vfs)
        call, store_method = _OPERATION_CASES[operation]

        async def fail(*args, **kwargs):
            raise RuntimeError("store down")

        monkeypatch.setattr(vfs._meta, store_method, fail)
        with (
            patch.object(registry, "resolve_execution_provider", return_value=_FakeExecProvider()),
            patch.object(op_counter, "add") as counted,
            patch.object(op_histogram, "record") as timed,
            pytest.raises(RuntimeError, match="store down"),
        ):
            await call(vfs, ns.id, agent.id)
        counted.assert_not_called()
        timed.assert_not_called()

    @pytest.mark.asyncio
    async def test_all_namespace_gc_metric_has_no_namespace(self, otel_vfs_instance):
        vfs = otel_vfs_instance
        with patch.object(op_counter, "add") as counted:
            await vfs.run_gc()
        assert [c.args for c in counted.call_args_list] == [(1, {"vfs.operation": "gc"})]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["search", "versions"])
    async def test_metric_recorded_before_the_cursor_is_encoded(self, otel_vfs_instance, operation, monkeypatch):
        """``search`` and ``versions`` record the operation before they encode the next cursor."""
        vfs = otel_vfs_instance
        ns, agent = await self._world(vfs)
        await vfs.write(ns.id, "/b.py", b"b", principal_id=agent.id)

        def fail_encode(*args, **kwargs):
            raise RuntimeError("encode failed")

        monkeypatch.setattr("vfs.vfs.encode_cursor", fail_encode)
        with patch.object(op_counter, "add") as counted, pytest.raises(RuntimeError, match="encode failed"):
            if operation == "search":
                await vfs.search(
                    ns.id, "*.py", scope="/", search_type=_search_type("GLOB"), principal_id=agent.id, limit=1
                )
            else:
                await vfs.versions(ns.id, "/a.py", principal_id=agent.id, limit=1)
        assert _counted_operations(counted) == [operation]


class TestWriteSpan:
    """WriteSpanAttributes and ChildSpans."""

    @pytest.mark.asyncio
    async def test_write_span_attributes(self, otel_vfs_instance):
        """WriteSpanAttributes: the span carries the published version's number, hash, and size."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "writeattrs", {"read", "write"})
        with captured_spans() as exporter:
            version = await vfs.write(ns.id, "/a.txt", b"hello", principal_id=agent.id)
        [span] = spans_named(exporter, "vfs.write")
        assert dict(span.attributes) == {
            "vfs.namespace": ns.id,
            "vfs.path": "/a.txt",
            "vfs.principal_id": agent.id,
            "vfs.version_number": version.version_number,
            "vfs.content_hash": version.content_hash,
            "vfs.blob_size_bytes": 5,
        }

    @pytest.mark.asyncio
    async def test_write_child_spans(self, otel_vfs_instance):
        """ChildSpans: metadata, blob, and search indexing calls are children of vfs.write."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "writechildren", {"read", "write"})
        with captured_spans() as exporter:
            await vfs.write(ns.id, "/a.txt", b"hello", principal_id=agent.id)
        [write_span] = spans_named(exporter, "vfs.write")
        children = {s.name for s in children_of(exporter, write_span)}
        assert {"metadata.get_file", "blob.put", "search.index", "search.index_text"} <= children, children

    @pytest.mark.asyncio
    async def test_write_is_one_trace_with_one_root(self, otel_vfs_instance):
        """ChildSpans: every store call a write makes, the permission check included, is inside vfs.write."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, "oneroot", {"read", "write"})
        with captured_spans() as exporter:
            await vfs.write(ns.id, "/a.txt", b"hello", principal_id=agent.id)
        spans = exporter.get_finished_spans()
        assert [s.name for s in spans if s.parent is None] == ["vfs.write"]
        assert "metadata.check_permission" in {s.name for s in spans}

    @pytest.mark.asyncio
    async def test_calls_outside_an_operation_start_no_trace(self, otel_vfs_instance):
        """Store calls made by untraced administrative calls create no span of their own."""
        vfs = otel_vfs_instance
        with captured_spans() as exporter:
            await vfs.create_namespace("quiet", created_by="creator")
            await vfs.create_principal("quiet-principal")
        assert exporter.get_finished_spans() == ()

    @pytest.mark.asyncio
    async def test_cached_blob_store_child_span(self, tmp_path):
        """ChildSpans through the blob cache wrapper: one blob.put span per write, and reads still work."""
        from vfs.config import VFSConfig
        from vfs.stores.cached_blob import CachedBlobStore
        from vfs.vfs import VFS

        vfs = VFS(
            VFSConfig(
                metadata_store_uri=f"sqlite:///{tmp_path / 'cached.db'}",
                blob_store_uri=f"file:///{tmp_path / 'blobs'}/",
                blob_cache_enabled=True,
                blob_cache_dir=str(tmp_path / "cache"),
                otel_enabled=True,
            )
        )
        await vfs.initialize()
        try:
            assert isinstance(vfs._blob, CachedBlobStore)
            ns, agent = await _agent_with(vfs, "cachedspan", {"read", "write"})
            with captured_spans() as exporter:
                await vfs.write(ns.id, "/a.txt", b"hello", principal_id=agent.id)
            assert len(spans_named(exporter, "blob.put")) == 1
            assert await vfs.read(ns.id, "/a.txt", principal_id=agent.id) == b"hello"
        finally:
            await vfs.close()

    @pytest.mark.asyncio
    async def test_child_spans_on_native_index_write(self, otel_vfs_instance):
        """ChildSpans write-site: the native index_text call creates a search.index_text child span."""
        vfs = otel_vfs_instance
        assert vfs._meta.native_text_search() is not None
        ns, agent = await _agent_with(vfs, "nativechild", {"read", "write"})
        with captured_spans() as exporter:
            await vfs.write(ns.id, "/a.txt", b"hello words", principal_id=agent.id)
        [write_span] = spans_named(exporter, "vfs.write")
        assert "search.index_text" in {s.name for s in children_of(exporter, write_span)}

    @pytest.mark.asyncio
    async def test_child_spans_keep_store_types(self, otel_vfs_instance):
        """Instrumentation keeps the stores' types, and a class-level patch still takes effect."""
        from vfs.stores.local_blob import LocalFSBlobStore
        from vfs.stores.sqlite_metadata import SQLiteMetadataStore

        vfs = otel_vfs_instance
        assert isinstance(vfs._meta, SQLiteMetadataStore)
        assert isinstance(vfs._blob, LocalFSBlobStore)
        ns, agent = await _agent_with(vfs, "keeptypes", {"read", "write"})
        failing_get_file = AsyncMock(side_effect=RuntimeError("class patch reached"))
        with (
            patch.object(SQLiteMetadataStore, "get_file", failing_get_file),
            pytest.raises(RuntimeError, match="class patch reached"),
        ):
            await vfs.stat(ns.id, "/a.txt", principal_id=agent.id)

    @pytest.mark.asyncio
    async def test_no_child_spans_when_otel_disabled(self, vfs_instance):
        """NoOpWhenDisabled: with OTel off, the stores are not instrumented and no span is created."""
        vfs = vfs_instance
        assert not vfs._config.otel_enabled
        assert "get_file" not in vars(vfs._meta)
        ns, agent = await _agent_with(vfs, "nochild", {"read", "write"})
        with captured_spans() as exporter:
            await vfs.write(ns.id, "/a.txt", b"hello", principal_id=agent.id)
        assert exporter.get_finished_spans() == ()


class TestNamespaceCreationAudit:
    """AuditLogStateChanges for namespace creation."""

    @pytest.mark.asyncio
    async def test_namespace_creation_audited(self, otel_vfs_instance):
        """NamespaceCreationAudited: one event in the new namespace, attributed to the creator."""
        vfs = otel_vfs_instance
        creator = await vfs.create_principal("ns-creator")
        events = _spy_audit(vfs)
        ns = await vfs.create_namespace("team-a", created_by=creator.id)
        [event] = events
        assert (event.operation, event.namespace_id, event.principal_id) == ("create_namespace", ns.id, creator.id)
        assert event.detail == {"display_name": "team-a"}

    @pytest.mark.asyncio
    async def test_refused_namespace_creation_not_audited(self, otel_vfs_instance):
        """RefusedNamespaceCreationNotAudited: a duplicate name raises and writes no event."""
        from vfs.errors import ConflictError

        vfs = otel_vfs_instance
        await vfs.create_namespace("team-a", created_by="creator")
        events = _spy_audit(vfs)
        with pytest.raises(ConflictError):
            await vfs.create_namespace("team-a", created_by="creator")
        assert events == []

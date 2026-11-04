"""Tests for OTel tracing helpers and audit log."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import importlib.util
import inspect
from unittest.mock import AsyncMock, MagicMock, patch

from opentelemetry.trace import StatusCode
import pytest
from tests.otel_capture import (
    captured_metrics,
    captured_spans,
    children_of,
    descends_from,
    histogram_points,
    root_names,
    spans_named,
)
from tests.store_probes import (
    assert_store_calls_traced,
    fail_every_store_call,
    record_audit_events,
    record_store_calls,
    record_store_calls_outside_operations,
)
from tests.vfs_world import admin_and_agent
from typing_extensions import get_protocol_members

from vfs.models import AuditEvent
from vfs.observability.audit import audit, audit_execute, audit_write
from vfs.observability.tracing import (
    blob_histogram,
    op_histogram,
    record_blob_size,
    record_op,
    vfs_span,
)
from vfs.session import Session


class TestOTelTracing:
    """OTel tracing helpers."""

    def test_span_created_when_enabled(self):
        with patch("vfs.observability.tracing._tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)
            with vfs_span("write", attrs={"path": "/a"}) as span:
                assert span is not None
            mock_tracer.start_as_current_span.assert_called_once()
            assert mock_tracer.start_as_current_span.call_args[0][0] == "vfs.write"

    def test_successful_call_duration_recorded(self):
        with patch.object(op_histogram, "record") as mock_record:
            record_op("write", duration_s=0.0155, attrs={"vfs.namespace": "ns"})
        mock_record.assert_called_once_with(0.0155, {"vfs.operation.name": "write", "vfs.namespace": "ns"})

    def test_failed_call_duration_carries_error_type(self):
        with patch.object(op_histogram, "record") as mock_record:
            record_op("write", duration_s=0.01, attrs={}, error_type="NotFoundError")
        mock_record.assert_called_once_with(0.01, {"vfs.operation.name": "write", "error.type": "NotFoundError"})

    def test_metrics_blob_size_histogram_recorded(self):
        with patch.object(blob_histogram, "record") as mock_record:
            record_blob_size(1024, otel_enabled=True)
            mock_record.assert_called_once_with(1024)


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
        ns, principal = await _agent_with(vfs, ns_name="trace", perms={"read", "write"})

        with (
            captured_spans() as exporter,
            otel_trace.get_tracer("test").start_as_current_span("parent-span") as parent,
        ):
            parent_ctx = parent.get_span_context()
            assert parent_ctx.trace_id != 0, "parent span should have a real SDK trace_id"
            await vfs.write("/a.py", namespace_id=ns.id, data=b"data", principal_id=principal.id)

        write_spans = spans_named(exporter, name="vfs.write")
        assert write_spans, f"no vfs.write span captured; saw: {[s.name for s in exporter.get_finished_spans()]}"
        for s in write_spans:
            assert s.context.trace_id == parent_ctx.trace_id, (
                f"vfs.write trace_id={s.context.trace_id:x} != parent {parent_ctx.trace_id:x}"
            )
            assert s.parent is not None, "vfs.write should have a parent context"
            assert s.parent.span_id == parent_ctx.span_id, "vfs.write parent span_id should match the outer span"

    def test_no_error_when_otel_not_configured(self):
        # Should not raise even without an SDK
        with vfs_span("read", attrs={}):
            pass
        record_op("read", duration_s=0.001, attrs={})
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
        event = mock_store.append_audit_event.call_args.kwargs["event"]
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
        event = mock_store.append_audit_event.call_args.kwargs["event"]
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
        event = mock_store.append_audit_event.call_args.kwargs["event"]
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
            await audit(mock_store, event=event, audit_log_enabled=True)
        stored = mock_store.append_audit_event.call_args.kwargs["event"]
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
        await audit(mock_store, event=event, audit_log_enabled=True)
        stored = mock_store.append_audit_event.call_args.kwargs["event"]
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
        ns, principal = await _agent_with(vfs, ns_name="span", perms={"read", "write", "delete", "execute"})
        # Pre-populate state required by read/list/stat/delete/copy/move/versions/rollback/search.
        await vfs.write("/a.py", namespace_id=ns.id, data=b"v1", principal_id=principal.id)
        await vfs.write("/a.py", namespace_id=ns.id, data=b"v2", principal_id=principal.id)

        captured: list[tuple[str, dict]] = []

        def _capture(name, *, attributes=None, **kwargs):
            captured.append((name, dict(attributes or {})))
            from unittest.mock import MagicMock

            cm = MagicMock()
            cm.__enter__ = MagicMock(return_value=MagicMock())
            cm.__exit__ = MagicMock(return_value=False)
            return cm

        with patch("vfs.observability.tracing._tracer.start_as_current_span", side_effect=_capture):
            # Drive every public VFS method that opens a span.
            await vfs.stat("/a.py", namespace_id=ns.id, principal_id=principal.id)
            await vfs.stat_many(["/a.py"], namespace_id=ns.id, principal_id=principal.id)
            await vfs.require_permission("/a.py", namespace_id=ns.id, principal_id=principal.id, operation="read")
            await vfs.list("/", namespace_id=ns.id, principal_id=principal.id, recursive=True)
            await vfs.write("/b.py", namespace_id=ns.id, data=b"new", principal_id=principal.id)
            await vfs.read("/a.py", namespace_id=ns.id, principal_id=principal.id)
            await vfs.copy(namespace_id=ns.id, src="/a.py", dst="/copy_dst.py", principal_id=principal.id)
            await vfs.move(namespace_id=ns.id, src="/b.py", dst="/move_dst.py", principal_id=principal.id)
            await vfs.versions("/a.py", namespace_id=ns.id, principal_id=principal.id)
            await vfs.rollback("/a.py", namespace_id=ns.id, target_version=1, principal_id=principal.id)
            await vfs.delete("/a.py", namespace_id=ns.id, principal_id=principal.id)
            from vfs.models import SearchType

            await vfs.search(
                "*.py", namespace_id=ns.id, scope="/", search_type=SearchType.GLOB, principal_id=principal.id
            )

            # Drive vfs.execute with a fake provider so no optional extra is needed.
            from vfs.execution import registry

            with patch.object(registry, "resolve_execution_provider", return_value=_CallbackProvider(_noop)):
                await vfs.execute("noop", namespace_id=ns.id, principal_id=principal.id, provider_name="fake", cwd="/")

        # Group captured spans by operation name.
        by_op: dict[str, list[dict]] = defaultdict(list)
        for name, attrs in captured:
            by_op[name].append(attrs)

        expected_ops = {
            "vfs.stat",
            "vfs.stat_many",
            "vfs.require_permission",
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


class _CallbackProvider:
    """ExecutionProvider whose ``execute`` awaits ``act(fs_ops, fs_port=...)`` and keeps its return value."""

    def __init__(self, act):
        self._act = act
        self.value = None

    async def execute(self, *, code, fs_ops, fs_port, resource_limits):  # noqa: ARG002
        from vfs.protocols.execution import ExecutionResult

        self.value = await self._act(fs_ops, fs_port=fs_port)
        return ExecutionResult(success=True, output=None)

    def capabilities(self):
        from vfs.protocols.execution import ExecutionCapabilities

        return ExecutionCapabilities(supports_async=True, language="python", tier="callback")


async def _execute_with_window(vfs, *, namespace_id, principal_id, act):
    """Run ``act(fs_ops, fs_port=...)`` inside ``vfs.execute``; return the exporter, the act's value, and its spans.

    The spans are those that finished while ``act`` ran.
    """
    from vfs.execution import registry

    window = {}

    async def timed(fs_ops, *, fs_port):
        window["start"] = len(exporter.get_finished_spans())
        value = await act(fs_ops, fs_port=fs_port)
        window["end"] = len(exporter.get_finished_spans())
        return value

    provider = _CallbackProvider(timed)
    with captured_spans() as exporter, patch.object(registry, "resolve_execution_provider", return_value=provider):
        await vfs.execute("noop", namespace_id=namespace_id, principal_id=principal_id, provider_name="callback")
    return exporter, provider.value, exporter.get_finished_spans()[window["start"] : window["end"]]


async def _noop(_fs_ops, *, fs_port):  # noqa: ARG001
    """Return nothing; an act for ``_execute_with_window`` that makes no call."""


def _holding_operation(exporter, *, store_call):
    """Return the span of the operation that made ``store_call``.

    A store call made inside another store method (a store calling itself) belongs to the
    operation that made the outer call.
    """
    by_id = {s.context.span_id: s for s in exporter.get_finished_spans()}
    holder = by_id[store_call.parent.span_id]
    while holder.name.startswith("metadata."):
        holder = by_id[holder.parent.span_id]
    return holder


def _assert_run_store_calls_inside_operations(exporter, *, execute) -> None:
    """Assert that every store call of a run is made by a VFS operation that descends from ``execute``.

    The run's own store calls, which ``vfs.execute`` makes directly (its permission checks on
    ``cwd`` and its audit event), and the store calls those make, are excluded.
    """
    own_calls = {
        s.context.span_id
        for s in children_of(exporter, parent=execute)
        if s.name in {"metadata.check_permission", "metadata.append_audit_event"}
    }
    store_calls = [
        s
        for s in exporter.get_finished_spans()
        if s.name.startswith("metadata.") and s.context.span_id not in own_calls and s.parent.span_id not in own_calls
    ]
    assert store_calls
    for call in store_calls:
        holder = _holding_operation(exporter, store_call=call)
        assert holder.name.startswith("vfs.") and holder is not execute, (call.name, holder.name)
        assert descends_from(exporter, span=holder, ancestor=execute), (call.name, holder.name)


async def _agent_with(vfs, *, ns_name, perms):
    """Create namespace ``ns_name`` whose agent holds ``perms`` on ``/``; return ``(ns, agent)``."""
    ns, _, agent = await admin_and_agent(
        vfs, operations=perms, namespace_name=ns_name, admin_name=f"admin-{ns_name}", agent_name=f"agent-{ns_name}"
    )
    return ns, agent


@pytest.mark.asyncio
async def test_write_audit_event_records_content_hash_and_size(vfs_instance, monkeypatch):
    """WriteAudited: the event carries path, version_id, and content_hash and size in detail."""
    ns, agent = await _agent_with(vfs_instance, ns_name="writeaudit", perms={"read", "write"})
    events = record_audit_events(vfs_instance, monkeypatch=monkeypatch)

    version = await vfs_instance.write("/a.txt", namespace_id=ns.id, data=b"hello", principal_id=agent.id)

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
            ns, agent = await _agent_with(vfs, ns_name="exectrace", perms={"read", "write", "execute"})
            with patch.object(
                registry,
                "resolve_execution_provider",
                return_value=_CallbackProvider(lambda ops, *, fs_port: ops.write("/inner.txt", b"data")),
            ):
                await vfs.execute("noop", namespace_id=ns.id, principal_id=agent.id, provider_name="fake", cwd="/")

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
        ns, agent = await _agent_with(vfs, ns_name="execnoop", perms={"read", "write", "execute"})

        captured: list[str] = []

        def _capture(name, *, attributes=None, **kwargs):
            captured.append(name)
            from unittest.mock import MagicMock

            cm = MagicMock()
            cm.__enter__ = MagicMock(return_value=MagicMock())
            cm.__exit__ = MagicMock(return_value=False)
            return cm

        with (
            patch("vfs.observability.tracing._tracer.start_as_current_span", side_effect=_capture),
            patch.object(registry, "resolve_execution_provider", return_value=_CallbackProvider(_noop)),
        ):
            result = await vfs.execute(
                "noop", namespace_id=ns.id, principal_id=agent.id, provider_name="fake", cwd="/"
            )

        assert result.success is True
        assert "vfs.execute" not in captured

    @pytest.mark.asyncio
    async def test_execute_and_inner_write_share_trace_and_both_audited(self, otel_vfs_instance, monkeypatch):
        """ExecuteInnerWritesIndependentlyAudited: write + execute events, one shared trace_id."""
        from vfs.execution import registry

        with captured_spans():
            vfs = otel_vfs_instance
            ns, agent = await _agent_with(vfs, ns_name="execaudit", perms={"read", "write", "execute"})
            events = record_audit_events(vfs, monkeypatch=monkeypatch)
            with patch.object(
                registry,
                "resolve_execution_provider",
                return_value=_CallbackProvider(lambda ops, *, fs_port: ops.write("/inner.txt", b"data")),
            ):
                await vfs.execute("noop", namespace_id=ns.id, principal_id=agent.id, provider_name="fake", cwd="/")

            exec_events = [e for e in events if e.operation == "execute"]
            write_events = [e for e in events if e.operation == "write"]
            assert len(exec_events) == 1
            assert write_events, "the inner write must be audited independently"
            assert exec_events[0].trace_id is not None
            assert write_events[0].trace_id == exec_events[0].trace_id

    @pytest.mark.asyncio
    async def test_execute_permission_denial_not_audited(self, otel_vfs_instance, monkeypatch):
        """An execute-permission denial raises and audits nothing (no code ran)."""
        from vfs.errors import PermissionDeniedError
        from vfs.execution import registry

        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="execdeny", perms={"read", "write"})  # no execute
        events = record_audit_events(vfs, monkeypatch=monkeypatch)
        with (
            patch.object(registry, "resolve_execution_provider", return_value=_CallbackProvider(_noop)),
            pytest.raises(PermissionDeniedError),
        ):
            await vfs.execute("noop", namespace_id=ns.id, principal_id=agent.id, provider_name="fake", cwd="/")
        assert not [e for e in events if e.operation == "execute"]

    @pytest.mark.asyncio
    async def test_execute_not_audited_when_disabled(self, otel_vfs_instance, monkeypatch):
        """No execute audit event is persisted when audit_log_enabled is False."""
        from vfs.execution import registry

        vfs = otel_vfs_instance
        vfs._config.audit_log_enabled = False
        ns, agent = await _agent_with(vfs, ns_name="execauditoff", perms={"read", "write", "execute"})
        events = record_audit_events(vfs, monkeypatch=monkeypatch)
        with patch.object(registry, "resolve_execution_provider", return_value=_CallbackProvider(_noop)):
            await vfs.execute("noop", namespace_id=ns.id, principal_id=agent.id, provider_name="fake", cwd="/")
        assert not [e for e in events if e.operation == "execute"]


class TestCopyMoveAudit:
    """Copy and move emit audit events."""

    @pytest.mark.asyncio
    async def test_copy_audited(self, otel_vfs_instance, monkeypatch):
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="copyaud", perms={"read", "write", "delete"})
        await vfs.write("/src.txt", namespace_id=ns.id, data=b"x", principal_id=agent.id)
        events = record_audit_events(vfs, monkeypatch=monkeypatch)
        new_ver = await vfs.copy(namespace_id=ns.id, src="/src.txt", dst="/dst.txt", principal_id=agent.id)
        copy_events = [e for e in events if e.operation == "copy"]
        assert len(copy_events) == 1
        assert copy_events[0].path == "/dst.txt"
        assert copy_events[0].version_id == new_ver.id
        assert copy_events[0].detail.get("src_path") == "/src.txt"

    @pytest.mark.asyncio
    async def test_single_file_move_audited(self, otel_vfs_instance, monkeypatch):
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="moveaud", perms={"read", "write", "delete"})
        await vfs.write("/src.txt", namespace_id=ns.id, data=b"x", principal_id=agent.id)
        source = await vfs.stat("/src.txt", namespace_id=ns.id, principal_id=agent.id)
        events = record_audit_events(vfs, monkeypatch=monkeypatch)
        await vfs.move(namespace_id=ns.id, src="/src.txt", dst="/dst.txt", principal_id=agent.id)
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
    async def test_replace_move_audits_displaced_occupant(self, otel_vfs_instance, monkeypatch):
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="moveaudreplace", perms={"read", "write", "delete"})
        await vfs.write("/src.txt", namespace_id=ns.id, data=b"source", principal_id=agent.id)
        await vfs.write("/dst.txt", namespace_id=ns.id, data=b"occupant", principal_id=agent.id)
        source = await vfs.stat("/src.txt", namespace_id=ns.id, principal_id=agent.id)
        occupant = await vfs.stat("/dst.txt", namespace_id=ns.id, principal_id=agent.id)
        events = record_audit_events(vfs, monkeypatch=monkeypatch)

        await vfs.move(namespace_id=ns.id, src="/src.txt", dst="/dst.txt", principal_id=agent.id, replace=True)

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
    async def test_subtree_move_single_event_lists_all_files(self, otel_vfs_instance, monkeypatch):
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="moveaudtree", perms={"read", "write", "delete"})
        await vfs.write("/src/a.txt", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        await vfs.write("/src/nested/b.txt", namespace_id=ns.id, data=b"b", principal_id=agent.id)
        source_a = await vfs.stat("/src/a.txt", namespace_id=ns.id, principal_id=agent.id)
        source_b = await vfs.stat("/src/nested/b.txt", namespace_id=ns.id, principal_id=agent.id)
        events = record_audit_events(vfs, monkeypatch=monkeypatch)

        await vfs.move(namespace_id=ns.id, src="/src/", dst="/dst/", principal_id=agent.id)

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
    async def test_subtree_replace_move_audits_every_displaced_occupant(self, otel_vfs_instance, monkeypatch):
        """AuditLogStateChanges: one subtree move event lists each moved file and each displaced occupant.

        The live occupant needs ``replace``; the tombstoned occupant is displaced without it,
        and both appear in the same event with their former and trash paths.
        """
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="moveaudtreereplace", perms={"read", "write", "delete"})
        await vfs.write("/src/a.txt", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        await vfs.write("/src/b.txt", namespace_id=ns.id, data=b"b", principal_id=agent.id)
        await vfs.write("/dst/a.txt", namespace_id=ns.id, data=b"live occupant", principal_id=agent.id)
        await vfs.write("/dst/b.txt", namespace_id=ns.id, data=b"tombstoned occupant", principal_id=agent.id)
        await vfs.delete("/dst/b.txt", namespace_id=ns.id, principal_id=agent.id)
        source_a = await vfs.stat("/src/a.txt", namespace_id=ns.id, principal_id=agent.id)
        source_b = await vfs.stat("/src/b.txt", namespace_id=ns.id, principal_id=agent.id)
        live = await vfs._meta.get_file(namespace_id=ns.id, path="/dst/a.txt")
        tombstoned = await vfs._meta.get_file(namespace_id=ns.id, path="/dst/b.txt")
        events = record_audit_events(vfs, monkeypatch=monkeypatch)

        await vfs.move(namespace_id=ns.id, src="/src/", dst="/dst/", principal_id=agent.id, replace=True)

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
    async def test_restore_from_trash_audited_as_a_move(self, otel_vfs_instance, monkeypatch):
        """AuditLogStateChanges: restoring a trash entry is one move event from its trash path."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="moveaudrestore", perms={"read", "write", "delete"})
        await vfs.write("/src.txt", namespace_id=ns.id, data=b"source", principal_id=agent.id)
        await vfs.write("/dst.txt", namespace_id=ns.id, data=b"occupant", principal_id=agent.id)
        occupant = await vfs.stat("/dst.txt", namespace_id=ns.id, principal_id=agent.id)
        await vfs.move(namespace_id=ns.id, src="/src.txt", dst="/dst.txt", principal_id=agent.id, replace=True)
        trash_path = f"/.trash/{occupant.id}/dst.txt"
        events = record_audit_events(vfs, monkeypatch=monkeypatch)

        await vfs.move(namespace_id=ns.id, src=trash_path, dst="/restored.txt", principal_id=agent.id)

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
        ns, agent = await _agent_with(vfs, ns_name="moveaudpartial", perms={"read", "write", "delete"})
        await vfs.write("/src.txt", namespace_id=ns.id, data=b"source", principal_id=agent.id)
        await vfs.write("/dst.txt", namespace_id=ns.id, data=b"occupant", principal_id=agent.id)
        occupant = await vfs.stat("/dst.txt", namespace_id=ns.id, principal_id=agent.id)

        @asynccontextmanager
        async def best_effort_transaction():
            yield

        async def failing_rename(*, file_id, src, dst):
            raise RuntimeError("store failed mid-move")

        monkeypatch.setattr(vfs._meta, "transaction", best_effort_transaction)
        monkeypatch.setattr(vfs._meta, "rename_file", failing_rename)
        events = record_audit_events(vfs, monkeypatch=monkeypatch)

        with pytest.raises(RuntimeError, match="mid-move"):
            await vfs.move(namespace_id=ns.id, src="/src.txt", dst="/dst.txt", principal_id=agent.id, replace=True)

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
        ns, agent = await _agent_with(vfs, ns_name="moveaudrollback", perms={"read", "write", "delete"})
        await vfs.write("/src/a.txt", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        await vfs.write("/src/b.txt", namespace_id=ns.id, data=b"b", principal_id=agent.id)
        original_rename = vfs._meta.rename_file

        async def fail_second_rename(*, file_id, src, dst):
            if src == "/src/b.txt":
                raise RuntimeError("store failed mid-move")
            await original_rename(file_id=file_id, src=src, dst=dst)

        monkeypatch.setattr(vfs._meta, "rename_file", fail_second_rename)
        events = record_audit_events(vfs, monkeypatch=monkeypatch)

        with pytest.raises(RuntimeError, match="mid-move"):
            await vfs.move(namespace_id=ns.id, src="/src/", dst="/dst/", principal_id=agent.id)

        assert [e for e in events if e.operation == "move"] == []
        assert await vfs.read("/src/a.txt", namespace_id=ns.id, principal_id=agent.id) == b"a"


def _counted_operations(histogram_mock):
    return [c.args[1]["vfs.operation.name"] for c in histogram_mock.call_args_list]


class TestOperationCoverage:
    """OTelSpansOnAllOperations and OTelMetrics for listing, history, GC, and reindex."""

    @pytest.mark.asyncio
    async def test_list_children_span_and_metric(self, otel_vfs_instance):
        """ListChildrenSpan: list_children opens a span and counts as an operation."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="lschildren", perms={"read", "write"})
        await vfs.write("/docs/a.txt", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        with captured_spans() as exporter, patch.object(op_histogram, "record") as counted:
            await vfs.list_children("/docs/", namespace_id=ns.id, principal_id=agent.id)
        [span] = spans_named(exporter, name="vfs.list_children")
        assert dict(span.attributes) == {"vfs.namespace": ns.id, "vfs.path": "/docs/", "vfs.principal_id": agent.id}
        assert _counted_operations(counted) == ["list_children"]

    @pytest.mark.asyncio
    async def test_stat_many_span(self, otel_vfs_instance):
        """StatManySpan: one vfs.stat_many span at the paths' common directory; its store calls are its children."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="statmany", perms={"read", "write"})
        await vfs.write("/docs/a.md", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        await vfs.write("/docs/sub/b.md", namespace_id=ns.id, data=b"b", principal_id=agent.id)
        with captured_spans() as exporter:
            await vfs.stat_many(["/docs/a.md", "/docs/sub/b.md"], namespace_id=ns.id, principal_id=agent.id)
        [span] = spans_named(exporter, name="vfs.stat_many")
        assert dict(span.attributes) == {"vfs.namespace": ns.id, "vfs.path": "/docs/", "vfs.principal_id": agent.id}
        spans = exporter.get_finished_spans()
        assert root_names(exporter) == ["vfs.stat_many"]
        store_spans = [s for s in spans if s.name.startswith(("metadata.", "blob."))]
        assert store_spans and all(s.parent.span_id == span.context.span_id for s in store_spans)

    @pytest.mark.asyncio
    async def test_lookup_span(self, otel_vfs_instance):
        """OTelSpansOnAllOperations: one vfs.lookup span with the operation attributes; its store calls are its children."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="lookup", perms={"read", "write"})
        await vfs.write("/docs/a.md", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        with captured_spans() as exporter:
            await vfs.lookup("/docs/a.md", namespace_id=ns.id, principal_id=agent.id)
        [span] = spans_named(exporter, name="vfs.lookup")
        assert dict(span.attributes) == {
            "vfs.namespace": ns.id,
            "vfs.path": "/docs/a.md",
            "vfs.principal_id": agent.id,
        }
        assert root_names(exporter) == ["vfs.lookup"]
        assert children_of(exporter, parent=span)

    @pytest.mark.asyncio
    async def test_require_permission_span(self, otel_vfs_instance):
        """RequirePermissionSpan: one vfs.require_permission span; the permission lookup is its child."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="requireperm", perms={"read"})
        with captured_spans() as exporter:
            await vfs.require_permission("/workspace/", namespace_id=ns.id, principal_id=agent.id, operation="read")
        [span] = spans_named(exporter, name="vfs.require_permission")
        assert dict(span.attributes) == {
            "vfs.namespace": ns.id,
            "vfs.path": "/workspace/",
            "vfs.principal_id": agent.id,
        }
        assert root_names(exporter) == ["vfs.require_permission"]
        children = {s.name for s in children_of(exporter, parent=span)}
        assert any(name.startswith("metadata.") for name in children), children

    @pytest.mark.asyncio
    async def test_ls_long_metadata_reads_traced(self, otel_vfs_instance, monkeypatch):
        """LsLongMetadataReadsTraced: every store call of ls -l is made inside a VFS operation within vfs.execute."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="lslong", perms={"read", "write", "execute"})
        await vfs.write("/docs/a.md", namespace_id=ns.id, data=b"aa", principal_id=agent.id)
        await vfs.write("/docs/b.md", namespace_id=ns.id, data=b"bbb", principal_id=agent.id)
        calls = record_store_calls(vfs, monkeypatch=monkeypatch)

        exporter, listing, window = await _execute_with_window(
            vfs,
            namespace_id=ns.id,
            principal_id=agent.id,
            act=lambda fs_ops, *, fs_port: fs_ops.ls("/docs/", long=True),
        )

        [execute] = spans_named(exporter, name="vfs.execute")
        operations = [s for s in window if s.name.startswith("vfs.")]
        store_calls = [s for s in window if s.name.startswith("metadata.")]
        assert [item["size"] for item in listing["items"]] == [2, 3]
        assert store_calls
        for call in store_calls:
            holding = [op for op in operations if descends_from(exporter, span=call, ancestor=op)]
            assert holding and all(descends_from(exporter, span=op, ancestor=execute) for op in holding)
        assert_store_calls_traced(calls, spans=exporter.get_finished_spans())

    @pytest.mark.asyncio
    @pytest.mark.skipif(importlib.util.find_spec("just_bash") is None, reason="just-bash not installed")
    async def test_execute_long_listing_spans(self, otel_vfs_instance, monkeypatch):
        """ExecuteLongListingSpans: bash ls -l lists and sizes the directory through traced operations."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="bashls", perms={"read", "write", "execute"})
        await vfs.write("/docs/a.md", namespace_id=ns.id, data=b"aa", principal_id=agent.id)
        calls = record_store_calls(vfs, monkeypatch=monkeypatch)

        with captured_spans() as exporter:
            result = await vfs.execute(
                "ls -l /docs/", namespace_id=ns.id, principal_id=agent.id, provider_name="just-bash"
            )

        assert result.success, result
        assert "a.md" in str(result.output)
        [execute] = spans_named(exporter, name="vfs.execute")
        _assert_run_store_calls_inside_operations(exporter, execute=execute)
        assert_store_calls_traced(calls, spans=exporter.get_finished_spans())

    @pytest.mark.asyncio
    async def test_fs_port_stat_reports_size_through_session(self, otel_vfs_instance):
        """FsPortStatThroughSession: the port's stat returns the current size, read inside a VFS operation."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="portstat", perms={"read", "write", "execute"})
        await vfs.write("/f.bin", namespace_id=ns.id, data=b"x" * 10, principal_id=agent.id)
        await vfs.write("/f.bin", namespace_id=ns.id, data=b"x" * 1234, principal_id=agent.id)

        exporter, stat, window = await _execute_with_window(
            vfs, namespace_id=ns.id, principal_id=agent.id, act=lambda _ops, *, fs_port: fs_port.stat(path="/f.bin")
        )

        operations = [s for s in window if s.name.startswith("vfs.")]
        assert (stat.size, stat.version_number, stat.is_dir) == (1234, 2, False)
        assert operations
        assert all(
            any(descends_from(exporter, span=s, ancestor=op) for op in operations)
            for s in window
            if s.name.startswith("metadata.")
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("search_type", ["REGEX", "FULLTEXT"])
    async def test_search_reads_stores_only_inside_its_operation(self, otel_vfs_instance, monkeypatch, search_type):
        """OTelSpansOnAllOperations: the capability lookup and the index-profile read happen inside vfs.search."""
        vfs = otel_vfs_instance
        if vfs._meta.native_text_search() is None:
            pytest.skip("FTS5 trigram tokenizer not available")
        ns, agent = await _agent_with(vfs, ns_name=f"searchspan-{search_type.lower()}", perms={"read", "write"})
        await vfs.write("/a.md", namespace_id=ns.id, data=b"needle here", principal_id=agent.id)
        outside = record_store_calls_outside_operations(vfs, monkeypatch=monkeypatch)

        await vfs.search(
            "needle", namespace_id=ns.id, scope="/", search_type=_search_type(search_type), principal_id=agent.id
        )

        assert outside == []

    @pytest.mark.asyncio
    async def test_execute_checks_inside_its_own_span(self, otel_vfs_instance, monkeypatch):
        """ExecuteChecksInsideItsOwnSpan: the run's permission checks are store calls of vfs.execute, not operations."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="cwdtrace", perms={"read", "execute"})
        calls = record_store_calls(vfs, monkeypatch=monkeypatch)

        exporter, _value, _window = await _execute_with_window(
            vfs, namespace_id=ns.id, principal_id=agent.id, act=_noop
        )

        [execute] = spans_named(exporter, name="vfs.execute")
        spans = exporter.get_finished_spans()
        assert [s.name for s in spans if s.name.startswith("vfs.")] == ["vfs.execute"]
        store_calls = [s for s in spans if s.name.startswith("metadata.")]
        assert len(store_calls) > 1
        assert all(_holding_operation(exporter, store_call=s) is execute for s in store_calls)
        assert_store_calls_traced(calls, spans=spans)

    @pytest.mark.asyncio
    async def test_cd_traced(self, otel_vfs_instance, monkeypatch):
        """CdTraced: cd's check is one VFS operation span on the target, and every store call it makes is its child."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="cdtraced", perms={"read"})
        session = Session(vfs, namespace_id=ns.id, principal_id=agent.id)
        calls = record_store_calls(vfs, monkeypatch=monkeypatch)
        with captured_spans() as exporter:
            await session.cd("/workspace/")
        spans = exporter.get_finished_spans()
        [span] = [s for s in spans if s.name.startswith("vfs.") and s.attributes.get("vfs.path") == "/workspace/"]
        assert [s for s in spans if s.parent is None] == [span]
        store_calls = [s for s in spans if s.name.startswith("metadata.")]
        assert store_calls
        assert all(_holding_operation(exporter, store_call=s) is span for s in store_calls)
        assert children_of(exporter, parent=span)
        assert_store_calls_traced(calls, spans=spans)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limited", [True, False], ids=["one-namespace", "all-namespaces"])
    async def test_gc_run_span(self, otel_vfs_instance, limited):
        """GcRunSpan: a GC run opens vfs.gc, carrying the namespace only when limited to one."""
        vfs = otel_vfs_instance
        ns, _ = await _agent_with(vfs, ns_name="gcspan", perms={"read"})
        with captured_spans() as exporter, patch.object(op_histogram, "record") as counted:
            await vfs.run_gc(namespace_id=ns.id if limited else None)
        [span] = spans_named(exporter, name="vfs.gc")
        assert dict(span.attributes) == ({"vfs.namespace": ns.id} if limited else {})
        assert children_of(exporter, parent=span) == []
        assert _counted_operations(counted) == ["gc"]

    @pytest.mark.asyncio
    async def test_reindex_span(self, otel_vfs_instance):
        """ReindexSpan: reindex opens vfs.reindex carrying the namespace and the scope."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="reindexspan", perms={"read", "write"})
        await vfs.write("/docs/a.txt", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        with captured_spans() as exporter, patch.object(op_histogram, "record") as counted:
            await vfs.reindex(ns.id, scope="/docs/")
        [span] = spans_named(exporter, name="vfs.reindex")
        assert dict(span.attributes) == {"vfs.namespace": ns.id, "vfs.path": "/docs/"}
        assert children_of(exporter, parent=span) == []
        assert _counted_operations(counted) == ["reindex"]

    @pytest.mark.asyncio
    async def test_execute_listing_span_is_descendant(self, otel_vfs_instance, monkeypatch):
        """ExecuteListingSpan: every store call of a bash `ls` inside execute is made inside a VFS operation under it."""
        pytest.importorskip("just_bash")
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="execls", perms={"read", "write", "execute"})
        await vfs.write("/docs/a.txt", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        calls = record_store_calls(vfs, monkeypatch=monkeypatch)
        with captured_spans() as exporter:
            result = await vfs.execute(
                "ls /docs/", namespace_id=ns.id, principal_id=agent.id, provider_name="just-bash"
            )
        assert result.success, result
        assert "a.txt" in str(result.output)
        [execute_span] = spans_named(exporter, name="vfs.execute")
        _assert_run_store_calls_inside_operations(exporter, execute=execute_span)
        assert_store_calls_traced(calls, spans=exporter.get_finished_spans())


# Each traced operation and the call that drives it.
_OPERATION_CASES = {
    "stat": lambda vfs, *, ns, who: vfs.stat("/a.py", namespace_id=ns, principal_id=who),
    "stat_many": lambda vfs, *, ns, who: vfs.stat_many(["/a.py"], namespace_id=ns, principal_id=who),
    "require_permission": lambda vfs, *, ns, who: vfs.require_permission(
        "/", namespace_id=ns, principal_id=who, operation="read"
    ),
    "list": lambda vfs, *, ns, who: vfs.list("/", namespace_id=ns, principal_id=who, recursive=True),
    "list_children": lambda vfs, *, ns, who: vfs.list_children("/", namespace_id=ns, principal_id=who),
    "write": lambda vfs, *, ns, who: vfs.write("/new.py", namespace_id=ns, data=b"new", principal_id=who),
    "read": lambda vfs, *, ns, who: vfs.read("/a.py", namespace_id=ns, principal_id=who),
    "delete": lambda vfs, *, ns, who: vfs.delete("/a.py", namespace_id=ns, principal_id=who),
    "copy": lambda vfs, *, ns, who: vfs.copy(namespace_id=ns, src="/a.py", dst="/c.py", principal_id=who),
    "move": lambda vfs, *, ns, who: vfs.move(namespace_id=ns, src="/a.py", dst="/m.py", principal_id=who),
    "versions": lambda vfs, *, ns, who: vfs.versions("/a.py", namespace_id=ns, principal_id=who),
    "rollback": lambda vfs, *, ns, who: vfs.rollback("/a.py", namespace_id=ns, target_version=1, principal_id=who),
    "search": lambda vfs, *, ns, who: vfs.search(
        "*.py", namespace_id=ns, scope="/", search_type=_search_type("GLOB"), principal_id=who
    ),
    "execute": lambda vfs, *, ns, who: vfs.execute(
        "noop", namespace_id=ns, principal_id=who, provider_name="fake", cwd="/"
    ),
    "gc": lambda vfs, *, ns, who: vfs.run_gc(namespace_id=ns),
    "reindex": lambda vfs, *, ns, who: vfs.reindex(ns),
}


def _search_type(name):
    from vfs.models import SearchType

    return SearchType[name]


@pytest.mark.asyncio
async def test_write_records_blob_size(otel_vfs_instance):
    """OTelMetrics: a write that stores new content records its size on the blob size histogram."""
    ns, agent = await _agent_with(otel_vfs_instance, ns_name="blobsize", perms={"read", "write"})

    with patch.object(blob_histogram, "record") as recorded:
        await otel_vfs_instance.write("/a.py", namespace_id=ns.id, data=b"hello", principal_id=agent.id)

    assert [c.args for c in recorded.call_args_list] == [(5,)]


def _metric_records(recorder, *, operation):
    """Return the ``(value, attributes)`` of each metric record ``recorder`` took for ``operation``."""
    return [c.args for c in recorder.call_args_list if c.args[1]["vfs.operation.name"] == operation]


class TestOperationMetric:
    """OTelMetrics: each traced call records one duration measurement, whether it fails or not."""

    async def _world(self, vfs):
        ns, agent = await _agent_with(vfs, ns_name="opmetric", perms={"read", "write", "delete", "execute"})
        await vfs.write("/a.py", namespace_id=ns.id, data=b"v1", principal_id=agent.id)
        await vfs.write("/a.py", namespace_id=ns.id, data=b"v2", principal_id=agent.id)
        return ns, agent

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", list(_OPERATION_CASES))
    async def test_success_records_metric_once(self, otel_vfs_instance, operation):
        from vfs.execution import registry

        vfs = otel_vfs_instance
        ns, agent = await self._world(vfs)
        call = _OPERATION_CASES[operation]
        with (
            patch.object(registry, "resolve_execution_provider", return_value=_CallbackProvider(_noop)),
            patch.object(op_histogram, "record") as timed,
        ):
            await call(vfs, ns=ns.id, who=agent.id)
        attrs = {"vfs.operation.name": operation, "vfs.namespace": ns.id}
        assert [record[1] for record in _metric_records(timed, operation=operation)] == [attrs]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", list(_OPERATION_CASES))
    async def test_failed_call_measured(self, otel_vfs_instance, operation, monkeypatch):
        """OTelMetrics: a call that raises records one measurement carrying its ``error.type``."""
        from vfs.execution import registry

        vfs = otel_vfs_instance
        ns, agent = await self._world(vfs)
        fail_every_store_call(vfs, monkeypatch=monkeypatch)
        with (
            patch.object(registry, "resolve_execution_provider", return_value=_CallbackProvider(_noop)),
            patch.object(op_histogram, "record") as timed,
            pytest.raises(RuntimeError, match="store down"),
        ):
            await _OPERATION_CASES[operation](vfs, ns=ns.id, who=agent.id)
        attrs = {"vfs.operation.name": operation, "vfs.namespace": ns.id, "error.type": "RuntimeError"}
        assert [record[1] for record in _metric_records(timed, operation=operation)] == [attrs]

    @pytest.mark.asyncio
    async def test_all_namespace_gc_metric_has_no_namespace(self, otel_vfs_instance):
        vfs = otel_vfs_instance
        with patch.object(op_histogram, "record") as timed:
            await vfs.run_gc()
        assert [c.args[1] for c in timed.call_args_list] == [{"vfs.operation.name": "gc"}]


class TestWriteSpan:
    """WriteSpanAttributes and ChildSpans."""

    @pytest.mark.asyncio
    async def test_write_span_attributes(self, otel_vfs_instance):
        """WriteSpanAttributes: the span carries the published version's number, hash, and size."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="writeattrs", perms={"read", "write"})
        with captured_spans() as exporter:
            version = await vfs.write("/a.txt", namespace_id=ns.id, data=b"hello", principal_id=agent.id)
        [span] = spans_named(exporter, name="vfs.write")
        assert dict(span.attributes) == {
            "vfs.namespace": ns.id,
            "vfs.path": "/a.txt",
            "vfs.principal_id": agent.id,
            "vfs.version_number": version.version_number,
            "vfs.content_hash": version.content_hash,
            "vfs.blob_size_bytes": 5,
        }

    @pytest.mark.asyncio
    async def test_write_child_spans(self, otel_vfs_instance, monkeypatch):
        """ChildSpans: a metadata store call, the blob write, and the native index call are children of vfs.write,
        and every store call the write makes is traced inside its span."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="writechildren", perms={"read", "write"})
        calls = record_store_calls(vfs, monkeypatch=monkeypatch)
        with captured_spans() as exporter:
            await vfs.write("/a.txt", namespace_id=ns.id, data=b"hello", principal_id=agent.id)
        [write_span] = spans_named(exporter, name="vfs.write")
        children = {s.name for s in children_of(exporter, parent=write_span)}
        assert any(name.startswith("metadata.") for name in children), children
        assert {"blob.put", "search.index_text"} <= children, children
        assert all(
            _holding_operation(exporter, store_call=s) is write_span
            for s in exporter.get_finished_spans()
            if s.name.startswith(("metadata.", "blob."))
        )
        assert [name for name, inside in calls if not inside] == []
        assert_store_calls_traced(calls, spans=exporter.get_finished_spans())

    @pytest.mark.asyncio
    async def test_write_without_capability_has_no_search_span(self, otel_vfs_instance, monkeypatch):
        """WriteWithoutCapabilityHasNoSearchSpan: without NativeTextSearch no child of vfs.write is a search span."""
        vfs = otel_vfs_instance
        monkeypatch.setattr(vfs._meta, "native_text_search", lambda: None)
        ns, agent = await _agent_with(vfs, ns_name="nocapability", perms={"read", "write"})
        with captured_spans() as exporter:
            await vfs.write("/a.txt", namespace_id=ns.id, data=b"hello", principal_id=agent.id)
        [write_span] = spans_named(exporter, name="vfs.write")
        children = {s.name for s in children_of(exporter, parent=write_span)}
        assert "blob.put" in children
        assert not [name for name in children if name.startswith("search.")]

    @pytest.mark.asyncio
    async def test_write_is_one_trace_with_one_root(self, otel_vfs_instance):
        """ChildSpans: a write is one trace whose only root is vfs.write.

        ``test_write_child_spans`` shows that every store call the write makes,
        its permission check included, is made inside that span.
        """
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="oneroot", perms={"read", "write"})
        with captured_spans() as exporter:
            await vfs.write("/a.txt", namespace_id=ns.id, data=b"hello", principal_id=agent.id)
        assert root_names(exporter) == ["vfs.write"]

    @pytest.mark.asyncio
    async def test_lifecycle_calls_untraced(self, tmp_path):
        """LifecycleCallsUntraced: initialize and close are no operations, so their store calls create no span."""
        from vfs.config import VFSConfig
        from vfs.vfs import VFS

        vfs = VFS(
            VFSConfig(
                metadata_store_uri=f"sqlite:///{tmp_path / 'lifecycle.db'}",
                blob_store_uri=f"file://{tmp_path / 'blobs'}/",
                otel_enabled=True,
            )
        )
        with captured_spans() as exporter:
            await vfs.initialize()
            await vfs.close()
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
                blob_store_uri=f"file://{tmp_path / 'blobs'}/",
                blob_cache_enabled=True,
                blob_cache_dir=str(tmp_path / "cache"),
                otel_enabled=True,
            )
        )
        await vfs.initialize()
        try:
            assert isinstance(vfs._blob, CachedBlobStore)
            ns, agent = await _agent_with(vfs, ns_name="cachedspan", perms={"read", "write"})
            with captured_spans() as exporter:
                await vfs.write("/a.txt", namespace_id=ns.id, data=b"hello", principal_id=agent.id)
            assert len(spans_named(exporter, name="blob.put")) == 1
            assert await vfs.read("/a.txt", namespace_id=ns.id, principal_id=agent.id) == b"hello"
        finally:
            await vfs.close()

    @pytest.mark.asyncio
    async def test_child_spans_on_native_index_write(self, otel_vfs_instance):
        """ChildSpans write-site: the native index_text call creates a search.index_text child span."""
        vfs = otel_vfs_instance
        assert vfs._meta.native_text_search() is not None
        ns, agent = await _agent_with(vfs, ns_name="nativechild", perms={"read", "write"})
        with captured_spans() as exporter:
            await vfs.write("/a.txt", namespace_id=ns.id, data=b"hello words", principal_id=agent.id)
        [write_span] = spans_named(exporter, name="vfs.write")
        assert "search.index_text" in {s.name for s in children_of(exporter, parent=write_span)}

    @pytest.mark.asyncio
    async def test_native_search_queries_are_search_spans(self, otel_vfs_instance):
        """Capability calls get ``search.<method>`` spans: no NativeTextSearch call of a search is a metadata span."""
        from vfs.models import SearchType
        from vfs.protocols.search import NativeTextSearch

        vfs = otel_vfs_instance
        if vfs._meta.native_text_search() is None:
            pytest.skip("FTS5 trigram tokenizer not available")
        ns, agent = await _agent_with(vfs, ns_name="nativespans", perms={"read", "write"})
        await vfs.write("/a.txt", namespace_id=ns.id, data=b"hello words", principal_id=agent.id)
        with captured_spans() as exporter:
            await vfs.search(
                "hello", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )
        [search_span] = spans_named(exporter, name="vfs.search")
        children = {s.name for s in children_of(exporter, parent=search_span)}
        assert any(name.startswith("search.") for name in children), children
        assert not children & {f"metadata.{member}" for member in get_protocol_members(NativeTextSearch)}, children

    @pytest.mark.asyncio
    async def test_child_spans_keep_store_types(self, otel_vfs_instance):
        """Instrumentation keeps the stores' types, and a class-level patch still takes effect."""
        from vfs.stores.local_blob import LocalFSBlobStore
        from vfs.stores.sqlite_metadata import SQLiteMetadataStore

        vfs = otel_vfs_instance
        assert isinstance(vfs._meta, SQLiteMetadataStore)
        assert isinstance(vfs._blob, LocalFSBlobStore)
        ns, agent = await _agent_with(vfs, ns_name="keeptypes", perms={"read", "write"})
        failing_get_file = AsyncMock(side_effect=RuntimeError("class patch reached"))
        with (
            patch.object(SQLiteMetadataStore, "get_file", failing_get_file),
            pytest.raises(RuntimeError, match="class patch reached"),
        ):
            await vfs.stat("/a.txt", namespace_id=ns.id, principal_id=agent.id)

    @pytest.mark.asyncio
    async def test_no_child_spans_when_otel_disabled(self, vfs_instance):
        """NoOpWhenDisabled: with OTel off, the stores are not instrumented and no span is created."""
        vfs = vfs_instance
        assert not vfs._config.otel_enabled
        assert "get_file" not in vars(vfs._meta)
        ns, agent = await _agent_with(vfs, ns_name="nochild", perms={"read", "write"})
        with captured_spans() as exporter:
            await vfs.write("/a.txt", namespace_id=ns.id, data=b"hello", principal_id=agent.id)
        assert exporter.get_finished_spans() == ()


class TestNamespaceCreationAudit:
    """AuditLogStateChanges for namespace creation."""

    @pytest.mark.asyncio
    async def test_namespace_creation_audited(self, otel_vfs_instance, monkeypatch):
        """NamespaceCreationAudited: one event in the new namespace, attributed to the creator."""
        vfs = otel_vfs_instance
        creator = await vfs.create_principal("ns-creator")
        events = record_audit_events(vfs, monkeypatch=monkeypatch)
        ns = await vfs.create_namespace("team-a", principal_id=creator.id)
        [event] = events
        assert (event.operation, event.namespace_id, event.principal_id) == ("create_namespace", ns.id, creator.id)
        assert event.detail == {"display_name": "team-a"}

    @pytest.mark.asyncio
    async def test_refused_namespace_creation_not_audited(self, otel_vfs_instance, monkeypatch):
        """RefusedNamespaceCreationNotAudited: a duplicate name raises and writes no event."""
        from vfs.errors import ConflictError

        vfs = otel_vfs_instance
        await vfs.create_namespace("team-a", principal_id="creator")
        events = record_audit_events(vfs, monkeypatch=monkeypatch)
        with pytest.raises(ConflictError):
            await vfs.create_namespace("team-a", principal_id="creator")
        assert events == []


def _is_failed(span, *, error_type):
    """Return whether ``span`` has error status and carries ``error.type = error_type``."""
    return span.status.status_code is StatusCode.ERROR and span.attributes.get("error.type") == error_type


def _is_clean(span):
    """Return whether ``span`` has no error status and no ``error.type``."""
    return span.status.status_code is not StatusCode.ERROR and "error.type" not in span.attributes


class _ResultProvider:
    """ExecutionProvider whose ``execute`` returns ``result``, or sleeps ``sleep_seconds`` first."""

    def __init__(self, result=None, *, sleep_seconds=0.0):
        from vfs.protocols.execution import ExecutionResult

        self._result = result or ExecutionResult(success=True, output=None)
        self._sleep_seconds = sleep_seconds

    async def execute(self, *, code, fs_ops, fs_port, resource_limits):  # noqa: ARG002
        if self._sleep_seconds:
            await asyncio.sleep(self._sleep_seconds)
        return self._result

    def capabilities(self):
        from vfs.protocols.execution import ExecutionCapabilities

        return ExecutionCapabilities(supports_async=True, language="python", tier="callback")


async def _run(vfs, *, ns, who, provider, **kwargs):
    from vfs.execution import registry

    with patch.object(registry, "resolve_execution_provider", return_value=provider):
        return await vfs.execute("noop", namespace_id=ns, principal_id=who, provider_name="fake", **kwargs)


async def _cancelled_read(vfs, *, monkeypatch):
    """Cancel a read while it waits on the metadata store; return the exporter and the metric reader."""
    from vfs.protocols.metadata import MetadataStore

    ns, agent = await _agent_with(vfs, ns_name="cancelled", perms={"read", "write"})
    await vfs.write("/a.txt", namespace_id=ns.id, data=b"a", principal_id=agent.id)
    entered = asyncio.Event()

    async def wait_forever(*args, **kwargs):  # noqa: ARG001
        entered.set()
        await asyncio.Event().wait()

    for name in get_protocol_members(MetadataStore):
        if inspect.iscoroutinefunction(getattr(MetadataStore, name, None)):
            monkeypatch.setattr(vfs._meta, name, wait_forever)
    with captured_spans() as exporter, captured_metrics() as reader:
        read = asyncio.create_task(vfs.read("/a.txt", namespace_id=ns.id, principal_id=agent.id))
        await entered.wait()
        read.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read
        points, _unit = histogram_points(reader, name="vfs.operation.duration")
    return exporter, points, ns


class TestAdminSpans:
    """OTelSpansOnAllOperations for the administrative calls and the blob registry repair."""

    @pytest.mark.asyncio
    async def test_grant_span_correlates_with_audit(self, otel_vfs_instance, monkeypatch):
        """GrantSpanCorrelatesWithAudit: the grant span names the granter, and the audit event shares its trace."""
        vfs = otel_vfs_instance
        ns, admin, agent = await admin_and_agent(vfs, operations={"read"}, namespace_name="grantspan")
        events = record_audit_events(vfs, monkeypatch=monkeypatch)
        with captured_spans() as exporter:
            await vfs.grant(
                grantor_id=admin.id, grantee_id=agent.id, namespace_id=ns.id, path_prefix="/docs/", operations={"read"}
            )
        [span] = spans_named(exporter, name="vfs.grant")
        assert dict(span.attributes) == {"vfs.namespace": ns.id, "vfs.path": "/docs/", "vfs.principal_id": admin.id}
        [event] = [e for e in events if e.operation == "permission_change"]
        assert event.trace_id == format(span.context.trace_id, "032x")

    @pytest.mark.asyncio
    async def test_bootstrap_admin_span(self, otel_vfs_instance):
        """BootstrapAdminSpanNamesTarget: the span carries the namespace and the principal bootstrapped."""
        vfs = otel_vfs_instance
        ns = await vfs.create_namespace("bootspan", principal_id="creator")
        principal = await vfs.create_principal("first-admin")
        with captured_spans() as exporter:
            await vfs.bootstrap_admin(principal_id=principal.id, namespace_id=ns.id)
        [span] = spans_named(exporter, name="vfs.bootstrap_admin")
        assert dict(span.attributes) == {"vfs.namespace": ns.id, "vfs.principal_id": principal.id}

    @pytest.mark.asyncio
    async def test_create_namespace_span(self, otel_vfs_instance):
        """CreateNamespaceSpan: the span carries the creator, and its metadata calls are its child spans."""
        vfs = otel_vfs_instance
        with captured_spans() as exporter:
            await vfs.create_namespace("team-a", principal_id="creator")
        [span] = spans_named(exporter, name="vfs.create_namespace")
        assert dict(span.attributes) == {"vfs.principal_id": "creator"}
        assert root_names(exporter) == ["vfs.create_namespace"]
        assert any(s.name.startswith("metadata.") for s in children_of(exporter, parent=span))

    @pytest.mark.asyncio
    async def test_create_principal_span_names_nothing(self, otel_vfs_instance):
        """CreatePrincipalSpanNamesNothing: the span has no namespace, path, or principal attribute."""
        with captured_spans() as exporter:
            await otel_vfs_instance.create_principal("newcomer")
        [span] = spans_named(exporter, name="vfs.create_principal")
        assert dict(span.attributes) == {}

    @pytest.mark.asyncio
    async def test_repair_blob_registry_span(self, otel_vfs_instance):
        """RepairBlobRegistrySpan: one span with no child spans."""
        with captured_spans() as exporter:
            await otel_vfs_instance.repair_blob_registry()
        [span] = spans_named(exporter, name="vfs.repair_blob_registry")
        assert children_of(exporter, parent=span) == []


class TestCopyMoveSpans:
    """CopySpan and MoveSpan: vfs.path is the destination and vfs.source_path the source."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["copy", "move"])
    async def test_copy_and_move_spans(self, otel_vfs_instance, operation):
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name=f"{operation}span", perms={"read", "write", "delete"})
        await vfs.write("/a.md", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        with captured_spans() as exporter:
            await getattr(vfs, operation)(src="/a.md", dst="/b.md", namespace_id=ns.id, principal_id=agent.id)
        [span] = spans_named(exporter, name=f"vfs.{operation}")
        assert dict(span.attributes) == {
            "vfs.namespace": ns.id,
            "vfs.path": "/b.md",
            "vfs.source_path": "/a.md",
            "vfs.principal_id": agent.id,
        }


class TestFailedCallSpans:
    """OTelSpansOnAllOperations: a failed call's span has error status and error.type."""

    @pytest.mark.asyncio
    async def test_argument_error_traced(self, otel_vfs_instance):
        """ArgumentErrorTraced: a non-canonical read path fails inside a vfs.read span with no child spans."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="argerror", perms={"read"})
        with captured_spans() as exporter, pytest.raises(ValueError):  # noqa: PT011
            await vfs.read("a.md", namespace_id=ns.id, principal_id=agent.id)
        [span] = spans_named(exporter, name="vfs.read")
        assert _is_failed(span, error_type="ValueError")
        assert children_of(exporter, parent=span) == []

    @pytest.mark.asyncio
    async def test_permission_refusal_traced(self, otel_vfs_instance):
        """PermissionRefusalTraced: a refused execute fails inside its span, which holds the check's store calls."""
        from vfs.errors import PermissionDeniedError

        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="execrefused", perms={"read"})
        provider = _CallbackProvider(_noop)
        with captured_spans() as exporter, pytest.raises(PermissionDeniedError):
            await _run(vfs, ns=ns.id, who=agent.id, provider=provider)
        [span] = spans_named(exporter, name="vfs.execute")
        assert _is_failed(span, error_type="PermissionDeniedError")
        store_calls = [s for s in exporter.get_finished_spans() if s.name.startswith("metadata.")]
        assert store_calls
        assert all(_holding_operation(exporter, store_call=s) is span for s in store_calls)
        assert provider.value is None and root_names(exporter) == ["vfs.execute"]

    @pytest.mark.asyncio
    async def test_admin_refusal_traced(self, otel_vfs_instance):
        """AdminRefusalTraced: a grant by a principal without admin fails inside its vfs.grant span."""
        from vfs.errors import PermissionDeniedError

        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="grantrefused", perms={"read"})
        with captured_spans() as exporter, pytest.raises(PermissionDeniedError):
            await vfs.grant(
                grantor_id=agent.id, grantee_id=agent.id, namespace_id=ns.id, path_prefix="/", operations={"write"}
            )
        [span] = spans_named(exporter, name="vfs.grant")
        assert _is_failed(span, error_type="PermissionDeniedError")

    @pytest.mark.asyncio
    async def test_cancelled_call_traced(self, otel_vfs_instance, monkeypatch):
        """CancelledCallTraced: a read its caller cancels fails with error.type CancelledError."""
        exporter, _points, _ns = await _cancelled_read(otel_vfs_instance, monkeypatch=monkeypatch)
        [span] = spans_named(exporter, name="vfs.read")
        assert _is_failed(span, error_type="CancelledError")

    @pytest.mark.asyncio
    async def test_attrs_failure_traced(self, otel_vfs_instance):
        """A stat_many path that is not canonical fails with the method's ValueError inside its span."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="attrsfail", perms={"read"})
        with captured_spans() as exporter, pytest.raises(ValueError, match="docs/a.md"):
            await vfs.stat_many(["/docs/b.md", "docs/a.md"], namespace_id=ns.id, principal_id=agent.id)
        [span] = spans_named(exporter, name="vfs.stat_many")
        assert _is_failed(span, error_type="ValueError")
        assert "vfs.path" not in span.attributes

    @pytest.mark.asyncio
    async def test_successful_span_has_no_error_type(self, otel_vfs_instance):
        """WriteSpanAttributes: a successful write's span has no error status and no error.type."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="cleanwrite", perms={"read", "write"})
        with captured_spans() as exporter:
            await vfs.write("/a.md", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        [span] = spans_named(exporter, name="vfs.write")
        assert _is_clean(span)


class TestRunSpans:
    """OTelSpansOnAllOperations: a vfs.execute span classifies the run's result."""

    @pytest.mark.asyncio
    async def test_failed_run_traced(self, otel_vfs_instance):
        """FailedRunTraced: a timed-out run fails with error.type timeout and has no process.exit.code."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="runtimeout", perms={"read", "execute"})
        with captured_spans() as exporter:
            result = await _run(
                vfs, ns=ns.id, who=agent.id, provider=_ResultProvider(sleep_seconds=10.0), timeout=0.05
            )
        assert result.error_type == "timeout"
        [span] = spans_named(exporter, name="vfs.execute")
        assert _is_failed(span, error_type="timeout")
        assert "process.exit.code" not in span.attributes

    @pytest.mark.asyncio
    @pytest.mark.skipif(importlib.util.find_spec("just_bash") is None, reason="just-bash not installed")
    async def test_nonzero_exit_run_traced(self, otel_vfs_instance):
        """NonzeroExitRunTraced: the run fails with nonzero_exit and its exit code; its inner reads do not fail."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="runexit", perms={"read", "write", "execute"})
        await vfs.write("/docs/a.md", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        with captured_spans() as exporter:
            result = await vfs.execute(
                "cat /docs/a.md\nexit 1", namespace_id=ns.id, principal_id=agent.id, provider_name="just-bash"
            )
        assert (result.error_type, result.exit_code) == ("nonzero_exit", 1)
        [span] = spans_named(exporter, name="vfs.execute")
        assert _is_failed(span, error_type="nonzero_exit")
        assert span.attributes["process.exit.code"] == 1
        inner = [
            s
            for s in exporter.get_finished_spans()
            if s.name.startswith("vfs.") and descends_from(exporter, span=s, ancestor=span)
        ]
        assert inner
        assert all(_is_clean(s) for s in inner)

    @pytest.mark.asyncio
    @pytest.mark.skipif(importlib.util.find_spec("pydantic_monty") is None, reason="pydantic-monty not installed")
    async def test_refused_inside_run_traced(self, otel_vfs_instance):
        """RefusedInsideRunTraced: the run fails with permission_denied; the refused inner call names its class."""
        vfs = otel_vfs_instance
        ns, admin, agent = await admin_and_agent(vfs, operations={"read", "write"}, namespace_name="runrefused")
        await vfs.write("/secret/file.txt", namespace_id=ns.id, data=b"secret", principal_id=agent.id)
        restricted = await vfs.create_principal("restricted")
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=restricted.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"execute", "read"},
        )
        with captured_spans() as exporter:
            result = await vfs.execute(
                "await cat('/secret/file.txt')",
                namespace_id=ns.id,
                principal_id=restricted.id,
                provider_name="monty",
                cwd="/workspace/",
            )
        assert result.error_type == "permission_denied"
        [span] = spans_named(exporter, name="vfs.execute")
        assert _is_failed(span, error_type="permission_denied")
        assert any(
            s.name.startswith("vfs.")
            and descends_from(exporter, span=s, ancestor=span)
            and s.attributes.get("error.type") == "PermissionDeniedError"
            for s in exporter.get_finished_spans()
        )

    @pytest.mark.asyncio
    async def test_successful_run_has_no_error_type(self, otel_vfs_instance):
        """SuccessfulRunHasNoErrorType: a successful run's span has no error status, error.type, or exit code."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="runclean", perms={"read", "execute"})
        with captured_spans() as exporter:
            await _run(vfs, ns=ns.id, who=agent.id, provider=_ResultProvider())
        [span] = spans_named(exporter, name="vfs.execute")
        assert _is_clean(span)
        assert "process.exit.code" not in span.attributes


class TestDurationMetric:
    """OTelMetrics, collected with an in-memory metric reader."""

    @pytest.mark.asyncio
    async def test_operation_duration_counts_calls(self, otel_vfs_instance):
        """OperationDurationCountsCalls: the histogram is in seconds and counts calls per operation name."""
        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="durcount", perms={"read", "write"})
        with captured_metrics() as reader:
            for n in range(3):
                await vfs.write(f"/f{n}.md", namespace_id=ns.id, data=b"x", principal_id=agent.id)
            for _ in range(5):
                await vfs.read("/f0.md", namespace_id=ns.id, principal_id=agent.id)
            points, unit = histogram_points(reader, name="vfs.operation.duration")
        assert unit == "s"
        assert sorted(points, key=str) == sorted(
            [
                ({"vfs.operation.name": "read", "vfs.namespace": ns.id}, 5),
                ({"vfs.operation.name": "write", "vfs.namespace": ns.id}, 3),
            ],
            key=str,
        )

    @pytest.mark.asyncio
    async def test_failed_read_measured(self, otel_vfs_instance):
        """FailedCallMeasured: a read that raises NotFoundError is counted apart, with its error.type."""
        from vfs.errors import NotFoundError

        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="durfail", perms={"read", "write"})
        await vfs.write("/a.md", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        with captured_metrics() as reader:
            for _ in range(2):
                await vfs.read("/a.md", namespace_id=ns.id, principal_id=agent.id)
            with pytest.raises(NotFoundError):
                await vfs.read("/missing.md", namespace_id=ns.id, principal_id=agent.id)
            points, _unit = histogram_points(reader, name="vfs.operation.duration")
        read = {"vfs.operation.name": "read", "vfs.namespace": ns.id}
        assert sorted(points, key=str) == sorted([(read, 2), ({**read, "error.type": "NotFoundError"}, 1)], key=str)

    @pytest.mark.asyncio
    async def test_failed_run_measured(self, otel_vfs_instance):
        """FailedRunMeasured: a run that returns nonzero_exit is counted apart, with its error.type."""
        from vfs.protocols.execution import ExecutionResult

        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="durrun", perms={"read", "execute"})
        failed = ExecutionResult(
            success=False, output=None, error_type="nonzero_exit", error_message="exit 1", exit_code=1
        )
        with captured_metrics() as reader:
            await _run(vfs, ns=ns.id, who=agent.id, provider=_ResultProvider())
            await _run(vfs, ns=ns.id, who=agent.id, provider=_ResultProvider(failed))
            points, _unit = histogram_points(reader, name="vfs.operation.duration")
        run = {"vfs.operation.name": "execute", "vfs.namespace": ns.id}
        assert sorted(points, key=str) == sorted([(run, 1), ({**run, "error.type": "nonzero_exit"}, 1)], key=str)

    @pytest.mark.asyncio
    async def test_every_kind_of_call_measured(self, otel_vfs_instance):
        """EveryKindOfCallMeasured: a read, a grant, and a gc run each record one measurement."""
        vfs = otel_vfs_instance
        ns, admin, agent = await admin_and_agent(vfs, operations={"read", "write"}, namespace_name="durkinds")
        await vfs.write("/a.md", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        with captured_metrics() as reader:
            await vfs.read("/a.md", namespace_id=ns.id, principal_id=agent.id)
            await vfs.grant(
                grantor_id=admin.id, grantee_id=agent.id, namespace_id=ns.id, path_prefix="/", operations={"delete"}
            )
            await vfs.run_gc()
            points, _unit = histogram_points(reader, name="vfs.operation.duration")
        assert sorted((attrs["vfs.operation.name"], count) for attrs, count in points) == [
            ("gc", 1),
            ("grant", 1),
            ("read", 1),
        ]

    @pytest.mark.asyncio
    async def test_cancelled_call_measured(self, otel_vfs_instance, monkeypatch):
        """CancelledCallTraced: a cancelled read records one measurement with error.type CancelledError."""
        _exporter, points, ns = await _cancelled_read(otel_vfs_instance, monkeypatch=monkeypatch)
        assert points == [({"vfs.operation.name": "read", "vfs.namespace": ns.id, "error.type": "CancelledError"}, 1)]

    @pytest.mark.asyncio
    async def test_read_refusal_on_cwd_counted_once(self, otel_vfs_instance):
        """ReadRefusalOnCwdCountedOnce: an execute refused for lack of read on cwd records one failed measurement."""
        from vfs.errors import PermissionDeniedError

        vfs = otel_vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="durcwd", perms={"execute"})
        with captured_metrics() as reader, pytest.raises(PermissionDeniedError):
            await _run(vfs, ns=ns.id, who=agent.id, provider=_ResultProvider())
        points, _unit = histogram_points(reader, name="vfs.operation.duration")
        assert points == [
            ({"vfs.operation.name": "execute", "vfs.namespace": ns.id, "error.type": "PermissionDeniedError"}, 1)
        ]

    @pytest.mark.asyncio
    async def test_duration_bucket_advisory(self, otel_vfs_instance):
        """OTelMetrics: the histogram's buckets are the boundaries advised for durations in seconds."""
        vfs = otel_vfs_instance
        with captured_metrics() as reader:
            await vfs.create_principal("bucketed")
            data = reader.get_metrics_data()
        [metric] = [
            m
            for rm in data.resource_metrics
            for sm in rm.scope_metrics
            for m in sm.metrics
            if m.name == "vfs.operation.duration"
        ]
        [point] = metric.data.data_points
        assert list(point.explicit_bounds) == [
            0.005,
            0.01,
            0.025,
            0.05,
            0.075,
            0.1,
            0.25,
            0.5,
            0.75,
            1,
            2.5,
            5,
            7.5,
            10,
        ]

    @pytest.mark.asyncio
    async def test_no_metric_when_disabled(self, vfs_instance):
        """NoOpWhenDisabled: with OTel off, a read records no measurement and creates no span."""
        vfs = vfs_instance
        ns, agent = await _agent_with(vfs, ns_name="durdisabled", perms={"read", "write"})
        await vfs.write("/a.md", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        with captured_spans() as exporter, captured_metrics() as reader:
            await vfs.read("/a.md", namespace_id=ns.id, principal_id=agent.id)
            assert histogram_points(reader, name="vfs.operation.duration") == ([], None)
        assert exporter.get_finished_spans() == ()

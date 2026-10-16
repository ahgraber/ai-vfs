"""Audit log helpers with OTel trace ID correlation."""

from __future__ import annotations

from datetime import datetime, timezone
import posixpath

from opentelemetry import trace as otel_trace
from ulid import ULID

from vfs.models import AuditEvent


def _current_trace_id() -> str | None:
    span = otel_trace.get_current_span()
    ctx = span.get_span_context()
    if ctx and ctx.trace_id != 0:
        return format(ctx.trace_id, "032x")
    return None


async def audit(meta_store, *, event: AuditEvent, audit_log_enabled: bool) -> None:
    """Persist an audit event if auditing is enabled."""
    if not audit_log_enabled:
        return
    event = event.model_copy(update={"trace_id": _current_trace_id()})
    await meta_store.append_audit_event(event=event)


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def audit_write(
    meta_store,
    *,
    namespace_id: str,
    principal_id: str,
    path: str,
    version_id: str,
    content_hash: str,
    size: int,
    audit_log_enabled: bool,
) -> None:
    """Record a write operation to the audit log."""
    event = AuditEvent(
        event_id=str(ULID()),
        timestamp=_now(),
        namespace_id=namespace_id,
        principal_id=principal_id,
        operation="write",
        path=path,
        version_id=version_id,
        detail={"content_hash": content_hash, "size": size},
    )
    await audit(meta_store, event=event, audit_log_enabled=audit_log_enabled)


async def audit_delete(
    meta_store,
    *,
    namespace_id: str,
    principal_id: str,
    path: str,
    version_id: str,
    audit_log_enabled: bool,
) -> None:
    """Record a delete operation to the audit log."""
    event = AuditEvent(
        event_id=str(ULID()),
        timestamp=_now(),
        namespace_id=namespace_id,
        principal_id=principal_id,
        operation="delete",
        path=path,
        version_id=version_id,
    )
    await audit(meta_store, event=event, audit_log_enabled=audit_log_enabled)


async def audit_rollback(
    meta_store,
    *,
    namespace_id: str,
    principal_id: str,
    path: str,
    version_id: str,
    target_version_id: str,
    audit_log_enabled: bool,
) -> None:
    """Record a rollback operation to the audit log."""
    event = AuditEvent(
        event_id=str(ULID()),
        timestamp=_now(),
        namespace_id=namespace_id,
        principal_id=principal_id,
        operation="rollback",
        path=path,
        version_id=version_id,
        detail={"target_version_id": target_version_id},
    )
    await audit(meta_store, event=event, audit_log_enabled=audit_log_enabled)


async def audit_copy(
    meta_store,
    *,
    namespace_id: str,
    principal_id: str,
    src_path: str,
    dst_path: str,
    version_id: str,
    audit_log_enabled: bool,
) -> None:
    """Record a copy operation to the audit log."""
    event = AuditEvent(
        event_id=str(ULID()),
        timestamp=_now(),
        namespace_id=namespace_id,
        principal_id=principal_id,
        operation="copy",
        path=dst_path,
        version_id=version_id,
        detail={"src_path": src_path},
    )
    await audit(meta_store, event=event, audit_log_enabled=audit_log_enabled)


async def audit_move(
    meta_store,
    *,
    namespace_id: str,
    principal_id: str,
    moved: list[tuple[str, str, str]],
    displaced: list[tuple[str, str, str]],
    replace: bool,
    audit_log_enabled: bool,
    partial: bool = False,
) -> None:
    """Record one move event containing every renamed and displaced file.

    ``partial`` marks a move that failed on a store without multi-document transactions
    after some of its writes persisted; the event then lists only what completed and its
    detail carries ``"partial": True``.
    """
    destinations = [dst for _, _, dst in moved] or [former_path for _, former_path, _ in displaced]
    event_path = destinations[0] if len(destinations) == 1 else posixpath.commonpath(destinations).rstrip("/") + "/"
    detail: dict = {
        "moved": [{"file_id": file_id, "src": src, "dst": dst} for file_id, src, dst in moved],
        "displaced": [
            {"file_id": file_id, "former_path": former_path, "trash_path": trash_path}
            for file_id, former_path, trash_path in displaced
        ],
        "replace": replace,
    }
    if partial:
        detail["partial"] = True
    event = AuditEvent(
        event_id=str(ULID()),
        timestamp=_now(),
        namespace_id=namespace_id,
        principal_id=principal_id,
        operation="move",
        path=event_path,
        detail=detail,
    )
    await audit(meta_store, event=event, audit_log_enabled=audit_log_enabled)


async def audit_execute(
    meta_store,
    *,
    namespace_id: str,
    principal_id: str,
    path: str,
    provider: str,
    success: bool,
    error_type: str | None = None,
    audit_log_enabled: bool,
) -> None:
    """Record a sandboxed execute invocation as a single audit event.

    Distinct from — and in addition to — the per-operation audit events of any
    state-changing file operations the executed code performs. ``path`` is the
    invocation cwd; ``detail`` carries the provider and the outcome (plus the
    ``error_type`` on failure).
    """
    detail: dict = {"provider": provider, "outcome": "success" if success else "failure"}
    if not success and error_type is not None:
        detail["error_type"] = error_type
    event = AuditEvent(
        event_id=str(ULID()),
        timestamp=_now(),
        namespace_id=namespace_id,
        principal_id=principal_id,
        operation="execute",
        path=path,
        detail=detail,
    )
    await audit(meta_store, event=event, audit_log_enabled=audit_log_enabled)


async def audit_permission_change(
    meta_store,
    *,
    namespace_id: str,
    grantor_id: str,
    grantee_id: str,
    path_prefix: str,
    operations: set[str],
    audit_log_enabled: bool,
) -> None:
    """Record a permission grant or modification to the audit log."""
    event = AuditEvent(
        event_id=str(ULID()),
        timestamp=_now(),
        namespace_id=namespace_id,
        principal_id=grantor_id,
        operation="permission_change",
        detail={
            "grantee_id": grantee_id,
            "path_prefix": path_prefix,
            "operations": sorted(operations),
        },
    )
    await audit(meta_store, event=event, audit_log_enabled=audit_log_enabled)


async def audit_namespace_creation(
    meta_store,
    *,
    namespace_id: str,
    principal_id: str,
    display_name: str,
    audit_log_enabled: bool,
) -> None:
    """Record the creation of a namespace, in that namespace, to the audit log."""
    event = AuditEvent(
        event_id=str(ULID()),
        timestamp=_now(),
        namespace_id=namespace_id,
        principal_id=principal_id,
        operation="create_namespace",
        detail={"display_name": display_name},
    )
    await audit(meta_store, event=event, audit_log_enabled=audit_log_enabled)


async def audit_gc_run(
    meta_store,
    *,
    namespace_id: str | None,
    versions_reclaimed: int,
    blobs_reclaimed: int,
    audit_log_enabled: bool,
) -> None:
    """Record a garbage collection run to the audit log."""
    event = AuditEvent(
        event_id=str(ULID()),
        timestamp=_now(),
        namespace_id=namespace_id or "__system__",
        principal_id="__system__",
        operation="gc_run",
        detail={
            "versions_reclaimed": versions_reclaimed,
            "blobs_reclaimed": blobs_reclaimed,
        },
    )
    await audit(meta_store, event=event, audit_log_enabled=audit_log_enabled)

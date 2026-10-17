"""Observability: the traces, metrics, and audit events the VFS emits.

Traces and metrics share one switch, ``otel_enabled``.  The audit log has its own switch,
``audit_log_enabled``.  Both are settings in :class:`VFSConfig`; to start, set them there.

Traces and metrics use OpenTelemetry (OTel).  The VFS records them through the global OTel
tracer and meter named ``vfs``.  It does not configure an exporter; the host application does.
``otel_enabled`` (environment variable ``AIFS_OTEL_ENABLED``, default true) turns both on or off.

- Each VFS operation (``read``, ``write``, ``delete``, ``copy``, ``move``, ``rollback``, ``stat``, ``stat_many``,
  ``lookup``, ``list``, ``versions``, ``search``, ``execute``, ``reindex``, and ``gc``) opens one span named
  ``vfs.<operation>``.  The span carries the attributes ``vfs.namespace``, ``vfs.path``, and
  ``vfs.principal_id`` when the operation has them.
- Inside an operation, each async method that the store protocols declare opens a child span named
  ``metadata.<method>``, ``blob.<method>``, or, for a store with native text search,
  ``search.<method>``.  The maintenance operations ``gc`` and ``reindex``
  open no child spans, so a long run stays one span.
- Two metrics describe operations: the counter ``vfs.operation.count`` and the histogram
  ``vfs.operation.duration`` in milliseconds.  Both carry the attributes ``vfs.operation`` and,
  when the operation has a namespace, ``vfs.namespace``.  An operation that raises records
  neither.
- The histogram ``vfs.blob.size``, in bytes, records the size of each blob the VFS stores.

The audit log is a record of changes, stored as :class:`AuditEvent` rows in the metadata store.
``audit_log_enabled`` (``AIFS_AUDIT_LOG_ENABLED``, default true) turns it on or off.  The VFS
appends one event for each of these operations: ``write``, ``delete``, ``rollback``, ``copy``,
``move``, ``execute``, ``permission_change``, ``create_namespace``, and ``gc_run``.  Reads and
searches are not audited.  An event holds the namespace, the principal, the path and version when
they apply, and operation-specific detail.  When the call runs inside an active trace, the event
also holds the span's trace ID, so you can join an audit row to its trace.

Notes:
    The audit log shares the metadata store.  The VFS offers no call that reads events back;
    query the store's ``audit_events`` table (SQL stores) or collection (MongoDB).

See Also:
    VFSConfig: the ``otel_enabled`` and ``audit_log_enabled`` settings.
    AuditEvent: the fields of an audit event.
"""

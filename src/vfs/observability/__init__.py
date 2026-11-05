"""Observability: the traces, metrics, and audit events the VFS emits.

Traces and metrics share one switch, ``otel_enabled``.  The audit log has its own switch,
``audit_log_enabled``.  Both are settings in :class:`VFSConfig`; to start, set them there.

Traces and metrics use OpenTelemetry (OTel).  The VFS records them through the global OTel
tracer and meter named ``vfs``.  It does not configure an exporter; the host application does.
``otel_enabled`` (environment variable ``AIFS_OTEL_ENABLED``, default true) turns both on or off.

- Each call to a public VFS method opens one span named ``vfs.<method>`` (``vfs.gc`` for
  ``run_gc``), except ``initialize``, ``close``, and the ``iter_*`` iterators, whose pages come
  from traced methods.  The span covers the whole call, argument and permission checks included.
  It carries the attributes ``vfs.namespace``, ``vfs.path``, and ``vfs.principal_id`` when the
  call names them.  A ``copy`` or ``move`` span sets ``vfs.path`` to the destination and
  ``vfs.source_path`` to the source.  A ``write`` span also carries the ``vfs.version_number``,
  ``vfs.content_hash``, and ``vfs.blob_size_bytes`` of the version it created.
- A call fails when it raises, or when ``execute`` returns a result with ``success=False``.  A
  failed span has error status and ``error.type``: the exception's class name without its module,
  such as ``PermissionDeniedError``, or the result's ``error_type`` (``_OTHER`` when the result
  names none).  An ``execute`` span carries ``process.exit.code`` when the run has an exit code.
- Inside an operation, each async method that the store protocols declare opens a child span named
  ``metadata.<method>``, ``blob.<method>``, or, for a store with native text search,
  ``search.<method>``.  The maintenance operations ``gc``, ``reindex``, and
  ``repair_blob_registry`` open no child spans, so a long run stays one span.
- The histogram ``vfs.operation.duration``, in seconds, records one measurement for every traced
  call, whether it fails or not.  It carries ``vfs.operation.name`` (the span name without
  ``vfs.``), ``vfs.namespace`` when the span carries it, and ``error.type`` when the call failed.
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

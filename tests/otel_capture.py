"""Capture finished OTel spans in memory for span assertions."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from opentelemetry.trace import StatusCode


@contextmanager
def captured_spans() -> Iterator:
    """Install an in-memory SDK tracer provider for the block and yield its exporter.

    The prior provider is restored on exit, whether or not the block raises. Spans that
    finish before the block opens are not captured, so a test opens it around its act phase.

    OpenTelemetry's module-level ``ProxyTracer`` (``tracing._tracer``) caches the
    first real provider it resolves in ``_real_tracer`` and never re-resolves. An
    earlier test that installed a provider therefore poisons this one — spans go to
    the stale (torn-down) provider and never reach ``exporter``. Clearing the cache
    on install forces re-resolution against the provider just set; clearing it on
    restore leaves no stale delegate for the next test.
    """
    from opentelemetry import trace as otel_trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from vfs.observability import tracing

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    prior = otel_trace._TRACER_PROVIDER  # type: ignore[attr-defined]
    otel_trace._TRACER_PROVIDER = provider  # type: ignore[attr-defined]
    tracing._tracer._real_tracer = None  # type: ignore[attr-defined]  # force re-resolve to `provider`
    try:
        yield exporter
    finally:
        otel_trace._TRACER_PROVIDER = prior  # type: ignore[attr-defined]
        tracing._tracer._real_tracer = None  # type: ignore[attr-defined]


@contextmanager
def captured_metrics() -> Iterator:
    """Back the ``vfs`` meter's instruments with an in-memory SDK reader for the block and yield the reader.

    The API's proxy meter (``tracing._meter``) creates its real instruments when it learns of a
    provider.  Setting the global provider works only once per process, so the block hands the
    provider to the proxy meter directly, and on exit detaches the meter and every instrument,
    which then drop measurements again.
    """
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from vfs.observability import tracing

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    tracing._meter.on_set_meter_provider(provider)  # type: ignore[attr-defined]
    try:
        yield reader
    finally:
        tracing._meter._real_meter = None  # type: ignore[attr-defined]
        for instrument in tracing._meter._instruments:  # type: ignore[attr-defined]
            instrument._real_instrument = None
        provider.shutdown()


def histogram_metric(reader, *, name):
    """Return the histogram ``name`` the reader collected, or ``None`` when it collected none."""
    data = reader.get_metrics_data()
    metrics = [
        metric
        for resource_metrics in (data.resource_metrics if data else [])
        for scope_metrics in resource_metrics.scope_metrics
        for metric in scope_metrics.metrics
        if metric.name == name
    ]
    if not metrics:
        return None
    [metric] = metrics
    return metric


def histogram_points(reader, *, name):
    """Return ``(attributes, count)`` for each data point of histogram ``name``, and the histogram's unit.

    Returns ``([], None)`` when the reader collected no histogram called ``name``.
    """
    metric = histogram_metric(reader, name=name)
    if metric is None:
        return [], None
    return [(dict(p.attributes), p.count) for p in metric.data.data_points], metric.unit


def is_failed(span, *, error_type):
    """Return whether ``span`` has error status and carries ``error.type = error_type``."""
    return span.status.status_code is StatusCode.ERROR and span.attributes.get("error.type") == error_type


def is_clean(span):
    """Return whether ``span`` has no error status and no ``error.type``."""
    return span.status.status_code is not StatusCode.ERROR and "error.type" not in span.attributes


def spans_named(exporter, *, name):
    """Return the finished spans called ``name``."""
    return [s for s in exporter.get_finished_spans() if s.name == name]


def root_names(exporter):
    """Return the names of the finished spans that have no parent."""
    return [s.name for s in exporter.get_finished_spans() if s.parent is None]


def descends_from(exporter, *, span, ancestor):
    """Return whether ``ancestor`` is on ``span``'s parent chain, the transitive form of :func:`children_of`."""
    by_id = {s.context.span_id: s for s in exporter.get_finished_spans()}
    parent = span.parent
    while parent is not None:
        if parent.span_id == ancestor.context.span_id:
            return True
        parent = by_id[parent.span_id].parent if parent.span_id in by_id else None
    return False


def children_of(exporter, *, parent):
    """Return the finished spans whose direct parent is ``parent``."""
    return [
        s for s in exporter.get_finished_spans() if s.parent is not None and s.parent.span_id == parent.context.span_id
    ]

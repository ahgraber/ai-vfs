"""Capture finished OTel spans in memory for span assertions."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager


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
    """Back the VFS meter's instruments with an in-memory SDK reader for the block; yield the reader.

    The VFS creates its instruments at import through OpenTelemetry's proxy meter, which
    binds them to a real meter only when a global provider is set, and a global provider
    can be set once per process.  This binds the proxy meter to a fresh provider directly
    and restores the prior backing on exit, so each block sees only its own measurements.
    """
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from vfs.observability import tracing

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    meter = tracing._meter
    prior_meter = meter._real_meter  # type: ignore[attr-defined]
    prior_instruments = [(instrument, instrument._real_instrument) for instrument in meter._instruments]  # type: ignore[attr-defined]
    meter.on_set_meter_provider(provider)  # type: ignore[attr-defined]
    try:
        yield reader
    finally:
        meter._real_meter = prior_meter  # type: ignore[attr-defined]
        for instrument, real_instrument in prior_instruments:
            instrument._real_instrument = real_instrument


def histogram_points(reader, name):
    """Return the data points ``reader`` holds for the histogram called ``name``, one per attribute set."""
    data = reader.get_metrics_data()
    if data is None:
        return []
    return [
        point
        for resource_metrics in data.resource_metrics
        for scope_metrics in resource_metrics.scope_metrics
        for metric in scope_metrics.metrics
        if metric.name == name
        for point in metric.data.data_points
    ]


def spans_named(exporter, name):
    """Return the finished spans called ``name``."""
    return [s for s in exporter.get_finished_spans() if s.name == name]


def children_of(exporter, parent):
    """Return the finished spans whose direct parent is ``parent``."""
    return [
        s for s in exporter.get_finished_spans() if s.parent is not None and s.parent.span_id == parent.context.span_id
    ]

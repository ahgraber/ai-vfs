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

"""OTel tracing and metrics helpers: the operation span, child spans on store calls, and metric recorders."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import inspect
from typing import Any

from opentelemetry import metrics, trace

_tracer = trace.get_tracer("vfs")
_meter = metrics.get_meter("vfs")

op_counter = _meter.create_counter("vfs.operation.count", unit="1")
op_histogram = _meter.create_histogram("vfs.operation.duration", unit="ms")
blob_histogram = _meter.create_histogram("vfs.blob.size", unit="By")


#: Whether store and native text search calls made now get child spans.
_child_spans: ContextVar[bool] = ContextVar("vfs_child_spans", default=False)


@contextmanager
def vfs_span(operation: str, *, attrs: dict[str, Any], otel_enabled: bool, child_spans: bool = True):
    """Open the span ``vfs.<operation>`` with ``attrs`` and yield it; yield ``None`` when ``otel_enabled`` is false.

    Store and native text search calls made inside the span get child spans unless ``child_spans``
    is false; maintenance runs pass false so a long run stays one span.
    """
    if not otel_enabled:
        yield None
        return
    token = _child_spans.set(child_spans)
    try:
        with _tracer.start_as_current_span(f"vfs.{operation}", attributes=attrs) as span:
            yield span
    finally:
        _child_spans.reset(token)


def instrument_calls(obj: Any, *, prefix: str, protocol: type) -> None:
    """Make each coroutine method ``protocol`` declares open a ``<prefix>.<method>`` span on ``obj``.

    A call gets a span only inside a ``vfs_span`` that allows child spans, so calls
    outside an operation never start a trace of their own.  The wrappers are instance
    attributes, so ``obj`` keeps its type.  Each call looks the method up on ``type(obj)``,
    so a patch of the class method still takes effect.  A call that does not return an
    awaitable (an async generator) passes through without a span.
    """
    for name, member in vars(protocol).items():
        if name.startswith("_") or not inspect.iscoroutinefunction(member) or not hasattr(type(obj), name):
            continue
        setattr(obj, name, _traced_method(obj, span_name=f"{prefix}.{name}", name=name))


def _traced_method(obj: Any, *, span_name: str, name: str):
    def call(*args: Any, **kwargs: Any) -> Any:
        attr = inspect.getattr_static(type(obj), name)
        method = attr.__get__(obj, type(obj)) if hasattr(attr, "__get__") else attr
        result = method(*args, **kwargs)
        if not inspect.isawaitable(result) or not _child_spans.get():
            return result
        return _await_in_span(span_name, awaitable=result)

    return call


async def _await_in_span(span_name: str, *, awaitable: Any) -> Any:
    with _tracer.start_as_current_span(span_name):
        return await awaitable


def record_op(operation: str, *, duration_ms: float, attrs: dict[str, Any], otel_enabled: bool) -> None:
    """Record operation count and duration metrics."""
    if not otel_enabled:
        return
    op_counter.add(1, {"vfs.operation": operation, **attrs})
    op_histogram.record(duration_ms, {"vfs.operation": operation, **attrs})


def record_blob_size(size: int, *, otel_enabled: bool) -> None:
    """Record blob size metric."""
    if not otel_enabled:
        return
    blob_histogram.record(size)

"""OTel tracing and metrics helpers: the operation span, child spans on store calls, and metric recorders."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import functools
import inspect
import time
from typing import Any, ParamSpec, TypeVar

from opentelemetry import metrics, trace
from opentelemetry.trace import Status, StatusCode

_tracer = trace.get_tracer("vfs")
_meter = metrics.get_meter("vfs")

#: The bucket boundaries the HTTP semantic conventions advise for durations in seconds.
DURATION_BUCKETS = [0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10]

op_histogram = _meter.create_histogram(
    "vfs.operation.duration", unit="s", explicit_bucket_boundaries_advisory=DURATION_BUCKETS
)
blob_histogram = _meter.create_histogram("vfs.blob.size", unit="By")


#: Whether store and native text search calls made now get child spans.
_child_spans: ContextVar[bool] = ContextVar("vfs_child_spans", default=False)


@contextmanager
def vfs_span(
    operation: str,
    *,
    attrs: dict[str, Any],
    child_spans: bool = True,
):
    """Open the span ``vfs.<operation>`` with ``attrs`` and yield it.

    The caller checks ``otel_enabled`` first; with no OTel SDK installed, the span is the API's no-op span.

    Store and native text search calls made inside the span get child spans unless ``child_spans``
    is false; maintenance runs pass false so a long run stays one span.  The SDK records no
    exception event and sets no status when the body raises; the caller does both, so it can set
    ``error.type``.
    """
    token = _child_spans.set(child_spans)
    try:
        with _tracer.start_as_current_span(
            f"vfs.{operation}",
            attributes=attrs,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            yield span
    finally:
        _child_spans.reset(token)


_P = ParamSpec("_P")
_R = TypeVar("_R")


@dataclass(frozen=True, kw_only=True)
class SpanAttrs:
    """How a traced call's span attributes come from its arguments.

    ``compute`` receives the call's bound arguments, keyed by parameter name, and returns the
    attributes.  ``parameters`` names the parameters ``compute`` reads; :func:`traced` refuses a
    method that lacks one, so a renamed parameter fails at import instead of dropping the attributes.
    """

    parameters: frozenset[str]
    compute: Callable[[Mapping[str, Any]], dict[str, Any]]


#: Returns the ``error.type`` of a returned value (``None`` when the call did not fail), and the
#: attributes to add to the span.
ResultClassifier = Callable[[Any], tuple[str | None, dict[str, Any]]]


def traced(
    operation: str,
    attrs: SpanAttrs,
    *,
    child_spans: bool = True,
    classify_result: ResultClassifier | None = None,
) -> Callable[[Callable[_P, Awaitable[_R]]], Callable[_P, Awaitable[_R]]]:
    """Make a ``VFS`` coroutine method one operation: a ``vfs.<operation>`` span over the whole call, and one measurement.

    The span opens before the method body runs, so argument and permission checks run inside it.
    ``attrs`` computes the span's starting attributes from the call's arguments, defaults applied.
    Decorating a method that lacks a parameter ``attrs`` reads raises ``TypeError``.
    A call fails when it raises (``asyncio.CancelledError`` included) or when ``classify_result``
    returns an ``error.type`` for the returned value.  A failed span gets error status with no
    description and ``error.type``: the exception's ``__qualname__``, or the classifier's value.
    Every call records its duration, whether it fails or not, with the span's ``error.type``.
    The method's instance must have ``_config.otel_enabled``; when it is false, the method runs
    with no span and no measurement.
    """

    def decorate(method: Callable[_P, Awaitable[_R]]) -> Callable[_P, Awaitable[_R]]:
        signature = inspect.signature(method)
        missing = attrs.parameters - signature.parameters.keys()
        if missing:
            names = ", ".join(sorted(missing))
            label = getattr(method, "__qualname__", method)
            raise TypeError(f"{label} has no parameter {names} for its span attributes")

        @functools.wraps(method)
        async def call(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            instance: Any = args[0]
            if not instance._config.otel_enabled:
                return await method(*args, **kwargs)
            span_attrs = _call_attrs(attrs, signature=signature, args=args, kwargs=kwargs)
            metric_attrs = {"vfs.namespace": span_attrs["vfs.namespace"]} if "vfs.namespace" in span_attrs else {}
            error_type: str | None = None
            started = time.monotonic()
            with vfs_span(operation, attrs=span_attrs, child_spans=child_spans) as span:
                try:
                    result = await method(*args, **kwargs)
                except BaseException as exc:
                    error_type = type(exc).__qualname__
                    span.record_exception(exc)
                    _mark_failed(span, error_type=error_type)
                    raise
                else:
                    error_type = _classify(result, span=span, classify_result=classify_result)
                    return result
                finally:
                    record_op(
                        operation,
                        duration_s=time.monotonic() - started,
                        attrs=metric_attrs,
                        error_type=error_type,
                    )

        return call

    return decorate


def _call_attrs(
    attrs: SpanAttrs, *, signature: inspect.Signature, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> dict[str, Any]:
    """Return the attributes ``attrs`` computes from the call's arguments; ``{}`` if they do not bind or it raises.

    The span starts with these attributes, so a sampler can read them.  The call runs either way,
    and the method raises its own error inside the span: telemetry never changes a call's outcome.
    """
    try:
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        return attrs.compute(bound.arguments)
    except Exception:  # noqa: BLE001
        return {}


def _classify(result: Any, *, span: Any, classify_result: ResultClassifier | None) -> str | None:
    """Apply ``classify_result`` to ``result`` on ``span``; return the ``error.type`` it gives, if any.

    A classifier that raises leaves the span unclassified: telemetry never changes a call's outcome.
    """
    if classify_result is None:
        return None
    try:
        error_type, result_attrs = classify_result(result)
    except Exception:  # noqa: BLE001
        return None
    span.set_attributes(result_attrs)
    if error_type is not None:
        _mark_failed(span, error_type=error_type)
    return error_type


def _mark_failed(span: Any, *, error_type: str) -> None:
    # No status description: it would repeat ``error.type``, and an error message can name a
    # principal or carry a script's stderr.
    span.set_status(Status(StatusCode.ERROR))
    span.set_attribute("error.type", error_type)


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
        setattr(obj, name, _child_span_method(obj, span_name=f"{prefix}.{name}", name=name))


def _child_span_method(obj: Any, *, span_name: str, name: str):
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


def record_op(operation: str, *, duration_s: float, attrs: dict[str, Any], error_type: str | None = None) -> None:
    """Record one call's duration in seconds, labeled ``vfs.operation.name`` and, for a failed call, ``error.type``.

    The caller checks ``otel_enabled`` first.
    """
    labels = {"vfs.operation.name": operation, **attrs}
    if error_type is not None:
        labels["error.type"] = error_type
    op_histogram.record(duration_s, labels)


def record_blob_size(size: int, *, otel_enabled: bool) -> None:
    """Record blob size metric."""
    if not otel_enabled:
        return
    blob_histogram.record(size)

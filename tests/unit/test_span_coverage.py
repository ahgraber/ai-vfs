"""Span coverage: every public ``VFS`` method creates its span, or is exempt by name.

Each traced method has a recipe: a valid call, and for a method with an argument check or a
permission check, a call that check refuses.  A new public method fails
``test_every_public_method_has_a_recipe`` until it gets a recipe or an exemption.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from unittest.mock import patch

import pytest
from tests.execution_fakes import FakeProvider
from tests.otel_capture import (
    captured_metrics,
    captured_spans,
    descends_from,
    histogram_points,
    is_clean,
    is_failed,
    spans_named,
)
from tests.store_probes import fail_every_store_call
from tests.vfs_world import admin_and_reader

from vfs.errors import PermissionDeniedError
from vfs.execution import registry
from vfs.models import SearchType
from vfs.vfs import VFS

#: The methods the spec exempts from tracing: the lifecycle calls, and the paged iterators,
#: whose pages come from traced methods.
_EXEMPT = {"initialize", "close", "iter_list", "iter_children", "iter_search", "iter_versions"}

#: The traced methods that make no argument check or permission check, so no call refuses.
_NEVER_REFUSED = {"run_gc", "repair_blob_registry", "resolve_name", "create_principal", "create_namespace"}

#: The recipes whose call reads the store to build its arguments, so a failing store stops the
#: recipe before the method under test runs.
_ARGUMENTS_READ_FROM_STORE = {"bootstrap_admin", "index_profile_migrate", "index_profile_retire"}


@dataclass
class _World:
    """A namespace with ``/docs/a.md`` (two versions), its admin, an agent, and an outsider with no grant."""

    vfs: VFS
    ns: str
    admin: str
    agent: str
    outsider: str


Call = Callable[[_World], Awaitable[object]]


@dataclass
class _Recipe:
    call: Call
    refused: Call | None = None
    refused_by: type[Exception] | None = None
    prepare: Call | None = None


def _file_op(make: Callable[[_World, str], Awaitable[object]]) -> _Recipe:
    """A recipe for a file operation: the agent's call succeeds, and the outsider's is refused."""
    return _Recipe(
        call=lambda w: make(w, w.agent), refused=lambda w: make(w, w.outsider), refused_by=PermissionDeniedError
    )


def _path_op(make: Callable[[_World, str], Awaitable[object]], *, path: str) -> _Recipe:
    """A recipe for a call that filters what its caller may not read instead of refusing it.

    The agent's call on ``path`` succeeds, and its call on the path without the leading ``/`` is
    refused by the argument check.
    """
    return _Recipe(
        call=lambda w: make(w, path), refused=lambda w: make(w, path.removeprefix("/")), refused_by=ValueError
    )


def _search(w: _World, scope: str):
    return w.vfs.search("*.md", namespace_id=w.ns, principal_id=w.agent, scope=scope, search_type=SearchType.GLOB)


def _execute(w: _World, who: str):
    return w.vfs.execute("noop", namespace_id=w.ns, principal_id=who, provider_name="noop")


async def _migrate(w: _World):
    nts = w.vfs._meta.native_text_search()
    await w.vfs.index_profile_migrate(nts.provider_key, new_params_hash="profile-v2")


async def _retire_old_profile(w: _World):
    nts = w.vfs._meta.native_text_search()
    await w.vfs.index_profile_retire(nts.provider_key, params_hash=nts.params_hash)


async def _retire_serving_profile(w: _World):
    nts = w.vfs._meta.native_text_search()
    await w.vfs.index_profile_retire(nts.provider_key, params_hash="profile-v2")


async def _bootstrap_unclaimed(w: _World):
    unclaimed = await w.vfs.resolve_name("unclaimed", entity_type="namespace")
    await w.vfs.bootstrap_admin(principal_id=w.agent, namespace_id=unclaimed)


async def _create_unclaimed(w: _World):
    await w.vfs.create_namespace("unclaimed", principal_id=w.agent)


def _grant(grantor: str):
    return lambda w: w.vfs.grant(
        grantor_id=getattr(w, grantor),
        grantee_id=w.outsider,
        namespace_id=w.ns,
        path_prefix="/docs/",
        operations={"read"},
    )


_RECIPES: dict[str, _Recipe] = {
    "require_permission": _file_op(
        lambda w, who: w.vfs.require_permission("/docs/", namespace_id=w.ns, principal_id=who, operation="read")
    ),
    "stat": _file_op(lambda w, who: w.vfs.stat("/docs/a.md", namespace_id=w.ns, principal_id=who)),
    "stat_many": _path_op(
        lambda w, path: w.vfs.stat_many([path], namespace_id=w.ns, principal_id=w.agent), path="/docs/a.md"
    ),
    "lookup": _file_op(lambda w, who: w.vfs.lookup("/docs/a.md", namespace_id=w.ns, principal_id=who)),
    "list": _path_op(lambda w, path: w.vfs.list(path, namespace_id=w.ns, principal_id=w.agent), path="/docs/"),
    "list_children": _path_op(
        lambda w, path: w.vfs.list_children(path, namespace_id=w.ns, principal_id=w.agent), path="/docs/"
    ),
    "read": _file_op(lambda w, who: w.vfs.read("/docs/a.md", namespace_id=w.ns, principal_id=who)),
    "write": _file_op(lambda w, who: w.vfs.write("/docs/b.md", namespace_id=w.ns, principal_id=who, data=b"b")),
    "delete": _file_op(lambda w, who: w.vfs.delete("/docs/a.md", namespace_id=w.ns, principal_id=who)),
    "copy": _file_op(
        lambda w, who: w.vfs.copy(src="/docs/a.md", dst="/docs/c.md", namespace_id=w.ns, principal_id=who)
    ),
    "move": _file_op(
        lambda w, who: w.vfs.move(src="/docs/a.md", dst="/docs/m.md", namespace_id=w.ns, principal_id=who)
    ),
    "versions": _file_op(lambda w, who: w.vfs.versions("/docs/a.md", namespace_id=w.ns, principal_id=who)),
    "rollback": _file_op(
        lambda w, who: w.vfs.rollback("/docs/a.md", namespace_id=w.ns, principal_id=who, target_version=1)
    ),
    "search": _path_op(_search, path="/docs/"),
    "execute": _file_op(_execute),
    "run_gc": _Recipe(call=lambda w: w.vfs.run_gc(namespace_id=w.ns)),
    "repair_blob_registry": _Recipe(call=lambda w: w.vfs.repair_blob_registry()),
    "reindex": _Recipe(
        call=lambda w: w.vfs.reindex(w.ns, scope="/docs/"),
        refused=lambda w: w.vfs.reindex(w.ns, scope="docs"),
        refused_by=ValueError,
    ),
    "index_profile_migrate": _Recipe(
        call=_migrate,
        refused=lambda w: w.vfs.index_profile_migrate("no-such-provider", new_params_hash="v2"),
        refused_by=ValueError,
    ),
    "index_profile_retire": _Recipe(
        prepare=_migrate, call=_retire_old_profile, refused=_retire_serving_profile, refused_by=ValueError
    ),
    "grant": _Recipe(call=_grant("admin"), refused=_grant("agent"), refused_by=PermissionDeniedError),
    "bootstrap_admin": _Recipe(
        prepare=_create_unclaimed,
        call=_bootstrap_unclaimed,
        refused=lambda w: w.vfs.bootstrap_admin(principal_id=w.agent, namespace_id=w.ns),
        refused_by=PermissionDeniedError,
    ),
    "create_namespace": _Recipe(call=lambda w: w.vfs.create_namespace("team-b", principal_id=w.admin)),
    "create_principal": _Recipe(call=lambda w: w.vfs.create_principal("newcomer")),
    "resolve_name": _Recipe(call=lambda w: w.vfs.resolve_name("newcomer", entity_type="principal")),
}


def _span_name(method: str) -> str:
    return "vfs.gc" if method == "run_gc" else f"vfs.{method}"


async def _world(vfs: VFS) -> _World:
    ns, admin, agent = await admin_and_reader(
        vfs, grants={"/": {"read", "write", "delete", "execute"}}, namespace_name="coverage", reader_name="agent"
    )
    outsider = await vfs.create_principal("outsider")
    await vfs.write("/docs/a.md", namespace_id=ns.id, principal_id=agent.id, data=b"v1")
    await vfs.write("/docs/a.md", namespace_id=ns.id, principal_id=agent.id, data=b"v2")
    return _World(vfs=vfs, ns=ns.id, admin=admin.id, agent=agent.id, outsider=outsider.id)


def test_every_public_method_has_a_recipe():
    """EveryPublicMethodTraced: each public callable of VFS is exempt by the spec's list or has a recipe."""
    public = {name for name in dir(VFS) if not name.startswith("_") and callable(getattr(VFS, name))}
    assert not _EXEMPT & _RECIPES.keys()
    assert public == _EXEMPT | _RECIPES.keys()


def test_methods_without_a_refused_call_are_recorded():
    """RefusedCallsTraced: a recipe without a refused call is a recorded choice, and every refused call names its error."""
    assert {name for name, recipe in _RECIPES.items() if recipe.refused is None} == _NEVER_REFUSED
    assert all((recipe.refused is None) == (recipe.refused_by is None) for recipe in _RECIPES.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("method", sorted(_RECIPES))
async def test_every_public_method_traced(otel_vfs_instance, method):
    """EveryPublicMethodTraced: a valid call creates one span named for its method, without error status."""
    recipe = _RECIPES[method]
    world = await _world(otel_vfs_instance)
    if recipe.prepare is not None:
        await recipe.prepare(world)
    with (
        captured_spans() as exporter,
        patch.object(registry, "resolve_execution_provider", return_value=FakeProvider()),
    ):
        await recipe.call(world)
    [span] = spans_named(exporter, name=_span_name(method))
    assert is_clean(span)
    assert _operation_spans_within(exporter, span=span) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", sorted(set(_RECIPES) - _NEVER_REFUSED))
async def test_refused_calls_traced(otel_vfs_instance, method):
    """RefusedCallsTraced: a call refused by an argument or permission check creates one span with error.type."""
    recipe = _RECIPES[method]
    world = await _world(otel_vfs_instance)
    if recipe.prepare is not None:
        await recipe.prepare(world)
    with (
        captured_spans() as exporter,
        patch.object(registry, "resolve_execution_provider", return_value=FakeProvider()),
        pytest.raises(recipe.refused_by) as raised,
    ):
        await recipe.refused(world)
    assert type(raised.value) is recipe.refused_by
    [span] = spans_named(exporter, name=_span_name(method))
    assert is_failed(span, error_type=recipe.refused_by.__qualname__)
    assert _operation_spans_within(exporter, span=span) == []


def _operation_spans_within(exporter, *, span) -> list[str]:
    """Return the names of the operation spans under ``span``; a call's own permission checks create none."""
    return [
        s.name
        for s in exporter.get_finished_spans()
        if s.name.startswith("vfs.") and descends_from(exporter, span=s, ancestor=span)
    ]


def _measurements(reader, *, method: str) -> list[tuple[dict, int]]:
    """Return the duration points the reader collected for ``method``'s operation name."""
    points, _unit = histogram_points(reader, name="vfs.operation.duration")
    return [point for point in points if point[0]["vfs.operation.name"] == _operation_name(method)]


def _operation_name(method: str) -> str:
    return _span_name(method).removeprefix("vfs.")


def _expected_attrs(span, *, method: str) -> dict:
    """Return the measurement attributes that match ``span``: its operation name, its namespace, and its error.type."""
    names = ("vfs.namespace", "error.type")
    return {"vfs.operation.name": _operation_name(method)} | {
        k: span.attributes[k] for k in names if k in span.attributes
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("method", sorted(_RECIPES))
async def test_every_traced_call_measured(otel_vfs_instance, method):
    """OTelMetrics: a valid call records one duration measurement, with its span's operation name and namespace."""
    recipe = _RECIPES[method]
    world = await _world(otel_vfs_instance)
    if recipe.prepare is not None:
        await recipe.prepare(world)
    with (
        captured_spans() as exporter,
        captured_metrics() as reader,
        patch.object(registry, "resolve_execution_provider", return_value=FakeProvider()),
    ):
        await recipe.call(world)
        measured = _measurements(reader, method=method)
    [span] = spans_named(exporter, name=_span_name(method))
    assert measured == [(_expected_attrs(span, method=method), 1)]
    assert "error.type" not in measured[0][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", sorted(set(_RECIPES) - _ARGUMENTS_READ_FROM_STORE))
async def test_every_failed_call_measured(otel_vfs_instance, method, monkeypatch):
    """FailedCallMeasured: a call whose store fails records one measurement with its span's error.type."""
    recipe = _RECIPES[method]
    world = await _world(otel_vfs_instance)
    if recipe.prepare is not None:
        await recipe.prepare(world)
    fail_every_store_call(otel_vfs_instance, monkeypatch=monkeypatch)
    with (
        captured_spans() as exporter,
        captured_metrics() as reader,
        patch.object(registry, "resolve_execution_provider", return_value=FakeProvider()),
    ):
        with pytest.raises(RuntimeError, match="store down"):
            await recipe.call(world)
        measured = _measurements(reader, method=method)
    [span] = spans_named(exporter, name=_span_name(method))
    assert is_failed(span, error_type="RuntimeError")
    assert measured == [(_expected_attrs(span, method=method), 1)]

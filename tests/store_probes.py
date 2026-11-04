"""Direct reads of store state that the public VFS API does not expose."""

from __future__ import annotations

from collections import Counter
import inspect
from typing import Any, Callable

import pytest
from sqlalchemy import select, update
from typing_extensions import get_protocol_members

from vfs.models import AuditEvent
from vfs.observability.tracing import _child_spans
from vfs.protocols.blob import BlobStore
from vfs.protocols.metadata import MetadataStore
from vfs.stores.schema import audit_events, files, permissions, versions
from vfs.stores.sql_metadata import BaseSqlMetadataStore
from vfs.vfs import VFS


def count_blob_reads(vfs: VFS, *, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the content hash of every blob ``get`` that ``vfs`` makes from now on.

    Returns the list the hashes are appended to; ``monkeypatch`` restores the blob store at teardown.
    """
    reads: list[str] = []
    original_get = vfs._blob.get

    async def record_get(*, content_hash: str) -> bytes:
        reads.append(content_hash)
        return await original_get(content_hash=content_hash)

    monkeypatch.setattr(vfs._blob, "get", record_get)
    return reads


def record_audit_events(vfs: VFS, *, monkeypatch: pytest.MonkeyPatch) -> list[AuditEvent]:
    """Record every audit event ``vfs`` appends from now on, then pass it on to the store.

    Returns the list the events are appended to; ``monkeypatch`` restores the store at teardown.
    """
    events: list[AuditEvent] = []
    original_append = vfs._meta.append_audit_event

    async def record_append(*, event: AuditEvent) -> None:
        events.append(event)
        await original_append(event=event)

    monkeypatch.setattr(vfs._meta, "append_audit_event", record_append)
    return events


def _on_store_calls(vfs: VFS, *, monkeypatch: pytest.MonkeyPatch, on_call: Callable[..., None]) -> None:
    """Call ``on_call(name, inside=...)`` before every store protocol call ``vfs`` makes from now on."""
    for prefix, store, protocol in (("metadata", vfs._meta, MetadataStore), ("blob", vfs._blob, BlobStore)):
        for name in get_protocol_members(protocol):
            original = getattr(store, name)

            def record(*args: Any, _original: Any = original, _name: str = f"{prefix}.{name}", **kwargs: Any) -> Any:
                on_call(_name, inside=_child_spans.get())
                return _original(*args, **kwargs)

            monkeypatch.setattr(store, name, record)


def record_store_calls(vfs: VFS, *, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Record every ``MetadataStore`` and ``BlobStore`` protocol call that ``vfs`` makes from now on.

    Each entry is ``("<metadata|blob>.<method>", inside)``, where ``inside`` is whether a
    ``vfs.*`` operation span that allows child spans was open when the call was made.
    The ``inside`` flag needs OTel enabled: without it no operation opens a span, so every
    call is outside.  The names are recorded either way.
    """
    calls: list[tuple[str, bool]] = []
    _on_store_calls(vfs, monkeypatch=monkeypatch, on_call=lambda name, *, inside: calls.append((name, inside)))
    return calls


def fail_every_store_call(vfs: VFS, *, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every ``MetadataStore`` and ``BlobStore`` protocol call ``vfs`` makes from now on raise ``RuntimeError``."""

    def fail(name: str, *, inside: bool) -> None:  # noqa: ARG001
        raise RuntimeError(f"store down: {name}")

    _on_store_calls(vfs, monkeypatch=monkeypatch, on_call=fail)


def assert_store_calls_traced(calls: list[tuple[str, bool]], *, spans: Any) -> None:
    """Assert that every traced store call in ``calls`` made inside an operation produced its own span.

    ``calls`` comes from :func:`record_store_calls`; ``spans`` are the finished spans of the same
    window.  Only coroutine protocol methods are traced, so the comparison counts those alone.
    The check derives the expected span names from the calls that happened, so an operation may
    change which store methods it uses without changing the test.
    """
    traced = {
        f"{prefix}.{name}"
        for prefix, protocol in (("metadata", MetadataStore), ("blob", BlobStore))
        for name in get_protocol_members(protocol)
        if inspect.iscoroutinefunction(getattr(protocol, name, None))
    }
    expected = Counter(name for name, inside in calls if inside and name in traced)
    emitted = Counter(span.name for span in spans if span.name in traced)
    assert expected == emitted, (expected, emitted)


def record_store_calls_outside_operations(vfs: VFS, *, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Return the list the store protocol calls ``vfs`` makes outside any operation are appended to.

    Needs OTel enabled: without it no operation opens a span, so every call is outside.
    """
    outside: list[str] = []
    _on_store_calls(
        vfs, monkeypatch=monkeypatch, on_call=lambda name, *, inside: None if inside else outside.append(name)
    )
    return outside


async def set_search_meta(store: Any, *, version_id: str, search_meta: dict) -> None:
    """Replace the whole ``search_meta`` manifest of a version, which no store method does.

    Tests use it to make stragglers and malformed manifests.  SQL stores update the
    ``versions`` row through their own connection.
    """
    async with store._operation():
        await store._db.execute(update(versions).where(versions.c.id == version_id).values(search_meta=search_meta))


async def audit_operations(vfs: VFS, *, namespace_id: str, store: Any = None) -> list[str]:
    """Return the operation name of every audit event recorded in ``namespace_id``.

    ``store`` is the SQL store to read when ``vfs._meta`` wraps one; it defaults to ``vfs._meta``.
    """
    rows = await (store or vfs._meta)._execute_fetchall(
        "SELECT operation FROM audit_events WHERE namespace_id=?", params=(namespace_id,)
    )
    return [row[0] for row in rows]


async def stored_audit_timestamps(store: Any) -> list[str]:
    """Return the stored ``timestamp`` text of every audit event, which no store method reads back.

    SQL stores are read through their own connection; any other store is read as MongoDB.
    """
    if isinstance(store, BaseSqlMetadataStore):
        async with store._operation():
            result = await store._db.execute(select(audit_events.c.timestamp))
            return [row[0] for row in result.all()]
    return [doc["timestamp"] async for doc in store._db.audit_events.find({}, {"timestamp": 1})]


async def write_stored_timestamp_text(store: Any, *, table: str, record_id: str, column: str, text: str) -> None:
    """Overwrite one stored timestamp with ``text``, as a tool other than ai-vfs could write it.

    ``table`` is ``files``, ``versions``, or ``permissions``; ``record_id`` is the record's ``id``.
    """
    if isinstance(store, BaseSqlMetadataStore):
        target = {"files": files, "versions": versions, "permissions": permissions}[table]
        async with store._operation():
            await store._db.execute(update(target).where(target.c.id == record_id).values({column: text}))
        return
    await store._db[table].update_one({"id": record_id}, {"$set": {column: text}})

"""Direct reads of store state that the public VFS API does not expose."""

from __future__ import annotations

from typing import Any, Callable, get_protocol_members

import pytest
from sqlalchemy import update

from vfs.observability.tracing import _child_spans
from vfs.protocols.blob import BlobStore
from vfs.protocols.metadata import MetadataStore
from vfs.stores.schema import versions
from vfs.vfs import VFS


def count_blob_reads(vfs: VFS, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the content hash of every blob ``get`` that ``vfs`` makes from now on.

    Returns the list the hashes are appended to; ``monkeypatch`` restores the blob store at teardown.
    """
    reads: list[str] = []
    original_get = vfs._blob.get

    async def record_get(content_hash: str) -> bytes:
        reads.append(content_hash)
        return await original_get(content_hash)

    monkeypatch.setattr(vfs._blob, "get", record_get)
    return reads


def _on_store_calls(vfs: VFS, monkeypatch: pytest.MonkeyPatch, on_call: Callable[[str, bool], None]) -> None:
    """Call ``on_call(name, inside)`` before every store protocol call ``vfs`` makes from now on."""
    for prefix, store, protocol in (("metadata", vfs._meta, MetadataStore), ("blob", vfs._blob, BlobStore)):
        for name in get_protocol_members(protocol):
            original = getattr(store, name)

            def record(*args: Any, _original: Any = original, _name: str = f"{prefix}.{name}", **kwargs: Any) -> Any:
                on_call(_name, _child_spans.get())
                return _original(*args, **kwargs)

            monkeypatch.setattr(store, name, record)


def record_store_calls(vfs: VFS, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Record every ``MetadataStore`` and ``BlobStore`` protocol call that ``vfs`` makes from now on.

    Each entry is ``("<metadata|blob>.<method>", inside)``, where ``inside`` is whether a
    ``vfs.*`` operation span that allows child spans was open when the call was made.
    Needs OTel enabled: without it no operation opens a span, so every call is outside.
    """
    calls: list[tuple[str, bool]] = []
    _on_store_calls(vfs, monkeypatch, lambda name, inside: calls.append((name, inside)))
    return calls


def store_calls_outside_operations(vfs: VFS, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Return the list the store protocol calls ``vfs`` makes outside any operation are appended to.

    Needs OTel enabled, as :func:`record_store_calls` does.
    """
    outside: list[str] = []
    _on_store_calls(vfs, monkeypatch, lambda name, inside: None if inside else outside.append(name))
    return outside


async def set_search_meta(store: Any, version_id: str, search_meta: dict) -> None:
    """Replace the whole ``search_meta`` manifest of a version, which no store method does.

    Tests use it to make stragglers and malformed manifests.  SQL stores update the
    ``versions`` row through their own connection; MongoDB updates the version document.
    """
    if hasattr(store, "_operation"):
        async with store._operation():
            await store._db.execute(
                update(versions).where(versions.c.id == version_id).values(search_meta=search_meta)
            )
    else:
        await store._db.versions.update_one({"id": version_id}, {"$set": {"search_meta": search_meta}})


async def audit_operations(vfs: VFS, namespace_id: str, *, store: Any = None) -> list[str]:
    """Return the operation name of every audit event recorded in ``namespace_id``.

    ``store`` is the SQL store to read when ``vfs._meta`` wraps one; it defaults to ``vfs._meta``.
    """
    rows = await (store or vfs._meta)._execute_fetchall(
        "SELECT operation FROM audit_events WHERE namespace_id=?", (namespace_id,)
    )
    return [row[0] for row in rows]

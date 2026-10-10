"""The store protocols declare exactly what the VFS calls (storage ``MetadataStoreProtocol``, ``BlobStoreProtocol``)."""

from __future__ import annotations

import importlib
import inspect
from pathlib import Path
import re
from typing import get_protocol_members

import pytest
from tests.protocol_only_stores import ProtocolOnlyBlobStore, ProtocolOnlyMetadataStore
from tests.vfs_world import self_admin

from vfs.config import VFSConfig
from vfs.models import SearchType
from vfs.protocols.blob import BlobStore
from vfs.protocols.metadata import MetadataStore
from vfs.protocols.search import NativeTextSearch
from vfs.vfs import VFS

_SRC = Path(__file__).resolve().parents[2] / "src" / "vfs"


def test_metadata_protocol_members():
    members = get_protocol_members(MetadataStore)
    assert "close" in members
    assert {"update_search_meta", "visible_occurrences", "count_search_stragglers"}.isdisjoint(members)
    assert {"visible_occurrences", "count_search_stragglers"} <= get_protocol_members(NativeTextSearch)


def test_blob_protocol_declares_close():
    assert "close" in get_protocol_members(BlobStore)
    assert inspect.iscoroutinefunction(BlobStore.close)


async def _protocol_only_vfs(tmp_path) -> VFS:
    vfs = VFS(
        VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path / 'unused.db'}",
            blob_store_uri=f"file:///{tmp_path / 'unused'}/",
            blob_cache_enabled=False,
            otel_enabled=False,
        )
    )
    vfs._meta = ProtocolOnlyMetadataStore(tmp_path / "meta.db")
    vfs._blob = ProtocolOnlyBlobStore(tmp_path / "blobs")
    await vfs.initialize()
    return vfs


@pytest.mark.asyncio
async def test_minimal_metadata_adapter_runs_end_to_end(tmp_path):
    vfs = await _protocol_only_vfs(tmp_path)
    store = vfs._meta
    namespace, principal = await self_admin(vfs, {"read", "write", "delete"}, admin_name="admin", namespace_name="ns")
    ns, pid = namespace.id, principal.id

    await vfs.write(ns, "/src/a.py", b"import os\n", principal_id=pid)
    await vfs.write(ns, "/src/b.py", b"print('x')\n", principal_id=pid)
    assert await vfs.read(ns, "/src/a.py", principal_id=pid) == b"import os\n"
    assert [f.path for f in (await vfs.list(ns, "/src/", principal_id=pid)).items] == ["/src/a.py", "/src/b.py"]
    assert len((await vfs.list_children(ns, "/", principal_id=pid)).items) == 1
    for search_type, query in ((SearchType.GLOB, "*.py"), (SearchType.FIND, "*"), (SearchType.REGEX, "import")):
        page = await vfs.search(ns, query, scope="/src/", search_type=search_type, principal_id=pid)
        assert page.items
    await vfs.move(ns, "/src/a.py", "/src/c.py", principal_id=pid)
    await vfs.delete(ns, "/src/b.py", principal_id=pid)
    await vfs.run_gc()
    assert await vfs.reindex(ns) == 0
    await vfs.close()

    assert store.close_calls == 1


def test_every_metadata_protocol_method_has_a_vfs_caller():
    """Every member is called somewhere in the VFS outside the stores and the protocols.

    ``BlobStore`` is not checked: its streaming placeholders are specified without a caller.
    """
    sources = "\n".join(
        path.read_text()
        for path in _SRC.rglob("*.py")
        if path.relative_to(_SRC).parts[0] not in {"stores", "protocols"}
    )
    uncalled = sorted(name for name in get_protocol_members(MetadataStore) if not re.search(rf"\.{name}\(", sources))
    assert uncalled == []


@pytest.mark.asyncio
async def test_protocol_only_blob_store_closed_with_vfs(tmp_path):
    vfs = await _protocol_only_vfs(tmp_path)
    blob = vfs._blob
    await vfs.close()
    assert blob.close_calls == 1


def _shape(function) -> str:
    """Return a function's parameters after ``self`` as ``"a, b, *, c"``: names and kinds, no defaults."""
    parameters = list(inspect.signature(function).parameters.values())[1:]
    names: list[str] = []
    for parameter in parameters:
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY and "*" not in names:
            names.append("*")
        names.append(parameter.name)
    return ", ".join(names)


_STORE_CLASSES = {
    "SQLiteMetadataStore": ("vfs.stores.sqlite_metadata", MetadataStore),
    "PostgresMetadataStore": ("vfs.stores.postgres_metadata", MetadataStore),
    "MongoMetadataStore": ("vfs.stores.mongo_metadata", MetadataStore),
    "LocalFSBlobStore": ("vfs.stores.local_blob", BlobStore),
    "S3BlobStore": ("vfs.stores.s3_blob", BlobStore),
    "CachedBlobStore": ("vfs.stores.cached_blob", BlobStore),
}


@pytest.mark.parametrize("class_name", sorted(_STORE_CLASSES))
def test_store_signatures_match_protocol(class_name):
    """Each protocol member exists on the store with the protocol's parameter names and kinds."""
    module_name, protocol = _STORE_CLASSES[class_name]
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        pytest.skip(f"{module_name} needs an extra that is not installed: {exc}")
    store_class = getattr(module, class_name)
    mismatched = {
        name: (_shape(getattr(protocol, name)), _shape(getattr(store_class, name, None) or (lambda self: None)))
        for name in sorted(get_protocol_members(protocol))
        if not hasattr(store_class, name) or _shape(getattr(store_class, name)) != _shape(getattr(protocol, name))
    }
    assert mismatched == {}
    # A protocol coroutine implemented as a plain method would hand the VFS a value to await.
    synchronous = [
        name
        for name in sorted(get_protocol_members(protocol))
        if inspect.iscoroutinefunction(getattr(protocol, name))
        and not inspect.iscoroutinefunction(getattr(store_class, name))
        and not inspect.isasyncgenfunction(getattr(store_class, name))
    ]
    assert synchronous == []


def test_protocol_keyword_only_parameters():
    """The keyword-only rule on the store protocols: only the leading identity arguments are positional."""
    expected = {
        "get_version": "file_id, *, version_number",
        "check_permission": "principal_id, namespace_id, path, *, operation",
        "set_name": "entity_type, entity_id, *, display_name",
        "resolve_name": "entity_type, *, display_name",
        "list_reclaimable_versions": "policy, *, namespace_id, after, limit",
        "claim_blob_for_reclaim": "content_hash, *, owner, ttl, grace",
        "verify_and_renew_reclaim": "content_hash, *, owner, ttl",
        "clear_reclaim": "content_hash, *, owner",
        "delete_blob_row_if_owner": "content_hash, *, owner",
        "acquire_gc_lease": "name, *, owner, ttl",
        "renew_gc_lease": "name, *, owner, ttl",
        "release_gc_lease": "name, *, owner",
        "set_gc_cursor": "name, *, cursor",
        "set_reindex_cursor": "key, *, cursor",
        "get_permissions": "principal_id, namespace_id",
        "update_search_artifact": "version_id, provider_key, artifact",
        "set_index_profile": "provider_key, serving, accepted",
        "rename_file": "file_id, src_path, dst_path",
        "rename_prefix": "namespace_id, src_prefix, dst_prefix",
        "restore_from_trash": "file_id, src_path, dst_path",
    }
    assert {name: _shape(getattr(MetadataStore, name)) for name in expected} == expected
    assert {name: _shape(getattr(BlobStore, name)) for name in ("put", "get", "delete", "exists")} == {
        "put": "content_hash, data",
        "get": "content_hash",
        "delete": "content_hash",
        "exists": "content_hash",
    }


_NATIVE_SEARCH_SHAPES = {
    "index_text": "version_id, *, content_hash, params_hash, text",
    "regex_candidates": "namespace_id, *, scope, literal, read_rules, parent_path, start_at, batch",
    "fulltext_candidates": "namespace_id, *, scope, query, mode, read_rules, parent_path, start_at, limit",
    "visible_occurrences": "namespace_id, *, scope, content_hashes, parent_path, read_rules, after, limit",
    "count_search_stragglers": "namespace_id, *, scope, read_rules, accepted_params_hashes, parent_path",
    "delete_text_artifacts": "*, content_hashes, retired_params_hashes",
}


@pytest.mark.parametrize(
    "capability",
    [
        NativeTextSearch,
        ("vfs.stores.sqlite_metadata", "_SQLiteNativeTextSearch"),
        ("vfs.stores.postgres_metadata", "_PostgresNativeTextSearch"),
    ],
    ids=["protocol", "sqlite", "postgres"],
)
def test_native_text_search_keyword_only_parameters(capability):
    """NativeTextSearchCapability: only the leading identity argument of each operation is positional."""
    if isinstance(capability, tuple):
        try:
            capability = getattr(importlib.import_module(capability[0]), capability[1])
        except ImportError as exc:
            pytest.skip(f"{capability[0]} needs an extra that is not installed: {exc}")
    assert {name: _shape(getattr(capability, name)) for name in _NATIVE_SEARCH_SHAPES} == _NATIVE_SEARCH_SHAPES


@pytest.mark.asyncio
async def test_index_text_refuses_positional_arguments(tmp_path):
    """Four ``str`` arguments by position could index text under the wrong key; the call raises instead."""
    from vfs.stores.sqlite_metadata import SQLiteMetadataStore

    store = SQLiteMetadataStore(str(tmp_path / "meta.db"))
    await store.initialize()
    try:
        nts = store.native_text_search()
        if nts is None:
            pytest.skip("FTS5 trigram tokenizer not available")
        with pytest.raises(TypeError):
            await nts.index_text("version", "content-hash", nts.params_hash, "text")
    finally:
        await store.close()

"""The store protocols declare exactly what the VFS calls (storage ``MetadataStoreProtocol``, ``BlobStoreProtocol``)."""

from __future__ import annotations

import ast
import dataclasses
import importlib
import inspect
from pathlib import Path

import pytest
from tests.protocol_only_stores import protocol_only_vfs
from tests.vfs_world import self_admin
from typing_extensions import get_protocol_members

from vfs.models import SearchType
from vfs.protocols.blob import BlobStore
from vfs.protocols.metadata import MetadataStore
from vfs.protocols.search import NativeTextSearch


def test_metadata_protocol_members():
    """MetadataStoreProtocol: the protocol declares ``close`` and leaves the native-search-only queries to
    ``NativeTextSearch``."""
    members = get_protocol_members(MetadataStore)
    assert "close" in members
    assert {"update_search_meta", "visible_occurrences", "count_search_stragglers"}.isdisjoint(members)
    assert {"visible_occurrences", "count_search_stragglers"} <= get_protocol_members(NativeTextSearch)


def test_blob_protocol_declares_close():
    """BlobStoreProtocol: the protocol declares an async ``close``."""
    assert "close" in get_protocol_members(BlobStore)
    assert inspect.iscoroutinefunction(BlobStore.close)


@pytest.mark.asyncio
async def test_minimal_metadata_adapter_runs_end_to_end(tmp_path):
    """MinimalAdapterRunsEndToEnd: a store with only the protocol members, each refusing any positional argument,
    serves every operation below without a ``TypeError``, and its ``close()`` runs once when the VFS closes."""
    vfs = await protocol_only_vfs(tmp_path)
    store = vfs._meta
    try:
        namespace, principal = await self_admin(
            vfs, operations={"read", "write", "delete"}, admin_name="admin", namespace_name="ns"
        )
        ns, pid = namespace.id, principal.id

        await vfs.write("/src/a.py", namespace_id=ns, data=b"import os\n", principal_id=pid)
        await vfs.write("/src/b.py", namespace_id=ns, data=b"print('x')\n", principal_id=pid)
        assert await vfs.read("/src/a.py", namespace_id=ns, principal_id=pid) == b"import os\n"
        assert [f.path for f in (await vfs.list("/src/", namespace_id=ns, principal_id=pid)).items] == [
            "/src/a.py",
            "/src/b.py",
        ]
        assert len((await vfs.list_children("/", namespace_id=ns, principal_id=pid)).items) == 1
        searches = {
            search_type: [
                (r.path, r.line_number)
                for r in (
                    await vfs.search(query, namespace_id=ns, scope="/src/", search_type=search_type, principal_id=pid)
                ).items
            ]
            for search_type, query in (
                (SearchType.GLOB, "*.py"),
                (SearchType.FIND, "a.*"),
                (SearchType.REGEX, "import"),
            )
        }
        assert searches == {
            SearchType.GLOB: [("/src/a.py", None), ("/src/b.py", None)],
            SearchType.FIND: [("/src/a.py", None)],
            SearchType.REGEX: [("/src/a.py", 1)],
        }
        await vfs.move(namespace_id=ns, src="/src/a.py", dst="/src/c.py", principal_id=pid)
        await vfs.delete("/src/b.py", namespace_id=ns, principal_id=pid)
        await vfs.run_gc()
        assert await vfs.reindex(ns) == 0
    finally:
        await vfs.close()

    assert store.close_calls == 1


_METADATA_RECEIVERS = {"self._meta", "meta_store"}
"""The expressions through which VFS code outside the stores reaches its metadata store."""


def _metadata_store_calls() -> set[str]:
    """Return the method names called on a metadata store receiver anywhere in ``vfs`` outside the stores and protocols.

    Parses the installed package, so only real calls count: a name in a docstring or comment, or a call on
    another object, does not.
    """
    import vfs

    root = Path(vfs.__file__).parent
    called: set[str] = set()
    for path in root.rglob("*.py"):
        if path.relative_to(root).parts[0] in {"stores", "protocols"}:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and ast.unparse(node.func.value) in _METADATA_RECEIVERS
            ):
                called.add(node.func.attr)
    return called


def test_every_metadata_protocol_method_has_a_vfs_caller():
    """MetadataStoreProtocol: the protocol declares no method that no VFS operation calls, so every member
    is called on the metadata store somewhere in the VFS outside the stores and the protocols.

    ``BlobStore`` is not checked: its streaming placeholders are specified without a caller.
    """
    assert sorted(get_protocol_members(MetadataStore) - _metadata_store_calls()) == []


@pytest.mark.asyncio
async def test_protocol_only_blob_store_closed_with_vfs(tmp_path):
    """ThirdPartyBlobStoreClosed: a blob store with only the protocol members is closed once with the VFS."""
    vfs = await protocol_only_vfs(tmp_path)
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
    """MetadataStoreProtocol, BlobStoreProtocol: every parameter is keyword-only; the exact signatures are pinned."""
    for protocol in (MetadataStore, BlobStore):
        for name in get_protocol_members(protocol):
            parameters = list(inspect.signature(getattr(protocol, name)).parameters.values())[1:]
            positional = [p.name for p in parameters if p.kind is not inspect.Parameter.KEYWORD_ONLY]
            assert positional == [], f"{protocol.__name__}.{name} takes {positional} by position"
    expected = {
        "put_file": "*, file",
        "get_file": "*, namespace_id, path",
        "get_version": "*, file_id, version_number",
        "check_permission": "*, principal_id, namespace_id, path, operation",
        "set_name": "*, entity_type, entity_id, display_name",
        "resolve_name": "*, entity_type, display_name",
        "list_dir": "*, namespace_id, directory, recursive, after, limit, include_trash, read_rules",
        "list_children": "*, namespace_id, directory, after, limit, include_trash, read_rules",
        "list_search_files": "*, namespace_id, scope, parent_dir, read_rules, after, limit",
        "list_reclaimable_versions": "*, policy, namespace_id, after, limit",
        "claim_blob_for_reclaim": "*, content_hash, owner, ttl, grace",
        "acquire_gc_lease": "*, key, owner, ttl",
        "renew_gc_lease": "*, key, owner, ttl",
        "release_gc_lease": "*, key, owner",
        "get_gc_cursor": "*, key",
        "set_gc_cursor": "*, key, cursor",
        "set_reindex_cursor": "*, key, cursor",
        "rename_file": "*, file_id, src, dst",
        "rename_dir": "*, namespace_id, src, dst",
        "restore_from_trash": "*, file_id, src, dst",
        "iter_versions_for_gc": "*, namespace_id, file_id, after",
    }
    assert {name: _shape(getattr(MetadataStore, name)) for name in expected} == expected
    assert {name: _shape(getattr(BlobStore, name)) for name in ("put", "put_stream", "get", "delete", "exists")} == {
        "put": "*, content_hash, data",
        "put_stream": "*, content_hash, stream",
        "get": "*, content_hash",
        "delete": "*, content_hash",
        "exists": "*, content_hash",
    }


def test_vfs_and_session_keyword_only_parameters():
    """KeywordOnlyArguments: public VFS methods take at most their first argument by position; the exact VFS and Session signatures are pinned."""
    from vfs.session import Session
    from vfs.vfs import VFS

    vfs_expected = {
        "bootstrap_admin": "*, principal_id, namespace_id",
        "copy": "*, src, dst, namespace_id, principal_id, expected_version",
        "create_namespace": "display_name, *, principal_id",
        "create_principal": "display_name, *, principal_type",
        "delete": "path, *, namespace_id, principal_id",
        "execute": "code, *, namespace_id, principal_id, provider_name, timeout, resource_limits, cwd",
        "grant": "*, grantor_id, grantee_id, namespace_id, path_prefix, operations",
        "index_profile_migrate": "provider_key, *, new_params_hash",
        "index_profile_retire": "provider_key, *, params_hash",
        "iter_children": "directory, *, namespace_id, principal_id",
        "iter_list": "directory, *, namespace_id, principal_id, recursive",
        "iter_search": "query, *, namespace_id, principal_id, scope, search_type, find_predicates, match_mode, recursive",
        "iter_versions": "path, *, namespace_id, principal_id",
        "list": "directory, *, namespace_id, principal_id, recursive, limit, cursor",
        "list_children": "directory, *, namespace_id, principal_id, limit, cursor",
        "lookup": "path, *, namespace_id, principal_id",
        "move": "*, src, dst, namespace_id, principal_id, replace",
        "read": "path, *, namespace_id, principal_id, version_number",
        "reindex": "namespace_id, *, scope",
        "require_permission": "path, *, namespace_id, principal_id, operation",
        "resolve_name": "display_name, *, entity_type",
        "rollback": "path, *, namespace_id, principal_id, target_version",
        "run_gc": "*, namespace_id",
        "search": (
            "query, *, namespace_id, principal_id, scope, search_type, find_predicates, match_mode, recursive, limit, cursor"
        ),
        "stat": "path, *, namespace_id, principal_id",
        "stat_many": "paths, *, namespace_id, principal_id",
        "versions": "path, *, namespace_id, principal_id, limit, cursor",
        "write": "path, *, namespace_id, principal_id, data, expected_version",
    }
    session_expected = {
        "__init__": "vfs, *, namespace_id, principal_id",
        "cd": "path",
        "copy": "*, src, dst, expected_version",
        "delete": "path",
        "execute": "code, *, provider_name, timeout, resource_limits",
        "iter_children": "directory",
        "iter_list": "directory, *, recursive",
        "iter_search": "query, *, scope, search_type, find_predicates, match_mode, recursive",
        "iter_versions": "path",
        "list": "directory, *, recursive, limit, cursor",
        "list_children": "directory, *, limit, cursor",
        "lookup": "path",
        "move": "*, src, dst, replace",
        "read": "path, *, version_number",
        "require_permission": "path, *, operation",
        "rollback": "path, *, target_version",
        "search": "query, *, scope, search_type, find_predicates, match_mode, recursive, limit, cursor",
        "stat": "path",
        "stat_many": "paths",
        "versions": "path, *, limit, cursor",
        "write": "path, *, data, expected_version",
    }
    assert {name: _shape(getattr(VFS, name)) for name in vfs_expected} == vfs_expected
    assert {name: _shape(getattr(Session, name)) for name in session_expected} == session_expected


def _public_dataclasses() -> list[type]:
    """Dataclasses in ``vfs.__all__``, plus four that public methods and protocols return or take but the package does not re-export."""
    import vfs
    from vfs.models import SearchArtifact
    from vfs.paging import Page
    from vfs.protocols.fs_port import FsStat
    from vfs.protocols.search import FindPredicates

    exported = [obj for name in vfs.__all__ if dataclasses.is_dataclass(obj := getattr(vfs, name))]
    return [*exported, Page, SearchArtifact, FsStat, FindPredicates]


def _placeholder(field: dataclasses.Field) -> object:
    if field.default_factory is not dataclasses.MISSING:
        return field.default_factory()
    if field.default is not dataclasses.MISSING:
        return field.default
    # A required bool gets True: ExecutionResult refuses success=None.
    return True if field.type in (bool, "bool") else None


@pytest.mark.parametrize("cls", _public_dataclasses(), ids=lambda cls: cls.__name__)
def test_exported_dataclasses_refuse_positional_fields(cls):
    """KeywordOnlyArguments: a public dataclass takes every field by name and refuses one passed by position."""
    values = {field.name: _placeholder(field) for field in dataclasses.fields(cls)}
    by_name = cls(**values)
    assert {name: getattr(by_name, name) for name in values} == values
    with pytest.raises(TypeError, match="positional"):
        cls(*values.values())


def _positional_parameters(func) -> list[str]:
    """Return the parameters of ``func`` that a call may pass by position, leaving out the bound instance."""
    parameters = list(inspect.signature(func).parameters.values())
    if parameters and parameters[0].name in ("self", "cls", "__pydantic_self__"):
        parameters = parameters[1:]
    return [p.name for p in parameters if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]


def _exported_callables() -> list:
    """Every function in ``vfs.__all__``, and the constructor and public methods of every exported class.

    A constructor is read from ``__init__``, not from the class: pydantic rewrites a model's class
    signature to its fields, which hides the options its inherited ``__init__`` takes by position.
    Protocol classes are left out; their methods take no argument by position, which the pins above check.
    Methods a class inherits from a library, other than the constructor, are the library's API and are not walked.
    """
    import vfs

    found = []
    for name in vfs.__all__:
        obj = getattr(vfs, name)
        if not inspect.isclass(obj):
            found.append(pytest.param(obj, id=name))
        elif not getattr(obj, "_is_protocol", False):
            found.append(pytest.param(obj.__init__, id=f"{name}()"))
            for attr, member in vars(obj).items():
                function = member.__func__ if isinstance(member, (staticmethod, classmethod)) else member
                if not attr.startswith("_") and inspect.isfunction(function):
                    found.append(pytest.param(function, id=f"{name}.{attr}"))
    return found


@pytest.mark.parametrize("func", _exported_callables())
def test_exports_take_at_most_one_positional_argument(func):
    """KeywordOnlyArguments: every function, constructor, and public method the ``vfs`` package exports takes at most one argument by position."""
    assert len(_positional_parameters(func)) <= 1, _positional_parameters(func)


def test_config_refuses_arguments_by_position():
    """KeywordOnlyArguments: ``VFSConfig`` takes its settings, and the options of the settings library, by name only."""
    from vfs import VFSConfig

    with pytest.raises(TypeError, match="positional"):
        VFSConfig("sqlite:///./by-position.db")
    assert VFSConfig(page_size=7, _env_file=None).page_size == 7


_NATIVE_SEARCH_SHAPES = {
    "index_text": "*, version_id, content_hash, params_hash, text",
    "regex_candidates": "*, namespace_id, scope, literal, read_rules, parent_dir, start_at, limit",
    "fulltext_candidates": "*, namespace_id, scope, query, match_mode, read_rules, parent_dir, start_at, limit",
    "visible_occurrences": "*, namespace_id, scope, content_hashes, parent_dir, read_rules, after, limit",
    "count_search_stragglers": "*, namespace_id, scope, read_rules, accepted_params_hashes, parent_dir",
    "delete_text_artifacts": "*, content_hashes, retired_params_hashes",
}


def _native_search_shapes(capability) -> dict[str, str]:
    return {name: _shape(getattr(capability, name)) for name in _NATIVE_SEARCH_SHAPES}


def test_native_text_search_protocol_keyword_only_parameters():
    """NativeTextSearchCapability: every parameter of every protocol operation is keyword-only; the signatures are pinned."""
    for name in get_protocol_members(NativeTextSearch):
        member = getattr(NativeTextSearch, name, None)
        if not callable(member):
            continue
        parameters = list(inspect.signature(member).parameters.values())[1:]
        positional = [p.name for p in parameters if p.kind is not inspect.Parameter.KEYWORD_ONLY]
        assert positional == [], f"NativeTextSearch.{name} takes {positional} by position"
    assert _native_search_shapes(NativeTextSearch) == _NATIVE_SEARCH_SHAPES


@pytest.mark.asyncio
async def test_sqlite_native_text_search_keyword_only_parameters(vfs_no_audit):
    """NativeTextSearchCapability: the SQLite store's capability takes every parameter by keyword."""
    capability = vfs_no_audit._meta.native_text_search()
    if capability is None:
        pytest.skip("this SQLite build has no FTS5, so the store offers no native text search")
    assert _native_search_shapes(type(capability)) == _NATIVE_SEARCH_SHAPES


def test_postgres_native_text_search_keyword_only_parameters():
    """NativeTextSearchCapability: the PostgreSQL store's capability takes every parameter by keyword.

    The store opens no connection until ``initialize``, so its capability is read without a database.
    """
    try:
        from vfs.stores.postgres_metadata import PostgresMetadataStore
    except ImportError as exc:
        pytest.skip(f"vfs.stores.postgres_metadata needs an extra that is not installed: {exc}")
    capability = PostgresMetadataStore("postgresql://localhost/vfs").native_text_search()
    assert _native_search_shapes(type(capability)) == _NATIVE_SEARCH_SHAPES


_EXECUTION_SHAPES = {
    "execute": "*, code, fs_ops, fs_port, resource_limits",
    "capabilities": "",
}

_FS_PORT_SHAPES = {
    "read": "*, path",
    "write": "*, path, data",
    "list": "*, path",
    "stat": "*, path",
    "exists": "*, path",
    "delete": "*, path",
    "move": "*, src, dst, replace",
    "mkdir": "*, path",
    "symlink": "*, path",
    "readlink": "*, path",
    "chmod": "*, path",
    "utime": "*, path",
}


def test_execution_and_fs_port_keyword_only_parameters():
    """ExecutionProtocol, FsPortContract: every parameter of every protocol method is keyword-only; the signatures are pinned."""
    from vfs.protocols.execution import ExecutionProvider
    from vfs.protocols.fs_port import FsPort

    for protocol, shapes in ((ExecutionProvider, _EXECUTION_SHAPES), (FsPort, _FS_PORT_SHAPES)):
        assert set(get_protocol_members(protocol)) == set(shapes)
        assert {name: _shape(getattr(protocol, name)) for name in shapes} == shapes


@pytest.mark.parametrize(
    ("module", "class_name", "shapes"),
    [
        ("vfs.execution.fs_port", "SessionFsPort", _FS_PORT_SHAPES),
        ("vfs.execution.monty_provider", "MontyExecutionProvider", _EXECUTION_SHAPES),
        ("vfs.execution.just_bash_provider", "JustBashExecutionProvider", _EXECUTION_SHAPES),
    ],
)
def test_shipped_execution_implementations_match_the_protocols(module, class_name, shapes):
    """ExecutionProtocol, FsPortContract: the shipped FS-port and providers declare the protocol signatures."""
    try:
        implementation = getattr(importlib.import_module(module), class_name)
    except ImportError as exc:
        pytest.skip(f"{module} needs an extra that is not installed: {exc}")
    assert {name: _shape(getattr(implementation, name)) for name in shapes} == shapes

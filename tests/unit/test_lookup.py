"""Unit tests for ``VFS.lookup`` and ``Session.lookup``: what is at a path, without raising for absence.

Covers:
    PathLookup/LookupReportsFile
    PathLookup/LookupReportsDirectory
    PathLookup/LookupReportsNothing
    PathLookup/LookupDeletedFileIsNothing
    PathLookup/LookupDeniedFileRaises
    PathLookup/LookupHiddenDirectoryIsNothing
    PathLookup/LookupDeniedPathWithReadableDirectory
    PathLookup/LookupHiddenTrashEntryIsNothing
    PathLookup/LookupFileWinsWithoutSlash
    PathLookup/LookupSlashMeansDirectory
    PathLookup/LookupRootIsADirectory
    PathLookup/LookupNonCanonicalPathRefused
    SessionProxiesVFS/SessionLookupResolved
"""

from __future__ import annotations

import pytest
from tests.otel_capture import captured_spans
from tests.protocol_only_stores import protocol_only_vfs
from tests.store_probes import count_blob_reads, record_store_calls
from tests.vfs_world import admin_and_reader, displace_secret, secret_reader_and_outsider, self_admin

from vfs.errors import PermissionDeniedError
from vfs.models import DirectoryEntry, FileStat
from vfs.session import Session


async def _owner(vfs):
    """Return ``(namespace, principal)`` for a principal holding read, write, delete, and admin on ``/``."""
    return await self_admin(
        vfs, operations={"read", "write", "delete", "admin"}, admin_name="owner", namespace_name="lookup"
    )


@pytest.mark.asyncio
async def test_lookup_reports_file(vfs_no_audit, monkeypatch):
    """LookupReportsFile: the result is the FileStat that stat returns, read without the blob store."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write("/docs/a.md", namespace_id=ns.id, data=b"twelve bytes", principal_id=owner.id)
    blob_reads = count_blob_reads(vfs, monkeypatch=monkeypatch)

    entry = await vfs.lookup("/docs/a.md", namespace_id=ns.id, principal_id=owner.id)

    assert isinstance(entry, FileStat)
    assert entry == await vfs.stat("/docs/a.md", namespace_id=ns.id, principal_id=owner.id)
    assert entry.size == 12
    assert blob_reads == []


@pytest.mark.asyncio
async def test_lookup_reports_directory(vfs_no_audit):
    """LookupReportsDirectory: a path with or without a slash names the directory a live file lies beneath."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write("/docs/a.md", namespace_id=ns.id, data=b"a", principal_id=owner.id)

    for path in ("/docs", "/docs/"):
        assert await vfs.lookup(path, namespace_id=ns.id, principal_id=owner.id) == DirectoryEntry(path="/docs/")


@pytest.mark.asyncio
async def test_lookup_reports_nothing(vfs_no_audit):
    """LookupReportsNothing: absence is None, not an error."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write("/docs/a.md", namespace_id=ns.id, data=b"a", principal_id=owner.id)

    for path in ("/missing", "/missing/", "/docs/a.md/"):
        assert await vfs.lookup(path, namespace_id=ns.id, principal_id=owner.id) is None


@pytest.mark.asyncio
async def test_lookup_deleted_file_is_nothing(vfs_no_audit):
    """LookupDeletedFileIsNothing: a tombstoned file, and a directory holding only it, are nothing."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write("/d/x.txt", namespace_id=ns.id, data=b"x", principal_id=owner.id)
    await vfs.delete("/d/x.txt", namespace_id=ns.id, principal_id=owner.id)

    assert await vfs.lookup("/d/x.txt", namespace_id=ns.id, principal_id=owner.id) is None
    assert await vfs.lookup("/d/", namespace_id=ns.id, principal_id=owner.id) is None


@pytest.mark.asyncio
async def test_lookup_denied_file_raises_as_stat_does(vfs_no_audit):
    """LookupDeniedFileRaises: a file the principal may not read raises ``PermissionDeniedError``, as ``stat`` does."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write("/secret/a.md", namespace_id=ns.id, data=b"a", principal_id=owner.id)
    _reader, outsider = await secret_reader_and_outsider(vfs, namespace=ns, admin=owner)

    with pytest.raises(PermissionDeniedError):
        await vfs.stat("/secret/a.md", namespace_id=ns.id, principal_id=outsider.id)
    with pytest.raises(PermissionDeniedError):
        await vfs.lookup("/secret/a.md", namespace_id=ns.id, principal_id=outsider.id)


@pytest.mark.asyncio
async def test_lookup_hidden_directory_is_nothing(vfs_no_audit):
    """LookupHiddenDirectoryIsNothing: a directory holding only unreadable files is ``None``, like a missing one."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write("/secret/a.md", namespace_id=ns.id, data=b"a", principal_id=owner.id)
    _reader, outsider = await secret_reader_and_outsider(vfs, namespace=ns, admin=owner)

    assert await vfs.lookup("/secret/", namespace_id=ns.id, principal_id=outsider.id) is None
    assert await vfs.lookup("/nothing-here/", namespace_id=ns.id, principal_id=outsider.id) is None


@pytest.mark.asyncio
async def test_lookup_hidden_trash_entry_is_nothing(vfs_no_audit):
    """LookupHiddenTrashEntryIsNothing: a hidden trash entry and its directory are ``None``, like a missing entry,
    and the trash root is a directory."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    trash_path = await displace_secret(vfs, namespace=ns, admin=owner)
    _reader, outsider = await secret_reader_and_outsider(vfs, namespace=ns, admin=owner)
    entry_dir = trash_path.rsplit("/", 1)[0] + "/"

    for path in (trash_path, entry_dir, entry_dir.rstrip("/"), "/.trash/no-such-entry/plan.md"):
        assert await vfs.lookup(path, namespace_id=ns.id, principal_id=outsider.id) is None, path
    for path in ("/.trash", "/.trash/"):
        assert await vfs.lookup(path, namespace_id=ns.id, principal_id=outsider.id) == DirectoryEntry(path="/.trash/")


@pytest.mark.asyncio
async def test_lookup_trash_entry_visible_to_former_path_reader(vfs_no_audit):
    """PathLookup: a reader of a trash entry's former path gets the entry's ``FileStat`` and its directory."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    trash_path = await displace_secret(vfs, namespace=ns, admin=owner)
    reader, _outsider = await secret_reader_and_outsider(vfs, namespace=ns, admin=owner)
    entry_dir = trash_path.rsplit("/", 1)[0] + "/"

    assert isinstance(await vfs.lookup(trash_path, namespace_id=ns.id, principal_id=reader.id), FileStat)
    assert await vfs.lookup(entry_dir, namespace_id=ns.id, principal_id=reader.id) == DirectoryEntry(path=entry_dir)


@pytest.mark.asyncio
async def test_lookup_file_wins_without_slash(vfs_no_audit):
    """LookupFileWinsWithoutSlash: where a file and a directory share ``/a``, ``/a`` is the file and ``/a/`` the directory."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write("/a", namespace_id=ns.id, data=b"file", principal_id=owner.id)
    await vfs.write("/a/b", namespace_id=ns.id, data=b"child", principal_id=owner.id)

    file_entry = await vfs.lookup("/a", namespace_id=ns.id, principal_id=owner.id)
    assert isinstance(file_entry, FileStat) and file_entry.path == "/a"
    assert await vfs.lookup("/a/", namespace_id=ns.id, principal_id=owner.id) == DirectoryEntry(path="/a/")


@pytest.mark.asyncio
async def test_lookup_slash_means_directory(vfs_no_audit):
    """LookupSlashMeansDirectory: ``/b/`` is ``None`` when ``/b`` is a file with nothing beneath it."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write("/b", namespace_id=ns.id, data=b"file", principal_id=owner.id)

    assert await vfs.lookup("/b/", namespace_id=ns.id, principal_id=owner.id) is None


@pytest.mark.asyncio
async def test_deleted_file_falls_through_to_the_directory_beneath(vfs_no_audit):
    """LookupDeletedFileIsNothing: a deleted file at /a does not hide the live directory /a/."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write("/a", namespace_id=ns.id, data=b"file", principal_id=owner.id)
    await vfs.write("/a/b", namespace_id=ns.id, data=b"child", principal_id=owner.id)
    await vfs.delete("/a", namespace_id=ns.id, principal_id=owner.id)

    assert await vfs.lookup("/a", namespace_id=ns.id, principal_id=owner.id) == DirectoryEntry(path="/a/")


async def _proj_reader(vfs):
    """Return ``(namespace, reader)``: the reader's only rule grants read on ``/proj/``.

    ``/proj/a.txt`` and ``/other/b.txt`` exist.
    """
    ns, admin, reader = await admin_and_reader(vfs, grants={"/proj/": {"read"}}, namespace_name="lookup-proj")
    await vfs.write("/proj/a.txt", namespace_id=ns.id, data=b"a", principal_id=admin.id)
    await vfs.write("/other/b.txt", namespace_id=ns.id, data=b"b", principal_id=admin.id)
    return ns, reader


@pytest.mark.asyncio
async def test_lookup_denied_path_with_readable_directory(vfs_no_audit):
    """LookupDeniedPathWithReadableDirectory: ``/proj`` is the readable directory ``/proj/``, and a denied path
    with nothing there raises ``PermissionDeniedError``."""
    vfs = vfs_no_audit
    ns, reader = await _proj_reader(vfs)

    assert await vfs.lookup("/proj", namespace_id=ns.id, principal_id=reader.id) == DirectoryEntry(path="/proj/")
    with pytest.raises(PermissionDeniedError):
        await vfs.lookup("/elsewhere", namespace_id=ns.id, principal_id=reader.id)


@pytest.mark.asyncio
async def test_lookup_denied_path_over_files_raises(vfs_no_audit):
    """PathLookup: a denied path with files beneath it but no readable directory raises ``PermissionDeniedError``."""
    vfs = vfs_no_audit
    ns, reader = await _proj_reader(vfs)

    with pytest.raises(PermissionDeniedError):
        await vfs.lookup("/other", namespace_id=ns.id, principal_id=reader.id)


@pytest.mark.asyncio
async def test_lookup_miss_beneath_a_readable_directory_is_nothing(vfs_no_audit):
    """PathLookup: a missing path the principal may read is ``None``, not a denial."""
    vfs = vfs_no_audit
    ns, reader = await _proj_reader(vfs)

    assert await vfs.lookup("/proj/none", namespace_id=ns.id, principal_id=reader.id) is None


# TODO: remove this test when the POSIX filesystem semantics change makes a path either a file or
# a directory, never both; the collision it covers then cannot exist.
@pytest.mark.asyncio
async def test_denied_file_over_a_readable_directory_reports_the_directory(vfs_no_audit):
    """PathLookup: a file at /proj the principal may not read does not hide the readable directory /proj/."""
    vfs = vfs_no_audit
    ns, admin, reader = await admin_and_reader(vfs, grants={"/proj/": {"read"}}, namespace_name="lookup-collision")
    await vfs.write("/proj", namespace_id=ns.id, data=b"file", principal_id=admin.id)
    await vfs.write("/proj/a.txt", namespace_id=ns.id, data=b"a", principal_id=admin.id)

    with pytest.raises(PermissionDeniedError):
        await vfs.stat("/proj", namespace_id=ns.id, principal_id=reader.id)
    assert await vfs.lookup("/proj", namespace_id=ns.id, principal_id=reader.id) == DirectoryEntry(path="/proj/")


@pytest.mark.asyncio
async def test_lookup_works_on_a_store_with_only_the_protocol_members(tmp_path):
    """PathLookup: lookup needs no store method beyond the MetadataStore protocol's required members."""
    vfs = await protocol_only_vfs(tmp_path)
    try:
        ns, owner = await _owner(vfs)
        await vfs.write("/docs/a.md", namespace_id=ns.id, data=b"a", principal_id=owner.id)

        assert isinstance(await vfs.lookup("/docs/a.md", namespace_id=ns.id, principal_id=owner.id), FileStat)
        assert await vfs.lookup("/docs", namespace_id=ns.id, principal_id=owner.id) == DirectoryEntry(path="/docs/")
        assert await vfs.lookup("/missing", namespace_id=ns.id, principal_id=owner.id) is None
    finally:
        await vfs.close()


@pytest.mark.asyncio
async def test_root_is_a_directory_in_an_empty_namespace(vfs_no_audit):
    """LookupRootIsADirectory: the root exists for every principal, even with no file in the namespace."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)

    assert await vfs.lookup("/", namespace_id=ns.id, principal_id=owner.id) == DirectoryEntry(path="/")


@pytest.mark.asyncio
async def test_lookup_non_canonical_path_refused_before_storage(vfs_no_audit, monkeypatch):
    """LookupNonCanonicalPathRefused: ValueError before any permission check or storage access."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    calls = record_store_calls(vfs, monkeypatch=monkeypatch)

    with pytest.raises(ValueError):
        await vfs.lookup("/docs/../a.md", namespace_id=ns.id, principal_id=owner.id)

    assert calls == []


@pytest.mark.asyncio
async def test_lookup_is_one_operation_span(otel_vfs_instance):
    """PathLookup and OTelSpansOnAllOperations: a miss is exactly one operation span, ``vfs.lookup``, and no span failed."""
    from opentelemetry.trace import StatusCode

    vfs = otel_vfs_instance
    ns, owner = await _owner(vfs)
    with captured_spans() as exporter:
        assert await vfs.lookup("/missing", namespace_id=ns.id, principal_id=owner.id) is None

    spans = exporter.get_finished_spans()
    assert [span.name for span in spans if span.name.startswith("vfs.")] == ["vfs.lookup"]
    assert [span.name for span in spans if span.status.status_code is StatusCode.ERROR] == []


@pytest.mark.asyncio
async def test_session_lookup_resolved_through_cwd(vfs_no_audit):
    """SessionLookupResolved: a relative path is looked up as the VFS looks up the path resolved against cwd."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write("/workspace/src/a.py", namespace_id=ns.id, data=b"a", principal_id=owner.id)
    session = Session(vfs, namespace_id=ns.id, principal_id=owner.id)
    await session.cd("/workspace/")

    assert await session.lookup("src/") == DirectoryEntry(path="/workspace/src/")
    file_entry = await session.lookup("src/a.py")
    assert isinstance(file_entry, FileStat) and file_entry.path == "/workspace/src/a.py"
    assert await session.lookup("nothing") is None

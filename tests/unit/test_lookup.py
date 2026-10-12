"""Unit tests for ``VFS.lookup`` and ``Session.lookup``: what is at a path, without raising for absence.

Covers:
    PathLookup/LookupReportsFile
    PathLookup/LookupReportsDirectory
    PathLookup/LookupReportsNothing
    PathLookup/LookupDeletedFileIsNothing
    PathLookup/LookupDeniedFileRaises
    PathLookup/LookupHiddenDirectoryIsNothing
    PathLookup/LookupHiddenTrashEntryIsNothing
    PathLookup/LookupFileWinsWithoutSlash
    PathLookup/LookupSlashMeansDirectory
    PathLookup/LookupRootIsADirectory
    PathLookup/LookupNonCanonicalPathRefused
    SessionProxiesVFS/SessionLookupResolved
"""

from __future__ import annotations

import pytest
from tests.otel_capture import captured_spans, spans_named
from tests.protocol_only_stores import protocol_only_vfs
from tests.store_probes import count_blob_reads, record_store_calls
from tests.vfs_world import admin_and_reader, displace_secret, secret_reader_and_outsider, self_admin

from vfs.errors import PermissionDeniedError
from vfs.models import DirectoryEntry, FileStat
from vfs.session import Session


async def _owner(vfs):
    """Return ``(namespace, principal)`` for a principal holding read, write, delete, and admin on ``/``."""
    return await self_admin(vfs, {"read", "write", "delete", "admin"}, admin_name="owner", namespace_name="lookup")


@pytest.mark.asyncio
async def test_lookup_reports_file(vfs_no_audit, monkeypatch):
    """LookupReportsFile: the result is the FileStat that stat returns, read without the blob store."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write(ns.id, "/docs/a.md", b"twelve bytes", principal_id=owner.id)
    blob_reads = count_blob_reads(vfs, monkeypatch)

    entry = await vfs.lookup(ns.id, "/docs/a.md", principal_id=owner.id)

    assert isinstance(entry, FileStat)
    assert entry == await vfs.stat(ns.id, "/docs/a.md", principal_id=owner.id)
    assert entry.size == 12
    assert blob_reads == []


@pytest.mark.asyncio
async def test_lookup_reports_directory(vfs_no_audit):
    """LookupReportsDirectory: a path with or without a slash names the directory a live file lies beneath."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write(ns.id, "/docs/a.md", b"a", principal_id=owner.id)

    for path in ("/docs", "/docs/"):
        assert await vfs.lookup(ns.id, path, principal_id=owner.id) == DirectoryEntry(path="/docs/")


@pytest.mark.asyncio
async def test_lookup_reports_nothing(vfs_no_audit):
    """LookupReportsNothing: absence is None, not an error."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write(ns.id, "/docs/a.md", b"a", principal_id=owner.id)

    for path in ("/missing", "/missing/", "/docs/a.md/"):
        assert await vfs.lookup(ns.id, path, principal_id=owner.id) is None


@pytest.mark.asyncio
async def test_lookup_deleted_file_is_nothing(vfs_no_audit):
    """LookupDeletedFileIsNothing: a tombstoned file, and a directory holding only it, are nothing."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write(ns.id, "/d/x.txt", b"x", principal_id=owner.id)
    await vfs.delete(ns.id, "/d/x.txt", principal_id=owner.id)

    assert await vfs.lookup(ns.id, "/d/x.txt", principal_id=owner.id) is None
    assert await vfs.lookup(ns.id, "/d/", principal_id=owner.id) is None


@pytest.mark.asyncio
async def test_lookup_denied_file_raises_as_stat_does(vfs_no_audit):
    """LookupDeniedFileRaises and LookupHiddenDirectoryIsNothing for a principal shut out of /secret/."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write(ns.id, "/secret/a.md", b"a", principal_id=owner.id)
    _reader, outsider = await secret_reader_and_outsider(vfs, namespace=ns, admin=owner)

    with pytest.raises(PermissionDeniedError):
        await vfs.stat(ns.id, "/secret/a.md", principal_id=outsider.id)
    with pytest.raises(PermissionDeniedError):
        await vfs.lookup(ns.id, "/secret/a.md", principal_id=outsider.id)
    assert await vfs.lookup(ns.id, "/secret/", principal_id=outsider.id) is None
    assert await vfs.lookup(ns.id, "/nothing-here/", principal_id=outsider.id) is None


@pytest.mark.asyncio
async def test_lookup_hidden_trash_entry_is_nothing(vfs_no_audit):
    """LookupHiddenTrashEntryIsNothing: a hidden trash entry, its directory, and a missing one all look the same."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    trash_path = await displace_secret(vfs, namespace=ns, admin=owner)
    reader, outsider = await secret_reader_and_outsider(vfs, namespace=ns, admin=owner)
    entry_dir = trash_path.rsplit("/", 1)[0] + "/"

    for path in (trash_path, entry_dir, entry_dir.rstrip("/"), "/.trash/no-such-entry/plan.md"):
        assert await vfs.lookup(ns.id, path, principal_id=outsider.id) is None, path
    for path in ("/.trash", "/.trash/"):
        assert await vfs.lookup(ns.id, path, principal_id=outsider.id) == DirectoryEntry(path="/.trash/")
    # The former path's reader still sees the entry and its directory.
    assert isinstance(await vfs.lookup(ns.id, trash_path, principal_id=reader.id), FileStat)
    assert await vfs.lookup(ns.id, entry_dir, principal_id=reader.id) == DirectoryEntry(path=entry_dir)


@pytest.mark.asyncio
async def test_lookup_file_wins_without_slash(vfs_no_audit):
    """LookupFileWinsWithoutSlash and LookupSlashMeansDirectory."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write(ns.id, "/a", b"file", principal_id=owner.id)
    await vfs.write(ns.id, "/a/b", b"child", principal_id=owner.id)
    await vfs.write(ns.id, "/b", b"file", principal_id=owner.id)

    file_entry = await vfs.lookup(ns.id, "/a", principal_id=owner.id)
    assert isinstance(file_entry, FileStat) and file_entry.path == "/a"
    assert await vfs.lookup(ns.id, "/a/", principal_id=owner.id) == DirectoryEntry(path="/a/")
    assert await vfs.lookup(ns.id, "/b/", principal_id=owner.id) is None


@pytest.mark.asyncio
async def test_deleted_file_falls_through_to_the_directory_beneath(vfs_no_audit):
    """LookupDeletedFileIsNothing: a deleted file at /a does not hide the live directory /a/."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write(ns.id, "/a", b"file", principal_id=owner.id)
    await vfs.write(ns.id, "/a/b", b"child", principal_id=owner.id)
    await vfs.delete(ns.id, "/a", principal_id=owner.id)

    assert await vfs.lookup(ns.id, "/a", principal_id=owner.id) == DirectoryEntry(path="/a/")


@pytest.mark.asyncio
async def test_bare_path_denied_but_directory_readable_reports_the_directory(vfs_no_audit):
    """A grant on /proj/ alone makes /proj a directory, not a denial; a denied path with nothing visible still raises."""
    vfs = vfs_no_audit
    ns, admin, reader = await admin_and_reader(vfs, {"/proj/": {"read"}}, namespace_name="lookup-proj")
    await vfs.write(ns.id, "/proj/a.txt", b"a", principal_id=admin.id)
    await vfs.write(ns.id, "/other/b.txt", b"b", principal_id=admin.id)

    assert await vfs.lookup(ns.id, "/proj", principal_id=reader.id) == DirectoryEntry(path="/proj/")
    assert await vfs.lookup(ns.id, "/proj/none", principal_id=reader.id) is None
    with pytest.raises(PermissionDeniedError):
        await vfs.lookup(ns.id, "/other", principal_id=reader.id)
    with pytest.raises(PermissionDeniedError):
        await vfs.lookup(ns.id, "/truly-missing", principal_id=reader.id)


# TODO: remove this test when the POSIX filesystem semantics change makes a path either a file or
# a directory, never both; the collision it covers then cannot exist.
@pytest.mark.asyncio
async def test_denied_file_over_a_readable_directory_reports_the_directory(vfs_no_audit):
    """PathLookup: a file at /proj the principal may not read does not hide the readable directory /proj/."""
    vfs = vfs_no_audit
    ns, admin, reader = await admin_and_reader(vfs, {"/proj/": {"read"}}, namespace_name="lookup-collision")
    await vfs.write(ns.id, "/proj", b"file", principal_id=admin.id)
    await vfs.write(ns.id, "/proj/a.txt", b"a", principal_id=admin.id)

    with pytest.raises(PermissionDeniedError):
        await vfs.stat(ns.id, "/proj", principal_id=reader.id)
    assert await vfs.lookup(ns.id, "/proj", principal_id=reader.id) == DirectoryEntry(path="/proj/")


@pytest.mark.asyncio
async def test_lookup_works_on_a_store_with_only_the_protocol_members(tmp_path):
    """PathLookup: lookup needs no store method beyond the MetadataStore protocol's required members."""
    vfs = await protocol_only_vfs(tmp_path)
    try:
        ns, owner = await _owner(vfs)
        await vfs.write(ns.id, "/docs/a.md", b"a", principal_id=owner.id)

        assert isinstance(await vfs.lookup(ns.id, "/docs/a.md", principal_id=owner.id), FileStat)
        assert await vfs.lookup(ns.id, "/docs", principal_id=owner.id) == DirectoryEntry(path="/docs/")
        assert await vfs.lookup(ns.id, "/missing", principal_id=owner.id) is None
    finally:
        await vfs.close()


@pytest.mark.asyncio
async def test_root_is_a_directory_in_an_empty_namespace(vfs_no_audit):
    """LookupRootIsADirectory: the root exists for every principal, even with no file in the namespace."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)

    assert await vfs.lookup(ns.id, "/", principal_id=owner.id) == DirectoryEntry(path="/")


@pytest.mark.asyncio
async def test_lookup_non_canonical_path_refused_before_storage(vfs_no_audit, monkeypatch):
    """LookupNonCanonicalPathRefused: ValueError before any permission check or storage access."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    calls = record_store_calls(vfs, monkeypatch)

    with pytest.raises(ValueError):
        await vfs.lookup(ns.id, "/docs/../a.md", principal_id=owner.id)

    assert calls == []


@pytest.mark.asyncio
async def test_lookup_is_one_operation_span(otel_vfs_instance):
    """A miss is one successful vfs.lookup span, with no failed stat or list operation beside it."""
    vfs = otel_vfs_instance
    ns, owner = await _owner(vfs)
    with captured_spans() as exporter:
        assert await vfs.lookup(ns.id, "/missing", principal_id=owner.id) is None

    from opentelemetry.trace import StatusCode

    lookups = spans_named(exporter, "vfs.lookup")
    assert len(lookups) == 1
    assert lookups[0].status.status_code is not StatusCode.ERROR
    assert spans_named(exporter, "vfs.stat") == []
    assert spans_named(exporter, "vfs.list") == []


@pytest.mark.asyncio
async def test_session_lookup_resolved_through_cwd(vfs_no_audit):
    """SessionLookupResolved: a relative path reaches VFS.lookup resolved through cwd."""
    vfs = vfs_no_audit
    ns, owner = await _owner(vfs)
    await vfs.write(ns.id, "/workspace/src/a.py", b"a", principal_id=owner.id)
    session = Session(vfs, ns.id, owner.id)
    await session.cd("/workspace/")

    assert await session.lookup("src/") == DirectoryEntry(path="/workspace/src/")
    file_entry = await session.lookup("src/a.py")
    assert isinstance(file_entry, FileStat) and file_entry.path == "/workspace/src/a.py"
    assert await session.lookup("nothing") is None

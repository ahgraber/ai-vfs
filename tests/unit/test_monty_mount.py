"""Unit tests for the Monty native filesystem mount (MontyVfsOS / FS-port).

All tests are gated by ``HAS_MONTY``.

Covers `MontyNativeFilesystemMount`:
  NativeOpenReadsVfsFile
  NativeWritePersistsVersion
  MountEnforcesPermissions
  NativeMountDenialTranslatesToPermissionDenied
  MountDoesNotExposeHostFilesystem
  HostEventLoopNotBlockedDuringNativeFsCalls
and `MontyProviderIntegration/NativeFilesystemAccessFromSandbox`.
"""

from __future__ import annotations

import importlib.util

import pytest
import pytest_asyncio
from tests.event_loop_probes import heartbeat, ticks_during_calls

from vfs.errors import NotFoundError
from vfs.protocols.execution import ResourceLimits

HAS_MONTY = importlib.util.find_spec("pydantic_monty") is not None
skip_no_monty = pytest.mark.skipif(not HAS_MONTY, reason="pydantic-monty not installed")


@pytest_asyncio.fixture
async def env(vfs_no_audit):
    """Returns (vfs, ns, admin, agent); agent has full rights on '/'."""
    ns = await vfs_no_audit.create_namespace("mount-ns", principal_id="admin")
    admin = await vfs_no_audit.create_principal("admin")
    await vfs_no_audit.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
    agent = await vfs_no_audit.create_principal("agent")
    await vfs_no_audit.grant(
        grantor_id=admin.id,
        grantee_id=agent.id,
        namespace_id=ns.id,
        path_prefix="/",
        operations={"read", "write", "delete", "execute"},
    )
    return vfs_no_audit, ns, admin, agent


class TestNativeFilesystemMount:
    @skip_no_monty
    @pytest.mark.asyncio
    async def test_native_rename_refuses_occupied_and_translates(self, env):
        vfs, ns, _, agent = env
        await vfs.write("/ws/src.txt", namespace_id=ns.id, data=b"source", principal_id=agent.id)
        await vfs.write("/ws/dst.txt", namespace_id=ns.id, data=b"occupant", principal_id=agent.id)

        result = await vfs.execute(
            "from pathlib import Path\nPath('/ws/src.txt').rename('/ws/dst.txt')",
            namespace_id=ns.id,
            principal_id=agent.id,
            provider_name="monty",
            cwd="/ws/",
        )

        assert result.success is False
        assert result.error_type == "destination_exists"
        assert await vfs.read("/ws/src.txt", namespace_id=ns.id, principal_id=agent.id) == b"source"
        assert await vfs.read("/ws/dst.txt", namespace_id=ns.id, principal_id=agent.id) == b"occupant"

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_native_rename_to_a_free_path_keeps_identity_and_history(self, env):
        """MontyNativeFilesystemMount: a rename onto a free path moves the file itself, with its identity and every version."""
        vfs, ns, _, agent = env
        for content in (b"v1", b"v2", b"v3"):
            await vfs.write("/ws/src.txt", namespace_id=ns.id, data=content, principal_id=agent.id)
        source = await vfs.stat("/ws/src.txt", namespace_id=ns.id, principal_id=agent.id)

        result = await vfs.execute(
            "from pathlib import Path\nPath('/ws/src.txt').rename('/ws/dst.txt')",
            namespace_id=ns.id,
            principal_id=agent.id,
            provider_name="monty",
            cwd="/ws/",
        )

        assert result.success is True, result
        assert (await vfs.stat("/ws/dst.txt", namespace_id=ns.id, principal_id=agent.id)).id == source.id
        history = (await vfs.versions("/ws/dst.txt", namespace_id=ns.id, principal_id=agent.id)).items
        assert [version.version_number for version in history] == [3, 2, 1]
        assert await vfs.read("/ws/dst.txt", namespace_id=ns.id, principal_id=agent.id, version_number=1) == b"v1"
        assert await vfs.read("/ws/dst.txt", namespace_id=ns.id, principal_id=agent.id) == b"v3"
        with pytest.raises(NotFoundError):
            await vfs.stat("/ws/src.txt", namespace_id=ns.id, principal_id=agent.id)

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_native_replace_is_not_available_in_sandbox(self, env):
        """NativeReplaceIsNotAvailableInSandbox: the replacing form is refused, not silent.

        The interpreter provides no ``Path.replace``, ``os.rename`` or ``os.replace``, so the
        mount cannot offer a replacing verb.  What matters for the contract is that the attempt
        fails loudly and displaces nobody; ``mv -f`` and ``FsPort.move(replace=True)`` remain
        the replacing path.
        """
        vfs, ns, _, agent = env
        await vfs.write("/ws/src.txt", namespace_id=ns.id, data=b"source", principal_id=agent.id)
        await vfs.write("/ws/dst.txt", namespace_id=ns.id, data=b"occupant", principal_id=agent.id)

        result = await vfs.execute(
            "from pathlib import Path\nPath('/ws/src.txt').replace('/ws/dst.txt')",
            namespace_id=ns.id,
            principal_id=agent.id,
            provider_name="monty",
            cwd="/ws/",
        )

        assert result.success is False
        assert await vfs.read("/ws/src.txt", namespace_id=ns.id, principal_id=agent.id) == b"source"
        assert await vfs.read("/ws/dst.txt", namespace_id=ns.id, principal_id=agent.id) == b"occupant"
        entries = (
            await vfs.list("/.trash/", namespace_id=ns.id, principal_id=agent.id, recursive=True, limit=10)
        ).items
        assert entries == []

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_native_pathlib_read(self, env):
        vfs, ns, _, agent = env
        await vfs.write("/ws/a.txt", namespace_id=ns.id, data=b"hello\nworld", principal_id=agent.id)
        code = "from pathlib import Path\nPath('/ws/a.txt').read_text()"
        result = await vfs.execute(code, namespace_id=ns.id, principal_id=agent.id, provider_name="monty", cwd="/ws/")
        assert result.success is True
        assert result.output == "hello\nworld"

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_native_open_read(self, env):
        vfs, ns, _, agent = env
        await vfs.write("/ws/a.txt", namespace_id=ns.id, data=b"opened", principal_id=agent.id)
        code = "open('/ws/a.txt').read()"
        result = await vfs.execute(code, namespace_id=ns.id, principal_id=agent.id, provider_name="monty", cwd="/ws/")
        assert result.success is True
        assert result.output == "opened"

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_native_write_persists_version(self, env):
        vfs, ns, _, agent = env
        code = "from pathlib import Path\nPath('/ws/new.txt').write_text('native write')\n'done'"
        result = await vfs.execute(code, namespace_id=ns.id, principal_id=agent.id, provider_name="monty", cwd="/ws/")
        assert result.success is True
        content = await vfs.read("/ws/new.txt", namespace_id=ns.id, principal_id=agent.id)
        assert content == b"native write"

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_native_access_without_injected_verb(self, env):
        """MontyProviderIntegration/NativeFilesystemAccessFromSandbox."""
        vfs, ns, _, agent = env
        await vfs.write("/ws/data.txt", namespace_id=ns.id, data=b"42", principal_id=agent.id)
        # Uses pathlib only — no injected shell verb.
        code = "from pathlib import Path\nint(Path('/ws/data.txt').read_text())"
        result = await vfs.execute(code, namespace_id=ns.id, principal_id=agent.id, provider_name="monty", cwd="/ws/")
        assert result.success is True
        assert result.output == 42

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_mount_denial_translates_to_permission_denied(self, vfs_no_audit):
        """An unauthorized native read surfaces error_type='permission_denied'."""
        ns = await vfs_no_audit.create_namespace("ns2", principal_id="admin")
        admin = await vfs_no_audit.create_principal("admin2")
        await vfs_no_audit.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
        # Author a secret outside the agent's grant.
        author = await vfs_no_audit.create_principal("author")
        await vfs_no_audit.grant(
            grantor_id=admin.id,
            grantee_id=author.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write"},
        )
        await vfs_no_audit.write("/secret/data.txt", namespace_id=ns.id, data=b"top secret", principal_id=author.id)
        # Agent may execute + read only under /ws/.
        agent = await vfs_no_audit.create_principal("agent")
        await vfs_no_audit.grant(
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/ws/",
            operations={"read", "execute"},
        )
        code = "from pathlib import Path\nPath('/secret/data.txt').read_text()"
        result = await vfs_no_audit.execute(
            code, namespace_id=ns.id, principal_id=agent.id, provider_name="monty", cwd="/ws/"
        )
        assert result.success is False
        assert result.error_type == "permission_denied"
        assert "/Users" not in (result.error_message or "")

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_host_filesystem_not_reachable(self, env):
        vfs, ns, _, agent = env
        code = "from pathlib import Path\nPath('/etc/hosts').read_text()"
        result = await vfs.execute(code, namespace_id=ns.id, principal_id=agent.id, provider_name="monty", cwd="/")
        # Host file is not reachable: the mount routes to the VFS, which has no such file.
        assert result.success is False
        assert result.error_type == "not_found"

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_host_event_loop_not_blocked(self, env, monkeypatch):
        """HostEventLoopNotBlockedDuringNativeFsCalls: while a native read waits on the VFS, the host event loop keeps running."""
        from pyleak import no_thread_leaks

        vfs, ns, _, agent = env
        await vfs.write("/ws/a.txt", namespace_id=ns.id, data=b"x" * 100, principal_id=agent.id)
        code = "\n".join(
            ["from pathlib import Path", "for _ in range(3):", "    Path('/ws/a.txt').read_text()", "'ok'"]
        )
        async with no_thread_leaks(action="raise"), heartbeat() as beat:
            slow_read, ticks_during_reads = ticks_during_calls(beat, method=vfs.read)
            monkeypatch.setattr(vfs, "read", slow_read)
            result = await vfs.execute(
                code, namespace_id=ns.id, principal_id=agent.id, provider_name="monty", cwd="/ws/"
            )

        assert result.success is True, result
        assert len(ticks_during_reads) == 3, ticks_during_reads
        assert all(during >= 2 for during in ticks_during_reads), ticks_during_reads


async def _execute_without_leaks(vfs, *, code, ns, agent, **kwargs):
    """Run ``code`` through ``vfs.execute`` with Monty, failing on a leaked asyncio task or thread."""
    from pyleak import no_task_leaks, no_thread_leaks

    async with no_task_leaks(action="raise"), no_thread_leaks(action="raise"):
        return await vfs.execute(code, namespace_id=ns.id, principal_id=agent.id, provider_name="monty", **kwargs)


@skip_no_monty
@pytest.mark.asyncio
async def test_native_iterdir_shows_subdirectories(env):
    """NativeIterdirShowsSubdirectories: iterdir names the child directory and the file, in name order."""
    vfs, ns, _, agent = env
    for path in ["/p/b.txt", "/p/a/x.txt"]:
        await vfs.write(path, namespace_id=ns.id, data=b"x", principal_id=agent.id)
    code = "from pathlib import Path\n[child.name for child in Path('/p').iterdir()]"

    result = await _execute_without_leaks(vfs, code=code, ns=ns, agent=agent)

    assert (result.success, result.output) == (True, ["a", "b.txt"])


@skip_no_monty
@pytest.mark.asyncio
async def test_native_iterdir_over_ceiling_fails(env):
    """NativeIterdirOverCeilingFails: a directory above max_result_items fails the run as budget_exceeded."""
    vfs, ns, _, agent = env
    for index in range(4):
        await vfs.write(f"/big/{index}.txt", namespace_id=ns.id, data=b"x", principal_id=agent.id)
    code = "from pathlib import Path\nlist(Path('/big').iterdir())"

    result = await _execute_without_leaks(
        vfs, code=code, ns=ns, agent=agent, resource_limits=ResourceLimits(max_result_items=3)
    )

    assert (result.success, result.error_type) == (False, "budget_exceeded")
    assert "max_result_items" in result.error_message


@skip_no_monty
@pytest.mark.asyncio
async def test_native_iterdir_refusal_caught_by_code_is_handled(env):
    """Python code that catches the listing refusal handled it, so the run succeeds (bash runs escalate)."""
    vfs, ns, _, agent = env
    for index in range(4):
        await vfs.write(f"/big/{index}.txt", namespace_id=ns.id, data=b"x", principal_id=agent.id)
    code = "\n".join(
        [
            "from pathlib import Path",
            "try:",
            "    names = list(Path('/big').iterdir())",
            "except Exception:",
            "    names = 'refused'",
            "names",
        ]
    )

    result = await _execute_without_leaks(
        vfs, code=code, ns=ns, agent=agent, resource_limits=ResourceLimits(max_result_items=3)
    )

    assert (result.success, result.output) == (True, "refused")


@skip_no_monty
@pytest.mark.asyncio
async def test_opening_a_new_file_for_append_asks_without_a_failed_read(otel_vfs_instance):
    """FsPortProbeMissIsNotAnError: opening a new file for append records no VFS operation span with error status."""
    from opentelemetry.trace import StatusCode
    from tests.otel_capture import captured_spans
    from tests.vfs_world import admin_and_agent

    vfs = otel_vfs_instance
    ns, _admin, agent = await admin_and_agent(
        vfs, operations={"read", "write", "execute"}, namespace_name="append-probe"
    )
    code = "f = open(\x27/ws/new.txt\x27, \x27a\x27)\nf.write(\x27x\x27)\nf = open(\x27/ws/new.txt\x27, \x27a\x27)\nf.write(\x27y\x27)\nopen(\x27/ws/new.txt\x27).read()"

    with captured_spans() as exporter:
        result = await vfs.execute(code, namespace_id=ns.id, principal_id=agent.id, provider_name="monty", cwd="/ws/")

    operations = [span for span in exporter.get_finished_spans() if span.name.startswith("vfs.")]
    assert (result.success, result.output) == (True, "xy"), result.error_message
    assert operations
    assert [span.name for span in operations if span.status.status_code is StatusCode.ERROR] == []


@skip_no_monty
@pytest.mark.asyncio
async def test_native_path_queries_report_the_vfs(env):
    """MontyNativeFilesystemMount: pathlib's existence, type, size, and byte reads in the sandbox report VFS state."""
    vfs, ns, _, agent = env
    await vfs.write("/ws/a.txt", namespace_id=ns.id, data=b"abc", principal_id=agent.id)
    code = (
        "from pathlib import Path\n"
        "f = Path('/ws/a.txt')\n"
        "d = Path('/ws/')\n"
        "m = Path('/ws/missing.txt')\n"
        "[f.exists(), m.exists(), f.is_file(), d.is_file(), d.is_dir(), f.is_dir(), f.stat().st_size, f.read_bytes()]"
    )

    result = await _execute_without_leaks(vfs, code=code, ns=ns, agent=agent, cwd="/ws/")

    assert (result.success, result.output) == (True, [True, False, True, False, True, False, 3, b"abc"]), (
        result.error_message
    )


@skip_no_monty
@pytest.mark.asyncio
async def test_native_path_mutations_reach_the_vfs(env):
    """MontyNativeFilesystemMount: pathlib's byte write and unlink in the sandbox change the VFS."""
    vfs, ns, _, agent = env
    await vfs.write("/ws/old.txt", namespace_id=ns.id, data=b"old", principal_id=agent.id)
    code = (
        "from pathlib import Path\nPath('/ws/b.bin').write_bytes(b'\\x00\\x01')\nPath('/ws/old.txt').unlink()\n'done'"
    )

    result = await _execute_without_leaks(vfs, code=code, ns=ns, agent=agent, cwd="/ws/")

    assert (result.success, result.output) == (True, "done"), result.error_message
    assert await vfs.read("/ws/b.bin", namespace_id=ns.id, principal_id=agent.id) == b"\x00\x01"
    with pytest.raises(NotFoundError):
        await vfs.read("/ws/old.txt", namespace_id=ns.id, principal_id=agent.id)


@skip_no_monty
@pytest.mark.asyncio
async def test_native_mkdir_requires_write(env):
    """MontyNativeFilesystemMount: pathlib's mkdir in the sandbox succeeds where the principal may write and is refused where it may not."""
    vfs, ns, admin, writer = env
    reader = await vfs.create_principal("reader")
    await vfs.grant(
        grantor_id=admin.id, grantee_id=reader.id, namespace_id=ns.id, path_prefix="/", operations={"read", "execute"}
    )
    code = "from pathlib import Path\nPath('/ws/sub').mkdir()\n'made'"

    allowed = await _execute_without_leaks(vfs, code=code, ns=ns, agent=writer, cwd="/ws/")
    refused = await _execute_without_leaks(vfs, code=code, ns=ns, agent=reader, cwd="/ws/")

    assert (allowed.success, allowed.output) == (True, "made"), allowed.error_message
    assert (refused.success, refused.error_type) == (False, "permission_denied")

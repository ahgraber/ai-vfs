"""Unit tests for JustBashExecutionProvider — bash over the governed VFS.

All tests are gated by ``HAS_JUST_BASH``; they skip automatically where the
``just-bash`` extra is absent and run normally in dev (``uv sync --extra just-bash``).

Covers the ``JustBashProvider`` requirement scenarios:
  JustBashProvider/BashCatReadsVfsFile
  JustBashProvider/BashWritePersistsVersion
  JustBashProvider/GrepRoutesToSearchIndex
  JustBashProvider/BashRespectsPermissions

The act phases are wrapped in ``pyleak.no_task_leaks`` because ``Bash.exec`` runs
the bash program asynchronously over the async FS-port adapter.
"""

from __future__ import annotations

import asyncio
import importlib.util

from pyleak import no_task_leaks
import pytest
import pytest_asyncio
from tests.vfs_world import admin_and_agent

from vfs.errors import NotFoundError, VFSError
from vfs.protocols.execution import ExecutionCapabilities, ExecutionResult, ResourceLimits

HAS_JUST_BASH = importlib.util.find_spec("just_bash") is not None

skip_no_just_bash = pytest.mark.skipif(not HAS_JUST_BASH, reason="just-bash not installed")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def env(vfs_no_audit):
    """Bootstrap namespace + admin + agent principals.

    Returns (vfs, ns, admin_principal, agent_principal); the agent has
    read/write/delete/execute on '/'.
    """
    ns, admin, agent = await admin_and_agent(
        vfs_no_audit, operations={"read", "write", "delete", "execute"}, namespace_name="jb-ns"
    )
    return vfs_no_audit, ns, admin, agent


# ---------------------------------------------------------------------------
# JustBashProvider/BashCatReadsVfsFile
# ---------------------------------------------------------------------------


class TestBashCatReadsVfsFile:
    """Sandboxed bash ``cat`` reads the VFS file's current content from stdout."""

    @skip_no_just_bash
    @pytest.mark.asyncio
    async def test_cat_reads_vfs_file(self, env):
        vfs, ns, admin, agent = env
        await vfs.write("/work/a.txt", namespace_id=ns.id, data=b"hello\nworld\n", principal_id=agent.id)

        async with no_task_leaks(action="raise"):
            result = await vfs.execute(
                "cat /work/a.txt",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="just-bash",
                resource_limits=ResourceLimits(timeout_seconds=10.0),
                cwd="/",
            )

        assert result.success is True, f"cat failed: {result}"
        assert result.output == "hello\nworld\n"
        assert result.error_type is None


# ---------------------------------------------------------------------------
# JustBashProvider/BashWritePersistsVersion
# ---------------------------------------------------------------------------


class TestBashWritePersistsVersion:
    """Sandboxed bash redirection (``> /path``) creates a new VFS version."""

    @skip_no_just_bash
    @pytest.mark.asyncio
    async def test_redirection_persists_version(self, env):
        vfs, ns, admin, agent = env

        async with no_task_leaks(action="raise"):
            result = await vfs.execute(
                "echo written > /work/b.txt",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="just-bash",
                resource_limits=ResourceLimits(timeout_seconds=10.0),
                cwd="/",
            )

        assert result.success is True, f"redirection write failed: {result}"
        # The written content is readable as a new VFS version.
        content = await vfs.read("/work/b.txt", namespace_id=ns.id, principal_id=agent.id)
        assert content == b"written\n"
        meta = await vfs.stat("/work/b.txt", namespace_id=ns.id, principal_id=agent.id)
        assert meta.current_version_number >= 1


# ---------------------------------------------------------------------------
# JustBashProvider/GrepRoutesToSearchIndex
# ---------------------------------------------------------------------------


class TestGrepRoutesToSearchIndex:
    """The overridden ``grep`` resolves to the VFS search index, not brute-force.

    Driven through the provider directly so the session-bound ``FsOperations.grep``
    (the index-routed wrapper) can be spied: a brute-force bash ``grep`` over the
    ``fs=`` adapter would never touch it.
    """

    @skip_no_just_bash
    @pytest.mark.asyncio
    async def test_grep_routes_to_index(self, env):
        from vfs.execution.fs_ops import fs_operations_for
        from vfs.execution.fs_port import SessionFsPort
        from vfs.execution.just_bash_provider import JustBashExecutionProvider
        from vfs.session import Session

        vfs, ns, admin, agent = env
        await vfs.write(
            "/work/hello.py",
            namespace_id=ns.id,
            data=b"def hello():\n    return 'hello world'\n",
            principal_id=agent.id,
        )

        provider = JustBashExecutionProvider()
        session = Session(vfs, namespace_id=ns.id, principal_id=agent.id)
        await session.cd("/")
        limits = ResourceLimits(timeout_seconds=10.0)
        fs_ops = fs_operations_for(session, resource_limits=limits)
        fs_port = SessionFsPort(session)

        # Spy on the index-routed grep wrapper to prove the override invoked it.
        grep_calls: list[tuple] = []
        original_grep = fs_ops.grep

        async def spy_grep(*args, **kwargs):
            grep_calls.append((args, kwargs))
            return await original_grep(*args, **kwargs)

        fs_ops.grep = spy_grep

        async with no_task_leaks(action="raise"):
            try:
                result = await provider.execute(
                    code="grep hello /work", fs_ops=fs_ops, fs_port=fs_port, resource_limits=limits
                )
            except VFSError:
                # A search backend without native text index (no SQLite FTS5) raises;
                # routing to the index is still proven by the spy below.
                result = None

        assert grep_calls, "grep did not route to the VFS search index (override not invoked)"
        assert grep_calls[0][0][0] == "hello"
        if result is not None:
            assert result.success is True, f"grep failed: {result}"
            assert "/work/hello.py" in result.output


# ---------------------------------------------------------------------------
# JustBashProvider/BashRespectsPermissions
# ---------------------------------------------------------------------------


class TestBashRespectsPermissions:
    """Sandboxed bash ``cat`` on an unauthorized path is denied, not bypassed."""

    @skip_no_just_bash
    @pytest.mark.asyncio
    async def test_unauthorized_cat_denied(self, env):
        vfs, ns, admin, agent = env
        # Seed a secret file (agent can write under '/').
        await vfs.write("/secret/file.txt", namespace_id=ns.id, data=b"top secret", principal_id=agent.id)

        # A principal with execute+read on '/pub/' only — cannot read '/secret/'.
        restricted = await vfs.create_principal("restricted")
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=restricted.id,
            namespace_id=ns.id,
            path_prefix="/pub/",
            operations={"execute", "read"},
        )

        async with no_task_leaks(action="raise"):
            result = await vfs.execute(
                "cat /secret/file.txt",
                namespace_id=ns.id,
                principal_id=restricted.id,
                provider_name="just-bash",
                resource_limits=ResourceLimits(timeout_seconds=10.0),
                cwd="/pub/",
            )

        assert (result.success, result.error_type) == (False, "nonzero_exit")
        assert result.stderr == "cat: /secret/file.txt: Permission denied\n"
        msg = result.error_message or ""
        # No host path or raw traceback leaks into the sandbox-visible message.
        assert "/Users" not in msg
        assert "Traceback" not in msg
        # The secret content is never produced.
        assert "top secret" not in (result.output or "")


class TestBashNonZeroExitReportsFailure:
    """A script that exits non-zero is reported as a failure with its stderr.

    The result carries the script's ``exit_code`` and ``stderr``, never a hardcoded success.
    """

    @skip_no_just_bash
    @pytest.mark.asyncio
    async def test_nonzero_exit_surfaces_stderr(self, env):
        vfs, ns, admin, agent = env

        async with no_task_leaks(action="raise"):
            result = await vfs.execute(
                "echo oops >&2; exit 3",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="just-bash",
                resource_limits=ResourceLimits(timeout_seconds=10.0),
                cwd="/",
            )

        assert result.success is False
        assert result.error_type == "nonzero_exit"
        assert "oops" in (result.error_message or "")
        assert result.stderr == "oops\n"


@skip_no_just_bash
@pytest.mark.asyncio
async def test_exit_code_reported(env):
    """ExecutionProtocol/ShellRunReportsExitCode: a run that ends because the script exited carries its status."""
    vfs, ns, _, agent = env
    await vfs.write("/p/a.txt", namespace_id=ns.id, principal_id=agent.id, data=b"hay\n")

    async def run(code: str) -> ExecutionResult:
        return await vfs.execute(code, namespace_id=ns.id, principal_id=agent.id, provider_name="just-bash")

    no_match = await run("grep needle /p/a.txt")
    ok = await run("echo ok")

    assert (no_match.success, no_match.error_type, no_match.exit_code) == (False, "nonzero_exit", 1)
    assert (ok.success, ok.error_type, ok.exit_code) == (True, None, 0)


class TestBashMove:
    @skip_no_just_bash
    @pytest.mark.asyncio
    async def test_mv_refuses_occupied(self, env):
        vfs, ns, _, agent = env
        await vfs.write("/src.txt", namespace_id=ns.id, data=b"source", principal_id=agent.id)
        await vfs.write("/dst.txt", namespace_id=ns.id, data=b"occupant", principal_id=agent.id)

        async with no_task_leaks(action="raise"):
            result = await vfs.execute(
                "mv /src.txt /dst.txt", namespace_id=ns.id, principal_id=agent.id, provider_name="just-bash"
            )

        assert result.success is False
        assert "destination" in (result.error_message or "").lower()
        assert await vfs.read("/src.txt", namespace_id=ns.id, principal_id=agent.id) == b"source"
        assert await vfs.read("/dst.txt", namespace_id=ns.id, principal_id=agent.id) == b"occupant"

    @skip_no_just_bash
    @pytest.mark.asyncio
    @pytest.mark.parametrize("command", ["mv /src.txt /dst.txt", "mv -f /src.txt /dst.txt"])
    async def test_mv_to_a_free_path_keeps_identity_and_history(self, env, command):
        """JustBashProvider: mv onto a free path moves the file itself, with its identity and every version."""
        vfs, ns, _, agent = env
        for content in (b"v1", b"v2", b"v3"):
            await vfs.write("/src.txt", namespace_id=ns.id, data=content, principal_id=agent.id)
        source = await vfs.stat("/src.txt", namespace_id=ns.id, principal_id=agent.id)

        result = await vfs.execute(command, namespace_id=ns.id, principal_id=agent.id, provider_name="just-bash")

        assert result.success is True, result
        assert (await vfs.stat("/dst.txt", namespace_id=ns.id, principal_id=agent.id)).id == source.id
        history = (await vfs.versions("/dst.txt", namespace_id=ns.id, principal_id=agent.id)).items
        assert [version.version_number for version in history] == [3, 2, 1]
        assert await vfs.read("/dst.txt", namespace_id=ns.id, principal_id=agent.id, version_number=1) == b"v1"
        assert await vfs.read("/dst.txt", namespace_id=ns.id, principal_id=agent.id) == b"v3"
        with pytest.raises(NotFoundError):
            await vfs.stat("/src.txt", namespace_id=ns.id, principal_id=agent.id)

    @skip_no_just_bash
    @pytest.mark.asyncio
    async def test_mv_force_replaces(self, env):
        """BashMvForceReplaces: the moved file keeps its identity and versions; the occupant goes to the trash."""
        vfs, ns, _, agent = env
        for content in (b"v1", b"v2", b"source"):
            await vfs.write("/src.txt", namespace_id=ns.id, data=content, principal_id=agent.id)
        await vfs.write("/dst.txt", namespace_id=ns.id, data=b"occupant", principal_id=agent.id)
        source = await vfs.stat("/src.txt", namespace_id=ns.id, principal_id=agent.id)
        occupant = await vfs.stat("/dst.txt", namespace_id=ns.id, principal_id=agent.id)

        async with no_task_leaks(action="raise"):
            result = await vfs.execute(
                "mv -f /src.txt /dst.txt", namespace_id=ns.id, principal_id=agent.id, provider_name="just-bash"
            )

        assert result.success is True
        assert await vfs.read("/dst.txt", namespace_id=ns.id, principal_id=agent.id) == b"source"
        assert (await vfs.stat("/dst.txt", namespace_id=ns.id, principal_id=agent.id)).id == source.id
        history = (await vfs.versions("/dst.txt", namespace_id=ns.id, principal_id=agent.id)).items
        assert [version.version_number for version in history] == [3, 2, 1]
        assert await vfs.read("/dst.txt", namespace_id=ns.id, principal_id=agent.id, version_number=1) == b"v1"
        assert (
            await vfs.read(
                f"/.trash/{occupant.id}/dst.txt",
                namespace_id=ns.id,
                principal_id=agent.id,
            )
            == b"occupant"
        )

    @skip_no_just_bash
    @pytest.mark.asyncio
    async def test_mv_resolves_relative_paths_against_shell_cwd(self, env):
        vfs, ns, _, agent = env
        await vfs.write("/ws/src.txt", namespace_id=ns.id, data=b"source", principal_id=agent.id)

        result = await vfs.execute(
            "cd /ws && mv src.txt dst.txt", namespace_id=ns.id, principal_id=agent.id, provider_name="just-bash"
        )

        assert result.success is True
        assert await vfs.read("/ws/dst.txt", namespace_id=ns.id, principal_id=agent.id) == b"source"

    @skip_no_just_bash
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("command", "message"),
        [
            ("mv /missing.txt /dst.txt", "No such file or directory"),
            ("mv /src.txt /.trash/x/src.txt", "cannot be written to"),
            ("mv /src.txt /d/", "both be directory prefixes"),
            ("mv / /d/", "inside its own source"),
            ("mv /.trash/x/ /d/", "one file at a time"),
        ],
        ids=[
            "missing-source",
            "trash-destination",
            "file-onto-directory",
            "directory-into-itself",
            "trash-directory",
        ],
    )
    async def test_mv_failure_is_a_nonzero_exit_with_message(self, env, command, message):
        vfs, ns, _, agent = env
        await vfs.write("/src.txt", namespace_id=ns.id, data=b"source", principal_id=agent.id)

        result = await vfs.execute(
            f"{command}; echo exit=$?", namespace_id=ns.id, principal_id=agent.id, provider_name="just-bash"
        )

        assert result.success is True
        assert "exit=1" in (result.output or "")
        assert "mv:" in (result.stderr or "")
        assert message in (result.stderr or "")
        assert await vfs.read("/src.txt", namespace_id=ns.id, principal_id=agent.id) == b"source"

    @skip_no_just_bash
    @pytest.mark.asyncio
    async def test_mv_out_of_an_unwritable_path_fails_only_the_command(self, vfs_no_audit):
        """A move the principal may not make fails the ``mv`` command, as in bash; the script goes on."""
        from tests.vfs_world import admin_and_reader

        ns, admin, agent = await admin_and_reader(
            vfs_no_audit,
            grants={"/": {"read", "write", "execute"}, "/locked/": {"read"}},
            namespace_name="mv-locked",
            admin_name="mv-locked-admin",
            reader_name="mv-locked-agent",
        )
        await vfs_no_audit.write("/locked/a.txt", namespace_id=ns.id, data=b"kept\n", principal_id=admin.id)

        result = await _run((vfs_no_audit, ns, admin, agent), code="mv /locked/a.txt /b.txt || echo refused")

        assert (result.success, result.output, result.stderr) == (
            True,
            "refused\n",
            "mv: cannot move '/locked/a.txt' to '/b.txt': Permission denied\n",
        )
        assert await vfs_no_audit.read("/locked/a.txt", namespace_id=ns.id, principal_id=admin.id) == b"kept\n"


# ---------------------------------------------------------------------------
# JustBashProvider capabilities / registry resolution
# ---------------------------------------------------------------------------


class TestProviderCapabilities:
    """capabilities() declares the bash tier; the registry resolves it."""

    @skip_no_just_bash
    def test_capabilities(self):
        from vfs.execution.just_bash_provider import JustBashExecutionProvider

        caps = JustBashExecutionProvider().capabilities()
        assert isinstance(caps, ExecutionCapabilities)
        assert caps.supports_async is True
        assert caps.language == "bash"
        assert caps.tier == "just-bash"
        # just-bash has no in-sandbox memory limit to enforce.
        assert caps.enforces_memory_limit is False

    @skip_no_just_bash
    def test_registry_resolves_just_bash(self):
        from vfs.execution.just_bash_provider import JustBashExecutionProvider
        from vfs.execution.registry import resolve_execution_provider

        provider = resolve_execution_provider("just-bash")
        assert isinstance(provider, JustBashExecutionProvider)


# ---------------------------------------------------------------------------
# Listing builtins: ls, truncation notices, and the option parser
# ---------------------------------------------------------------------------


async def _run(env, *, code: str, **limits) -> ExecutionResult:
    """Run ``code`` through ``vfs.execute`` with the just-bash provider as the agent, guarding against leaks."""
    from pyleak import no_thread_leaks

    vfs, ns, _admin, agent = env
    async with no_task_leaks(action="raise"), no_thread_leaks(action="raise"):
        return await vfs.execute(
            code,
            namespace_id=ns.id,
            principal_id=agent.id,
            provider_name="just-bash",
            resource_limits=ResourceLimits(**limits),
        )


async def _write(env, *, paths: list[str], data: bytes = b"needle\n") -> None:
    vfs, ns, _admin, agent = env
    for path in paths:
        await vfs.write(path, namespace_id=ns.id, data=data, principal_id=agent.id)


@skip_no_just_bash
@pytest.mark.asyncio
async def test_bash_ls_shows_subdirectories_in_name_order(env):
    """BashLsShowsSubdirectoriesInNameOrder: `ls /p` prints a, a.txt, b.txt, one per line."""
    await _write(env, paths=["/p/b.txt", "/p/a.txt", "/p/a/x.txt"])

    result = await _run(env, code="ls /p")

    assert (result.success, result.output, result.stderr) == (True, "a\na.txt\nb.txt\n", "")


@skip_no_just_bash
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verb", "command"),
    [("ls", "ls /p"), ("grep", "grep needle /p"), ("find", "find /p"), ("glob", "glob '**/*'")],
)
async def test_bash_output_truncation_named(env, verb, command):
    """BashOutputTruncationNamed: 10 results on stdout, one notice on stderr, the untruncated exit status."""
    await _write(env, paths=[f"/p/f{index:02}.txt" for index in range(15)])

    result = await _run(env, code=f"{command}; echo exit=$?", max_result_items=10)

    lines = result.output.splitlines()
    assert (len(lines), lines[-1]) == (11, "exit=0")
    assert result.stderr == f"{verb}: output truncated after 10 results; narrow the pattern or path\n"
    assert result.output_truncated is True


@skip_no_just_bash
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verb", "command"), [("ls", "ls /p /q"), ("grep", "grep needle /p /q"), ("find", "find /p /q")]
)
async def test_bash_output_ceiling_spans_operands(env, verb, command):
    """BashOutputTruncationNamed with several operands: one ceiling for the command, filled in operand order, one notice."""
    await _write(
        env, paths=[f"/p/p{index:02}.txt" for index in range(6)] + [f"/q/q{index:02}.txt" for index in range(6)]
    )

    result = await _run(env, code=f"{command}; echo exit=$?", max_result_items=10)

    *lines, status = result.output.splitlines()
    assert ["p" if "p0" in line else "q" for line in lines] == ["p"] * 6 + ["q"] * 4
    assert status == "exit=0"
    assert result.stderr == f"{verb}: output truncated after 10 results; narrow the pattern or path\n"
    assert result.output_truncated is True


@skip_no_just_bash
@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["grep needle /p /q", "find /p /q -name 'p*'"])
async def test_bash_output_ceiling_filled_with_no_results_left_has_no_notice(env, command):
    """BashOutputUntruncatedHasNoNotice with several operands: a later operand with no results adds no notice."""
    await _write(env, paths=[f"/p/p{index:02}.txt" for index in range(10)])
    await _write(env, paths=[f"/q/q{index:02}.txt" for index in range(3)], data=b"hay\n")

    result = await _run(env, code=command, max_result_items=10)

    assert (len(result.output.splitlines()), result.stderr, result.output_truncated) == (10, "", False)


@skip_no_just_bash
@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["ls /p /q", "grep needle /p /q", "find /p /q"])
async def test_truncation_kept_when_a_later_operand_fails_the_run(env, command):
    """A run that fails on a later operand still sets output_truncated for an earlier operand's truncation."""
    await _write(env, paths=["/p/a.txt", "/p/b.txt", "/q/c.txt"])

    result = await _run(env, code=command, max_result_items=1, max_operations=1)

    assert (result.success, result.error_type, result.output_truncated) == (False, "budget_exceeded", True)


@skip_no_just_bash
@pytest.mark.asyncio
async def test_truncation_kept_when_a_later_operand_times_out(env, monkeypatch):
    """A run that times out on a later operand still sets output_truncated for an earlier operand's truncation."""
    from vfs.session import Session

    search = Session.search

    async def stalled_for_q(self, query, **kwargs):
        if kwargs["scope"].startswith("/q/"):
            await asyncio.sleep(30)
        return await search(self, query, **kwargs)

    monkeypatch.setattr(Session, "search", stalled_for_q)
    await _write(env, paths=["/p/a.txt", "/p/b.txt", "/q/c.txt"])

    result = await _run(env, code="grep needle /p /q", max_result_items=1, timeout_seconds=0.5)

    assert (result.success, result.error_type, result.output_truncated) == (False, "timeout", True)


@skip_no_just_bash
@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["ls /p /q", "grep needle /p /q", "find /p /q", "glob '**/*.txt'"])
async def test_bash_output_without_a_ceiling_reads_every_page(env, monkeypatch, command):
    """With no max_result_items, each operand's results are written across all its pages, with no notice."""
    monkeypatch.setattr(env[0]._config, "page_size", 1)
    await _write(env, paths=["/p/a.txt", "/p/b.txt", "/q/c.txt"])

    result = await _run(env, code=command, max_result_items=None)

    assert (len(result.output.splitlines()), result.stderr, result.output_truncated) == (3, "", False)


@skip_no_just_bash
@pytest.mark.asyncio
async def test_failed_run_keeps_the_stderr_written_before_the_failure(env):
    """ExecutionProtocol: a run that fails on the operation budget returns the stderr it wrote, notices included."""
    await _write(env, paths=["/p/a.txt", "/p/b.txt"])

    result = await _run(
        env, code="echo early >&2; grep needle /p; grep needle /p", max_result_items=1, max_operations=1
    )

    assert (result.success, result.error_type) == (False, "budget_exceeded")
    assert result.stderr == "early\ngrep: output truncated after 1 results; narrow the pattern or path\n"


@skip_no_just_bash
@pytest.mark.asyncio
async def test_timed_out_run_keeps_its_truncation_notices(env, monkeypatch):
    """TimedOutRunKeepsItsTruncationNotices: a run that times out returns the truncation notices it wrote."""
    from vfs.session import Session

    search = Session.search

    async def stalled_for_q(self, query, **kwargs):
        if kwargs["scope"].startswith("/q/"):
            await asyncio.sleep(30)
        return await search(self, query, **kwargs)

    monkeypatch.setattr(Session, "search", stalled_for_q)
    await _write(env, paths=["/p/a.txt", "/p/b.txt", "/q/c.txt"])

    result = await _run(env, code="grep needle /p; grep needle /q", max_result_items=1, timeout_seconds=0.5)

    assert (result.error_type, result.stderr) == (
        "timeout",
        "grep: output truncated after 1 results; narrow the pattern or path\n",
    )


@skip_no_just_bash
@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["cat /p/big.txt | wc -l", "(cat /p/big.txt)", "echo $(cat /p/big.txt)"])
async def test_failure_inside_a_pipeline_or_subshell_stops_later_writes(env, failing):
    """A VFS error that a pipeline stage or subshell would contain still fails the run and blocks later VFS work."""
    vfs, ns, _admin, agent = env
    await _write(env, paths=["/p/big.txt"], data=b"0123456789\n")

    result = await _run(env, code=f"echo early >&2; {failing}; echo data > /later.txt", max_read_bytes=5)

    assert (result.success, result.error_type) == (False, "budget_exceeded")
    assert result.stderr.startswith("early\n")
    with pytest.raises(NotFoundError):
        await vfs.stat("/later.txt", namespace_id=ns.id, principal_id=agent.id)


@skip_no_just_bash
@pytest.mark.asyncio
async def test_run_that_failed_before_its_timeout_reports_the_failure(env):
    """FailureBeforeTheTimeoutIsReported: a VFS error recorded in a subshell outranks a later timeout."""
    await _write(env, paths=["/p/big.txt"], data=b"0123456789\n")

    result = await _run(env, code="(cat /p/big.txt); sleep 1", max_read_bytes=5, timeout_seconds=0.3)

    assert (result.success, result.error_type) == (False, "budget_exceeded")


@skip_no_just_bash
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("chmod 644 /p/a.txt", "chmod: changing permissions of '/p/a.txt': Operation not supported\n"),
        ("ln -s /p/a.txt /p/link", "ln: failed to create link: Operation not supported\n"),
    ],
)
async def test_unsupported_operation_fails_only_its_command(env, command, message):
    """An operation with no VFS equivalent fails its command with a message; the stderr before it is kept."""
    await _write(env, paths=["/p/a.txt"])

    result = await _run(env, code=f"echo early >&2; {command}")

    assert (result.success, result.error_type, result.stderr) == (False, "nonzero_exit", f"early\n{message}")


@skip_no_just_bash
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("cat /p/missing.txt", "cat: /p/missing.txt: No such file or directory\n"),
        ("stat /p/missing.txt", "stat: cannot stat '/p/missing.txt': No such file or directory\n"),
        # just-bash's rg skips a missing operand without a message and exits 1.
        ("rg needle /p/missing.txt", ""),
    ],
)
async def test_missing_file_fails_only_its_command(env, command, message):
    """A missing file fails the command that read it, as in bash; the script goes on."""
    result = await _run(env, code=f"{command} || echo gone")

    assert (result.success, result.output, result.stderr) == (True, "gone\n", message)


@skip_no_just_bash
@pytest.mark.asyncio
async def test_unreadable_file_fails_only_its_command(vfs_no_audit):
    """A file the principal may not read fails the command that read it, as in bash; the script goes on."""
    from tests.vfs_world import admin_and_reader

    ns, admin, agent = await admin_and_reader(
        vfs_no_audit,
        grants={"/": {"read", "write", "execute"}, "/secret/": set()},
        namespace_name="unreadable",
        admin_name="unreadable-admin",
        reader_name="unreadable-agent",
    )
    await vfs_no_audit.write("/secret/plan.txt", namespace_id=ns.id, data=b"top secret\n", principal_id=admin.id)

    result = await _run((vfs_no_audit, ns, admin, agent), code="cat /secret/plan.txt || echo denied")

    assert (result.success, result.output, result.stderr) == (
        True,
        "denied\n",
        "cat: /secret/plan.txt: Permission denied\n",
    )


@skip_no_just_bash
@pytest.mark.asyncio
async def test_bash_ls_file_operands_share_the_ceiling(env):
    """Each file operand of `ls` is one result under the command's ceiling."""
    await _write(env, paths=["/p/a.txt", "/p/b.txt"])

    result = await _run(env, code="ls /p/a.txt /p/b.txt", max_result_items=1)

    assert result.output == "/p/a.txt\n"
    assert result.stderr == "ls: output truncated after 1 results; narrow the pattern or path\n"
    assert result.output_truncated is True


@skip_no_just_bash
@pytest.mark.asyncio
async def test_bash_ls_reports_a_missing_operand_after_the_ceiling_is_filled(env):
    """LsMissingPath after the ceiling is filled: the missing operand still writes its error and sets exit status 2."""
    await _write(env, paths=[f"/p/p{index:02}.txt" for index in range(10)])

    result = await _run(env, code="ls /p /missing; echo exit=$?", max_result_items=10)

    *lines, status = result.output.splitlines()
    assert (len(lines), status) == (10, "exit=2")
    assert result.stderr == "ls: cannot access '/missing': No such file or directory\n"
    assert result.output_truncated is False


@skip_no_just_bash
@pytest.mark.asyncio
async def test_bash_output_untruncated_has_no_notice(env):
    """BashOutputUntruncatedHasNoNotice: exactly max_result_items results carry no notice."""
    await _write(env, paths=[f"/p/f{index:02}.txt" for index in range(10)])

    result = await _run(env, code="grep needle /p", max_result_items=10)

    assert (len(result.output.splitlines()), result.stderr, result.output_truncated) == (10, "", False)


@skip_no_just_bash
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "notice"),
    [
        ("grep -i needle /p", "grep: unsupported option -i; supported: -r, -R, -n, -H, -E"),
        ("grep -l needle /p", "grep: unsupported option -l; supported: -r, -R, -n, -H, -E"),
        ("find /p -type d", "find: unsupported option -type; supported: -name"),
        ("ls -R /p", "ls: unsupported option -R; supported: -l, -1, -a, -A"),
        ("ls -laR /p", "ls: unsupported option -R; supported: -l, -1, -a, -A"),
    ],
)
async def test_unsupported_option_rejected(env, command, notice):
    """UnsupportedOptionRejected: exit 2, the option and the supported list on stderr, nothing on stdout."""
    await _write(env, paths=["/p/a.txt", "/p/sub/b.txt"])

    result = await _run(env, code=f"{command}; echo exit=$?")

    assert (result.output, result.stderr) == ("exit=2\n", notice + "\n")


@skip_no_just_bash
@pytest.mark.asyncio
async def test_no_op_options_accepted(env):
    """NoOpOptionsAccepted: -a/-A/-1 and -r/-n/-H/-E change nothing, and ls shows dot-named files."""
    await _write(env, paths=["/p/.env", "/p/a.txt", "/p/sub/b.txt"])

    outputs = {}
    for command in ["ls -la /p", "ls -l /p", "ls -1A /p", "ls /p", "grep -rnE needle /p", "grep needle /p"]:
        result = await _run(env, code=command)
        assert (result.success, result.stderr) == (True, ""), command
        outputs[command] = result.output

    assert outputs["ls /p"] == ".env\na.txt\nsub\n"
    assert outputs["ls -la /p"] == outputs["ls -l /p"]
    assert outputs["ls -1A /p"] == outputs["ls /p"]
    assert outputs["grep -rnE needle /p"] == outputs["grep needle /p"]
    assert outputs["ls -l /p"] == "- 7 .env\n- 7 a.txt\nd - sub\n"


@skip_no_just_bash
@pytest.mark.asyncio
async def test_valued_option_consumes_its_value(env):
    """`find /p -name '*.py'` keeps /p as the scope and '*.py' as the name pattern."""
    await _write(env, paths=["/p/a.py", "/p/b.txt", "/q/c.py"])

    result = await _run(env, code="find /p -name '*.py'")

    assert (result.success, result.output) == (True, "/p/a.py\n")


@skip_no_just_bash
@pytest.mark.asyncio
async def test_ls_missing_path(env):
    """LsMissingPath: a path with no visible file or entry beneath it exits 2 with the POSIX message."""
    vfs, ns, admin, agent = env
    await _write(env, paths=["/secret/hidden.txt", "/pub/a.txt"])
    await vfs.grant(
        grantor_id=admin.id, grantee_id=agent.id, namespace_id=ns.id, path_prefix="/secret/", operations=set()
    )

    for path in ["/nope", "/secret", "/secret/", "/secret/hidden.txt", "/secret/nope.txt"]:
        result = await _run(env, code=f"ls {path}; echo exit=$?")
        assert (result.output, result.stderr) == (
            "exit=2\n",
            f"ls: cannot access '{path}': No such file or directory\n",
        ), path


@skip_no_just_bash
@pytest.mark.asyncio
async def test_ls_of_file_prints_file(env):
    """LsOfFilePrintsFile: `ls` of a visible file prints its path and exits 0."""
    await _write(env, paths=["/p/a.txt"])

    result = await _run(env, code="ls /p/a.txt; ls -l /p/a.txt")

    assert (result.success, result.output, result.stderr) == (True, "/p/a.txt\n- 7 /p/a.txt\n", "")


@skip_no_just_bash
@pytest.mark.asyncio
async def test_ls_lists_each_operand(env):
    """`ls` with several operands lists each one in turn, and a missing one sets exit 2."""
    await _write(env, paths=["/p/a.txt", "/q/b.txt"])

    result = await _run(env, code="ls /p /q /nope; echo exit=$?")

    assert result.output == "a.txt\nb.txt\nexit=2\n"
    assert result.stderr == "ls: cannot access '/nope': No such file or directory\n"


@skip_no_just_bash
@pytest.mark.asyncio
async def test_relative_operands_follow_the_shell_cwd(env):
    """RelativeOperandsFollowShellCwd: after `cd`, ls, grep, find, and glob address the shell's directory."""
    await _write(env, paths=["/w/sub/a.txt", "/sub/decoy.txt"])

    result = await _run(env, code="cd /w && ls sub && grep needle sub && find sub && glob 'sub/*'")

    assert result.output == "a.txt\n/w/sub/a.txt:1:needle\n/w/sub/a.txt\n/w/sub/a.txt\n"


@skip_no_just_bash
@pytest.mark.asyncio
async def test_grep_filters_piped_input(env):
    """GrepFiltersPipedInput: with no path, grep matches the lines a previous stage wrote."""
    await _write(env, paths=["/p/a.txt"], data=b"alpha\nneedle one\nneedle two\n")

    matched = await _run(env, code="cat /p/a.txt | grep needle")

    assert (matched.success, matched.output) == (True, "needle one\nneedle two\n")


@skip_no_just_bash
@pytest.mark.asyncio
async def test_grep_of_piped_input_without_a_match_exits_1(env):
    """GrepFiltersPipedInput: grep over piped input that holds no match exits 1."""
    await _write(env, paths=["/p/a.txt"], data=b"alpha\nneedle one\nneedle two\n")

    unmatched = await _run(env, code="cat /p/a.txt | grep zzz; echo exit=$?")

    assert unmatched.output == "exit=1\n"


@skip_no_just_bash
@pytest.mark.asyncio
async def test_grep_of_piped_input_capped_by_max_result_items(env):
    """GrepFiltersPipedInput: grep over piped input stops at max_result_items and says so on stderr."""
    await _write(env, paths=["/p/a.txt"], data=b"alpha\nneedle one\nneedle two\n")

    capped = await _run(env, code="cat /p/a.txt | grep needle", max_result_items=1)

    assert (capped.output, capped.output_truncated) == ("needle one\n", True)
    assert capped.stderr == "grep: output truncated after 1 results; narrow the pattern or path\n"


@skip_no_just_bash
@pytest.mark.asyncio
async def test_grep_without_path_reads_input(env):
    """GrepWithoutPathReadsInput: with no path and no input, grep reads its empty input (GNU) and exits 1."""
    await _write(env, paths=["/w/a.txt"])

    bare = await _run(env, code="cd /w && grep needle; echo exit=$?")

    assert bare.output == "exit=1\n"


@skip_no_just_bash
@pytest.mark.asyncio
async def test_grep_without_path_reads_an_empty_pipe(env):
    """GrepWithoutPathReadsInput: with no path, grep reads an empty pipe, not the current directory."""
    await _write(env, paths=["/w/a.txt"])

    empty_pipe = await _run(env, code="cd /w && printf '' | grep needle; echo exit=$?")

    assert empty_pipe.output == "exit=1\n"


@skip_no_just_bash
@pytest.mark.asyncio
async def test_recursive_grep_without_path_searches_the_current_directory(env):
    """GrepWithoutPathReadsInput: -r and -R with no path search the current directory."""
    await _write(env, paths=["/w/a.txt"])

    recursive = await _run(env, code="cd /w && grep -r needle && grep -R needle")

    assert recursive.output == "/w/a.txt:1:needle\n/w/a.txt:1:needle\n"


@skip_no_just_bash
@pytest.mark.asyncio
async def test_grep_and_find_each_operand(env):
    """GrepAndFindEachOperand: each path operand is searched in turn."""
    await _write(env, paths=["/a/x.txt", "/b/y.txt", "/c/z.txt"])

    grep = await _run(env, code="grep needle /a /b")
    find = await _run(env, code="find /a /b")

    assert grep.output == "/a/x.txt:1:needle\n/b/y.txt:1:needle\n"
    assert find.output == "/a/x.txt\n/b/y.txt\n"


@skip_no_just_bash
@pytest.mark.asyncio
async def test_bash_grep_of_a_file(env):
    """`grep PATTERN FILE` matches that file's lines only, not a sibling that shares its name as a prefix."""
    await _write(env, paths=["/p/a.txt", "/p/a.txt.bak"])

    result = await _run(env, code="grep needle /p/a.txt")

    assert (result.success, result.output) == (True, "/p/a.txt:1:needle\n")


@skip_no_just_bash
@pytest.mark.asyncio
async def test_grep_with_a_path_ignores_piped_input(env):
    """A path operand is searched even when a previous stage wrote input, as bash grep does."""
    await _write(env, paths=["/p/a.txt"])

    result = await _run(env, code="echo 'needle from stdin' | grep needle /p/a.txt")

    assert result.output == "/p/a.txt:1:needle\n"


@skip_no_just_bash
@pytest.mark.asyncio
@pytest.mark.parametrize("operands", ["/hit /miss", "/miss /hit"])
async def test_grep_exits_0_when_any_operand_matches(env, operands):
    """grep exits 0 when any operand matched, whichever order the operands come in."""
    await _write(env, paths=["/hit/a.txt"])
    await _write(env, paths=["/miss/b.txt"], data=b"plain\n")

    result = await _run(env, code=f"grep needle {operands}; echo exit=$?")

    assert result.output == "/hit/a.txt:1:needle\nexit=0\n"


@skip_no_just_bash
@pytest.mark.asyncio
async def test_grep_of_piped_input_with_an_invalid_pattern_matches_nothing(env):
    """An RE2-invalid pattern over piped input matches nothing, as it does over the VFS."""
    await _write(env, paths=["/p/a.txt"])

    result = await _run(env, code="cat /p/a.txt | grep 'needle('; echo exit=$?")

    assert (result.output, result.stderr) == ("exit=1\n", "")


@skip_no_just_bash
@pytest.mark.asyncio
async def test_double_dash_ends_options_and_long_options_are_named(env):
    """`--` ends the options, so an operand may start with '-'; a long option is reported whole."""
    await _write(env, paths=["/p/-x.txt"])

    ended = await _run(env, code="ls -- /p")
    refused = await _run(env, code="ls --all /p; echo exit=$?")

    assert (ended.success, ended.output) == (True, "-x.txt\n")
    assert refused.stderr == "ls: unsupported option --all; supported: -l, -1, -a, -A\n"


@skip_no_just_bash
@pytest.mark.asyncio
async def test_every_truncation_notice_survives(env):
    """Two truncated listings in one run each keep their notice, whether piped or not.

    A notice lost in a pipeline is restored after the run, so the notices may not keep
    the order the commands wrote them in.
    """
    await _write(env, paths=[f"/p/f{index:02}.txt" for index in range(15)])

    result = await _run(env, code="grep needle /p | wc -l; find /p > /dev/null", max_result_items=10)

    assert sorted(result.stderr.splitlines()) == [
        "find: output truncated after 10 results; narrow the pattern or path",
        "grep: output truncated after 10 results; narrow the pattern or path",
    ]


@skip_no_just_bash
@pytest.mark.asyncio
async def test_truncation_survives_pipeline(env):
    """TruncationSurvivesPipeline: `grep | wc -l` succeeds with 10 lines, the notice on stderr, and output_truncated."""
    await _write(env, paths=[f"/p/f{index:02}.txt" for index in range(25)])

    result = await _run(env, code="grep needle /p | wc -l", max_result_items=10)

    assert (result.success, result.output.strip(), result.output_truncated) == (True, "10", True)
    assert result.stderr == "grep: output truncated after 10 results; narrow the pattern or path\n"


@skip_no_just_bash
@pytest.mark.asyncio
async def test_truncation_lost_in_a_pipeline_reported_by_a_failed_run(env):
    """A run that fails after a pipeline lost a truncation notice reports it in stderr, error_message, and output_truncated."""
    await _write(env, paths=[f"/p/f{index:02}.txt" for index in range(25)])
    notice = "grep: output truncated after 10 results; narrow the pattern or path"

    result = await _run(env, code="grep needle /p | wc -l; exit 1", max_result_items=10)

    assert (result.success, result.error_type, result.output_truncated) == (False, "nonzero_exit", True)
    assert (result.stderr, result.error_message) == (notice + "\n", notice)


@skip_no_just_bash
@pytest.mark.asyncio
@pytest.mark.parametrize("script", ["du /big", "du /big; false"], ids=["exit-0", "nonzero-exit"])
async def test_swallowed_listing_refusal_fails_run(env, script):
    """SwallowedListingRefusalFailsRun: `du` over a directory above the ceiling fails the run as budget_exceeded.

    `du` cannot swallow the refusal: the refused listing ends the run, so the script's own exit
    status, zero or not, never decides the result.
    """
    await _write(env, paths=["/big/1.txt", "/big/2.txt", "/big/3.txt", "/big/4.txt"])

    result = await _run(env, code=script, max_result_items=3)

    assert (result.success, result.error_type) == (False, "budget_exceeded")
    assert "max_result_items" in result.error_message


@skip_no_just_bash
@pytest.mark.asyncio
async def test_bash_glob_expansion_over_ceiling_fails_run(env):
    """A glob expanded over a directory above the ceiling fails the run, even when the script exits 0."""
    await _write(env, paths=["/big/1.txt", "/big/2.txt", "/big/3.txt", "/big/4.txt"])

    result = await _run(env, code="echo /big/*; true", max_result_items=3)

    assert (result.success, result.error_type) == (False, "budget_exceeded")


@skip_no_just_bash
@pytest.mark.asyncio
async def test_listing_within_ceiling_runs_normally(env):
    """A directory at the ceiling lists in full and the run succeeds with nothing on stderr."""
    await _write(env, paths=["/fits/1.txt", "/fits/2.txt", "/fits/3.txt"])

    result = await _run(env, code="echo /fits/*", max_result_items=3)

    assert (result.success, result.output.split(), result.stderr, result.output_truncated) == (
        True,
        ["/fits/1.txt", "/fits/2.txt", "/fits/3.txt"],
        "",
        False,
    )


@skip_no_just_bash
@pytest.mark.asyncio
async def test_successful_run_returns_stderr(env):
    """A script that writes to stderr and exits 0 succeeds and returns that stderr."""
    result = await _run(env, code="echo out; echo warn >&2")

    assert (result.success, result.output, result.stderr) == (True, "out\n", "warn\n")

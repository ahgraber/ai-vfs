"""Unit tests for MontyExecutionProvider and related Monty integration scenarios.

All tests in this module are gated by ``HAS_MONTY``; they skip automatically in
environments without the ``monty`` extra and run normally in dev
(``uv sync --extra monty``).

Covers:
  MontyProviderIntegration/SimpleExpressionReturnsOutput
  MontyProviderIntegration/GrepBridgesAsyncSearch
  MontyProviderIntegration/MontyInternalTimeoutProducesProviderError
  MontyProviderIntegration/EventLoopHeartbeatDuringExecution
  ExecutionProviderRegistry/RegistryResolvesMonty
  VfsExecutePermission/ExecuteGrantedAllows
  VfsErrorPropagation/PermissionDeniedSurvivesMonty
"""

from __future__ import annotations

import importlib.util
import time

import pytest
import pytest_asyncio
from tests.event_loop_probes import heartbeat, ticks_during_calls
from tests.vfs_world import admin_and_agent

from vfs.protocols.execution import ExecutionCapabilities, ResourceLimits

HAS_MONTY = importlib.util.find_spec("pydantic_monty") is not None

skip_no_monty = pytest.mark.skipif(not HAS_MONTY, reason="pydantic-monty not installed")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def env(vfs_no_audit):
    """Bootstrap namespace + admin + agent principals.

    Returns (vfs, ns, admin_principal, agent_principal).
    The agent has read/write/execute on '/'.
    """
    ns, admin, agent = await admin_and_agent(
        vfs_no_audit, operations={"read", "write", "delete", "execute"}, namespace_name="monty-ns"
    )
    return vfs_no_audit, ns, admin, agent


# ---------------------------------------------------------------------------
# MontyProviderIntegration/SimpleExpressionReturnsOutput
# ---------------------------------------------------------------------------


class TestSimpleExpressionReturnsOutput:
    """vfs.execute('1 + 2', ..., provider_name='monty') → ExecutionResult(success=True, output=3)."""

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_simple_expression(self, env):
        vfs, ns, admin, agent = env
        result = await vfs.execute(
            "1 + 2",
            namespace_id=ns.id,
            principal_id=agent.id,
            provider_name="monty",
            resource_limits=ResourceLimits(timeout_seconds=10.0),
        )
        assert result.success is True
        assert result.output == 3
        assert result.error_type is None


@skip_no_monty
@pytest.mark.asyncio
async def test_python_run_has_no_exit_code_whether_it_completes_or_raises(env):
    """ProviderWithoutExitStatus: Python code has no exit status, whether it completes, raises, or does not parse."""
    vfs, ns, _, agent = env

    completed = await vfs.execute("1 + 2", namespace_id=ns.id, principal_id=agent.id, provider_name="monty")
    raised = await vfs.execute("1 / 0", namespace_id=ns.id, principal_id=agent.id, provider_name="monty")
    unparsed = await vfs.execute("def (", namespace_id=ns.id, principal_id=agent.id, provider_name="monty")

    assert (completed.success, completed.exit_code) == (True, None)
    assert (raised.success, raised.exit_code) == (False, None)
    assert (unparsed.success, unparsed.error_type, unparsed.exit_code) == (False, "provider_error", None)


@skip_no_monty
@pytest.mark.asyncio
async def test_script_catches_refusal_as_value_error(env):
    """PathRefusedErrorClass: a script catches a path refusal as ValueError and runs to completion."""
    vfs, ns, _, agent = env
    code = (
        "from pathlib import Path\n"
        "try:\n"
        "    Path('/.trash/a.md').write_text('x')\n"
        "    r = 'written'\n"
        "except ValueError:\n"
        "    r = 'refused'\n"
        "r"
    )

    result = await vfs.execute(code, namespace_id=ns.id, principal_id=agent.id, provider_name="monty")

    assert (result.success, result.output) == (True, "refused")


@skip_no_monty
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    ["Path('/.trash/a.md').write_text('x')", "write('/.trash/a.md', 'x')"],
    ids=["mounted-file-system", "shell-verb"],
)
async def test_caught_refusal_does_not_hide_the_error_that_ends_the_run(env, refusal):
    """A run's error_type names the error that ended it, not a refusal the script caught earlier."""
    vfs, ns, _, agent = env
    code = (
        f"from pathlib import Path\ntry:\n    {refusal}\nexcept ValueError:\n    pass\nPath('/nope.txt').read_text()"
    )

    result = await vfs.execute(code, namespace_id=ns.id, principal_id=agent.id, provider_name="monty")

    assert (result.success, result.error_type) == (False, "not_found")


# ---------------------------------------------------------------------------
# ExecutionProviderRegistry/RegistryResolvesMonty
# ---------------------------------------------------------------------------


class TestRegistryResolvesMonty:
    """resolve_execution_provider('monty') returns a MontyExecutionProvider."""

    @skip_no_monty
    def test_registry_returns_monty_provider(self):
        from vfs.execution.monty_provider import MontyExecutionProvider
        from vfs.execution.registry import resolve_execution_provider

        provider = resolve_execution_provider("monty")
        assert isinstance(provider, MontyExecutionProvider)

    @skip_no_monty
    def test_capabilities(self):
        from vfs.execution.monty_provider import MontyExecutionProvider

        provider = MontyExecutionProvider()
        caps = provider.capabilities()
        assert isinstance(caps, ExecutionCapabilities)
        assert caps.supports_async is True
        assert caps.language == "python"
        assert caps.tier == "monty"
        # Monty maps max_memory_bytes onto its runtime, so it declares memory enforcement.
        assert caps.enforces_memory_limit is True


# ---------------------------------------------------------------------------
# VfsExecutePermission/ExecuteGrantedAllows
# ---------------------------------------------------------------------------


class TestExecuteGrantedAllowsMonty:
    """With execute permission on cwd=/, vfs.execute returns success via Monty."""

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_execute_granted_allows(self, env):
        vfs, ns, admin, agent = env
        # env already grants execute on '/'
        result = await vfs.execute(
            "42",
            namespace_id=ns.id,
            principal_id=agent.id,
            provider_name="monty",
            resource_limits=ResourceLimits(timeout_seconds=10.0),
            cwd="/",
        )
        assert result.success is True
        assert result.output == 42


# ---------------------------------------------------------------------------
# MontyProviderIntegration/MontyInternalTimeoutProducesProviderError
# ---------------------------------------------------------------------------


class TestMontyInternalTimeoutProducesProviderError:
    """Monty's own max_duration_secs inner limit produces ExecutionResult(error_type='provider_error').

    No host path appears in error_message.
    """

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_inner_timeout(self, env):
        vfs, ns, admin, agent = env
        # Drive the provider directly so the inner limit is set independently of any outer one.
        code = "x = 0\nwhile True:\n    x += 1"
        from vfs.execution.fs_ops import fs_operations_for
        from vfs.execution.fs_port import SessionFsPort
        from vfs.execution.monty_provider import MontyExecutionProvider
        from vfs.session import Session

        provider = MontyExecutionProvider()
        session = Session(vfs, namespace_id=ns.id, principal_id=agent.id)
        await session.cd("/")
        limits = ResourceLimits(timeout_seconds=0.1, max_memory_bytes=None)
        fs_ops = fs_operations_for(session, resource_limits=limits)
        fs_port = SessionFsPort(session)

        result = await provider.execute(code=code, fs_ops=fs_ops, fs_port=fs_port, resource_limits=limits)

        assert result.success is False
        assert result.error_type == "provider_error"
        # No host path in error_message
        msg = result.error_message or ""
        assert "/Users" not in msg
        assert "/home" not in msg
        assert "Traceback" not in msg

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_inner_timeout_no_host_path(self, env):
        """error_message has no host paths for any Monty error."""
        from vfs.execution.fs_ops import fs_operations_for
        from vfs.execution.fs_port import SessionFsPort
        from vfs.execution.monty_provider import MontyExecutionProvider
        from vfs.session import Session

        vfs, ns, admin, agent = env
        provider = MontyExecutionProvider()
        session = Session(vfs, namespace_id=ns.id, principal_id=agent.id)
        await session.cd("/")
        limits = ResourceLimits(timeout_seconds=0.05, max_memory_bytes=None)
        fs_ops = fs_operations_for(session, resource_limits=limits)
        fs_port = SessionFsPort(session)

        result = await provider.execute(
            code="x = 0\nwhile True:\n    x += 1",
            fs_ops=fs_ops,
            fs_port=fs_port,
            resource_limits=limits,
        )

        assert result.success is False
        assert result.error_type == "provider_error"
        msg = result.error_message or ""
        for forbidden in ("/Users", "/home", "/var", "/private", "Traceback"):
            assert forbidden not in msg, f"Forbidden token {forbidden!r} found in: {msg!r}"


# ---------------------------------------------------------------------------
# MontyProviderIntegration/GrepBridgesAsyncSearch
# ---------------------------------------------------------------------------


class TestGrepBridgesAsyncSearch:
    """Monty sandbox code calls grep(...) and gets the search results back.

    Native text search (SQLite FTS5 trigram) may be unavailable; the test then accepts
    a search_unavailable error instead of results.
    """

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_grep_returns_results(self, env):
        """The sandbox's grep reaches VFS search and returns one page dict of matching lines."""
        vfs, ns, admin, agent = env
        await vfs.write(
            "/workspace/hello.py", namespace_id=ns.id, data=b"def hello(): return 'hello world'", principal_id=agent.id
        )
        code = "result = await grep('hello', '/workspace/')\nresult"

        result = await vfs.execute(
            code,
            namespace_id=ns.id,
            principal_id=agent.id,
            provider_name="monty",
            resource_limits=ResourceLimits(timeout_seconds=10.0),
        )

        assert result.success is True, result
        assert set(result.output) == {"items", "next_cursor", "truncated_by"}
        assert [item["path"] for item in result.output["items"]] == ["/workspace/hello.py"]
        assert result.output["next_cursor"] is None

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_host_event_loop_runs_during_grep(self, env, monkeypatch):
        """GrepBridgesAsyncSearch: while the sandbox's grep waits on the search, the host event loop keeps running."""
        from pyleak import no_task_leaks

        vfs, ns, admin, agent = env
        await vfs.write("/workspace/hello.py", namespace_id=ns.id, data=b"hello", principal_id=agent.id)
        async with no_task_leaks(action="raise"), heartbeat() as beat:
            slow_search, ticks_during_search = ticks_during_calls(beat, method=vfs.search)
            monkeypatch.setattr(vfs, "search", slow_search)
            result = await vfs.execute(
                "await grep('hello', '/workspace/')",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="monty",
                resource_limits=ResourceLimits(timeout_seconds=10.0),
            )

        assert result.success is True, result
        assert ticks_during_search
        assert all(during >= 2 for during in ticks_during_search), ticks_during_search


# ---------------------------------------------------------------------------
# MontyProviderIntegration/EventLoopHeartbeatDuringExecution
# ---------------------------------------------------------------------------


class TestEventLoopHeartbeatDuringExecution:
    """A concurrent asyncio.Task keeps ticking while Monty runs compute-heavy code.

    Wrapped in pyleak no_task_leaks to verify no tasks are orphaned.
    """

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_heartbeat_during_execution(self, env):
        from pyleak import no_task_leaks

        vfs, ns, admin, agent = env

        # Compute-heavy sandbox code (no external calls, just arithmetic)
        code = "x = 0\nfor i in range(5_000_000):\n    x += i\nx"

        interval = 0.01
        async with no_task_leaks(action="raise"), heartbeat(interval=interval) as beat:
            started, start_time = beat.ticks, time.monotonic()
            result = await vfs.execute(
                code,
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="monty",
                resource_limits=ResourceLimits(timeout_seconds=30.0),
            )
            ticks_during_run = beat.ticks - started
            elapsed = time.monotonic() - start_time

        assert result.success is True, f"execution failed: {result}"
        # A loop the sandbox starves counts about one tick, from execute's awaits before the run;
        # a free loop counts about one per interval, so require a quarter of that.
        assert ticks_during_run >= max(3, elapsed / interval / 4), (
            f"event loop starved: {ticks_during_run} ticks in {elapsed:.2f}s"
        )


# ---------------------------------------------------------------------------
# VfsErrorPropagation/PermissionDeniedSurvivesMonty
# ---------------------------------------------------------------------------


class TestVfsErrorPropagation:
    """VFS errors from FsOperations callables propagate through Monty to vfs.execute's
    translation table, producing the correct ExecutionResult error_type.

    The sandbox calls cat() on a path where the principal has no read permission.
    The PermissionDeniedError raised inside the FsOperations callable must survive
    Monty's exception downcast and be translated to error_type='permission_denied'.
    """

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_permission_denied_propagates(self, env):
        vfs, ns, admin, agent = env

        # Write a file in /secret/ using agent (who has write permission on /)
        await vfs.write("/secret/file.txt", namespace_id=ns.id, data=b"top secret", principal_id=agent.id)

        # Create a restricted principal with execute+read on /workspace/ only.
        # This principal can cd into /workspace/ but NOT read from /secret/.
        restricted = await vfs.create_principal("restricted")
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=restricted.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"execute", "read"},
        )

        # Sandbox code tries to cat a file outside the permitted prefix
        code = "await cat('/secret/file.txt')"

        result = await vfs.execute(
            code,
            namespace_id=ns.id,
            principal_id=restricted.id,
            provider_name="monty",
            resource_limits=ResourceLimits(timeout_seconds=10.0),
            cwd="/workspace/",
        )

        assert result.success is False
        assert result.error_type == "permission_denied"
        msg = result.error_message or ""
        # Must not expose host paths or raw traceback
        assert "/Users" not in msg
        assert "Traceback" not in msg

    @skip_no_monty
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("read", "message"),
        [
            ("await cat('/secret/file.txt')", "Permission denied"),
            ("Path('/secret/file.txt').read_text()", "Permission denied"),
            ("await cat('/workspace/missing.txt')", "No such file or directory"),
        ],
        ids=["verb-denied", "native-denied", "verb-missing"],
    )
    async def test_caught_vfs_error_names_no_principal_or_namespace(self, env, read, message):
        """A script that catches a VFS error sees a fixed message, not the principal or namespace id."""
        vfs, ns, admin, agent = env
        await vfs.write("/secret/file.txt", namespace_id=ns.id, data=b"top secret", principal_id=agent.id)
        restricted = await vfs.create_principal("restricted")
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=restricted.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"execute", "read"},
        )
        code = f"from pathlib import Path\ntry:\n    r = {read}\nexcept Exception as e:\n    r = str(e)\nr"

        result = await vfs.execute(
            code, namespace_id=ns.id, principal_id=restricted.id, provider_name="monty", cwd="/workspace/"
        )

        assert (result.success, result.output) == (True, message)


# ---------------------------------------------------------------------------
# write() from sandbox returns marshalable dict
# ---------------------------------------------------------------------------


class TestWriteFromSandbox:
    """Sandbox write() must return a plain dict (not a pydantic VersionMeta).

    Monty raises TypeError when the external function
    returns a pydantic model, even when the sandbox discards the value — and
    the write side-effect has already committed.
    """

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_write_returns_dict_and_content_round_trips(self, env):
        """Sandbox write() returns a serialisable dict; cat() reads the content back."""
        vfs, ns, admin, agent = env

        # Write a seed file so the namespace is initialised
        await vfs.write("/ws/seed.txt", namespace_id=ns.id, data=b"seed", principal_id=agent.id)

        code = """
result = await write('/ws/new_file.txt', b'hello from sandbox')
result
"""
        result = await vfs.execute(
            code,
            namespace_id=ns.id,
            principal_id=agent.id,
            provider_name="monty",
            resource_limits=ResourceLimits(timeout_seconds=10.0),
        )

        assert result.success is True, f"write from sandbox failed: {result}"
        assert isinstance(result.output, dict), f"write() return value should be a dict, got {type(result.output)}"
        assert "version_number" in result.output
        assert "size" in result.output

        # Verify the file was actually written
        raw = await vfs.read("/ws/new_file.txt", namespace_id=ns.id, principal_id=agent.id)
        assert raw == b"hello from sandbox"

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_write_names_its_bytes_data(self, env):
        """ShellOperationsLayer: sandboxed code may name the bytes of ``write`` as ``data``."""
        vfs, ns, _admin, agent = env

        result = await vfs.execute(
            "await write('/ws/named.txt', data=b'named')",
            namespace_id=ns.id,
            principal_id=agent.id,
            provider_name="monty",
            resource_limits=ResourceLimits(timeout_seconds=10.0),
        )

        assert result.success is True, f"write with data= failed: {result}"
        assert await vfs.read("/ws/named.txt", namespace_id=ns.id, principal_id=agent.id) == b"named"

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_write_then_cat_roundtrips(self, env):
        """Sandbox write() followed by cat() returns the written content."""
        vfs, ns, admin, agent = env

        code = """
await write('/ws2/f.txt', b'line one\\nline two\\n')
cat_result = await cat('/ws2/f.txt')
cat_result
"""
        result = await vfs.execute(
            code,
            namespace_id=ns.id,
            principal_id=agent.id,
            provider_name="monty",
            resource_limits=ResourceLimits(timeout_seconds=10.0),
        )

        assert result.success is True, f"write+cat failed: {result}"
        assert result.output["error"] is None
        assert result.output["lines"] == ["line one", "line two", ""]


# ---------------------------------------------------------------------------
# sentinel must not mask unrelated errors
# ---------------------------------------------------------------------------


class TestSentinelDoesNotMaskUnrelatedErrors:
    """If the sandbox catches a VFS error and then fails for an unrelated reason,
    the reported error_type must reflect the unrelated failure, NOT the caught VFS error.

    A caught permission_denied followed by a NameError must report
    internal_error, not permission_denied.
    """

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_caught_vfs_error_then_name_error(self, env):
        """Sandbox catches PermissionDeniedError, then hits NameError.

        Expected: error_type='internal_error' (not 'permission_denied').
        """
        vfs, ns, admin, agent = env

        # Create a restricted principal with execute+read on /workspace/ only.
        restricted = await vfs.create_principal("restricted-sentinel")
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=restricted.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"execute", "read"},
        )

        # Sandbox: catch the permission error, then reference an undefined name.
        code = """
try:
    await cat('/secret/file.txt')
except Exception:
    pass  # VFS error caught — must not poison the sentinel
undefined_name  # NameError: this is the actual terminating error
"""
        result = await vfs.execute(
            code,
            namespace_id=ns.id,
            principal_id=restricted.id,
            provider_name="monty",
            resource_limits=ResourceLimits(timeout_seconds=10.0),
            cwd="/workspace/",
        )

        assert result.success is False
        # The terminating error is NameError → internal_error, NOT permission_denied
        assert result.error_type != "permission_denied", "Caught VFS error was reported as the terminating failure"
        assert result.error_type in ("internal_error", "provider_error"), (
            f"Expected internal_error or provider_error, got {result.error_type!r}"
        )

    @skip_no_monty
    @pytest.mark.asyncio
    async def test_uncaught_vfs_error_propagates(self, env):
        """If the sandbox does NOT catch the VFS error, it must propagate correctly."""
        vfs, ns, admin, agent = env

        restricted = await vfs.create_principal("restricted-sentinel2")
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=restricted.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"execute", "read"},
        )

        # Sandbox raises PermissionDeniedError (NOT caught) — sentinel should fire
        code = "await cat('/secret/file.txt')"

        result = await vfs.execute(
            code,
            namespace_id=ns.id,
            principal_id=restricted.id,
            provider_name="monty",
            resource_limits=ResourceLimits(timeout_seconds=10.0),
            cwd="/workspace/",
        )

        assert result.success is False
        assert result.error_type == "permission_denied"


# ---------------------------------------------------------------------------
# _safe_error_message strips internal module paths
# ---------------------------------------------------------------------------


@skip_no_monty
class TestSafeErrorMessageStripsModulePaths:
    """_safe_error_message must strip dotted internal module paths like vfs.models.VersionMeta."""

    def test_strips_vfs_module_path(self):
        """vfs.models.VersionMeta in error message is replaced by bare class name."""
        from unittest.mock import MagicMock

        from vfs.execution.monty_provider import _safe_error_message

        # Construct a mock MontyError whose str() contains a dotted module path
        exc = MagicMock()
        exc.__str__ = lambda self: "TypeError: Cannot convert vfs.models.VersionMeta to Monty value"

        msg = _safe_error_message(exc, inner=None)
        assert "vfs.models." not in msg, f"Module path leaked: {msg!r}"
        # The bare class name should remain (informative without leaking structure)
        assert "VersionMeta" in msg

    def test_strips_vfs_errors_module_path(self):
        """vfs.errors.PermissionDeniedError is replaced by bare class name."""
        from unittest.mock import MagicMock

        from vfs.execution.monty_provider import _safe_error_message

        exc = MagicMock()
        exc.__str__ = lambda self: "vfs.errors.PermissionDeniedError: Access denied"

        msg = _safe_error_message(exc, inner=None)
        assert "vfs.errors." not in msg
        assert "PermissionDeniedError" in msg

    def test_host_paths_stripped(self):
        """Host filesystem paths are stripped from the message."""
        from unittest.mock import MagicMock

        from vfs.execution.monty_provider import _safe_error_message

        exc = MagicMock()
        exc.__str__ = lambda self: "Error in /Users/runner/vfs/src/vfs/execution/monty_provider.py"

        msg = _safe_error_message(exc, inner=None)
        assert "/Users" not in msg

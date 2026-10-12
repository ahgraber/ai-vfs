"""Unit tests for vfs.execute, Session.execute, and Session.search find_predicates.

Covers:
  VfsExecutePermission/ExecuteRequiresPermission
  VfsExecutePermission/ExecuteCwdDenied
  ExecuteGrantedAllows (fake provider, no Monty dependency)
  ExecutionProviderRegistry/UnknownProviderRejected
  VfsExecuteErrorTranslation/* (parametrized table)
  AccessControl/ExecutePermissionEnforced
  AccessControl/ExecutePermissionStorable
  SessionProxy/SessionExecuteProxiesToVfs
  SessionSearch/FindPredicatesPassthrough
  VfsExecuteErrorTranslation/TimeoutReturnsStructuredResult (pyleak-guarded)

Architecture note
-----------------
All tests drive through a real SQLite-backed VFS.  Provider dispatch is tested
via a minimal in-test ``FakeProvider`` that conforms to the ``ExecutionProvider``
protocol without any external dependencies.  The Monty-adapter scenario
(ExecuteGrantedAllows with the real MontyExecutionProvider) lives in test_monty_provider.py.
"""

from __future__ import annotations

import asyncio
import importlib.util
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from tests.store_probes import record_audit_events, record_store_calls
from tests.vfs_world import self_admin

from vfs.errors import (
    ConflictError,
    DestinationExistsError,
    IndexUnavailableError,
    NotFoundError,
    OperationBudgetExceededError,
    PermissionDeniedError,
    ReadBudgetExceededError,
    ReindexRequiredError,
    ResourceLimitExceededError,
    RetryableTransactionError,
    SearchTypeUnsupportedError,
    UnsupportedOperationError,
    VersionCollisionError,
    VFSError,
)
from vfs.protocols.execution import ExecutionCapabilities, ExecutionResult, ResourceLimits
from vfs.session import Session

# ---------------------------------------------------------------------------
# Fake provider (no Monty required)
# ---------------------------------------------------------------------------


class FakeProvider:
    """Minimal ExecutionProvider for testing dispatch without pydantic-monty.

    Behaviour is controlled by constructor arguments:
    - ``result``: the ExecutionResult to return on success.
    - ``raise_exc``: if not None, raised from execute() after dispatch.
    - ``sleep_seconds``: if > 0, execute sleeps this long (for timeout tests).
    """

    def __init__(
        self,
        result: ExecutionResult | None = None,
        raise_exc: BaseException | None = None,
        sleep_seconds: float = 0.0,
    ) -> None:
        self._result = result or ExecutionResult(success=True, output="ok")
        self._raise_exc = raise_exc
        self._sleep_seconds = sleep_seconds
        self.execute_calls: list[tuple[str, Any, Any, ResourceLimits]] = []

    async def execute(self, code: str, fs_ops: Any, fs_port: Any, resource_limits: ResourceLimits) -> ExecutionResult:
        self.execute_calls.append((code, fs_ops, fs_port, resource_limits))
        if self._sleep_seconds > 0:
            await asyncio.sleep(self._sleep_seconds)
        if self._raise_exc is not None:
            raise self._raise_exc
        return self._result

    def capabilities(self) -> ExecutionCapabilities:
        return ExecutionCapabilities(supports_async=True, language="python", tier="fake")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def env(vfs_no_audit):
    """Bootstrap namespace + admin + agent principals.

    Returns (vfs, ns, admin_principal, agent_principal).
    The admin has full rights; the agent has read/write/delete (no execute) on '/'.
    """
    ns = await vfs_no_audit.create_namespace("exec-ns", created_by="admin")
    admin = await vfs_no_audit.create_principal("admin")
    await vfs_no_audit.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
    agent = await vfs_no_audit.create_principal("agent")
    await vfs_no_audit.grant(
        granter_id=admin.id,
        target_principal_id=agent.id,
        namespace_id=ns.id,
        path_prefix="/",
        operations={"read", "write", "delete"},
    )
    return vfs_no_audit, ns, admin, agent


# ---------------------------------------------------------------------------
# VfsExecutePermission / AccessControl — ExecuteRequiresPermission
# ---------------------------------------------------------------------------


class TestExecuteRequiresPermission:
    """VfsExecutePermission/ExecuteRequiresPermission + AccessControl/ExecutePermissionEnforced.

    A principal without execute permission raises PermissionDeniedError.
    No session, FsOperations, or provider should be constructed.
    """

    @pytest.mark.asyncio
    async def test_no_execute_perm_raises(self, env):
        vfs, ns, admin, agent = env
        provider = FakeProvider()

        from vfs.execution import registry

        with (
            patch.object(registry, "resolve_execution_provider", return_value=provider),
            pytest.raises(PermissionDeniedError),
        ):
            await vfs.execute(
                "pass",
                ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

        # Provider must not have been called
        assert provider.execute_calls == []

    @pytest.mark.asyncio
    async def test_provider_not_constructed_on_denied(self, env):
        """Permission denial must prevent provider construction entirely.

        Uses a factory that records instantiation so we can assert the
        provider was never constructed (not just never *called*).
        """
        vfs, ns, admin, agent = env

        construction_calls: list = []

        class RecordingProvider(FakeProvider):
            def __init__(self):
                construction_calls.append(True)
                super().__init__()

        from vfs.execution import registry

        def _factory(name, config):  # noqa: ARG001
            return RecordingProvider()

        with (
            patch.object(registry, "resolve_execution_provider", side_effect=_factory),
            pytest.raises(PermissionDeniedError),
        ):
            await vfs.execute(
                "pass",
                ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

        assert construction_calls == [], "Provider must NOT be constructed when permission is denied"

    @pytest.mark.asyncio
    async def test_session_not_constructed_on_denied(self, env):
        """Instrument Session.__init__ to verify it is never called on permission denial."""
        vfs, ns, admin, agent = env
        provider = FakeProvider()

        session_inits: list = []
        original_init = Session.__init__

        def _tracking_init(self, *args, **kwargs):
            session_inits.append(True)
            original_init(self, *args, **kwargs)

        from vfs.execution import registry

        with (
            patch.object(registry, "resolve_execution_provider", return_value=provider),
            patch.object(Session, "__init__", _tracking_init),
            pytest.raises(PermissionDeniedError),
        ):
            await vfs.execute(
                "pass",
                ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

        assert session_inits == [], "Session should not be constructed before permission check passes"


class TestExecuteCwdDenied:
    """VfsExecutePermission/ExecuteCwdDenied.

    execute permission granted on /workspace/ only; cwd=/ is denied.
    """

    @pytest.mark.asyncio
    async def test_execute_on_ungranted_cwd_raises(self, env):
        vfs, ns, admin, agent = env
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"execute"},
        )

        provider = FakeProvider()

        from vfs.execution import registry

        with (
            patch.object(registry, "resolve_execution_provider", return_value=provider),
            pytest.raises(PermissionDeniedError),
        ):
            await vfs.execute(
                "pass",
                ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
                cwd="/",
            )

        assert provider.execute_calls == []

    @pytest.mark.asyncio
    async def test_execute_on_granted_cwd_succeeds(self, env):
        """Positive control: with execute on /workspace/ and cwd=/workspace/ the call proceeds."""
        vfs, ns, admin, agent = env
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"execute", "read"},
        )

        provider = FakeProvider(result=ExecutionResult(success=True, output="done"))

        from vfs.execution import registry

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "pass",
                ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
                cwd="/workspace/",
            )

        assert result.success is True
        assert len(provider.execute_calls) == 1


# ---------------------------------------------------------------------------
# ExecuteGrantedAllows (fake provider)
# ---------------------------------------------------------------------------


class TestExecuteGrantedAllowsFakeProvider:
    """Execute with a FakeProvider succeeds end-to-end.

    The Monty-named scenario (ExecuteGrantedAllows with MontyExecutionProvider)
    is in test_monty_provider.py.
    """

    @pytest.mark.asyncio
    async def test_execute_returns_provider_result(self, env):
        vfs, ns, admin, agent = env
        # Re-grant with execute included; set_permission replaces the existing row.
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )

        expected = ExecutionResult(success=True, output=42)
        provider = FakeProvider(result=expected)

        from vfs.execution import registry

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "1 + 1",
                ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

        assert result.success is True
        assert result.output == 42
        assert result.error_type is None


class TestExecuteAudited:
    """An execute invocation is audited once, distinct from inner file-op events.

    Covers AuditLogStateChanges/ExecuteAudited and
    ExecuteFailureAudited (invocation-level audit of the sandbox run).
    """

    @pytest.mark.asyncio
    async def test_execute_success_is_audited(self, env, monkeypatch):
        vfs, ns, admin, agent = env
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )
        vfs._config.audit_log_enabled = True

        events = record_audit_events(vfs, monkeypatch)
        provider = FakeProvider(result=ExecutionResult(success=True, output="done"))
        from vfs.execution import registry

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            await vfs.execute(
                "noop", ns.id, principal_id=agent.id, provider_name="fake", cwd="/", resource_limits=ResourceLimits()
            )

        execute_events = [e for e in events if e.operation == "execute"]
        assert len(execute_events) == 1
        assert execute_events[0].path == "/"
        assert execute_events[0].detail["provider"] == "fake"
        assert execute_events[0].detail["outcome"] == "success"

    @pytest.mark.asyncio
    async def test_execute_failure_is_audited_with_error_type(self, env, monkeypatch):
        vfs, ns, admin, agent = env
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )
        vfs._config.audit_log_enabled = True

        events = record_audit_events(vfs, monkeypatch)
        # Provider raises a NotFoundError post-dispatch → translated to not_found.
        provider = FakeProvider(raise_exc=NotFoundError("missing"))
        from vfs.execution import registry

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "noop", ns.id, principal_id=agent.id, provider_name="fake", cwd="/", resource_limits=ResourceLimits()
            )

        assert result.success is False and result.error_type == "not_found"
        execute_events = [e for e in events if e.operation == "execute"]
        assert len(execute_events) == 1
        assert execute_events[0].detail["outcome"] == "failure"
        assert execute_events[0].detail["error_type"] == "not_found"


class TestUnknownProviderRejected:
    """ExecutionProviderRegistry/UnknownProviderRejected.

    ValueError raised BEFORE session construction (but AFTER the permission check).
    A principal with execute permission on the cwd gets ValueError for an unknown
    provider.  A principal WITHOUT execute permission gets PermissionDeniedError
    (the permission check precedes provider resolution).
    """

    @pytest.mark.asyncio
    async def test_unknown_provider_raises_value_error(self, env):
        vfs, ns, admin, agent = env
        # Grant execute so the permission check passes; then the unknown provider
        # name triggers ValueError (permission check runs first).
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"execute"},
        )

        with pytest.raises(ValueError, match="nonexistent"):
            await vfs.execute(
                "pass",
                ns.id,
                principal_id=agent.id,
                provider_name="nonexistent",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

    @pytest.mark.asyncio
    async def test_unknown_provider_raised_before_session(self, env):
        """ValueError from unknown provider fires before Session is constructed."""
        vfs, ns, admin, agent = env
        # Grant execute so the permission check passes; then the unknown provider
        # name triggers ValueError before any Session is constructed.
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"execute"},
        )

        session_inits: list = []
        original_init = Session.__init__

        def _tracking_init(self, *args, **kwargs):
            session_inits.append(True)
            original_init(self, *args, **kwargs)

        with patch.object(Session, "__init__", _tracking_init), pytest.raises(ValueError):
            await vfs.execute(
                "pass",
                ns.id,
                principal_id=agent.id,
                provider_name="nonexistent",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

        assert session_inits == [], "Session must not be constructed before provider resolution"

    @pytest.mark.asyncio
    async def test_no_execute_perm_raises_permission_denied_before_value_error(self, env):
        """PermissionDeniedError fires before ValueError for unknown provider.

        The permission check precedes provider construction.
        An unprivileged caller gets PermissionDeniedError, not ValueError,
        even if the provider name is invalid.
        """
        vfs, ns, admin, agent = env
        with pytest.raises(PermissionDeniedError):
            await vfs.execute(
                "pass",
                ns.id,
                principal_id=agent.id,
                provider_name="nonexistent",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )


# ---------------------------------------------------------------------------
# VfsExecuteErrorTranslation — parametrized table
# ---------------------------------------------------------------------------

_TRANSLATION_TABLE = [
    # (exception_to_raise, expected_error_type)
    # Exception messages use distinctive marker strings that do not appear in
    # the curated error_message values to avoid false-positive overlap checks.
    (PermissionDeniedError("MARKER_perm /home/user/secret"), "permission_denied"),
    (NotFoundError("MARKER_notfound"), "not_found"),
    (ConflictError("MARKER_cas"), "conflict"),
    (RetryableTransactionError("MARKER_retryable"), "conflict"),
    (VersionCollisionError("MARKER_collision"), "conflict"),
    (OperationBudgetExceededError("MARKER_opbudget"), "budget_exceeded"),
    (ResourceLimitExceededError("MARKER_reslimit"), "budget_exceeded"),
    (ReadBudgetExceededError("MARKER_readbgt"), "search_unavailable"),
    (ReindexRequiredError("MARKER_reindex"), "search_unavailable"),
    (IndexUnavailableError("MARKER_idxdown"), "search_unavailable"),
    (DestinationExistsError("MARKER_destination"), "destination_exists"),
    (UnsupportedOperationError("MARKER_unsupported"), "unsupported"),
    (SearchTypeUnsupportedError("MARKER_searchtype"), "unsupported"),
    (RuntimeError("MARKER_unexpected"), "internal_error"),
]


def _vfs_error_classes(base: type[VFSError] = VFSError) -> set[type[VFSError]]:
    return {sub for direct in base.__subclasses__() for sub in {direct, *_vfs_error_classes(direct)}}


def test_every_vfs_error_class_has_a_translation_row():
    """VfsExecuteErrorTranslation: a VFS error class without a row would report ``internal_error``."""
    rows = {type(exc) for exc, _expected in _TRANSLATION_TABLE}
    assert _vfs_error_classes() <= rows


class TestErrorTranslationTable:
    """VfsExecuteErrorTranslation: each VFS error raised by the provider maps to its documented
    ``error_type``, and ``error_message`` carries no host path or traceback.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("exc,expected_type", _TRANSLATION_TABLE)
    async def test_error_translation(self, exc, expected_type, env):
        vfs, ns, admin, agent = env
        # Re-grant with execute; read is required for session.cd(cwd).
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )

        provider = FakeProvider(raise_exc=exc)

        from vfs.execution import registry

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "pass",
                ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

        assert result.success is False
        assert result.error_type == expected_type, (
            f"For {type(exc).__name__}: expected error_type={expected_type!r}, got {result.error_type!r}"
        )
        # No host paths or tracebacks in error_message
        msg = result.error_message or ""
        assert "/Users" not in msg, f"Host path leaked in error_message: {msg!r}"
        assert "Traceback" not in msg, f"Traceback leaked in error_message: {msg!r}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("exc,expected_type", _TRANSLATION_TABLE)
    async def test_error_message_no_exception_details(self, exc, expected_type, env):
        """Error messages must not expose exception args (which may carry host paths)."""
        vfs, ns, admin, agent = env
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )

        provider = FakeProvider(raise_exc=exc)

        from vfs.execution import registry

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "pass",
                ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

        # The error_message must be a short curated string, not a repr of the exception
        msg = result.error_message or ""
        # None of the exception arguments (e.g. "denied /secret/path") leak through
        assert str(exc) not in msg, f"Raw exception message leaked into error_message: {msg!r}"

    @pytest.mark.asyncio
    async def test_destination_exists_translated(self, env):
        """Validates: occupied destinations retain a distinct structured execution error."""
        from vfs import errors
        from vfs.execution import registry

        vfs, ns, admin, agent = env
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )
        provider = FakeProvider(raise_exc=errors.DestinationExistsError("MARKER_destination /private/path"))

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "pass",
                ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

        assert result.success is False
        assert result.error_type == "destination_exists"
        assert "MARKER_destination" not in (result.error_message or "")

    @pytest.mark.asyncio
    async def test_failed_transaction_is_not_reported_as_a_version_conflict(self, env):
        """VfsExecuteErrorTranslation: a failed store transaction is a conflict whose message says to retry, not to re-read."""
        from vfs.execution import registry

        vfs, ns, admin, agent = env
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )
        provider = FakeProvider(raise_exc=RetryableTransactionError("MARKER_retryable"))

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "pass",
                ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

        assert (result.error_type, result.error_message) == ("conflict", "Transaction failed; retry")


@pytest.mark.asyncio
@pytest.mark.skipif(importlib.util.find_spec("pydantic_monty") is None, reason="pydantic-monty not installed")
async def test_sandbox_sees_a_failed_transaction_as_one_to_retry(vfs_instance, monkeypatch):
    """A sandbox script that catches a failed store transaction sees a message that says to retry, not to re-read."""
    ns, admin = await self_admin(
        vfs_instance, {"read", "write", "execute"}, admin_name="admin", namespace_name="retry-view"
    )
    await vfs_instance.write(ns.id, "/a.txt", b"a", principal_id=admin.id)

    async def failed_transaction(self, *args, **kwargs):
        raise RetryableTransactionError(f"serialization failure in namespace {ns.id}")

    monkeypatch.setattr(Session, "read", failed_transaction)
    code = (
        "from pathlib import Path\ntry:\n    r = Path('/a.txt').read_text()\nexcept Exception as e:\n    r = str(e)\nr"
    )

    result = await vfs_instance.execute(code, ns.id, principal_id=admin.id, provider_name="monty")

    assert (result.success, result.output) == (True, "Transaction failed; retry"), result


class TestTimeoutReturnsStructuredResult:
    """VfsExecuteErrorTranslation/TimeoutReturnsStructuredResult.

    A provider that sleeps past the timeout produces ExecutionResult(error_type="timeout").
    Guarded with pyleak to verify the sleeping task is cancelled (no task leak).
    """

    @pytest.mark.asyncio
    async def test_timeout_returns_structured_result(self, env):
        from pyleak import no_task_leaks

        vfs, ns, admin, agent = env
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )

        sleeping_provider = FakeProvider(sleep_seconds=10.0)

        from vfs.execution import registry

        with patch.object(registry, "resolve_execution_provider", return_value=sleeping_provider):
            async with no_task_leaks(action="raise"):
                result = await vfs.execute(
                    "pass",
                    ns.id,
                    principal_id=agent.id,
                    provider_name="fake",
                    timeout=0.05,
                    resource_limits=ResourceLimits(timeout_seconds=0.05),
                )

        assert result.success is False
        assert result.error_type == "timeout"
        assert result.error_message is not None


class TestExecutePermissionStorable:
    """AccessControl/ExecutePermissionStorable.

    Admin grants {execute} on /workspace/; the grant persists and is queryable.
    """

    @pytest.mark.asyncio
    async def test_execute_permission_storable(self, env):
        vfs, ns, admin, agent = env
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"execute"},
        )

        has_perm = await vfs._meta.check_permission(agent.id, ns.id, "/workspace/", operation="execute")
        assert has_perm is True

    @pytest.mark.asyncio
    async def test_execute_permission_not_granted_by_default(self, env):
        """Agent without explicit execute grant is denied."""
        vfs, ns, admin, agent = env
        has_perm = await vfs._meta.check_permission(agent.id, ns.id, "/", operation="execute")
        assert has_perm is False


class TestSessionExecuteProxiesToVfs:
    """SessionProxy/SessionExecuteProxiesToVfs.

    session.execute delegates to vfs.execute with the session's namespace_id,
    principal_id, and current cwd.
    """

    @pytest.mark.asyncio
    async def test_session_execute_passes_namespace_principal_cwd(self, env):
        vfs, ns, admin, agent = env
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"execute", "read"},
        )

        session = Session(vfs, ns.id, agent.id)
        await session.cd("/workspace/")

        execute_calls: list[dict] = []
        original_execute = vfs.execute

        async def _tracking_execute(code, namespace_id, principal_id, provider_name, **kwargs):
            execute_calls.append(
                {
                    "code": code,
                    "namespace_id": namespace_id,
                    "principal_id": principal_id,
                    "provider_name": provider_name,
                    "cwd": kwargs.get("cwd"),
                }
            )
            return ExecutionResult(success=True, output="tracked")

        vfs.execute = _tracking_execute
        try:
            await session.execute("pass", provider_name="fake", resource_limits=ResourceLimits())
        finally:
            vfs.execute = original_execute

        assert len(execute_calls) == 1
        call = execute_calls[0]
        assert call["namespace_id"] == ns.id
        assert call["principal_id"] == agent.id
        assert call["cwd"] == "/workspace/"

    @pytest.mark.asyncio
    async def test_session_execute_passes_current_cwd(self, env):
        """cwd passed to vfs.execute is the session's CURRENT cwd at call time."""
        vfs, ns, admin, agent = env
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"execute", "read"},
        )
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/data/",
            operations={"execute", "read"},
        )

        session = Session(vfs, ns.id, agent.id)
        await session.cd("/data/")

        cwd_at_dispatch: list[str] = []
        original_execute = vfs.execute

        async def _capture_cwd(code, namespace_id, principal_id, provider_name, **kwargs):
            cwd_at_dispatch.append(kwargs.get("cwd", "/"))
            return ExecutionResult(success=True, output=None)

        vfs.execute = _capture_cwd
        try:
            await session.execute("pass", provider_name="fake")
        finally:
            vfs.execute = original_execute

        assert cwd_at_dispatch == ["/data/"]


class TestFindPredicatesPassthrough:
    """SessionSearch/FindPredicatesPassthrough.

    session.search forwards find_predicates to vfs.search unchanged.
    """

    @pytest.mark.asyncio
    async def test_find_predicates_forwarded(self, env):
        from vfs.models import SearchType
        from vfs.protocols.search import FindPredicates

        vfs, ns, admin, agent = env
        session = Session(vfs, ns.id, agent.id)

        captured: list[dict] = []
        original_search = vfs.search

        async def _capture_search(namespace_id, query, scope, search_type, **kwargs):
            captured.append(kwargs)
            return []

        vfs.search = _capture_search
        try:
            pred = FindPredicates(name="*.py")
            await session.search("*", scope="/", search_type=SearchType.FIND, find_predicates=pred)
        finally:
            vfs.search = original_search

        assert len(captured) == 1
        assert captured[0].get("find_predicates") is pred

    @pytest.mark.asyncio
    async def test_find_predicates_none_forwarded(self, env):
        """find_predicates=None is forwarded as None (not omitted)."""
        from vfs.models import SearchType

        vfs, ns, admin, agent = env
        session = Session(vfs, ns.id, agent.id)

        captured: list[dict] = []
        original_search = vfs.search

        async def _capture_search(namespace_id, query, scope, search_type, **kwargs):
            captured.append(kwargs)
            return []

        vfs.search = _capture_search
        try:
            await session.search("*", scope="/", search_type=SearchType.GLOB, find_predicates=None)
        finally:
            vfs.search = original_search

        assert len(captured) == 1
        assert captured[0].get("find_predicates") is None


_HAS_BOTH_PROVIDERS = all(importlib.util.find_spec(m) is not None for m in ("pydantic_monty", "just_bash"))


@pytest.mark.asyncio
@pytest.mark.skipif(not _HAS_BOTH_PROVIDERS, reason="needs both the monty and just-bash extras")
async def test_provider_named_per_call(vfs_instance, monkeypatch):
    """ProviderNamedPerCall: with default settings, each call runs on the provider it names."""
    ns, admin = await self_admin(vfs_instance, {"read", "execute"}, admin_name="admin", namespace_name="per-call")
    events = record_audit_events(vfs_instance, monkeypatch)

    python = await vfs_instance.execute("1 + 1", ns.id, principal_id=admin.id, provider_name="monty")
    bash = await vfs_instance.execute("echo bash", ns.id, principal_id=admin.id, provider_name="just-bash")

    assert python.success and python.output == 2
    assert bash.success and "bash" in str(bash.output)
    assert [e.detail["provider"] for e in events if e.operation == "execute"] == ["monty", "just-bash"]


@pytest.mark.asyncio
async def test_execute_arguments_keyword_only(env):
    """ExecuteArgumentsKeywordOnly: principal and provider cannot be passed by position."""
    vfs, ns, _admin, agent = env
    from vfs.execution import registry

    with patch.object(registry, "resolve_execution_provider") as resolve, pytest.raises(TypeError):
        await vfs.execute("pass", ns.id, agent.id, "monty")

    resolve.assert_not_called()


@pytest.mark.asyncio
async def test_non_canonical_cwd_refused_before_storage(env, monkeypatch):
    """VfsExecutePermission: a non-canonical ``cwd`` raises ``ValueError`` before any store call or provider lookup."""
    vfs, ns, _admin, agent = env
    calls = record_store_calls(vfs, monkeypatch)
    from vfs.execution import registry

    with (
        patch.object(registry, "resolve_execution_provider") as resolve,
        pytest.raises(ValueError, match="canonical"),
    ):
        await vfs.execute("pass", ns.id, principal_id=agent.id, provider_name="monty", cwd="/x/../y/")

    resolve.assert_not_called()
    assert calls == []


@pytest.mark.asyncio
async def test_cwd_read_denial_raises_before_the_provider_runs(env, monkeypatch):
    """VfsExecutePermission: execute without read on cwd raises, the provider never runs, and nothing is audited."""
    vfs, ns, admin, agent = env
    await vfs.grant(
        granter_id=admin.id,
        target_principal_id=agent.id,
        namespace_id=ns.id,
        path_prefix="/x/",
        operations={"execute"},
    )
    monkeypatch.setattr(vfs._config, "audit_log_enabled", True)
    events = record_audit_events(vfs, monkeypatch)
    provider = FakeProvider()
    from vfs.execution import registry

    with (
        patch.object(registry, "resolve_execution_provider", return_value=provider),
        pytest.raises(PermissionDeniedError),
    ):
        await vfs.execute("pass", ns.id, principal_id=agent.id, provider_name="fake", cwd="/x/")

    assert provider.execute_calls == []
    assert [e for e in events if e.operation == "execute"] == []

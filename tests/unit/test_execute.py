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

import importlib.util
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from tests.execution_fakes import FakeProvider
from tests.store_probes import record_audit_events, record_store_calls
from tests.vfs_world import admin_and_agent, self_admin

from vfs.errors import (
    ConflictError,
    DestinationExistsError,
    IndexUnavailableError,
    NotFoundError,
    OperationBudgetExceededError,
    PathRefusedError,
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
# Fake providers (no Monty required)
# ---------------------------------------------------------------------------


class WritingProvider(FakeProvider):
    """A FakeProvider whose run records the call and then writes ``/ran.txt``, so a run that happens is visible."""

    async def execute(
        self, *, code: str, fs_ops: Any, fs_port: Any, resource_limits: ResourceLimits
    ) -> ExecutionResult:
        result = await super().execute(code=code, fs_ops=fs_ops, fs_port=fs_port, resource_limits=resource_limits)
        await fs_ops.write("/ran.txt", b"ran")
        return result


async def assert_nothing_ran(vfs: Any, *, namespace_id: str, provider: WritingProvider, principal_id: str) -> None:
    """Assert that ``provider`` never ran: it recorded no call and ``/ran.txt`` does not exist."""
    assert provider.execute_calls == []
    with pytest.raises(NotFoundError):
        await vfs.stat("/ran.txt", namespace_id=namespace_id, principal_id=principal_id)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def env(vfs_no_audit):
    """Bootstrap namespace + admin + agent principals.

    Returns (vfs, ns, admin_principal, agent_principal).
    The admin has full rights; the agent has read/write/delete (no execute) on '/'.
    """
    ns, admin, agent = await admin_and_agent(
        vfs_no_audit, operations={"read", "write", "delete"}, namespace_name="exec-ns"
    )
    return vfs_no_audit, ns, admin, agent


# ---------------------------------------------------------------------------
# VfsExecutePermission / AccessControl — ExecuteRequiresPermission
# ---------------------------------------------------------------------------


class TestExecuteRequiresPermission:
    """VfsExecutePermission/ExecuteRequiresPermission + AccessControl/ExecutePermissionEnforced.

    A principal without execute permission raises PermissionDeniedError before the provider is
    resolved and before any code runs or any file is touched.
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
                "pass", namespace_id=ns.id, principal_id=agent.id, provider_name="monty", cwd="/workspace/"
            )

        # Provider must not have been called
        assert provider.execute_calls == []

    @pytest.mark.asyncio
    async def test_provider_not_resolved_on_denied(self, env):
        """A denied run never resolves the provider, so an unknown or unavailable one is never loaded."""
        vfs, ns, admin, agent = env

        resolution_calls: list = []

        class RecordingProvider(FakeProvider):
            def __init__(self):
                resolution_calls.append(True)
                super().__init__()

        from vfs.execution import registry

        def _factory(name):  # noqa: ARG001
            return RecordingProvider()

        with (
            patch.object(registry, "resolve_execution_provider", side_effect=_factory),
            pytest.raises(PermissionDeniedError),
        ):
            await vfs.execute(
                "pass",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

        assert resolution_calls == [], "Provider must NOT be resolved when permission is denied"

    @pytest.mark.asyncio
    async def test_denied_run_runs_no_code_and_writes_nothing(self, env):
        """A denied run executes no code and lands no write."""
        vfs, ns, admin, agent = env
        provider = WritingProvider()
        from vfs.execution import registry

        with (
            patch.object(registry, "resolve_execution_provider", return_value=provider),
            pytest.raises(PermissionDeniedError),
        ):
            await vfs.execute(
                "pass",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

        await assert_nothing_ran(vfs, namespace_id=ns.id, provider=provider, principal_id=agent.id)


class TestExecuteCwdDenied:
    """VfsExecutePermission/ExecuteCwdDenied.

    execute permission granted on /workspace/ only; cwd=/ is denied.
    """

    @pytest.mark.asyncio
    async def test_execute_on_ungranted_cwd_raises(self, env):
        """A run in a cwd without execute raises before any code runs or any file is touched."""
        vfs, ns, admin, agent = env
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"execute"},
        )

        provider = WritingProvider()

        from vfs.execution import registry

        with (
            patch.object(registry, "resolve_execution_provider", return_value=provider),
            pytest.raises(PermissionDeniedError),
        ):
            await vfs.execute(
                "pass",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
                cwd="/",
            )

        await assert_nothing_ran(vfs, namespace_id=ns.id, provider=provider, principal_id=agent.id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cwd", ["/workspace/", "/workspace"])
    async def test_execute_on_granted_cwd_succeeds(self, env, cwd):
        """Positive control: with execute on /workspace/, a cwd of /workspace/ or /workspace proceeds."""
        vfs, ns, admin, agent = env
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"execute", "read"},
        )

        provider = FakeProvider(ExecutionResult(success=True, output="done"))

        from vfs.execution import registry

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "pass",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
                cwd=cwd,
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
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )

        expected = ExecutionResult(success=True, output=42)
        provider = FakeProvider(expected)

        from vfs.execution import registry

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "1 + 1",
                namespace_id=ns.id,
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
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )
        vfs._config.audit_log_enabled = True

        events = record_audit_events(vfs, monkeypatch=monkeypatch)
        provider = FakeProvider(ExecutionResult(success=True, output="done"))
        from vfs.execution import registry

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            await vfs.execute(
                "noop",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="fake",
                cwd="/",
                resource_limits=ResourceLimits(),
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
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )
        vfs._config.audit_log_enabled = True

        events = record_audit_events(vfs, monkeypatch=monkeypatch)
        # Provider raises a NotFoundError post-dispatch → translated to not_found.
        provider = FakeProvider(raise_exc=NotFoundError("missing"))
        from vfs.execution import registry

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "noop",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="fake",
                cwd="/",
                resource_limits=ResourceLimits(),
            )

        assert result.success is False and result.error_type == "not_found"
        execute_events = [e for e in events if e.operation == "execute"]
        assert len(execute_events) == 1
        assert execute_events[0].detail["outcome"] == "failure"
        assert execute_events[0].detail["error_type"] == "not_found"


class TestUnknownProviderRejected:
    """ExecutionProviderRegistry/UnknownProviderRejected.

    A principal with execute permission on the cwd gets a ValueError naming the unknown
    provider.  A principal without it gets PermissionDeniedError, because the permission
    check comes before the provider is resolved.
    """

    @pytest.mark.asyncio
    async def test_unknown_provider_raises_value_error(self, env):
        vfs, ns, admin, agent = env
        # Grant execute and read so both permission checks pass; then the unknown provider
        # name triggers ValueError (permission checks run first).
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"execute", "read"},
        )

        with pytest.raises(ValueError, match="nonexistent"):
            await vfs.execute(
                "pass",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="nonexistent",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

    @pytest.mark.asyncio
    async def test_execute_without_read_denied_before_provider(self, env):
        """ExecuteWithoutReadDeniedBeforeProvider: a principal with ``execute`` and without
        ``read`` on ``cwd`` gets PermissionDeniedError for an unknown provider, not ValueError,
        and no provider is resolved."""
        vfs, ns, admin, agent = env
        await vfs.grant(
            grantor_id=admin.id, grantee_id=agent.id, namespace_id=ns.id, path_prefix="/w/", operations={"execute"}
        )

        from vfs.execution import registry

        with (
            patch.object(registry, "resolve_execution_provider", wraps=registry.resolve_execution_provider) as resolve,
            pytest.raises(PermissionDeniedError, match="lacks 'read'"),
        ):
            await vfs.execute(
                "pass",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="nonexistent",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
                cwd="/w/",
            )

        resolve.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_execute_perm_raises_permission_denied_before_value_error(self, env):
        """PermissionDeniedError fires before ValueError for unknown provider.

        The permission check precedes provider resolution.
        An unprivileged caller gets PermissionDeniedError, not ValueError,
        even if the provider name is invalid.
        """
        vfs, ns, admin, agent = env
        with pytest.raises(PermissionDeniedError):
            await vfs.execute(
                "pass",
                namespace_id=ns.id,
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
    (PathRefusedError("MARKER_refused"), "path_refused"),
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
        # Re-grant with execute; a run also needs read on its cwd.
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )

        provider = FakeProvider(raise_exc=exc)

        from vfs.execution import registry

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "pass",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

        assert result.success is False
        assert result.error_type == expected_type, (
            f"For {type(exc).__name__}: expected error_type={expected_type!r}, got {result.error_type!r}"
        )
        assert result.exit_code is None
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
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )

        provider = FakeProvider(raise_exc=exc)

        from vfs.execution import registry

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "pass",
                namespace_id=ns.id,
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
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )
        provider = FakeProvider(raise_exc=errors.DestinationExistsError("MARKER_destination /private/path"))

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "pass",
                namespace_id=ns.id,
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
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )
        provider = FakeProvider(raise_exc=RetryableTransactionError("MARKER_retryable"))

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "pass",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

        assert (result.error_type, result.error_message) == ("conflict", "Transaction failed; retry")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc,expected_message",
        [
            (TimeoutError("x"), "Execution timed out"),
            (PermissionDeniedError("x"), "Access denied to path"),
            (NotFoundError("x"), "File not found"),
            (DestinationExistsError("x"), "Destination already exists"),
            (RetryableTransactionError("x"), "Transaction failed; retry"),
            (ConflictError("x"), "Version conflict; re-read and retry"),
            (VersionCollisionError("x"), "Concurrent write; retry"),
            (OperationBudgetExceededError("x"), "Operation limit reached"),
            (ResourceLimitExceededError("x"), "Resource size limit exceeded"),
            (ReadBudgetExceededError("x"), "Search read budget exhausted; narrow the scope or the pattern"),
            (ReindexRequiredError("x"), "Index cold; run vfs.reindex()"),
            (IndexUnavailableError("x"), "Search index unavailable"),
            (UnsupportedOperationError("x"), "Operation not supported by the VFS"),
            (SearchTypeUnsupportedError("x"), "Search type not supported by this backend"),
            (RuntimeError("x"), "Execution error"),
        ],
    )
    async def test_error_message_is_the_curated_text(self, exc, expected_message, env):
        """VfsExecuteErrorTranslation: each error class reports its own curated ``error_message``."""
        from vfs.execution import registry

        vfs, ns, admin, agent = env
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )
        provider = FakeProvider(raise_exc=exc)

        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await vfs.execute(
                "pass",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0),
            )

        assert result.error_message == expected_message

    @pytest.mark.asyncio
    async def test_refused_listing_reports_the_listing_message(self, env):
        """VfsExecuteErrorTranslation: a listing over ``max_result_items`` reports how to narrow it."""
        from vfs.execution import registry

        vfs, ns, admin, agent = env
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete", "execute"},
        )
        for name in ("a", "b", "c", "d"):
            await vfs.write(f"/big/{name}.txt", namespace_id=ns.id, principal_id=agent.id, data=b"x")

        class ListingProvider(FakeProvider):
            async def execute(self, *, code, fs_ops, fs_port, resource_limits):
                await fs_port.list(path="/big")
                return self._result

        with patch.object(registry, "resolve_execution_provider", return_value=ListingProvider()):
            result = await vfs.execute(
                "pass",
                namespace_id=ns.id,
                principal_id=agent.id,
                provider_name="fake",
                resource_limits=ResourceLimits(timeout_seconds=5.0, max_result_items=3),
            )

        assert (result.error_type, result.error_message) == (
            "budget_exceeded",
            "Directory listing exceeded max_result_items; list a subdirectory or narrow the path",
        )


@pytest.mark.asyncio
@pytest.mark.skipif(importlib.util.find_spec("pydantic_monty") is None, reason="pydantic-monty not installed")
async def test_sandbox_sees_a_failed_transaction_as_one_to_retry(vfs_instance, monkeypatch):
    """A sandbox script that catches a failed store transaction sees a message that says to retry, not to re-read."""
    ns, admin = await self_admin(
        vfs_instance, operations={"read", "write", "execute"}, admin_name="admin", namespace_name="retry-view"
    )
    await vfs_instance.write("/a.txt", namespace_id=ns.id, data=b"a", principal_id=admin.id)

    async def failed_transaction(self, *args, **kwargs):
        raise RetryableTransactionError(f"serialization failure in namespace {ns.id}")

    monkeypatch.setattr(Session, "read", failed_transaction)
    code = (
        "from pathlib import Path\ntry:\n    r = Path('/a.txt').read_text()\nexcept Exception as e:\n    r = str(e)\nr"
    )

    result = await vfs_instance.execute(code, namespace_id=ns.id, principal_id=admin.id, provider_name="monty")

    assert (result.success, result.output) == (True, "Transaction failed; retry"), result


@pytest.mark.asyncio
@pytest.mark.skipif(importlib.util.find_spec("pydantic_monty") is None, reason="pydantic-monty not installed")
async def test_refusal_translated(vfs_instance):
    """RefusalTranslated: a Monty script that does not catch a trash-write refusal ends with path_refused and a fixed message."""
    ns, admin = await self_admin(
        vfs_instance, operations={"read", "write", "execute"}, admin_name="admin", namespace_name="refusal"
    )

    result = await vfs_instance.execute(
        "from pathlib import Path\nPath('/.trash/a.md').write_text('x')",
        namespace_id=ns.id,
        principal_id=admin.id,
        provider_name="monty",
    )

    assert (result.success, result.error_type) == (False, "path_refused")
    assert result.error_message == "Path refused; catch the error to read its reason"


@pytest.mark.asyncio
@pytest.mark.skipif(importlib.util.find_spec("pydantic_monty") is None, reason="pydantic-monty not installed")
async def test_refusal_through_a_shell_verb_translated(vfs_instance):
    """RefusalTranslated: a Monty script that does not catch a refusal raised by the write verb ends with path_refused."""
    ns, admin = await self_admin(
        vfs_instance, operations={"read", "write", "execute"}, admin_name="admin", namespace_name="verb-refusal"
    )

    result = await vfs_instance.execute(
        "await write('/.trash/a.md', b'x')",
        namespace_id=ns.id,
        principal_id=admin.id,
        provider_name="monty",
    )

    assert (result.success, result.error_type) == (False, "path_refused")
    assert result.error_message == "Path refused; catch the error to read its reason"


@pytest.mark.asyncio
@pytest.mark.skipif(importlib.util.find_spec("pydantic_monty") is None, reason="pydantic-monty not installed")
async def test_refusal_reraised_after_a_caught_error_translated(vfs_instance):
    """RefusalTranslated: a refusal the script re-raises after catching a later VFS error ends with path_refused."""
    ns, admin = await self_admin(
        vfs_instance, operations={"read", "write", "execute"}, admin_name="admin", namespace_name="reraise"
    )
    code = """
try:
    await write('/.trash/a.md', b'x')
except ValueError as refusal:
    try:
        await cat('/missing.md')
    except Exception:
        pass
    raise refusal
"""

    result = await vfs_instance.execute(code, namespace_id=ns.id, principal_id=admin.id, provider_name="monty")

    assert (result.success, result.error_type) == (False, "path_refused")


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
            grantor_id=admin.id,
            grantee_id=agent.id,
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
                    namespace_id=ns.id,
                    principal_id=agent.id,
                    provider_name="fake",
                    timeout=0.05,
                    resource_limits=ResourceLimits(timeout_seconds=0.05),
                )

        assert result.success is False
        assert result.error_type == "timeout"
        assert result.error_message is not None


_HAS_JUST_BASH = importlib.util.find_spec("just_bash") is not None


@pytest.mark.asyncio
async def test_timeout_has_no_exit_code(env):
    """ExecutionProtocol: a run that its timeout cancelled has no exit status."""
    from pyleak import no_task_leaks

    vfs, ns, admin, agent = env
    await vfs.grant(
        grantor_id=admin.id,
        grantee_id=agent.id,
        namespace_id=ns.id,
        path_prefix="/",
        operations={"read", "write", "delete", "execute"},
    )
    from vfs.execution import registry

    with patch.object(registry, "resolve_execution_provider", return_value=FakeProvider(sleep_seconds=10.0)):
        async with no_task_leaks(action="raise"):
            result = await vfs.execute(
                "pass", namespace_id=ns.id, principal_id=agent.id, provider_name="fake", timeout=0.05
            )

    assert (result.error_type, result.exit_code) == ("timeout", None)


@pytest.mark.asyncio
@pytest.mark.skipif(not _HAS_JUST_BASH, reason="just-bash not installed")
async def test_budget_error_run_has_no_exit_code(env):
    """RunEndedByVfsErrorHasNoExitCode: a bash run that a VFS error ended has no exit status."""
    vfs, ns, admin, agent = env
    await vfs.grant(
        grantor_id=admin.id,
        grantee_id=agent.id,
        namespace_id=ns.id,
        path_prefix="/",
        operations={"read", "write", "delete", "execute"},
    )
    await vfs.write("/a.txt", namespace_id=ns.id, principal_id=agent.id, data=b"a")

    result = await vfs.execute(
        "cat /a.txt; cat /a.txt; cat /a.txt",
        namespace_id=ns.id,
        principal_id=agent.id,
        provider_name="just-bash",
        resource_limits=ResourceLimits(max_operations=2),
    )

    assert (result.error_type, result.exit_code) == ("budget_exceeded", None)


class _ListingCatchingBashProvider:
    """A bash provider whose script catches the FS-port's refused listing and then exits 0."""

    async def execute(
        self, *, code: str, fs_ops: Any, fs_port: Any, resource_limits: ResourceLimits
    ) -> ExecutionResult:
        try:
            await fs_port.list(path="/big")
        except ResourceLimitExceededError:
            pass
        return ExecutionResult(success=True, output="", exit_code=0)

    def capabilities(self) -> ExecutionCapabilities:
        return ExecutionCapabilities(supports_async=True, language="bash", tier="fake")


@pytest.mark.asyncio
async def test_refused_listing_keeps_exit_code(env):
    """RefusedListingKeepsExitCode: a bash run failed for a refused listing keeps the status the script exited with."""
    vfs, ns, admin, agent = env
    await vfs.grant(
        grantor_id=admin.id,
        grantee_id=agent.id,
        namespace_id=ns.id,
        path_prefix="/",
        operations={"read", "write", "delete", "execute"},
    )
    for name in ("a", "b", "c", "d"):
        await vfs.write(f"/big/{name}.txt", namespace_id=ns.id, principal_id=agent.id, data=b"x")
    from vfs.execution import registry

    with patch.object(registry, "resolve_execution_provider", return_value=_ListingCatchingBashProvider()):
        result = await vfs.execute(
            "du /big",
            namespace_id=ns.id,
            principal_id=agent.id,
            provider_name="fake",
            resource_limits=ResourceLimits(max_result_items=3),
        )

    assert (result.success, result.error_type, result.exit_code) == (False, "budget_exceeded", 0)


class TestExecutePermissionStorable:
    """AccessControl/ExecutePermissionStorable.

    Admin grants {execute} on /workspace/; the grant persists and is queryable.
    """

    @pytest.mark.asyncio
    async def test_execute_permission_storable(self, env):
        vfs, ns, admin, agent = env
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"execute"},
        )

        has_perm = await vfs._meta.check_permission(
            principal_id=agent.id, namespace_id=ns.id, path="/workspace/", operation="execute"
        )
        assert has_perm is True

    @pytest.mark.asyncio
    async def test_execute_permission_not_granted_by_default(self, env):
        """Agent without explicit execute grant is denied."""
        vfs, ns, admin, agent = env
        has_perm = await vfs._meta.check_permission(
            principal_id=agent.id, namespace_id=ns.id, path="/", operation="execute"
        )
        assert has_perm is False


class TestSessionExecuteProxiesToVfs:
    """SessionProxiesVFS/SessionExecuteProxiesToVfs.

    session.execute runs as vfs.execute does for the session's namespace, principal, and
    current cwd; the run's execute audit event records all three.
    """

    @staticmethod
    async def _run(session, *, vfs, monkeypatch) -> list:
        """Run a no-op through ``session`` on a fake provider; return the execute audit events."""
        vfs._config.audit_log_enabled = True
        events = record_audit_events(vfs, monkeypatch=monkeypatch)
        from vfs.execution import registry

        provider = FakeProvider()
        with patch.object(registry, "resolve_execution_provider", return_value=provider):
            result = await session.execute("pass", provider_name="fake", resource_limits=ResourceLimits())
        assert result.success and len(provider.execute_calls) == 1
        return [e for e in events if e.operation == "execute"]

    @pytest.mark.asyncio
    async def test_session_execute_runs_with_namespace_principal_cwd(self, env, monkeypatch):
        vfs, ns, admin, agent = env
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"execute", "read"},
        )
        session = Session(vfs, namespace_id=ns.id, principal_id=agent.id)
        await session.cd("/workspace/")

        [event] = await self._run(session, vfs=vfs, monkeypatch=monkeypatch)

        assert (event.namespace_id, event.principal_id, event.path) == (ns.id, agent.id, "/workspace/")

    @pytest.mark.asyncio
    async def test_session_execute_uses_current_cwd(self, env, monkeypatch):
        """The run uses the session's cwd at call time, not the cwd it had when created."""
        vfs, ns, admin, agent = env
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"execute", "read"},
        )
        session = Session(vfs, namespace_id=ns.id, principal_id=agent.id)
        await session.cd("/data/")

        [event] = await self._run(session, vfs=vfs, monkeypatch=monkeypatch)

        assert event.path == "/data/"


class TestFindPredicatesPassthrough:
    """SessionSearch/FindPredicatesPassthrough.

    find_predicates selects the same files through the session as through vfs.search.
    """

    @staticmethod
    async def _search_both(vfs, *, ns, agent, search_type, find_predicates) -> tuple[set[str], set[str]]:
        """Return the paths a search finds through a session and through the VFS."""
        session = Session(vfs, namespace_id=ns.id, principal_id=agent.id)
        through_session = await session.search(
            "*", scope="/", search_type=search_type, find_predicates=find_predicates
        )
        through_vfs = await vfs.search(
            "*",
            namespace_id=ns.id,
            scope="/",
            search_type=search_type,
            principal_id=agent.id,
            find_predicates=find_predicates,
        )
        return {r.path for r in through_session.items}, {r.path for r in through_vfs.items}

    @staticmethod
    async def _write_corpus(vfs, *, ns, agent) -> None:
        for path in ("/a.py", "/b.txt", "/src/c.py"):
            await vfs.write(path, namespace_id=ns.id, data=b"x", principal_id=agent.id)

    @pytest.mark.asyncio
    async def test_find_predicates_select_the_same_files(self, env):
        from vfs.models import SearchType
        from vfs.protocols.search import FindPredicates

        vfs, ns, admin, agent = env
        await self._write_corpus(vfs, ns=ns, agent=agent)

        through_session, through_vfs = await self._search_both(
            vfs, ns=ns, agent=agent, search_type=SearchType.FIND, find_predicates=FindPredicates(name="*.py")
        )

        assert through_session == through_vfs == {"/a.py", "/src/c.py"}

    @pytest.mark.asyncio
    async def test_no_find_predicates_select_the_same_files(self, env):
        """Without find_predicates, the session and the VFS return the same files."""
        from vfs.models import SearchType

        vfs, ns, admin, agent = env
        await self._write_corpus(vfs, ns=ns, agent=agent)

        through_session, through_vfs = await self._search_both(
            vfs, ns=ns, agent=agent, search_type=SearchType.FIND, find_predicates=None
        )

        assert through_session == through_vfs == {"/a.py", "/b.txt", "/src/c.py"}


_HAS_BOTH_PROVIDERS = all(importlib.util.find_spec(m) is not None for m in ("pydantic_monty", "just_bash"))


@pytest.mark.asyncio
@pytest.mark.skipif(not _HAS_BOTH_PROVIDERS, reason="needs both the monty and just-bash extras")
async def test_provider_named_per_call(vfs_instance, monkeypatch):
    """ProviderNamedPerCall: with default settings, each call runs on the provider it names."""
    ns, admin = await self_admin(
        vfs_instance, operations={"read", "execute"}, admin_name="admin", namespace_name="per-call"
    )
    events = record_audit_events(vfs_instance, monkeypatch=monkeypatch)

    python = await vfs_instance.execute("1 + 1", namespace_id=ns.id, principal_id=admin.id, provider_name="monty")
    bash = await vfs_instance.execute(
        "echo bash", namespace_id=ns.id, principal_id=admin.id, provider_name="just-bash"
    )

    assert python.success and python.output == 2
    assert bash.success and "bash" in str(bash.output)
    assert [e.detail["provider"] for e in events if e.operation == "execute"] == ["monty", "just-bash"]


@pytest.mark.asyncio
async def test_execute_arguments_keyword_only(env):
    """ExecuteArgumentsKeywordOnly: the namespace passed by position raises TypeError before a provider is resolved."""
    vfs, ns, _admin, agent = env
    from vfs.execution import registry

    with patch.object(registry, "resolve_execution_provider") as resolve, pytest.raises(TypeError, match="positional"):
        await vfs.execute("pass", ns.id, principal_id=agent.id, provider_name="monty")

    resolve.assert_not_called()


@pytest.mark.asyncio
async def test_non_canonical_cwd_refused_before_storage(env, monkeypatch):
    """VfsExecutePermission: a non-canonical ``cwd`` raises ``ValueError`` before any store call or provider lookup."""
    vfs, ns, _admin, agent = env
    calls = record_store_calls(vfs, monkeypatch=monkeypatch)
    from vfs.execution import registry

    with (
        patch.object(registry, "resolve_execution_provider") as resolve,
        pytest.raises(ValueError, match="canonical"),
    ):
        await vfs.execute("pass", namespace_id=ns.id, principal_id=agent.id, provider_name="monty", cwd="/x/../y/")

    resolve.assert_not_called()
    assert calls == []


@pytest.mark.asyncio
async def test_cwd_read_denial_raises_before_the_provider_runs(env, monkeypatch):
    """VfsExecutePermission: execute without read on cwd raises, the provider never runs, and nothing is audited."""
    vfs, ns, admin, agent = env
    await vfs.grant(
        grantor_id=admin.id,
        grantee_id=agent.id,
        namespace_id=ns.id,
        path_prefix="/x/",
        operations={"execute"},
    )
    monkeypatch.setattr(vfs._config, "audit_log_enabled", True)
    events = record_audit_events(vfs, monkeypatch=monkeypatch)
    provider = FakeProvider()
    from vfs.execution import registry

    with (
        patch.object(registry, "resolve_execution_provider", return_value=provider),
        pytest.raises(PermissionDeniedError),
    ):
        await vfs.execute("pass", namespace_id=ns.id, principal_id=agent.id, provider_name="fake", cwd="/x/")

    assert provider.execute_calls == []
    assert [e for e in events if e.operation == "execute"] == []

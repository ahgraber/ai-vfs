"""Unit tests for the session-backed FS-port.

Covers `FsPortContract`:
  FsPortReadWriteRouteThroughSession
  FsPortRejectsUnauthorizedPath
  FsPortMkdirIsNoOp
  FsPortUnsupportedOperationRaises
  (+ host filesystem is not reachable through the port)
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from tests.otel_capture import captured_spans
from tests.store_probes import count_blob_reads, record_audit_events, record_store_calls_outside_operations
from tests.vfs_world import admin_and_agent, admin_and_reader

from vfs.errors import (
    DestinationExistsError,
    NotFoundError,
    OperationBudgetExceededError,
    PermissionDeniedError,
    ResourceLimitExceededError,
    UnsupportedOperationError,
)
from vfs.execution.fs_ops import OperationCounter, RunDiagnostics, fs_operations_for
from vfs.execution.fs_port import SessionFsPort
from vfs.protocols.execution import ResourceLimits
from vfs.protocols.fs_port import FsStat
from vfs.session import Session


@pytest_asyncio.fixture
async def env(vfs_no_audit):
    """Namespace + full-access principal; returns (vfs, ns, admin, agent, port)."""
    ns = await vfs_no_audit.create_namespace("testns", principal_id="admin")
    admin = await vfs_no_audit.create_principal("admin-user")
    await vfs_no_audit.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
    agent = await vfs_no_audit.create_principal("agent-user")
    await vfs_no_audit.grant(
        grantor_id=admin.id,
        grantee_id=agent.id,
        namespace_id=ns.id,
        path_prefix="/",
        operations={"read", "write", "delete"},
    )
    port = SessionFsPort(Session(vfs_no_audit, namespace_id=ns.id, principal_id=agent.id))
    return vfs_no_audit, ns, admin, agent, port


@pytest_asyncio.fixture
async def otel_session_env(otel_vfs_instance):
    """A full-access principal's session on an OTel-enabled VFS; returns (vfs, ns, agent, session)."""
    ns, _admin, agent = await admin_and_agent(
        otel_vfs_instance, operations={"read", "write", "delete", "execute"}, namespace_name="port-otel"
    )
    return otel_vfs_instance, ns, agent, Session(otel_vfs_instance, namespace_id=ns.id, principal_id=agent.id)


@pytest.fixture
def audit_events(vfs_no_audit, monkeypatch):
    """Enable auditing on ``vfs_no_audit`` and return the list every appended audit event lands in."""
    monkeypatch.setattr(vfs_no_audit._config, "audit_log_enabled", True)
    return record_audit_events(vfs_no_audit, monkeypatch=monkeypatch)


class TestFsPortContract:
    @pytest.mark.asyncio
    async def test_fs_port_move_keeps_history_and_charges_budget(self, env, audit_events):
        vfs_no_audit, ns, _, agent, _ = env
        session = Session(vfs_no_audit, namespace_id=ns.id, principal_id=agent.id)
        unmetered = SessionFsPort(session)
        await unmetered.write(path="/src.txt", data=b"v1")
        await unmetered.write(path="/src.txt", data=b"v2")
        source = await session.stat("/src.txt")
        counter = OperationCounter(1)
        port = SessionFsPort(session, resource_limits=ResourceLimits(max_operations=1), counter=counter)

        assert await port.move(src="/src.txt", dst="/dst.txt") == 2
        history = (await session.versions("/dst.txt")).items
        assert [version.version_number for version in history] == [2, 1]
        assert await session.lookup("/src.txt") is None
        [event] = [event for event in audit_events if event.operation == "move"]
        assert event.principal_id == agent.id
        assert event.detail["moved"] == [{"file_id": source.id, "src": "/src.txt", "dst": "/dst.txt"}]
        assert event.detail["displaced"] == []
        with pytest.raises(OperationBudgetExceededError):
            await port.stat(path="/dst.txt")

    @pytest.mark.asyncio
    async def test_fs_port_delete_tombstones_audits_and_charges_budget(self, env, audit_events):
        vfs_no_audit, ns, _, agent, _ = env
        session = Session(vfs_no_audit, namespace_id=ns.id, principal_id=agent.id)
        await SessionFsPort(session).write(path="/doomed.txt", data=b"bytes")
        port = SessionFsPort(session, resource_limits=ResourceLimits(max_operations=1), counter=OperationCounter(1))

        await port.delete(path="/doomed.txt")

        history = (await session.versions("/doomed.txt")).items
        assert [(version.version_number, version.is_tombstone) for version in history] == [(2, True), (1, False)]
        [event] = [event for event in audit_events if event.operation == "delete"]
        assert (event.path, event.principal_id, event.version_id) == ("/doomed.txt", agent.id, history[0].id)
        with pytest.raises(OperationBudgetExceededError):
            await port.exists(path="/doomed.txt")

    @pytest.mark.asyncio
    async def test_fs_port_delete_requires_delete_permission(self, env):
        vfs_no_audit, ns, admin, _, _ = env
        writer = await vfs_no_audit.create_principal("no-delete")
        await vfs_no_audit.grant(
            grantor_id=admin.id,
            grantee_id=writer.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write"},
        )
        port = SessionFsPort(Session(vfs_no_audit, namespace_id=ns.id, principal_id=writer.id))
        await port.write(path="/kept.txt", data=b"bytes")

        with pytest.raises(PermissionDeniedError):
            await port.delete(path="/kept.txt")

        assert await port.read(path="/kept.txt") == b"bytes"

    @pytest.mark.asyncio
    async def test_fs_port_move_refuses_occupied(self, env):
        _, _, _, _, port = env
        await port.write(path="/src.txt", data=b"source")
        await port.write(path="/dst.txt", data=b"occupant")

        with pytest.raises(DestinationExistsError):
            await port.move(src="/src.txt", dst="/dst.txt")

        assert await port.read(path="/src.txt") == b"source"
        assert await port.read(path="/dst.txt") == b"occupant"

    @pytest.mark.asyncio
    async def test_fs_port_move_destination_by_name(self, env):
        """FsPortMoveDestinationByName: a move with the paths passed by position raises TypeError and moves nothing."""
        _, _, _, _, port = env
        await port.write(path="/a.md", data=b"text")

        with pytest.raises(TypeError, match="positional"):
            await port.move("/a.md", "/b.md")

        assert await port.read(path="/a.md") == b"text"
        assert await port.exists(path="/b.md") is False

    @pytest.mark.asyncio
    async def test_read_write_route_through_session(self, env):
        _, _, _, _, port = env
        version = await port.write(path="/a.txt", data=b"hello")
        assert version == 1
        assert await port.read(path="/a.txt") == b"hello"
        st = await port.stat(path="/a.txt")
        assert isinstance(st, FsStat)
        assert st.size == 5 and st.is_dir is False and st.version_number == 1
        assert await port.exists(path="/a.txt") is True
        assert await port.exists(path="/missing.txt") is False

    @pytest.mark.asyncio
    async def test_rejects_unauthorized_path(self, vfs_no_audit):
        ns = await vfs_no_audit.create_namespace("ns2", principal_id="admin")
        admin = await vfs_no_audit.create_principal("admin2")
        await vfs_no_audit.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
        author = await vfs_no_audit.create_principal("author")
        await vfs_no_audit.grant(
            grantor_id=admin.id,
            grantee_id=author.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write"},
        )
        await SessionFsPort(Session(vfs_no_audit, namespace_id=ns.id, principal_id=author.id)).write(
            path="/secret.txt", data=b"x"
        )
        # A principal granted only under /pub cannot read /secret.txt.
        outsider = await vfs_no_audit.create_principal("outsider")
        await vfs_no_audit.grant(
            grantor_id=admin.id,
            grantee_id=outsider.id,
            namespace_id=ns.id,
            path_prefix="/pub/",
            operations={"read"},
        )
        port = SessionFsPort(Session(vfs_no_audit, namespace_id=ns.id, principal_id=outsider.id))
        with pytest.raises(PermissionDeniedError):
            await port.read(path="/secret.txt")

    @pytest.mark.asyncio
    async def test_mkdir_is_noop_then_write_under_prefix(self, env):
        _, _, _, _, port = env
        await port.mkdir(path="/sub")  # no directory entity created
        # Listing the (empty) prefix yields nothing; writing under it still works.
        assert await port.list(path="/sub") == []
        await port.write(path="/sub/file.txt", data=b"data")
        children = await port.list(path="/sub")
        assert children == ["/sub/file.txt"]
        # The prefix now stats as a synthesized directory.
        st = await port.stat(path="/sub")
        assert st.is_dir is True and st.version_number is None

    @pytest.mark.asyncio
    async def test_unsupported_operations_raise(self, env):
        _, _, _, _, port = env
        with pytest.raises(UnsupportedOperationError):
            port.symlink(path="/b")
        with pytest.raises(UnsupportedOperationError):
            port.readlink(path="/a")
        with pytest.raises(UnsupportedOperationError):
            port.chmod(path="/a")
        with pytest.raises(UnsupportedOperationError):
            port.utime(path="/a")

    @pytest.mark.asyncio
    async def test_host_filesystem_not_reachable(self, env):
        """An absolute path that exists on the host is not reachable via the port."""
        _, _, _, _, port = env
        # /etc/hosts exists on the host but is not a VFS path → NotFoundError, not host bytes.
        with pytest.raises(NotFoundError):
            await port.read(path="/etc/hosts")


# One call per ``FsPort`` method against ``/a.txt``; ``test_every_port_method_has_a_budget_case`` keeps it complete.
_PORT_CALLS = {
    "read": lambda port: port.read(path="/a.txt"),
    "write": lambda port: port.write(path="/b.txt", data=b"x"),
    "list": lambda port: port.list(path="/"),
    "stat": lambda port: port.stat(path="/a.txt"),
    "exists": lambda port: port.exists(path="/a.txt"),
    "delete": lambda port: port.delete(path="/a.txt"),
    "move": lambda port: port.move(src="/a.txt", dst="/moved.txt"),
    "mkdir": lambda port: port.mkdir(path="/d"),
    "symlink": lambda port: _refused(port.symlink),
    "readlink": lambda port: _refused(port.readlink),
    "chmod": lambda port: _refused(port.chmod),
    "utime": lambda port: _refused(port.utime),
}


async def _refused(port_method):
    """Call a port method with no VFS equivalent on ``/a.txt``; it must raise ``UnsupportedOperationError``."""
    with pytest.raises(UnsupportedOperationError):
        port_method(path="/a.txt")


class TestFsPortResourceGovernance:
    """The native mount enforces ResourceLimits: read/write size caps and the shared budget.

    ``open().read()`` and redirection route through this port, not the injected verbs, so
    the port — not only ``FsOperations`` — must enforce the caps.
    """

    @pytest.mark.asyncio
    async def test_read_over_max_read_bytes_is_refused_without_fetching(self, otel_session_env, monkeypatch):
        vfs, _ns, _agent, session = otel_session_env
        await SessionFsPort(session).write(path="/big.txt", data=b"x" * 100)
        limited = SessionFsPort(session, resource_limits=ResourceLimits(max_read_bytes=10))
        reads = count_blob_reads(vfs, monkeypatch=monkeypatch)
        outside = record_store_calls_outside_operations(vfs, monkeypatch=monkeypatch)
        with pytest.raises(ResourceLimitExceededError):
            await limited.read(path="/big.txt")
        assert reads == []
        assert outside == []

    @pytest.mark.asyncio
    async def test_write_over_max_write_bytes_is_refused(self, env):
        vfs_no_audit, ns, _, agent, _ = env
        port = SessionFsPort(
            Session(vfs_no_audit, namespace_id=ns.id, principal_id=agent.id),
            resource_limits=ResourceLimits(max_write_bytes=8),
        )
        with pytest.raises(ResourceLimitExceededError):
            await port.write(path="/big.txt", data=b"x" * 9)

    @pytest.mark.asyncio
    async def test_native_mount_and_verbs_share_one_operation_budget(self, env):
        vfs_no_audit, ns, _, agent, _ = env
        session = Session(vfs_no_audit, namespace_id=ns.id, principal_id=agent.id)
        # A budget of 2 shared between the injected verbs and the port: the port
        # spends one on write, fs_ops spends the second on cat, the third is refused.
        limits = ResourceLimits(max_operations=2)
        counter = OperationCounter(limits.max_operations)
        fs_ops = fs_operations_for(session, resource_limits=limits, counter=counter)
        port = SessionFsPort(session, resource_limits=limits, counter=counter)
        await port.write(path="/a.txt", data=b"hi")  # op 1 (via the mount)
        await fs_ops.cat("/a.txt")  # op 2 (via a verb)
        with pytest.raises(OperationBudgetExceededError):
            await port.read(path="/a.txt")  # op 3 — over the shared budget

    def test_every_port_method_has_a_budget_case(self):
        from vfs.protocols.fs_port import FsPort

        methods = {name for name in vars(FsPort) if not name.startswith("_")}
        assert methods == _PORT_CALLS.keys()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", sorted(_PORT_CALLS))
    async def test_each_port_method_charges_the_shared_budget(self, env, method):
        """FsPortEnforcesResourceLimits: every port method spends one operation of the shared budget."""
        vfs_no_audit, ns, _, agent, _ = env
        session = Session(vfs_no_audit, namespace_id=ns.id, principal_id=agent.id)
        await SessionFsPort(session).write(path="/a.txt", data=b"hi")
        counter = OperationCounter(1)
        port = SessionFsPort(session, resource_limits=ResourceLimits(max_operations=1), counter=counter)

        await _PORT_CALLS[method](port)
        with pytest.raises(OperationBudgetExceededError):
            counter.check_and_increment()

    @pytest.mark.asyncio
    async def test_no_limits_means_no_enforcement(self, env):
        """Direct construction without limits/counter keeps the port unrestricted."""
        _, _, _, _, port = env  # constructed with no limits
        await port.write(path="/big.txt", data=b"x" * 10_000)
        assert await port.read(path="/big.txt") == b"x" * 10_000


@pytest.mark.asyncio
async def test_list_includes_child_directories(env):
    """FsPortListIncludesChildDirectories: files and child directories, in name order, directories ending in '/'."""
    _, _, _, _, port = env
    for path in ["/p/b.txt", "/p/a/x.txt", "/p/c/d/y.txt", "/pq/elsewhere.txt"]:
        await port.write(path=path, data=b"x")

    assert await port.list(path="/p") == ["/p/a/", "/p/b.txt", "/p/c/"]
    assert await port.list(path="/p/c/") == ["/p/c/d/"]


async def _port_with_three_item_ceiling(env):
    """Return ``(port, diagnostics, counter)`` for a port capped at 3 result items.

    ``/fits`` has 3 children; ``/big`` has 4.
    """
    vfs_no_audit, ns, _, agent, unlimited = env
    for path in [
        "/big/1.txt",
        "/big/2.txt",
        "/big/3.txt",
        "/big/sub/4.txt",
        "/fits/1.txt",
        "/fits/2.txt",
        "/fits/d/3",
    ]:
        await unlimited.write(path=path, data=b"x")
    diagnostics = RunDiagnostics()
    counter = OperationCounter(100)
    port = SessionFsPort(
        Session(vfs_no_audit, namespace_id=ns.id, principal_id=agent.id),
        resource_limits=ResourceLimits(max_result_items=3),
        counter=counter,
        diagnostics=diagnostics,
    )
    return port, diagnostics, counter


@pytest.mark.asyncio
async def test_list_within_ceiling_listed(env):
    """FsPortListOverCeilingRefused: a listing with no more children than max_result_items is listed whole."""
    port, diagnostics, _ = await _port_with_three_item_ceiling(env)

    assert await port.list(path="/fits") == ["/fits/1.txt", "/fits/2.txt", "/fits/d/"]
    assert diagnostics.listing_refused is False


@pytest.mark.asyncio
async def test_list_over_ceiling_refused(env):
    """FsPortListOverCeilingRefused: more children than max_result_items is refused, never listed in part."""
    port, diagnostics, _ = await _port_with_three_item_ceiling(env)

    with pytest.raises(ResourceLimitExceededError, match="max_result_items"):
        await port.list(path="/big")
    assert diagnostics.listing_refused is True


@pytest.mark.asyncio
async def test_listed_and_refused_lists_each_count_one_operation(env):
    port, _, counter = await _port_with_three_item_ceiling(env)

    await port.list(path="/fits")
    with pytest.raises(ResourceLimitExceededError):
        await port.list(path="/big")

    assert counter.count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation", ["read", "write", "list", "stat-file", "stat-directory", "exists", "delete", "move", "mkdir"]
)
async def test_no_port_operation_calls_stores_outside_an_operation(otel_session_env, monkeypatch, operation):
    """FsPortContract: a port operation reaches the stores only through VFS operations."""
    vfs, _ns, _agent, session = otel_session_env
    port = SessionFsPort(session, resource_limits=ResourceLimits(max_read_bytes=1000))
    await port.write(path="/d/a.txt", data=b"alpha")
    calls = {
        "read": lambda: port.read(path="/d/a.txt"),
        "write": lambda: port.write(path="/d/b.txt", data=b"beta"),
        "list": lambda: port.list(path="/d/"),
        "stat-file": lambda: port.stat(path="/d/a.txt"),
        "stat-directory": lambda: port.stat(path="/d"),
        "exists": lambda: port.exists(path="/d/a.txt"),
        "delete": lambda: port.delete(path="/d/a.txt"),
        "move": lambda: port.move(src="/d/a.txt", dst="/d/moved.txt"),
        "mkdir": lambda: port.mkdir(path="/d/sub"),
    }
    outside = record_store_calls_outside_operations(vfs, monkeypatch=monkeypatch)

    await calls[operation]()

    assert outside == []


@pytest.mark.asyncio
async def test_mkdir_without_write_refused_and_charged(vfs_no_audit):
    """FsPortMkdirRequiresWrite: mkdir checks the write grant, and a refused mkdir is charged like any call."""
    ns, _admin, reader = await admin_and_reader(
        vfs_no_audit, grants={"/": {"read", "write"}, "/ro/": {"read"}}, namespace_name="mkdir-ns"
    )
    limits = ResourceLimits(max_operations=2)
    port = SessionFsPort(
        Session(vfs_no_audit, namespace_id=ns.id, principal_id=reader.id),
        resource_limits=limits,
        counter=OperationCounter(limits.max_operations),
    )

    with pytest.raises(PermissionDeniedError):
        await port.mkdir(path="/ro/d")
    await port.mkdir(path="/rw/d")
    with pytest.raises(OperationBudgetExceededError):
        await port.mkdir(path="/rw/e")


@pytest.mark.asyncio
async def test_mkdir_checks_the_directory_form_of_the_path(vfs_no_audit):
    """FsPortMkdirRequiresWrite: a write grant stored on the directory itself permits mkdir of that directory."""
    ns, _admin, reader = await admin_and_reader(
        vfs_no_audit, grants={"/": {"read"}, "/ro/w/": {"read", "write"}}, namespace_name="mkdir-form"
    )
    port = SessionFsPort(Session(vfs_no_audit, namespace_id=ns.id, principal_id=reader.id))

    await port.mkdir(path="/ro/w")
    with pytest.raises(PermissionDeniedError):
        await port.mkdir(path="/ro")


@pytest.mark.asyncio
async def test_probe_miss_is_not_an_error(otel_session_env):
    """FsPortProbeMissIsNotAnError: asking about a missing path records no failed VFS operation."""
    from opentelemetry.trace import StatusCode

    _vfs, _ns, _agent, session = otel_session_env
    port = SessionFsPort(session)
    with captured_spans() as exporter:
        assert await port.exists(path="/missing.txt") is False
        assert await port.exists(path="/d/") is False

    operations = [span for span in exporter.get_finished_spans() if span.name.startswith("vfs.")]
    assert operations
    assert [span.name for span in operations if span.status.status_code is StatusCode.ERROR] == []


@pytest.mark.asyncio
async def test_deleted_file_does_not_exist(env):
    """FsPortDeletedFileDoesNotExist: a deleted file, and a directory holding only it, do not exist."""
    _vfs, _ns, _admin, _agent, port = env
    await port.write(path="/d/x.txt", data=b"x")
    await port.delete(path="/d/x.txt")

    assert await port.exists(path="/d/x.txt") is False
    assert await port.exists(path="/d/") is False
    with pytest.raises(NotFoundError):
        await port.stat(path="/d/x.txt")

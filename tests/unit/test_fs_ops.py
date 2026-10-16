"""Unit tests for FsOperations and fs_operations_for factory.

Covers:
  FsOperationsFactory/RelativePathResolved
  FsOperationsRateLimiting/BudgetExceededOnOverflow
  FsOperationsRateLimiting/CounterFreshPerExecution
  ShellOperationsLayer/GrepDispatchesToSearch
  ShellOperationsLayer/GrepPropagatesColdIndex
  ShellOperationsLayer/FindWithPredicates
  ShellOperationsLayer/GlobPatternMatch
  ShellOperationsLayer/LsStructuredOutput
  ShellOperationsLayer/LsLongIncludesSize
  ShellOperationsLayer/OversizedReadReturnsError
  ShellOperationsLayer/BinaryFileReturnsError
  ShellOperationsLayer/HeadTailSlice
  ShellOperationsLayer/VerbPageClampedByCeiling
  ShellOperationsLayer/VerbCursorContinues
  ShellOperationsLayer/NonRecursiveGrepPages
  ShellOperationsLayer/LsPagesChildren
  ShellOperationsLayer/GrepFileOperand
  ShellOperationsLayer/GlobInPath
"""

from __future__ import annotations

import dataclasses
from datetime import datetime

from hypothesis import HealthCheck, given, settings, strategies as st
import pytest
import pytest_asyncio
from tests.otel_capture import captured_spans, spans_named
from tests.store_probes import count_blob_reads, record_store_calls, record_store_calls_outside_operations
from tests.vfs_world import admin_and_agent, admin_and_reader

from vfs.errors import OperationBudgetExceededError, ReindexRequiredError, ResourceLimitExceededError
from vfs.execution.fs_ops import FsOperations, OperationCounter, fs_operations_for
from vfs.protocols.execution import ResourceLimits
from vfs.session import Session
from vfs.vfs import VFS

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _setup_vfs(vfs: VFS):
    """Bootstrap a namespace and a principal with full access; return (ns, principal)."""
    ns, _, agent = await admin_and_agent(
        vfs,
        operations={"read", "write", "delete", "admin"},
        namespace_name="testns",
        admin_name="admin-user",
        agent_name="agent-user",
    )
    return ns, agent


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def env(vfs_no_audit):
    """Set up namespace + principal; return (vfs, session, ns, agent)."""
    ns, agent = await _setup_vfs(vfs_no_audit)
    session = Session(vfs_no_audit, namespace_id=ns.id, principal_id=agent.id)
    return vfs_no_audit, session, ns, agent


@pytest_asyncio.fixture
async def otel_env(otel_vfs_instance):
    """``env`` with OTel enabled, so the store-call probe can tell calls inside an operation from calls outside."""
    ns, agent = await _setup_vfs(otel_vfs_instance)
    session = Session(otel_vfs_instance, namespace_id=ns.id, principal_id=agent.id)
    return otel_vfs_instance, session, ns, agent


# ---------------------------------------------------------------------------
# OperationCounter direct tests
# ---------------------------------------------------------------------------


class TestOperationCounter:
    """OperationCounter increments and raises at the limit."""

    def test_increments(self):
        c = OperationCounter(3)
        c.check_and_increment()
        c.check_and_increment()
        assert c.count == 2

    def test_raises_at_limit(self):
        c = OperationCounter(2)
        c.check_and_increment()
        c.check_and_increment()
        with pytest.raises(OperationBudgetExceededError):
            c.check_and_increment()

    def test_raises_before_operation(self):
        """BudgetExceededOnOverflow: error raised BEFORE underlying op (counter at limit)."""
        c = OperationCounter(0)
        with pytest.raises(OperationBudgetExceededError):
            c.check_and_increment()


def test_fs_operations_fields_are_shell_verbs_and_diagnostics_only():
    """FsOperations has one field per shell verb, plus the run diagnostics, and nothing else."""
    shell_verbs = {"cd", "pwd", "cat", "head", "tail", "ls", "grep", "find", "glob", "write"}
    assert {item.name for item in dataclasses.fields(FsOperations)} == shell_verbs | {"diagnostics"}


class TestRelativePathResolved:
    """FsOperationsFactory/RelativePathResolved: a relative path resolves against the session's current directory."""

    @pytest.mark.asyncio
    async def test_cat_relative_path(self, env):
        """cat("utils.py") in a session at "/src/" returns the content of "/src/utils.py"."""
        vfs_obj, session, ns, agent = env

        content = b"def hello(): pass\n"
        await vfs_obj.write("/src/utils.py", namespace_id=ns.id, data=content, principal_id=agent.id)

        await session.cd("/src/")
        assert session.pwd() == "/src/"

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.cat("utils.py")
        assert result["error"] is None
        assert "def hello(): pass" in result["lines"]


# One call per shell verb on ``/budget.txt``; ``test_every_shell_verb_has_a_budget_case`` keeps it complete.
_VERB_CALLS = {
    "cd": lambda ops: ops.cd("/"),
    "pwd": lambda ops: ops.pwd(),
    "cat": lambda ops: ops.cat("/budget.txt"),
    "head": lambda ops: ops.head("/budget.txt", 1),
    "tail": lambda ops: ops.tail("/budget.txt", 1),
    "ls": lambda ops: ops.ls("/"),
    "grep": lambda ops: ops.grep("x", "/"),
    "find": lambda ops: ops.find("/"),
    "glob": lambda ops: ops.glob("*.txt"),
    "write": lambda ops: ops.write("/written.txt", b"x"),
}


class TestBudgetExceededOnOverflow:
    """FsOperationsFactory/BudgetExceededOnOverflow."""

    @pytest.mark.asyncio
    async def test_1001st_call_raises(self, env):
        """The 1001st shell wrapper call raises OperationBudgetExceededError."""
        vfs_obj, session, ns, agent = env
        await vfs_obj.write("/file.txt", namespace_id=ns.id, data=b"hi", principal_id=agent.id)

        limits = ResourceLimits(max_operations=1000)
        fs_ops = fs_operations_for(session, resource_limits=limits)

        for _ in range(1000):
            await fs_ops.pwd()

        with pytest.raises(OperationBudgetExceededError):
            await fs_ops.pwd()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("verb", sorted(_VERB_CALLS))
    async def test_verb_over_budget_performs_no_vfs_operation(self, otel_env, monkeypatch, verb):
        """BudgetExceededOnOverflow, OnlyShellVerbs: each verb counts one operation, and its second call
        over a budget of one raises before it makes any VFS operation or store call."""
        vfs_obj, session, ns, agent = otel_env
        await vfs_obj.write("/budget.txt", namespace_id=ns.id, data=b"x\n", principal_id=agent.id)
        fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_operations=1))
        await _VERB_CALLS[verb](fs_ops)
        calls = record_store_calls(vfs_obj, monkeypatch=monkeypatch)

        with captured_spans() as exporter, pytest.raises(OperationBudgetExceededError):
            await _VERB_CALLS[verb](fs_ops)

        assert calls == []
        assert exporter.get_finished_spans() == ()

    def test_every_shell_verb_has_a_budget_case(self):
        verbs = {item.name for item in dataclasses.fields(FsOperations)} - {"diagnostics"}
        assert verbs == _VERB_CALLS.keys()


class TestCounterFreshPerExecution:
    """FsOperationsRateLimiting/CounterFreshPerExecution."""

    @pytest.mark.asyncio
    async def test_separate_factories_have_independent_counters(self, env):
        """Two fs_operations_for calls produce independent counters."""
        _vfs, session, _ns, _agent = env
        limits = ResourceLimits(max_operations=2)

        fs_ops_a = fs_operations_for(session, resource_limits=limits)
        fs_ops_b = fs_operations_for(session, resource_limits=limits)

        await fs_ops_a.pwd()
        await fs_ops_a.pwd()
        with pytest.raises(OperationBudgetExceededError):
            await fs_ops_a.pwd()

        await fs_ops_b.pwd()
        await fs_ops_b.pwd()
        with pytest.raises(OperationBudgetExceededError):
            await fs_ops_b.pwd()


class TestGrepDispatchesToSearch:
    """ShellOperationsLayer/GrepDispatchesToSearch."""

    @pytest.mark.asyncio
    async def test_grep_returns_matching_results(self, env):
        """grep(pattern, path) returns the lines a REGEX search of the path matches."""
        vfs_obj, session, ns, agent = env

        await vfs_obj.write("/src/match.py", namespace_id=ns.id, data=b"def hello(): pass\n", principal_id=agent.id)
        await vfs_obj.write("/src/nomatch.py", namespace_id=ns.id, data=b"x = 1\n", principal_id=agent.id)

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.grep("hello", "/src/")
        paths = [r["path"] for r in result["items"]]
        assert "/src/match.py" in paths
        assert "/src/nomatch.py" not in paths


class TestVerbLimitBounds:
    """ShellOperationsLayer pages per CollectionPaging, so ls, grep and find (directory or file), and glob refuse a limit outside 1..page_max."""

    @staticmethod
    async def _call(fs_ops: FsOperations, *, verb: str, limit: int):
        if verb == "ls":
            return await fs_ops.ls("/src/", limit=limit)
        if verb == "grep_directory":
            return await fs_ops.grep("hello", "/src/", limit=limit)
        if verb == "grep_file":
            return await fs_ops.grep("hello", "/src/a.py", limit=limit)
        if verb == "find_directory":
            return await fs_ops.find("/src/", name="*.py", limit=limit)
        if verb == "find_file":
            return await fs_ops.find("/src/a.py", limit=limit)
        return await fs_ops.glob("*.py", path="/src/", limit=limit)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("verb", ["ls", "grep_directory", "grep_file", "find_directory", "find_file", "glob"])
    @pytest.mark.parametrize(
        ("limit", "max_result_items"), [(0, None), (-1, None), (10_001, None), (0, 100), (-1, 100)]
    )
    async def test_limit_outside_bounds_raises(self, env, verb, limit, max_result_items):
        vfs_obj, session, ns, agent = env
        await vfs_obj.write("/src/a.py", namespace_id=ns.id, data=b"hello\nhello\n", principal_id=agent.id)
        fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=max_result_items))

        with pytest.raises(ValueError, match="limit must be between 1 and"):
            await self._call(fs_ops, verb=verb, limit=limit)


class TestGrepPropagatesColdIndex:
    """ShellOperationsLayer/GrepPropagatesColdIndex."""

    @pytest.mark.asyncio
    async def test_grep_propagates_reindex_required(self, env):
        """grep re-raises ReindexRequiredError unchanged when search index is cold."""
        vfs_obj, session, ns, agent = env

        for i in range(12):
            await vfs_obj.write(f"/src/f{i}.py", namespace_id=ns.id, data=b"content", principal_id=agent.id)

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        # The default VFS uses SQLite with FTS5 if available, or brute-force otherwise.
        # To reliably test cold-index, patch session._vfs.search to raise.
        original_search = vfs_obj.search

        async def _cold_search(*args, **kwargs):
            raise ReindexRequiredError("index cold")

        vfs_obj.search = _cold_search
        try:
            with pytest.raises(ReindexRequiredError):
                await fs_ops.grep("pattern", "/src/")
        finally:
            vfs_obj.search = original_search


class TestFindWithPredicates:
    """ShellOperationsLayer/FindWithPredicates."""

    @pytest.mark.asyncio
    async def test_find_name_and_size_predicates(self, env):
        """find(path, name='*.py', size_max=10000) returns only matching files."""
        vfs_obj, session, ns, agent = env

        await vfs_obj.write("/code/app.py", namespace_id=ns.id, data=b"pass\n", principal_id=agent.id)
        await vfs_obj.write("/code/data.txt", namespace_id=ns.id, data=b"text content\n", principal_id=agent.id)
        await vfs_obj.write("/code/big.py", namespace_id=ns.id, data=b"x" * 20000, principal_id=agent.id)

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.find("/code/", name="*.py", size_max=10000)
        paths = [r["path"] for r in result["items"]]
        assert "/code/app.py" in paths
        assert "/code/data.txt" not in paths
        assert "/code/big.py" not in paths

    @pytest.mark.asyncio
    async def test_find_unslashed_scope_does_not_bleed_into_sibling_prefix(self, env):
        """find("/proj") must not return files under a sibling prefix like "/projector/"."""
        vfs_obj, session, ns, agent = env
        await vfs_obj.write("/proj/a.py", namespace_id=ns.id, data=b"pass\n", principal_id=agent.id)
        await vfs_obj.write("/projector/b.py", namespace_id=ns.id, data=b"pass\n", principal_id=agent.id)
        fs_ops = fs_operations_for(session, resource_limits=ResourceLimits())

        result = await fs_ops.find("/proj")

        assert [r["path"] for r in result["items"]] == ["/proj/a.py"]

    @pytest.mark.asyncio
    async def test_find_file_operand_returns_only_that_file(self, env):
        """find of a file returns that file alone, not files whose paths extend its name."""
        vfs_obj, session, ns, agent = env
        await vfs_obj.write("/proj", namespace_id=ns.id, data=b"a file\n", principal_id=agent.id)
        await vfs_obj.write("/projector/b.py", namespace_id=ns.id, data=b"pass\n", principal_id=agent.id)
        fs_ops = fs_operations_for(session, resource_limits=ResourceLimits())

        result = await fs_ops.find("/proj")

        assert ([r["path"] for r in result["items"]], result["next_cursor"]) == (["/proj"], None)

    @settings(max_examples=50, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    @given(name=st.text(alphabet="ab1*?[]!\\-._^", min_size=1, max_size=8).filter(lambda n: n not in {".", ".."}))
    @pytest.mark.asyncio
    async def test_find_file_operand_returns_exactly_that_file(self, env, name):
        """find of a file returns that file alone, whatever glob characters its name holds.

        Files from earlier examples stay in the directory, so names that one name's
        characters would match as a pattern are present.
        """
        vfs_obj, session, ns, agent = env
        await vfs_obj.write(f"/p/{name}", namespace_id=ns.id, data=b"x\n", principal_id=agent.id)
        fs_ops = fs_operations_for(session, resource_limits=ResourceLimits())

        result = await fs_ops.find(f"/p/{name}")

        assert [r["path"] for r in result["items"]] == [f"/p/{name}"]

    @pytest.mark.asyncio
    async def test_find_file_operand_refuses_any_cursor(self, env):
        """find of a file returns one page and mints no cursor, so a malformed cursor or one from a directory find is refused."""
        vfs_obj, session, ns, agent = env
        for path in ["/p/a.txt", "/p/b.txt"]:
            await vfs_obj.write(path, namespace_id=ns.id, data=b"x\n", principal_id=agent.id)
        fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=1))
        directory_cursor = (await fs_ops.find("/p/"))["next_cursor"]

        with pytest.raises(ValueError, match="invalid cursor"):
            await fs_ops.find("/p/a.txt", cursor="garbage")
        with pytest.raises(ValueError, match="minted for search"):
            await fs_ops.find("/p/a.txt", cursor=directory_cursor)

    @pytest.mark.asyncio
    async def test_find_hidden_file_operand_looks_missing(self, vfs_no_audit):
        """find of a file the principal may not read answers as find of a missing path does."""
        ns, admin, reader = await admin_and_reader(
            vfs_no_audit,
            grants={"/": {"read"}, "/secret/": set()},
            namespace_name="find-hidden",
            admin_name="find-hidden-admin",
            reader_name="find-hidden-reader",
        )
        await vfs_no_audit.write("/secret/plan.py", namespace_id=ns.id, data=b"x\n", principal_id=admin.id)
        fs_ops = fs_operations_for(
            Session(vfs_no_audit, namespace_id=ns.id, principal_id=reader.id), resource_limits=ResourceLimits()
        )

        hidden = await fs_ops.find("/secret/plan.py")
        missing = await fs_ops.find("/secret/nothing.py")

        assert hidden == missing == {"items": [], "next_cursor": None, "truncated_by": None}

    @pytest.mark.asyncio
    async def test_find_file_operand_does_not_search_its_directory(self, env, monkeypatch):
        """find of a file reads that file's own metadata; it does not page through its directory."""
        vfs_obj, session, ns, agent = env
        await vfs_obj.write("/p/a.txt", namespace_id=ns.id, data=b"x\n", principal_id=agent.id)

        async def no_listing(*_args, **_kwargs):
            raise AssertionError("find of one file listed its directory")

        monkeypatch.setattr(vfs_obj._meta, "list_search_files", no_listing)
        result = await fs_operations_for(session, resource_limits=ResourceLimits()).find("/p/a.txt")

        assert [r["path"] for r in result["items"]] == ["/p/a.txt"]

    @pytest.mark.asyncio
    async def test_find_file_operand_applies_predicates(self, env):
        """find of a file returns it only when it also meets the predicates."""
        vfs_obj, session, ns, agent = env
        await vfs_obj.write("/p/a.py", namespace_id=ns.id, data=b"x" * 100, principal_id=agent.id)
        fs_ops = fs_operations_for(session, resource_limits=ResourceLimits())

        small = await fs_ops.find("/p/a.py", size_max=10)
        named = await fs_ops.find("/p/a.py", name="*.py")
        misnamed = await fs_ops.find("/p/a.py", name="*.txt")

        assert ([r["path"] for r in small["items"]], [r["path"] for r in named["items"]], misnamed["items"]) == (
            [],
            ["/p/a.py"],
            [],
        )


class TestGlobPatternMatch:
    """ShellOperationsLayer/GlobPatternMatch."""

    @pytest.mark.asyncio
    async def test_glob_returns_only_matching_extension(self, env):
        """glob('*.py') returns only .py files in cwd."""
        vfs_obj, session, ns, agent = env

        await vfs_obj.write("/proj/a.py", namespace_id=ns.id, data=b"pass", principal_id=agent.id)
        await vfs_obj.write("/proj/b.py", namespace_id=ns.id, data=b"pass", principal_id=agent.id)
        await vfs_obj.write("/proj/c.txt", namespace_id=ns.id, data=b"text", principal_id=agent.id)

        await session.cd("/proj/")

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.glob("*.py")
        paths = [r["path"] for r in result["items"]]
        assert "/proj/a.py" in paths
        assert "/proj/b.py" in paths
        assert "/proj/c.txt" not in paths


# ---------------------------------------------------------------------------
# ShellOperationsLayer/LsStructuredOutput
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ls_structured_output(env):
    """LsStructuredOutput: a page dict of name-ordered entries; files and the child directory; no size."""
    vfs_obj, session, ns, agent = env
    for path in ["/workspace/foo.py", "/workspace/a.txt", "/workspace/a/x.txt"]:
        await vfs_obj.write(path, namespace_id=ns.id, data=b"pass", principal_id=agent.id)

    result = await fs_operations_for(session, resource_limits=ResourceLimits()).ls("/workspace/")

    assert set(result) == {"items", "next_cursor", "truncated_by"}
    assert (result["next_cursor"], result["truncated_by"]) == (None, None)
    assert [(entry["path"], entry["is_dir"]) for entry in result["items"]] == [
        ("/workspace/a/", True),
        ("/workspace/a.txt", False),
        ("/workspace/foo.py", False),
    ]
    for entry in result["items"]:
        assert set(entry) == {"name", "path", "is_dir", "version_number", "updated_at"}
    file_entry = result["items"][2]
    assert file_entry["name"] == "foo.py"
    assert isinstance(file_entry["version_number"], int)
    assert isinstance(file_entry["updated_at"], datetime)
    assert (result["items"][0]["version_number"], result["items"][0]["updated_at"]) == (None, None)


@pytest.mark.asyncio
async def test_ls_long_includes_size(otel_env, monkeypatch):
    """LsLongIncludesSize: each file carries its current version's size, and the page's sizes cost one vfs.stat_many."""
    vfs_obj, session, ns, agent = otel_env
    await vfs_obj.write("/workspace/hello.txt", namespace_id=ns.id, data=b"first", principal_id=agent.id)
    await vfs_obj.write("/workspace/hello.txt", namespace_id=ns.id, data=b"hello world", principal_id=agent.id)
    await vfs_obj.write("/workspace/b.txt", namespace_id=ns.id, data=b"bb", principal_id=agent.id)
    await vfs_obj.write("/workspace/sub/c.txt", namespace_id=ns.id, data=b"c", principal_id=agent.id)
    outside = record_store_calls_outside_operations(vfs_obj, monkeypatch=monkeypatch)

    with captured_spans() as exporter:
        result = await fs_operations_for(session, resource_limits=ResourceLimits()).ls("/workspace/", long=True)

    sizes = {entry["path"]: entry["size"] for entry in result["items"]}
    assert sizes == {"/workspace/b.txt": 2, "/workspace/hello.txt": 11, "/workspace/sub/": None}
    assert len(spans_named(exporter, name="vfs.stat_many")) == 1
    assert outside == []


@pytest.mark.asyncio
async def test_ls_long_row_describes_one_file_when_the_path_is_replaced(otel_env, monkeypatch):
    """LsLongIncludesSize: a file moved over a listed path between the listing and the sizes gives a row from one file."""
    vfs_obj, session, ns, agent = otel_env
    await vfs_obj.write("/workspace/x.txt", namespace_id=ns.id, data=b"ten bytes!", principal_id=agent.id)
    for content in (b"v1", b"v2", b"a hundred bytes".ljust(100, b".")):
        await vfs_obj.write("/elsewhere/b.txt", namespace_id=ns.id, data=content, principal_id=agent.id)
    real_stat_many = session.stat_many

    async def replace_then_stat(paths):
        await vfs_obj.move(
            namespace_id=ns.id, src="/elsewhere/b.txt", dst="/workspace/x.txt", principal_id=agent.id, replace=True
        )
        return await real_stat_many(paths)

    monkeypatch.setattr(session, "stat_many", replace_then_stat)

    result = await fs_operations_for(session, resource_limits=ResourceLimits()).ls("/workspace/", long=True)

    current = await vfs_obj.stat("/workspace/x.txt", namespace_id=ns.id, principal_id=agent.id)
    [row] = result["items"]
    assert (row["version_number"], row["updated_at"], row["size"]) == (
        current.current_version_number,
        current.updated_at,
        100,
    )


@pytest.mark.asyncio
async def test_ls_long_row_of_a_file_deleted_before_the_sizes_keeps_the_listed_version(otel_env, monkeypatch):
    """LsLongIncludesSize: a listed file deleted before the sizes shows its listed version, not the deletion, and no size."""
    vfs_obj, session, ns, agent = otel_env
    await vfs_obj.write("/workspace/x.txt", namespace_id=ns.id, data=b"ten bytes!", principal_id=agent.id)
    listed = await vfs_obj.stat("/workspace/x.txt", namespace_id=ns.id, principal_id=agent.id)
    real_stat_many = session.stat_many

    async def delete_then_stat(paths):
        await vfs_obj.delete("/workspace/x.txt", namespace_id=ns.id, principal_id=agent.id)
        return await real_stat_many(paths)

    monkeypatch.setattr(session, "stat_many", delete_then_stat)

    result = await fs_operations_for(session, resource_limits=ResourceLimits()).ls("/workspace/", long=True)

    [row] = result["items"]
    assert (row["version_number"], row["updated_at"], row["size"]) == (
        listed.current_version_number,
        listed.updated_at,
        None,
    )


class TestOversizedReadReturnsError:
    """ShellOperationsLayer/OversizedReadReturnsError."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("verb", ["cat", "head", "tail"])
    async def test_read_verbs_refuse_oversized_files_before_content_is_read(self, otel_env, monkeypatch, verb):
        """An oversized file is refused with oversized_read before any of its content is read."""
        vfs_obj, session, ns, agent = otel_env
        await vfs_obj.write("/big.txt", namespace_id=ns.id, data=b"line\n" * 100, principal_id=agent.id)
        fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_read_bytes=100))
        calls = {
            "cat": lambda: fs_ops.cat("/big.txt"),
            "head": lambda: fs_ops.head("/big.txt", 5),
            "tail": lambda: fs_ops.tail("/big.txt", 5),
        }
        reads = count_blob_reads(vfs_obj, monkeypatch=monkeypatch)
        outside = record_store_calls_outside_operations(vfs_obj, monkeypatch=monkeypatch)

        result = await calls[verb]()

        assert result["error"]["code"] == "oversized_read"
        if verb == "cat":
            assert result["lines"] == []
        assert reads == []
        assert outside == []


class TestOversizedWriteReturnsError:
    """The injected write verb enforces max_write_bytes (parity with the native mount)."""

    @pytest.mark.asyncio
    async def test_write_oversized_returns_structured_error_and_writes_nothing(self, env):
        vfs_obj, session, ns, agent = env

        limits = ResourceLimits(max_write_bytes=8)
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.write("/big.txt", b"x" * 9)
        assert result["error"] is not None
        assert result["error"]["code"] == "oversized_write"
        assert result["version_number"] is None
        from vfs.errors import NotFoundError

        with pytest.raises(NotFoundError):
            await vfs_obj.read("/big.txt", namespace_id=ns.id, principal_id=agent.id)

    @pytest.mark.asyncio
    async def test_write_within_cap_succeeds(self, env):
        vfs_obj, session, ns, agent = env
        limits = ResourceLimits(max_write_bytes=8)
        fs_ops = fs_operations_for(session, resource_limits=limits)
        result = await fs_ops.write("/ok.txt", b"12345678")
        assert result["error"] is None
        assert result["version_number"] == 1


class TestBinaryFileReturnsError:
    """ShellOperationsLayer/BinaryFileReturnsError."""

    @pytest.mark.asyncio
    async def test_cat_binary_returns_structured_error(self, env):
        """cat on non-UTF-8 content returns error dict."""
        vfs_obj, session, ns, agent = env

        binary_content = bytes(range(256))  # guaranteed non-UTF-8
        await vfs_obj.write("/binary.bin", namespace_id=ns.id, data=binary_content, principal_id=agent.id)

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.cat("/binary.bin")
        assert result["error"] is not None
        assert result["error"]["code"] == "binary_content"
        assert result["lines"] == []


class TestHeadTailSlice:
    """ShellOperationsLayer/HeadTailSlice."""

    @pytest.mark.asyncio
    async def test_head_returns_first_n_lines(self, env):
        """head(path, 5) returns the first 5 lines."""
        vfs_obj, session, ns, agent = env

        lines = [f"line {i}" for i in range(20)]
        content = "\n".join(lines).encode()
        await vfs_obj.write("/lines.txt", namespace_id=ns.id, data=content, principal_id=agent.id)

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.head("/lines.txt", 5)
        assert result["error"] is None
        assert result["lines"] == lines[:5]

    @pytest.mark.asyncio
    async def test_tail_returns_last_n_lines(self, env):
        """tail(path, 5) returns the last 5 lines."""
        vfs_obj, session, ns, agent = env

        lines = [f"line {i}" for i in range(20)]
        content = "\n".join(lines).encode()
        await vfs_obj.write("/lines.txt", namespace_id=ns.id, data=content, principal_id=agent.id)

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.tail("/lines.txt", 5)
        assert result["error"] is None
        assert result["lines"] == lines[-5:]


# ---------------------------------------------------------------------------
# write() returns marshalable dict
# ---------------------------------------------------------------------------


class TestWriteReturnsMarshalableDict:
    """write() must return a plain dict, not a raw pydantic VersionMeta.

    Monty raises TypeError if the return value of an external function is a
    pydantic model it cannot serialise — even when the sandbox ignores the
    value.  The side-effect (file written) is still committed, leaving the
    agent with a spurious failure after a successful mutation.
    """

    @pytest.mark.asyncio
    async def test_write_returns_dict_with_version_and_size(self, env):
        """write() return value is a plain dict with version_number and size."""
        vfs_obj, session, ns, agent = env

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        content = b"hello world\n"
        result = await fs_ops.write("/new_file.txt", content)

        assert isinstance(result, dict), f"Expected dict, got {type(result)}"
        assert "version_number" in result
        assert "size" in result
        assert isinstance(result["version_number"], int)
        assert result["size"] == len(content)

    @pytest.mark.asyncio
    async def test_write_then_cat_roundtrips(self, env):
        """write() dict return does not prevent reading the content back."""
        vfs_obj, session, ns, agent = env

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        content = b"line one\nline two\n"
        await fs_ops.write("/rw.txt", content)

        cat_result = await fs_ops.cat("/rw.txt")
        assert cat_result["error"] is None
        assert cat_result["lines"] == ["line one", "line two", ""]


# ---------------------------------------------------------------------------
# ls synthesizes directory entries
# ---------------------------------------------------------------------------


class TestLsSynthesizesDirectories:
    """ShellOperationsLayer: non-recursive ls must
    emit synthesized is_dir=True entries for implicit subdirectories.
    """

    @pytest.mark.asyncio
    async def test_ls_synthesizes_subdir_entry(self, env):
        """ls(path) returns a synthesized dir entry for any immediate subdirectory."""
        vfs_obj, session, ns, agent = env

        await vfs_obj.write("/proj/file.txt", namespace_id=ns.id, data=b"top-level file", principal_id=agent.id)
        await vfs_obj.write("/proj/sub/deep.txt", namespace_id=ns.id, data=b"nested file", principal_id=agent.id)

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.ls("/proj/")
        entries = result["items"]
        paths = {e["path"] for e in entries}

        assert "/proj/file.txt" in paths
        file_entry = next(e for e in entries if e["path"] == "/proj/file.txt")
        assert file_entry["is_dir"] is False

        assert "/proj/sub/" in paths
        dir_entry = next(e for e in entries if e["path"] == "/proj/sub/")
        assert dir_entry["is_dir"] is True
        assert dir_entry["name"] == "sub"
        assert dir_entry["version_number"] is None
        assert dir_entry["updated_at"] is None

    @pytest.mark.asyncio
    async def test_ls_caps_entries_in_name_order_and_returns_a_cursor(self, env):
        vfs_obj, session, ns, agent = env
        for path in ["/proj/a.txt", "/proj/b.txt", "/proj/sub/c.txt"]:
            await vfs_obj.write(path, namespace_id=ns.id, data=b"x", principal_id=agent.id)
        fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=2))

        result = await fs_ops.ls("/proj/")

        assert [entry["path"] for entry in result["items"]] == ["/proj/a.txt", "/proj/b.txt"]
        assert result["next_cursor"] is not None
        assert result["truncated_by"] is None

    @pytest.mark.asyncio
    async def test_ls_shows_a_restricted_principal_only_what_it_can_read(self, env):
        """InvisiblePruning through the shell layer: an unreadable file and a directory that
        holds only unreadable files do not appear."""
        vfs_obj, _session, ns, agent = env
        for path in ["/proj/c.txt", "/proj/hidden.txt", "/proj/pub/a.txt", "/proj/priv/b.txt"]:
            await vfs_obj.write(path, namespace_id=ns.id, data=b"x", principal_id=agent.id)
        reader = await vfs_obj.create_principal("restricted-reader")
        for prefix in ["/proj/c.txt", "/proj/pub/"]:
            await vfs_obj.grant(
                grantor_id=agent.id,
                grantee_id=reader.id,
                namespace_id=ns.id,
                path_prefix=prefix,
                operations={"read"},
            )
        fs_ops = fs_operations_for(
            Session(vfs_obj, namespace_id=ns.id, principal_id=reader.id), resource_limits=ResourceLimits()
        )

        result = await fs_ops.ls("/proj/")

        assert [entry["path"] for entry in result["items"]] == ["/proj/c.txt", "/proj/pub/"]
        assert result["next_cursor"] is None

    @pytest.mark.asyncio
    async def test_ls_unslashed_scope_does_not_bleed_into_sibling_prefix(self, env):
        """ls("/proj") must not list files under a sibling prefix like "/projector/"."""
        vfs_obj, session, ns, agent = env

        await vfs_obj.write("/proj/file.txt", namespace_id=ns.id, data=b"in proj", principal_id=agent.id)
        await vfs_obj.write("/projector/other.txt", namespace_id=ns.id, data=b"sibling", principal_id=agent.id)

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.ls("/proj")  # no trailing slash
        paths = {e["path"] for e in result["items"]}
        names = {e["name"] for e in result["items"]}

        assert "/proj/file.txt" in paths
        assert "/projector/other.txt" not in paths
        # No bogus synthesized dir from slicing "/projector/other.txt".
        assert "ector" not in names

    @pytest.mark.asyncio
    async def test_ls_deduplicates_synthesized_dirs(self, env):
        """Multiple files under the same subdir produce exactly one synthesized entry."""
        vfs_obj, session, ns, agent = env

        await vfs_obj.write("/root/sub/a.txt", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        await vfs_obj.write("/root/sub/b.txt", namespace_id=ns.id, data=b"b", principal_id=agent.id)

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.ls("/root/")
        dir_entries = [e for e in result["items"] if e["is_dir"]]
        assert len(dir_entries) == 1
        assert dir_entries[0]["path"] == "/root/sub/"

    @pytest.mark.asyncio
    async def test_ls_deep_nesting_synthesizes_only_immediate_child(self, env):
        """Deeply nested paths produce only the immediate child dir entry."""
        vfs_obj, session, ns, agent = env

        await vfs_obj.write("/tree/a/b/c/leaf.txt", namespace_id=ns.id, data=b"deep", principal_id=agent.id)

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.ls("/tree/")
        paths = {e["path"] for e in result["items"]}

        assert "/tree/a/" in paths
        assert "/tree/a/b/" not in paths

    @pytest.mark.asyncio
    async def test_ls_does_not_recursively_scan(self, env, monkeypatch):
        vfs_obj, session, ns, agent = env
        await vfs_obj.write("/tree/top.txt", namespace_id=ns.id, data=b"top", principal_id=agent.id)
        await vfs_obj.write("/tree/a/b/leaf.txt", namespace_id=ns.id, data=b"deep", principal_id=agent.id)
        calls = []

        def spy(name):
            original = getattr(vfs_obj._meta, name)

            async def record(**kwargs):
                calls.append((name, kwargs))
                return await original(**kwargs)

            return record

        monkeypatch.setattr(vfs_obj._meta, "list_dir", spy("list_dir"))
        monkeypatch.setattr(vfs_obj._meta, "list_children", spy("list_children"))

        result = await fs_operations_for(session, resource_limits=ResourceLimits()).ls("/tree/")

        assert {entry["path"] for entry in result["items"]} == {"/tree/top.txt", "/tree/a/"}
        assert [name for name, _ in calls] == ["list_children"]


# ---------------------------------------------------------------------------
# grep recursive param honored
# ---------------------------------------------------------------------------


class TestGrepRecursiveParam:
    """grep(pattern, path, recursive=False) must exclude subdirectory results."""

    @pytest.mark.asyncio
    async def test_grep_nonrecursive_excludes_subdirs(self, env):
        """grep with recursive=False returns only depth-1 matches."""
        vfs_obj, session, ns, agent = env

        await vfs_obj.write("/dir/top.py", namespace_id=ns.id, data=b"def hello(): pass", principal_id=agent.id)
        await vfs_obj.write("/dir/sub/nested.py", namespace_id=ns.id, data=b"def hello(): pass", principal_id=agent.id)

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.grep("hello", "/dir/", recursive=False)
        paths = {r["path"] for r in result["items"]}

        assert "/dir/top.py" in paths
        assert "/dir/sub/nested.py" not in paths

    @pytest.mark.asyncio
    async def test_grep_recursive_includes_subdirs(self, env):
        """grep with recursive=True (default) returns matches at all depths."""
        vfs_obj, session, ns, agent = env

        await vfs_obj.write("/dir2/top.py", namespace_id=ns.id, data=b"def hello(): pass", principal_id=agent.id)
        await vfs_obj.write(
            "/dir2/sub/nested.py", namespace_id=ns.id, data=b"def hello(): pass", principal_id=agent.id
        )

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.grep("hello", "/dir2/", recursive=True)
        paths = {r["path"] for r in result["items"]}

        assert "/dir2/top.py" in paths
        assert "/dir2/sub/nested.py" in paths

    @pytest.mark.asyncio
    async def test_grep_unslashed_scope_does_not_bleed_into_sibling_prefix(self, env):
        """grep(pattern, "/proj") must not match files under a sibling prefix like "/projector/"."""
        vfs_obj, session, ns, agent = env

        await vfs_obj.write("/proj/a.py", namespace_id=ns.id, data=b"needle here", principal_id=agent.id)
        await vfs_obj.write("/projector/b.py", namespace_id=ns.id, data=b"needle here", principal_id=agent.id)

        limits = ResourceLimits()
        fs_ops = fs_operations_for(session, resource_limits=limits)

        result = await fs_ops.grep("needle", "/proj")  # no trailing slash
        paths = {r["path"] for r in result["items"]}

        assert "/proj/a.py" in paths
        assert "/projector/b.py" not in paths


# ---------------------------------------------------------------------------
# ShellOperationsLayer: page dicts, the max_result_items ceiling, and cursors
# ---------------------------------------------------------------------------


def _verb_calls(fs_ops):
    """Return, per paged verb, a call over the 120 ``needle`` files ``_write_verb_corpus`` writes."""
    return {
        "ls": lambda **kw: fs_ops.ls("/p/", **kw),
        "grep": lambda **kw: fs_ops.grep("needle", "/p/", **kw),
        "find": lambda **kw: fs_ops.find("/p/", **kw),
        "glob": lambda **kw: fs_ops.glob("*.txt", **kw),
    }


async def _write_verb_corpus(vfs_obj, *, session, ns, agent, count=120):
    """Create ``/p/f000.txt`` onward holding ``needle``: the first written, the rest seeded with its content."""
    from tests.bulk_seed import seed_files

    first = await vfs_obj.write("/p/f000.txt", namespace_id=ns.id, data=b"needle\n", principal_id=agent.id)
    await seed_files(
        vfs_obj._meta,
        namespace_id=ns.id,
        paths_to_hashes={f"/p/f{index:03}.txt": first.content_hash for index in range(1, count)},
        indexed=True,
    )
    await session.cd("/p/")


@pytest.mark.asyncio
@pytest.mark.parametrize("verb", ["ls", "grep", "find", "glob"])
async def test_verb_page_clamped_by_ceiling(env, verb):
    """VerbPageClampedByCeiling: a page holds at most max_result_items, and names the ceiling only when it cut the page."""
    vfs_obj, session, ns, agent = env
    await _write_verb_corpus(vfs_obj, session=session, ns=ns, agent=agent)
    call = _verb_calls(fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=50)))[verb]

    over = await call(limit=100)
    default = await call()
    under = await call(limit=10)

    assert (len(over["items"]), over["truncated_by"]) == (50, "max_result_items")
    assert (len(default["items"]), default["truncated_by"]) == (50, None)
    assert (len(under["items"]), under["truncated_by"]) == (10, None)
    assert all(page["next_cursor"] is not None for page in (over, default, under))


@pytest.mark.asyncio
@pytest.mark.parametrize("verb", ["ls", "grep", "find", "glob"])
async def test_verb_ceiling_not_named_when_nothing_follows(env, verb):
    """A limit above the ceiling does not report truncation when every result fits the page."""
    vfs_obj, session, ns, agent = env
    await _write_verb_corpus(vfs_obj, session=session, ns=ns, agent=agent, count=30)
    call = _verb_calls(fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=50)))[verb]

    page = await call(limit=100)

    assert (len(page["items"]), page["next_cursor"], page["truncated_by"]) == (30, None, None)


@pytest.mark.asyncio
async def test_grep_file_page_clamped_by_ceiling(env):
    """VerbPageClampedByCeiling for grep of one file: the ceiling is named only when it cut the page."""
    vfs_obj, session, ns, agent = env
    await vfs_obj.write("/p/lines.txt", namespace_id=ns.id, data=b"needle\n" * 120, principal_id=agent.id)
    fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=50))

    over = await fs_ops.grep("needle", "/p/lines.txt", limit=100)
    default = await fs_ops.grep("needle", "/p/lines.txt")
    under = await fs_ops.grep("needle", "/p/lines.txt", limit=10)

    assert (len(over["items"]), over["truncated_by"]) == (50, "max_result_items")
    assert (len(default["items"]), default["truncated_by"]) == (50, None)
    assert (len(under["items"]), under["truncated_by"]) == (10, None)
    assert all(page["next_cursor"] is not None for page in (over, default, under))


@pytest.mark.asyncio
async def test_grep_file_ceiling_not_named_when_nothing_follows(env):
    """A limit above the ceiling does not report truncation when every matching line of the file fits the page."""
    vfs_obj, session, ns, agent = env
    await vfs_obj.write("/p/lines.txt", namespace_id=ns.id, data=b"needle\n" * 30, principal_id=agent.id)
    fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=50))

    page = await fs_ops.grep("needle", "/p/lines.txt", limit=100)

    assert (len(page["items"]), page["next_cursor"], page["truncated_by"]) == (30, None, None)


async def _pages(call, *args, **kwargs) -> list[dict]:
    """Return every page of a paged verb call, following ``next_cursor`` to the last page."""
    pages, cursor = [], None
    while True:
        page = await call(*args, cursor=cursor, **kwargs)
        pages.append(page)
        cursor = page["next_cursor"]
        if cursor is None:
            return pages


@pytest.mark.asyncio
@pytest.mark.parametrize("verb", ["ls", "grep", "find", "glob"])
async def test_verb_cursor_continues(env, verb):
    """VerbCursorContinues: three calls return all 120 results once, each charging one operation."""
    vfs_obj, session, ns, agent = env
    await _write_verb_corpus(vfs_obj, session=session, ns=ns, agent=agent)
    counter = OperationCounter(1000)
    call = _verb_calls(
        fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=50), counter=counter)
    )[verb]

    pages = await _pages(call)

    paths = [item["path"] for page in pages for item in page["items"]]
    assert [len(page["items"]) for page in pages] == [50, 50, 20]
    assert sorted(paths) == [f"/p/f{index:03}.txt" for index in range(120)]
    assert counter.count == 3


@pytest.mark.asyncio
async def test_non_recursive_grep_pages(env):
    """NonRecursiveGrepPages: 30 direct and 300 deeper matches; only the direct ones, in full pages of 10."""
    from tests.bulk_seed import seed_files
    from ulid import ULID

    vfs_obj, session, ns, _agent = env
    nts = vfs_obj._meta.native_text_search()
    if nts is None:
        pytest.skip("FTS5 trigram tokenizer not available (SQLite < 3.34)")
    await nts.index_text(
        version_id=str(ULID()), content_hash="needle-hash", params_hash=nts.params_hash, text="a needle\n"
    )
    direct = {f"/src/f{index:02}.txt": "needle-hash" for index in range(30)}
    deeper = {f"/src/d{index // 30}/f{index:03}.txt": "needle-hash" for index in range(300)}
    await seed_files(vfs_obj._meta, namespace_id=ns.id, paths_to_hashes={**direct, **deeper}, indexed=True)
    fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=10))

    pages = await _pages(fs_ops.grep, "needle", "/src/", recursive=False)

    assert sorted(item["path"] for page in pages for item in page["items"]) == sorted(direct)
    assert [len(page["items"]) for page in pages] == [10, 10, 10]


@pytest.mark.asyncio
async def test_ls_pages_children(env):
    """LsPagesChildren: 250 children at a ceiling of 100 come back as 100, 100, 50, in name order, once each."""
    from tests.bulk_seed import seed_files

    vfs_obj, session, ns, _agent = env
    paths = [f"/p/f{index:03}.txt" for index in range(150)] + [f"/p/d{index:03}/x.txt" for index in range(100)]
    await seed_files(vfs_obj._meta, namespace_id=ns.id, paths_to_hashes=dict.fromkeys(paths, "h"), indexed=False)
    fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=100))

    pages = await _pages(fs_ops.ls, "/p/")

    assert [len(page["items"]) for page in pages] == [100, 100, 50]
    assert [item["name"] for page in pages for item in page["items"]] == (
        [f"d{index:03}" for index in range(100)] + [f"f{index:03}.txt" for index in range(150)]
    )


async def _write_grep_file_operand(vfs_obj, *, ns, agent):
    """Write ``/p/a.txt`` with matches on lines 1, 3, and 4, and a sibling ``/p/a.txt.bak`` that also matches."""
    await vfs_obj.write(
        "/p/a.txt", namespace_id=ns.id, data=b"needle 1\nplain\nneedle 2\nneedle 3\n", principal_id=agent.id
    )
    await vfs_obj.write("/p/a.txt.bak", namespace_id=ns.id, data=b"needle bak\n", principal_id=agent.id)


@pytest.mark.asyncio
async def test_grep_file_operand(env):
    """GrepFileOperand: a file path matches only that file's lines, in line order, paged by line."""
    vfs_obj, session, ns, agent = env
    await _write_grep_file_operand(vfs_obj, ns=ns, agent=agent)
    fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=2))

    pages = await _pages(fs_ops.grep, "needle", "/p/a.txt")

    assert [[(item["path"], item["line_number"]) for item in page["items"]] for page in pages] == [
        [("/p/a.txt", 1), ("/p/a.txt", 3)],
        [("/p/a.txt", 4)],
    ]
    assert pages[0]["items"][1]["match_context"] == "needle 2"


@pytest.mark.asyncio
async def test_grep_hidden_file_operand_looks_missing(vfs_no_audit):
    """InvisiblePruning: grep of a file the principal may not read answers as grep of a missing path does."""
    ns, admin, reader = await admin_and_reader(
        vfs_no_audit,
        grants={"/": {"read"}, "/secret/": set()},
        namespace_name="grep-hidden",
        admin_name="grep-hidden-admin",
        reader_name="grep-hidden-reader",
    )
    await vfs_no_audit.write("/secret/plan.py", namespace_id=ns.id, data=b"needle\n", principal_id=admin.id)
    fs_ops = fs_operations_for(
        Session(vfs_no_audit, namespace_id=ns.id, principal_id=reader.id), resource_limits=ResourceLimits()
    )

    hidden = await fs_ops.grep("needle", "/secret/plan.py")
    missing = await fs_ops.grep("needle", "/secret/nothing.py")

    assert hidden == missing == {"items": [], "next_cursor": None, "truncated_by": None}


@pytest.mark.asyncio
async def test_grep_file_operand_charges_one_operation_per_page(env):
    """GrepFileOperand: each page of a file grep is one operation."""
    vfs_obj, session, ns, agent = env
    await _write_grep_file_operand(vfs_obj, ns=ns, agent=agent)
    counter = OperationCounter(1000)
    fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=2), counter=counter)

    await _pages(fs_ops.grep, "needle", "/p/a.txt")

    assert counter.count == 2


@pytest.mark.asyncio
async def test_grep_file_operand_resolves_a_relative_path(env):
    """GrepFileOperand: a relative file operand resolves against the session's working directory."""
    vfs_obj, session, ns, agent = env
    await _write_grep_file_operand(vfs_obj, ns=ns, agent=agent)
    fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=2))
    await session.cd("/p/")

    relative = await fs_ops.grep("needle", "a.txt")

    assert [item["line_number"] for item in relative["items"]] == [1, 3]


@pytest.mark.asyncio
async def test_grep_file_and_directory_cursors_refuse_each_other(env):
    """A cursor from grep of a file is refused by grep of a directory, and the reverse."""
    vfs_obj, session, ns, agent = env
    for path in ["/p/a.txt", "/p/b.txt", "/p/c.txt"]:
        await vfs_obj.write(path, namespace_id=ns.id, data=b"needle\nneedle\nneedle\n", principal_id=agent.id)
    fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=1))
    file_cursor = (await fs_ops.grep("needle", "/p/a.txt"))["next_cursor"]
    directory_cursor = (await fs_ops.grep("needle", "/p/"))["next_cursor"]

    with pytest.raises(ValueError, match="minted for grep"):
        await fs_ops.grep("needle", "/p/", cursor=file_cursor)
    with pytest.raises(ValueError, match="minted for search"):
        await fs_ops.grep("needle", "/p/a.txt", cursor=directory_cursor)
    with pytest.raises(ValueError, match="minted for grep"):
        await fs_ops.grep("other", "/p/a.txt", cursor=file_cursor)


@pytest.mark.asyncio
async def test_grep_file_cursor_refused_for_other_principal_and_namespace(env):
    """CursorRefusedForOtherPrincipal for grep of one file: another principal or namespace cannot replay the cursor."""
    vfs_obj, session, ns, agent = env
    await vfs_obj.write("/p/a.txt", namespace_id=ns.id, data=b"needle\nneedle\n", principal_id=agent.id)
    cursor = (
        await fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=1)).grep("needle", "/p/a.txt")
    )["next_cursor"]
    other = await vfs_obj.create_principal("other-reader")
    await vfs_obj.grant(
        grantor_id=agent.id, grantee_id=other.id, namespace_id=ns.id, path_prefix="/", operations={"read"}
    )
    other_ns, _, other_ns_agent = await admin_and_agent(
        vfs_obj,
        operations={"read", "write"},
        namespace_name="other-ns",
        admin_name="other-ns-admin",
        agent_name="other-ns-agent",
    )
    await vfs_obj.write("/p/a.txt", namespace_id=other_ns.id, data=b"needle\nneedle\n", principal_id=other_ns_agent.id)

    for replay_session in (
        Session(vfs_obj, namespace_id=ns.id, principal_id=other.id),
        Session(vfs_obj, namespace_id=other_ns.id, principal_id=other_ns_agent.id),
    ):
        with pytest.raises(ValueError, match="minted for grep"):
            await fs_operations_for(replay_session, resource_limits=ResourceLimits()).grep(
                "needle", "/p/a.txt", cursor=cursor
            )


@pytest.mark.asyncio
async def test_grep_file_operand_matches_like_directory_search(env):
    """File mode reports the same match text as directory mode, and an invalid pattern matches nothing."""
    vfs_obj, session, ns, agent = env
    await vfs_obj.write("/p/a.txt", namespace_id=ns.id, data=b"  needle x  \nplain\n", principal_id=agent.id)
    fs_ops = fs_operations_for(session, resource_limits=ResourceLimits())

    file_mode = await fs_ops.grep("needle", "/p/a.txt")
    directory_mode = await fs_ops.grep("needle", "/p/")
    invalid = await fs_ops.grep("needle(", "/p/a.txt")

    assert file_mode["items"] == directory_mode["items"]
    assert file_mode["items"][0]["match_context"] == "needle x"
    assert (invalid["items"], invalid["next_cursor"]) == ([], None)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [["3"], [1, 2], [True], []])
async def test_grep_file_cursor_with_malformed_key_refused(env, key):
    """A file-mode grep cursor holds one line number, or it is an invalid cursor."""
    from tests import paging_properties

    vfs_obj, session, ns, agent = env
    await vfs_obj.write("/p/a.txt", namespace_id=ns.id, data=b"needle\nneedle\n", principal_id=agent.id)
    fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_result_items=1))
    cursor = (await fs_ops.grep("needle", "/p/a.txt"))["next_cursor"]

    with pytest.raises(ValueError, match="invalid cursor"):
        await fs_ops.grep("needle", "/p/a.txt", cursor=paging_properties.with_key(cursor, key=key))


@pytest.mark.asyncio
async def test_grep_of_a_directory_path_under_a_directory_grant(env):
    """A principal granted only `/proj/` can grep `/proj` and `.` from it: the path is a directory, not a file."""
    vfs_obj, _session, ns, agent = env
    await vfs_obj.write("/proj/a.txt", namespace_id=ns.id, data=b"needle\n", principal_id=agent.id)
    reader = await vfs_obj.create_principal("proj-reader")
    await vfs_obj.grant(
        grantor_id=agent.id,
        grantee_id=reader.id,
        namespace_id=ns.id,
        path_prefix="/proj/",
        operations={"read"},
    )
    session = Session(vfs_obj, namespace_id=ns.id, principal_id=reader.id)
    fs_ops = fs_operations_for(session, resource_limits=ResourceLimits())

    bare = await fs_ops.grep("needle", "/proj")
    await session.cd("/proj/")
    dot = await fs_ops.grep("needle", ".")

    assert [item["path"] for item in bare["items"]] == ["/proj/a.txt"]
    assert [item["path"] for item in dot["items"]] == ["/proj/a.txt"]


@pytest.mark.asyncio
async def test_grep_file_operand_over_max_read_bytes_is_refused(otel_env, monkeypatch):
    """GrepFileOperandOversizedRefused: the size comes from a stat through the session, before any content read."""
    vfs_obj, session, ns, agent = otel_env
    await vfs_obj.write("/p/big.txt", namespace_id=ns.id, data=b"needle\n" * 10, principal_id=agent.id)
    fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_read_bytes=20))
    reads = count_blob_reads(vfs_obj, monkeypatch=monkeypatch)
    outside = record_store_calls_outside_operations(vfs_obj, monkeypatch=monkeypatch)

    with pytest.raises(ResourceLimitExceededError, match="max_read_bytes"):
        await fs_ops.grep("needle", "/p/big.txt")

    assert reads == []
    assert outside == []


@pytest.mark.asyncio
async def test_glob_in_path(env):
    """GlobInPath: glob searches the given path, and the current directory without one."""
    vfs_obj, session, ns, agent = env
    for path in ["/proj/a.py", "/b.py", "/proj/sub/c.py"]:
        await vfs_obj.write(path, namespace_id=ns.id, data=b"x", principal_id=agent.id)
    fs_ops = fs_operations_for(session, resource_limits=ResourceLimits())

    in_path = await fs_ops.glob("*.py", path="/proj/")
    relative = await fs_ops.glob("*.py", path="proj")
    at_cwd = await fs_ops.glob("*.py")

    assert [item["path"] for item in in_path["items"]] == ["/proj/a.py"]
    assert [item["path"] for item in relative["items"]] == ["/proj/a.py"]
    assert [item["path"] for item in at_cwd["items"]] == ["/b.py"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "verb",
    ["cd", "cat", "head", "tail", "ls", "ls-long", "grep-directory", "grep-file", "find", "glob", "write"],
)
async def test_no_verb_calls_stores_outside_an_operation(otel_env, monkeypatch, verb):
    """ShellOperationsLayer: every store call a verb causes is made inside a VFS operation."""
    vfs_obj, session, ns, agent = otel_env
    await vfs_obj.write("/d/a.txt", namespace_id=ns.id, data=b"needle\nmore\n", principal_id=agent.id)
    await vfs_obj.write("/d/sub/b.txt", namespace_id=ns.id, data=b"needle\n", principal_id=agent.id)
    fs_ops = fs_operations_for(session, resource_limits=ResourceLimits(max_read_bytes=1000))
    calls = {
        "cd": lambda: fs_ops.cd("/d/"),
        "cat": lambda: fs_ops.cat("/d/a.txt"),
        "head": lambda: fs_ops.head("/d/a.txt", 1),
        "tail": lambda: fs_ops.tail("/d/a.txt", 1),
        "ls": lambda: fs_ops.ls("/d/"),
        "ls-long": lambda: fs_ops.ls("/d/", long=True),
        "grep-directory": lambda: fs_ops.grep("needle", "/d/"),
        "grep-file": lambda: fs_ops.grep("needle", "/d/a.txt"),
        "find": lambda: fs_ops.find("/d/"),
        "glob": lambda: fs_ops.glob("*.txt", path="/d/"),
        "write": lambda: fs_ops.write("/d/c.txt", b"new"),
    }
    outside = record_store_calls_outside_operations(vfs_obj, monkeypatch=monkeypatch)

    await calls[verb]()

    assert outside == []


@pytest.mark.asyncio
async def test_ls_long_of_directories_only_makes_no_size_lookup(otel_env):
    """LsLongIncludesSize: a page with no files has no sizes, so it costs no vfs.stat_many operation."""
    vfs_obj, session, ns, agent = otel_env
    await vfs_obj.write("/top/sub/a.txt", namespace_id=ns.id, data=b"a", principal_id=agent.id)

    with captured_spans() as exporter:
        result = await fs_operations_for(session, resource_limits=ResourceLimits()).ls("/top/", long=True)

    operations = [span.name for span in exporter.get_finished_spans() if span.name.startswith("vfs.")]
    assert [(item["path"], item["size"]) for item in result["items"]] == [("/top/sub/", None)]
    assert operations  # the listing was traced, so the absence below is observed
    assert "vfs.stat_many" not in operations

"""Every just-bash builtin, run on a missing file and on a file the principal may not access.

The cases come from just-bash's command registry, so a builtin added by an upgrade fails
``test_every_builtin_is_classified`` until it gets an invocation or a reason to skip it.
Covers ``JustBashProvider``: a missing or inaccessible file fails only the command that used it
(``EveryBuiltinFailsOnlyItsCommand``), plus ``AppendNeverReplacesAnUnreadableFile``,
``DeniedInputRedirectEndsTheRun``, ``TouchCreatesOnlyMissingFiles``, and ``cp``.
"""

from __future__ import annotations

import importlib.util

from pyleak import no_task_leaks, no_thread_leaks
import pytest
import pytest_asyncio
from tests.vfs_world import TRASH_WRITE_REFUSAL

from vfs.errors import NotFoundError
from vfs.protocols.execution import ExecutionResult, ResourceLimits

pytestmark = pytest.mark.skipif(importlib.util.find_spec("just_bash") is None, reason="just-bash not installed")

SECRET = b"TOPSECRET\n"

# The invocation that makes each builtin read, write, or act on the file ``{path}``.
INVOCATIONS = {
    "awk": "awk '{{print}}' {path}",
    "base64": "base64 {path}",
    "bash": "bash {path}",
    "cat": "cat {path}",
    "chmod": "chmod 644 {path}",
    "column": "column {path}",
    "comm": "comm {path} /p/a.txt",
    "cp": "cp {path} /p/copy.txt",
    "cut": "cut -c1 {path}",
    "diff": "diff {path} /p/a.txt",
    "du": "du {path}",
    "egrep": "egrep x {path}",
    "expand": "expand {path}",
    "fgrep": "fgrep x {path}",
    "file": "file {path}",
    "find": "find {path}",
    "fold": "fold {path}",
    "grep": "grep x {path}",
    "gunzip": "gunzip {path}",
    "gzip": "gzip {path}",
    "head": "head {path}",
    "html-to-markdown": "html-to-markdown {path}",
    "join": "join {path} /p/a.txt",
    "jq": "jq . {path}",
    "ln": "ln {path} /p/link.txt",
    "ls": "ls {path}",
    "md5sum": "md5sum {path}",
    "mkdir": "mkdir {path}",
    "mv": "mv {path} /p/moved.txt",
    "nl": "nl {path}",
    "od": "od {path}",
    "paste": "paste {path}",
    "readlink": "readlink {path}",
    "rev": "rev {path}",
    "rg": "rg x {path}",
    "rm": "rm {path}",
    "rmdir": "rmdir {path}",
    "sed": "sed -n p {path}",
    "sh": "sh {path}",
    "sha1sum": "sha1sum {path}",
    "sha256sum": "sha256sum {path}",
    "shuf": "shuf {path}",
    "sort": "sort {path}",
    "split": "split {path} /p/part-",
    "sqlite3": "sqlite3 {path} 'select 1'",
    "stat": "stat {path}",
    "strings": "strings {path}",
    "tac": "tac {path}",
    "tail": "tail {path}",
    "tar": "tar -tf {path}",
    "tee": "echo x | tee -a {path}",
    "time": "time cat {path}",
    "timeout": "timeout 5 cat {path}",
    "touch": "touch {path}",
    "tree": "tree {path}",
    "unexpand": "unexpand {path}",
    "uniq": "uniq {path}",
    "wc": "wc {path}",
    "xan": "xan headers {path}",
    "xargs": "echo {path} | xargs cat",
    "yq": "yq . {path}",
    "zcat": "zcat {path}",
}

# Builtins that take no file operand, with the reason.
NO_FILE_OPERAND = {
    "alias": "shell alias table",
    "argv.py": "prints its arguments",
    "basename": "string operation on the path",
    "clear": "terminal control",
    "date": "no file operand",
    "dirname": "string operation on the path",
    "echo": "prints its arguments",
    "env": "environment",
    "expr": "arithmetic and strings",
    "false": "no operand",
    "help": "prints help",
    "history": "shell history",
    "hostname": "no file operand",
    "printenv": "environment",
    "printenv.py": "environment",
    "printf": "prints its arguments",
    "pwd": "no file operand",
    "read": "reads standard input only",
    "seq": "prints numbers",
    "sleep": "no file operand",
    "tr": "reads standard input only",
    "true": "no operand",
    "unalias": "shell alias table",
    "which": "searches the command table",
    "whoami": "no file operand",
}


def _registry() -> list[str]:
    from just_bash.commands import create_command_registry

    return sorted(create_command_registry())


def test_every_builtin_is_classified():
    """Each registered builtin has an invocation or a reason it takes no file operand."""
    assert set(_registry()) == INVOCATIONS.keys() | NO_FILE_OPERAND.keys()


@pytest_asyncio.fixture
async def world(vfs_no_audit):
    """A reader with full access under ``/`` except none on ``/denied/``, write-only ``/out/``, and read-only ``/ro/``."""
    from tests.vfs_world import admin_and_reader

    everything = {"read", "write", "delete", "execute"}
    ns, admin, reader = await admin_and_reader(
        vfs_no_audit,
        {"/": everything, "/denied/": set(), "/out/": {"write"}, "/ro/": {"read"}},
        namespace_name="builtins",
    )
    for path, content in (("/denied/plan.txt", SECRET), ("/out/log.txt", b"kept\n"), ("/p/a.txt", b"a\n")):
        await vfs_no_audit.write(ns.id, path, content, principal_id=admin.id)
    return vfs_no_audit, ns, admin, reader


async def _run(world, code: str) -> ExecutionResult:
    vfs, ns, _admin, reader = world
    async with no_task_leaks(action="raise"), no_thread_leaks(action="raise"):
        return await vfs.execute(
            code, ns.id, principal_id=reader.id, provider_name="just-bash", resource_limits=ResourceLimits()
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/p/missing.txt", "/denied/plan.txt"], ids=["missing", "denied"])
@pytest.mark.parametrize("builtin", sorted(INVOCATIONS))
async def test_builtin_failure_on_a_file_ends_only_the_command(world, builtin, path):
    """The builtin fails or succeeds on its own; the next command runs and prints no secret or identity."""
    _vfs, ns, _admin, reader = world
    result = await _run(world, f"{INVOCATIONS[builtin].format(path=path)}; echo after")

    assert (result.success, result.error_type) == (True, None), result.stderr
    assert result.output.endswith("after\n")
    for hidden in (SECRET.decode().strip(), ns.id, reader.id):
        assert hidden not in result.output + result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("wc /denied/plan.txt", "wc: /denied/plan.txt: Permission denied\n"),
        ("stat /denied/plan.txt", "stat: /denied/plan.txt: Permission denied\n"),
    ],
)
async def test_failed_builtin_writes_a_posix_message(world, command, message):
    """A builtin that does not catch a denial reports ``<command>: <path>: Permission denied`` and exits 1."""
    result = await _run(world, f"{command}; echo exit=$?")

    assert (result.output, result.stderr) == ("exit=1\n", message)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "script",
    [
        "wc /denied/plan.txt | cat; echo after",
        "wc /denied/plan.txt 2>/dev/null; echo after",
        "(wc /denied/plan.txt); echo after",
        "echo $(wc /denied/plan.txt); echo after",
    ],
)
async def test_denied_builtin_inside_a_pipeline_or_subshell_ends_only_the_command(world, script):
    result = await _run(world, script)

    assert (result.success, result.output.endswith("after\n")) == (True, True)


@pytest.mark.asyncio
async def test_denied_operand_does_not_stop_the_other_operands_of_cat(world):
    """``cat`` handles each operand's error itself, so it goes on to the later operands, as in bash."""
    result = await _run(world, "cat /p/a.txt /denied/plan.txt /p/a.txt")

    assert (result.output, result.stderr) == ("a\na\n", "cat: /denied/plan.txt: Permission denied\n")


@pytest.mark.asyncio
async def test_run_level_error_inside_a_builtin_still_ends_the_run(world):
    """The containment covers per-file errors only; a budget error still ends the run."""
    vfs, ns, _admin, reader = world
    async with no_task_leaks(action="raise"):
        result = await vfs.execute(
            "wc /p/a.txt; echo after",
            ns.id,
            principal_id=reader.id,
            provider_name="just-bash",
            resource_limits=ResourceLimits(max_read_bytes=1),
        )

    assert (result.success, result.error_type) == (False, "budget_exceeded")


@pytest.mark.asyncio
@pytest.mark.parametrize("script", ["echo x >> /out/log.txt", "echo x | tee -a /out/log.txt", "touch /out/log.txt"])
async def test_appending_to_an_unreadable_file_keeps_its_content(world, script):
    """AppendNeverReplacesAnUnreadableFile: an append or a touch fails only itself and keeps a write-only file."""
    vfs, ns, admin, _reader = world

    result = await _run(world, f"{script}; echo after")

    assert (result.success, result.output.endswith("after\n")) == (True, True)
    assert "Permission denied" in result.stderr
    assert await vfs.read(ns.id, "/out/log.txt", principal_id=admin.id) == b"kept\n"


@pytest.mark.asyncio
async def test_input_redirect_from_a_denied_file_ends_the_run(world):
    """DeniedInputRedirectEndsTheRun: just-bash reads the redirect outside any command."""
    result = await _run(world, "echo early; cat < /denied/plan.txt; echo after")

    assert (result.success, result.error_type) == (False, "permission_denied")
    assert result.stderr == "bash: /denied/plan.txt: Permission denied\n"


@pytest.mark.asyncio
async def test_test_builtin_answers_false_for_a_denied_file(world):
    result = await _run(world, "[ -f /denied/plan.txt ] || echo absent")

    assert (result.success, result.output) == (True, "absent\n")


@pytest.mark.asyncio
async def test_touch_creates_only_missing_files(world):
    """TouchCreatesOnlyMissingFiles: a new empty file, and no new version of an existing one."""
    vfs, ns, admin, _reader = world

    result = await _run(world, "touch /p/a.txt /p/new.txt")

    assert (result.success, result.stderr) == (True, "")
    assert await vfs.read(ns.id, "/p/new.txt", principal_id=admin.id) == b""
    assert len((await vfs.versions(ns.id, "/p/a.txt", principal_id=admin.id)).items) == 1


@pytest.mark.asyncio
async def test_touch_refuses_a_time_option(world):
    result = await _run(world, "touch -d 2020-01-01 /p/a.txt")

    assert (result.success, result.error_type) == (False, "nonzero_exit")
    assert result.stderr.startswith("touch: unsupported option -d")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "copies"),
    [
        ("cp /p/a.txt /p/b.txt", {"/p/b.txt": b"a\n"}),
        ("cp -r /p /q", {"/q/a.txt": b"a\n"}),
    ],
)
async def test_cp_copies_content_into_a_new_file(world, script, copies):
    vfs, ns, admin, _reader = world

    result = await _run(world, script)

    assert (result.success, result.stderr) == (True, "")
    for path, content in copies.items():
        assert await vfs.read(ns.id, path, principal_id=admin.id) == content


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", ["/denied/copy.txt", "/ro/copy.txt"], ids=["denied", "read-only"])
async def test_cp_to_an_unwritable_destination_fails_and_writes_nothing(world, destination):
    """just-bash's ``cp`` words a failed write as ``cannot copy '<src>'``, so only the denial is asserted."""
    vfs, ns, admin, _reader = world

    result = await _run(world, f"cp /p/a.txt {destination}; echo exit=$?")

    assert (result.output, "Permission denied" in result.stderr) == ("exit=1\n", True)
    with pytest.raises(NotFoundError):
        await vfs.stat(ns.id, destination, principal_id=admin.id)


@pytest.mark.asyncio
async def test_mkdir_in_a_denied_directory_fails_only_its_command(world):
    """FsPortMkdirRequiresWrite: mkdir where the principal may not write fails, and the next command runs."""
    result = await _run(world, "mkdir /ro/d; echo exit=$?; echo after")

    assert result.stderr == "mkdir: cannot create directory '/ro/d': Permission denied\n"
    assert result.output == "exit=1\nafter\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("mkdir /.trash/d", f"mkdir: cannot create directory '/.trash/d': {TRASH_WRITE_REFUSAL}\n"),
        ("touch /.trash/d", f"touch: cannot touch '/.trash/d': {TRASH_WRITE_REFUSAL}\n"),
        ("split /p/a.txt /.trash/part-", f"split: /.trash/part-aa: {TRASH_WRITE_REFUSAL}\n"),
    ],
    ids=["mkdir", "touch", "split"],
)
async def test_creating_in_the_trash_fails_only_its_command(world, command, message):
    """TrashPrefix: a command that would create a path in the trash fails with the trash message; the run goes on."""
    result = await _run(world, f"{command}; echo exit=$?; echo after")

    assert (result.success, result.stderr) == (True, message)
    assert result.output == "exit=1\nafter\n"


@pytest.mark.asyncio
async def test_refused_operation_spends_budget(world):
    """SandboxCallsChargedOnEntry: two refused ``ln -s`` calls spend a budget of 2, so the read is refused."""
    vfs, ns, _admin, reader = world
    result = await vfs.execute(
        "ln -s /p/a.txt /p/l; ln -s /p/a.txt /p/l; cat /p/a.txt",
        ns.id,
        principal_id=reader.id,
        provider_name="just-bash",
        resource_limits=ResourceLimits(max_operations=2),
    )

    assert result.error_type == "budget_exceeded", result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("chmod", ("/p/a.txt", 0o644)),
        ("symlink", ("/p/a.txt", "/p/l")),
        ("link", ("/p/a.txt", "/p/h")),
        ("readlink", ("/p/a.txt",)),
        ("utimes", ("/p/a.txt", 0.0, 0.0)),
    ],
)
async def test_adapter_refuses_through_the_port(world, method, args):
    """SandboxCallsChargedOnEntry: each operation with no VFS equivalent is refused by the FS-port, which charges one operation."""
    from vfs.execution.fs_ops import OperationCounter, RunDiagnostics
    from vfs.execution.fs_port import SessionFsPort
    from vfs.execution.just_bash_provider import _JustBashFs, _SandboxUnsupportedError
    from vfs.session import Session

    vfs, ns, _admin, reader = world
    counter = OperationCounter(10)
    port = SessionFsPort(Session(vfs, ns.id, reader.id), ResourceLimits(max_operations=10), counter)

    with pytest.raises(_SandboxUnsupportedError):
        await getattr(_JustBashFs(port, RunDiagnostics()), method)(*args)

    assert counter.count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "error"),
    [
        ("/p/a.txt", ValueError("not a refusal")),
        ("/.trash/01ZZZZZZZZZZZZZZZZZZZZZZZZ/a.txt", ValueError("not a refusal")),
        ("/.trash/01ZZZZZZZZZZZZZZZZZZZZZZZZ/a.bin", UnicodeDecodeError("utf-8", b"\xff", 0, 1, "not a refusal")),
    ],
    ids=["outside-the-trash", "in-the-trash", "decode-error-in-the-trash"],
)
async def test_value_error_that_is_not_a_refusal_is_not_contained(world, monkeypatch, path, error):
    """Only a refused trash path fails just its command; any other ValueError keeps its type."""
    from vfs.execution.fs_ops import RunDiagnostics
    from vfs.execution.fs_port import SessionFsPort
    from vfs.execution.just_bash_provider import _JustBashFs
    from vfs.session import Session

    vfs, ns, _admin, reader = world
    port = SessionFsPort(Session(vfs, ns.id, reader.id))

    async def broken(_path):
        raise error

    monkeypatch.setattr(port, "read", broken)

    with pytest.raises(type(error), match="not a refusal"):
        await _JustBashFs(port, RunDiagnostics()).read_file_bytes(path)


@pytest.mark.asyncio
async def test_touch_does_not_contain_a_value_error_outside_the_trash(world, monkeypatch):
    """The touch override reports only a refused trash path; any other ValueError ends the run."""
    from vfs.execution.fs_port import SessionFsPort

    async def broken(self, path, data):
        raise ValueError("not a refusal")

    monkeypatch.setattr(SessionFsPort, "write", broken)

    result = await _run(world, "touch /p/new.txt; echo after")

    assert (result.success, result.error_type) == (False, "internal_error")


BACKEND_DIAGNOSTIC = "backend decode failed at /private/service/metadata.db"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "method"),
    [
        ("cat /.trash/01ZZZZZZZZZZZZZZZZZZZZZZZZ/a.txt", "read"),
        ("touch /.trash/01ZZZZZZZZZZZZZZZZZZZZZZZZ/a.txt", "stat"),
        ("mv /p/a.txt /p/b.txt", "move"),
    ],
    ids=["cat-in-the-trash", "touch-in-the-trash", "mv"],
)
async def test_store_value_error_ends_the_run(world, monkeypatch, command, method):
    """VfsExecuteErrorTranslation: a store ValueError is an internal error, not a refusal that fails one command."""
    from vfs.execution.fs_port import SessionFsPort

    async def broken(self, *args, **kwargs):
        raise ValueError(BACKEND_DIAGNOSTIC)

    monkeypatch.setattr(SessionFsPort, method, broken)

    result = await _run(world, f"{command}; echo after")

    assert (result.success, result.error_type) == (False, "internal_error")
    assert "after" not in str(result.output)
    assert BACKEND_DIAGNOSTIC not in f"{result.output}{result.stderr}{result.error_message}"


@pytest.mark.asyncio
async def test_type_probes_ask_without_a_failed_operation(world, monkeypatch):
    """Type probes use lookup, so no stat or read raises NotFoundError for them.

    ``>>`` is left out: just-bash reads the target itself and treats a miss as empty, so
    appending to a new file still records one failed read (design ``PathLookup``).
    """
    from tests.store_probes import record_not_found_operations

    vfs, _ns, _admin, _reader = world
    missed = record_not_found_operations(vfs, monkeypatch)
    script = (
        "test -f /p/none.txt || echo no-file; test -d /p/none/ || echo no-dir; touch -c /p/none.txt; "
        "test -e /p/none.txt || echo none"
    )

    result = await _run(world, script)

    assert (result.success, result.output) == (True, "no-file\nno-dir\nnone\n"), result.stderr
    assert missed == []


@pytest.mark.asyncio
async def test_deleted_file_is_not_a_file(world):
    """FsPortDeletedFileDoesNotExist through bash: every command treats a deleted file as missing, and touch recreates it."""
    script = (
        "echo a > /p/gone.txt; rm /p/gone.txt; "
        "test -e /p/gone.txt || echo absent; test -f /p/gone.txt || echo not-a-file; "
        "ls /p/gone.txt || echo ls-missing; find /p/gone.txt -type f; grep a /p/gone.txt || echo grep-missing; "
        "touch /p/gone.txt; test -f /p/gone.txt && echo recreated"
    )

    result = await _run(world, script)

    assert result.success, result.stderr
    assert result.output == "absent\nnot-a-file\nls-missing\ngrep-missing\nrecreated\n", result.stderr

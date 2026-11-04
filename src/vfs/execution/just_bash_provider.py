"""Just-bash: run sandboxed Bash over the VFS.

``vfs.execute(code, ..., provider_name="just-bash")`` runs ``code`` in just-bash, a Bash
interpreter written in Python.  The script reads and writes VFS files with the usual commands,
redirection, and pipes.  Each file operation runs on behalf of the calling principal, with that
principal's permissions, and a write creates a version.  The script cannot reach the host
filesystem.  An operation with no VFS equivalent (``chmod``, ``ln``, ``readlink``, and setting
file times) fails its command with ``Operation not supported``.

To use this provider, install the ``just-bash`` extra: ``pip install 'ai-vfs[just-bash]'``.

The VFS replaces or adds six commands:

- ``ls``, ``grep``, ``find``, and ``glob`` (not a Bash command) use the VFS search; ``ls`` lists in
  name order.  They accept the options ``ls -l``, ``grep -r`` and ``-R``, and
  ``find -name PATTERN``.  ``ls -1 -a -A`` and ``grep -n -H -E`` are accepted and have no effect.
  Any other option fails with exit status 2.  With no path operand, ``grep`` matches its standard
  input, unless ``-r`` or ``-R`` makes it search the current directory.
- ``mv`` renames a file, and ``-f`` lets it replace an existing destination.
- ``touch`` creates a missing file, empty, and leaves an existing file unchanged, because the VFS
  sets a file's modification time itself.  ``-c`` creates nothing, and ``-a`` and ``-m`` have no effect.

A path the principal may not access, or that the VFS refuses (such as a write into the trash),
fails only the command that met it, with exit status 1 and a message of the form
``<command>: <path>: <reason>``.  The first VFS error that ends the run (for example, an exhausted
operation budget) comes back as a failed result, and ``error_type`` names it.  A script that exits
with a non-zero status comes back as ``error_type="nonzero_exit"``, with the script's standard
output in ``output``; ``error_message`` holds its standard error, or ``Command exited with status N``
when that is empty.  On success, ``output`` holds the
standard output.

``ls``, ``grep``, ``find``, and ``glob`` write at most ``ResourceLimits.max_result_items`` results
per command, shared across the command's path operands.  Past that, the command writes one notice
to standard error, and the result has ``output_truncated=True``.  The command can still exit 0, and
a pipeline can hide the notice, so check ``ExecutionResult.stderr`` and ``output_truncated``.

Notes:
    The VFS enforces the operation budget and the read, write, and result-count limits.  just-bash
    does not enforce ``ResourceLimits.max_memory_bytes``, and applies its own limits on call depth
    and on command and loop counts.

See Also:
    VFS.execute: run code with a provider.
    execution: sandboxed execution as a whole.
    monty_provider: run Python over the VFS instead.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import errno
import functools
from typing import TYPE_CHECKING, Any, Concatenate, NoReturn, ParamSpec, Protocol, TypeVar

from just_bash import Bash, ExecResult, FsStat
from just_bash.commands import create_command_registry
from just_bash.interpreter.errors import ExitError

from vfs.errors import (
    ConflictError,
    DestinationExistsError,
    NotFoundError,
    PathRefusedError,
    PermissionDeniedError,
    UnsupportedOperationError,
    VFSError,
)
from vfs.execution.sandbox_errors import sandbox_view
from vfs.protocols.execution import ExecutionCapabilities, ExecutionResult, ResourceLimits
from vfs.search._regex import RegexCompileError, compile_line_regex
from vfs.session import resolve_path

if TYPE_CHECKING:
    from just_bash import CommandContext

    from vfs.execution.fs_ops import FsOperations, RunDiagnostics
    from vfs.protocols.fs_port import FsPort


class _RunScoped(Protocol):
    """A sandbox entry point that reports to one run's diagnostics."""

    _diagnostics: RunDiagnostics


_S = TypeVar("_S", bound=_RunScoped)
_P = ParamSpec("_P")
_R = TypeVar("_R")


def _ends_run_on_vfs_error(
    method: Callable[Concatenate[_S, _P], Awaitable[_R]],
) -> Callable[Concatenate[_S, _P], Awaitable[_R]]:
    """Wrap a sandbox entry point so a VFS error ends the run and keeps the run's output.

    The first VFS error is recorded on the run's diagnostics and raised as just-bash's
    ``ExitError``, which carries the shell's stdout and stderr out of ``Bash.exec``; the
    provider then re-raises the recorded error.  ``ExitError`` ends only a pipeline stage, a
    subshell, or a command substitution, so once a failure is recorded every later call
    refuses at once: no VFS work runs after a failure.
    """

    @functools.wraps(method)
    async def call(self: _S, /, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        diagnostics = self._diagnostics
        if diagnostics.failure is not None:
            raise ExitError(1)
        try:
            return await method(self, *args, **kwargs)
        except VFSError as exc:
            diagnostics.failure = exc
            raise ExitError(1) from exc

    return call


class _SandboxDeniedError(PermissionError):
    """A path the principal may not access, raised into just-bash as ``Permission denied``.

    It is deliberately not a ``FileNotFoundError``: just-bash reads that error as an absent
    file, and some of its sites then write (``>>``, ``tee -a``), which would replace a file
    the principal may write but not read.
    """

    def __init__(self, path: str) -> None:
        super().__init__(errno.EACCES, "Permission denied", path)

    def __str__(self) -> str:
        return "Permission denied"


class _SandboxRefusedError(OSError):
    """A path the VFS refuses (``PathRefusedError``), raised into just-bash with the VFS's message."""

    def __init__(self, path: str, *, message: str, code: int = errno.EROFS) -> None:
        super().__init__(code, message, path)
        self._message = message

    def __str__(self) -> str:
        return self._message


class _SandboxUnsupportedError(_SandboxRefusedError):
    """A filesystem operation with no VFS equivalent, raised into just-bash as ``Operation not supported``."""

    def __init__(self, path: str) -> None:
        super().__init__(path, message="Operation not supported", code=errno.EOPNOTSUPP)


def _posix_file_errors(
    method: Callable[Concatenate[_S, _P], Awaitable[_R]],
) -> Callable[Concatenate[_S, _P], Awaitable[_R]]:
    """Wrap a file-system call so a missing, denied, or trash path fails only the command that used it.

    - A missing path becomes ``FileNotFoundError``.
    - A denied path becomes ``_SandboxDeniedError``.
    - A ``PathRefusedError`` (for these calls, a write or ``mkdir`` into the trash) becomes
      ``_SandboxRefusedError`` carrying the VFS's message.

    A builtin that does not catch these leaves them to ``_ContainedCommand``.  Any other
    error passes through: a VFS error ends the run (``_ends_run_on_vfs_error``), and so does
    any other exception.  Apply it beneath ``_ends_run_on_vfs_error``, which would otherwise
    end the run on these errors first.
    """

    @functools.wraps(method)
    async def call(self: _S, /, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return await method(self, *args, **kwargs)
        except NotFoundError:
            raise FileNotFoundError("No such file or directory") from None
        except PermissionDeniedError:
            raise _SandboxDeniedError(str(args[0])) from None
        except PathRefusedError as exc:
            raise _SandboxRefusedError(str(args[0]), message=str(exc)) from None

    return call


class _RefusingMethod(Protocol):
    """An FS-port method that charges the budget and raises ``UnsupportedOperationError``."""

    def __call__(self, *, path: str) -> NoReturn: ...


class _JustBashFs:
    """just-bash ``IFileSystem`` implemented over the session-backed FS-port."""

    def __init__(self, fs_port: FsPort, *, diagnostics: RunDiagnostics) -> None:
        self._fs = fs_port
        self._diagnostics = diagnostics

    @_ends_run_on_vfs_error
    @_posix_file_errors
    async def read_file(self, path: str, encoding: str = "utf-8") -> str:  # noqa: PLR0917
        return (await self._fs.read(path=path)).decode(encoding)

    @_ends_run_on_vfs_error
    @_posix_file_errors
    async def read_file_bytes(self, path: str) -> bytes:
        return await self._fs.read(path=path)

    @_ends_run_on_vfs_error
    @_posix_file_errors
    async def write_file(self, path: str, content: str | bytes, encoding: str = "utf-8") -> None:  # noqa: PLR0917
        data = content.encode(encoding) if isinstance(content, str) else content
        await self._fs.write(path=path, data=data)

    @_ends_run_on_vfs_error
    @_posix_file_errors
    async def append_file(self, path: str, content: str | bytes) -> None:  # noqa: PLR0917
        data = content.encode("utf-8") if isinstance(content, str) else content
        try:
            existing = await self._fs.read(path=path)
        except NotFoundError:
            existing = b""
        await self._fs.write(path=path, data=existing + data)

    @_ends_run_on_vfs_error
    @_posix_file_errors
    async def exists(self, path: str) -> bool:
        return await self._fs.exists(path=path)

    @_ends_run_on_vfs_error
    @_posix_file_errors
    async def is_file(self, path: str) -> bool:
        try:
            return not (await self._fs.stat(path=path)).is_dir
        except NotFoundError:
            return False

    @_ends_run_on_vfs_error
    @_posix_file_errors
    async def is_directory(self, path: str) -> bool:
        try:
            return (await self._fs.stat(path=path)).is_dir
        except NotFoundError:
            return False

    @_ends_run_on_vfs_error
    @_posix_file_errors
    async def readdir(self, path: str) -> list[str]:
        children = await self._fs.list(path=path)
        return [child.rstrip("/").rsplit("/", 1)[-1] for child in children]

    @_ends_run_on_vfs_error
    @_posix_file_errors
    async def mkdir(self, path: str, recursive: bool = False) -> None:  # noqa: ARG002, PLR0917
        await self._fs.mkdir(path=path)

    @_ends_run_on_vfs_error
    @_posix_file_errors
    async def rm(self, path: str, recursive: bool = False, force: bool = False) -> None:  # noqa: ARG002, PLR0917
        await self._fs.delete(path=path)

    @_ends_run_on_vfs_error
    @_posix_file_errors
    async def stat(self, path: str) -> FsStat:
        st = await self._fs.stat(path=path)
        return FsStat(is_file=not st.is_dir, is_directory=st.is_dir, size=st.size, mode=0o644)

    async def lstat(self, path: str) -> FsStat:
        # The VFS has no symbolic links, so every path is its own target.
        return await self.stat(path)

    async def cp(self, src: str, dest: str, recursive: bool = False) -> None:  # noqa: PLR0917
        """Copy content as POSIX ``cp`` does: write each source file's bytes to its destination.

        With ``recursive``, copy a directory's files under ``dest``.  Each step goes through
        this adapter's own methods, so an error names the path that step used.
        """
        if not (recursive and await self.is_directory(src)):
            await self.write_file(dest, await self.read_file_bytes(src))
            return
        for name in await self.readdir(src):
            await self.cp(f"{src.rstrip('/')}/{name}", f"{dest.rstrip('/')}/{name}", recursive=True)

    def resolve_path(self, base: str, path: str) -> str:  # noqa: PLR0917
        return resolve_path(path, cwd=base)

    async def realpath(self, path: str) -> str:
        return resolve_path(path, cwd="/")

    # --- operations above the floor (no VFS equivalent) -----------------------
    # Each is refused through the FS-port, which charges it against the budget.

    @_ends_run_on_vfs_error
    async def chmod(self, path: str, mode: int) -> None:  # noqa: ARG002, PLR0917
        self._unsupported(self._fs.chmod, path=path)

    @_ends_run_on_vfs_error
    async def symlink(self, target: str, link_path: str) -> None:  # noqa: ARG002, PLR0917
        self._unsupported(self._fs.symlink, path=link_path)

    @_ends_run_on_vfs_error
    async def link(self, existing_path: str, new_path: str) -> None:  # noqa: ARG002, PLR0917
        # A hard link, like a symbolic link, gives one file a second path, which the VFS has no way to hold.
        self._unsupported(self._fs.symlink, path=new_path)

    @_ends_run_on_vfs_error
    async def readlink(self, path: str) -> str:
        self._unsupported(self._fs.readlink, path=path)

    @_ends_run_on_vfs_error
    async def utimes(self, path: str, atime: float, mtime: float) -> None:  # noqa: ARG002, PLR0917
        self._unsupported(self._fs.utime, path=path)

    @staticmethod
    def _unsupported(port_method: _RefusingMethod, *, path: str) -> NoReturn:
        """Call ``port_method``, which charges the budget and raises, and report it to just-bash as unsupported."""
        try:
            port_method(path=path)
        except UnsupportedOperationError:
            raise _SandboxUnsupportedError(path) from None


_TRUNCATION_NOTICE = "{verb}: output truncated after {count} results; narrow the pattern or path\n"


def _option_words(arg: str, *, whole: bool) -> list[str]:
    """Return ``arg`` as one option, or its grouped short flags one by one (``-la`` is ``-l``, ``-a``)."""
    return [arg] if whole else [f"-{char}" for char in arg[1:]]


def _parse_options(
    args: list[str],
    *,
    verb: str,
    supported: tuple[str, ...] = (),
    no_ops: tuple[str, ...] = (),
    valued: tuple[str, ...] = (),
    combined: bool = True,
) -> tuple[set[str], dict[str, str], list[str]] | ExecResult:
    """Split ``args`` into supported flags, valued options, and operands, or refuse the command.

    ``combined`` expands grouped short flags (``-la`` is ``-l -a``); a valued option
    (``-name PATTERN``) consumes the next argument; ``--`` ends the options.  An option
    outside the table returns an exit-2 result naming the option and the accepted set, so
    the command never runs with an option it would ignore.
    """
    accepted = (*supported, *valued, *no_ops)
    flags: set[str] = set()
    values: dict[str, str] = {}
    operands: list[str] = []
    pending: str | None = None
    for index, arg in enumerate(args):
        if pending is not None:
            values[pending], pending = arg, None
        elif arg == "--":
            operands.extend(args[index + 1 :])
            break
        elif not arg.startswith("-") or arg == "-":
            operands.append(arg)
        elif arg in valued:
            pending = arg
        else:
            whole = arg in supported or arg in no_ops or arg.startswith("--") or not combined
            for option in _option_words(arg, whole=whole):
                if option in supported:
                    flags.add(option)
                elif option not in no_ops:
                    listed = ", ".join(accepted) or "none"
                    return ExecResult(
                        stderr=f"{verb}: unsupported option {option}; supported: {listed}\n", exit_code=2
                    )
    if pending is not None:
        return ExecResult(stderr=f"{verb}: option {pending} needs a value\n", exit_code=2)
    return flags, values, operands


def _with_lost_notices(stderr: str, *, notices: list[str]) -> str:
    """Return ``stderr`` with any truncation notice the run wrote but lost appended.

    just-bash 0.2.1 keeps only the last pipeline stage's stderr, while bash passes every
    stage's stderr through, so ``grep ... | wc -l`` would otherwise lose the notice.  A
    notice the script redirected (``2>/dev/null``) is restored too: the run cannot tell a
    redirected notice from a lost one, and truncation stays visible either way.
    """
    for notice in dict.fromkeys(notices):
        stderr += notice * max(notices.count(notice) - stderr.count(notice), 0)
    return stderr


def _listing_output(
    lines: list[str], *, verb: str, truncated: bool, diagnostics: RunDiagnostics, empty_exit: int
) -> ExecResult:
    """Return one page of a listing builtin's output, noting on stderr when more results exist.

    A truncated listing keeps the exit status it would have without truncation and sets
    the run's ``output_truncated``, since a pipeline hides stderr and exit statuses.
    """
    stderr = _note_truncation(verb, count=len(lines), diagnostics=diagnostics) if truncated else ""
    stdout = "".join(f"{line}\n" for line in lines)
    return ExecResult(stdout=stdout, stderr=stderr, exit_code=0 if lines else empty_exit)


def _note_truncation(verb: str, *, count: int, diagnostics: RunDiagnostics) -> str:
    """Record a truncation on the run's diagnostics and return its stderr notice."""
    diagnostics.output_truncated = True
    notice = _TRUNCATION_NOTICE.format(verb=verb, count=count)
    diagnostics.notices.append(notice)
    return notice


_OperandPage = tuple[list[str], str | None]
"""One page of an operand's result lines, and the cursor to its next page (``None`` at the end)."""


class _FetchPage(Protocol):
    """Fetch one page of an operand's result lines.

    Returns the page, or an ``ExecResult`` when the operand fails.
    """

    def __call__(
        self, operand: str, *, limit: int | None, cursor: str | None
    ) -> Awaitable[_OperandPage | ExecResult]: ...


async def _paged_operands(
    operands: list[str],
    *,
    verb: str,
    fetch: _FetchPage,
    ceiling: int | None,
    diagnostics: RunDiagnostics,
    empty_exit: int,
) -> ExecResult:
    """Return one builtin run over ``operands``, in operand order, under one ``max_result_items`` ceiling.

    ``fetch(operand, limit=..., cursor=...)`` returns one page of the operand's lines and the
    cursor to its next page, or an ``ExecResult`` when the operand fails.  The command keeps
    that result's stderr.  A ``ceiling`` of ``None`` means no limit.

    Each operand is read page by page, following its cursor, until it ends or the ceiling is
    filled.  The command writes at most ``ceiling`` results and at most one truncation notice.
    Once the ceiling is filled, each later operand is still fetched with a limit of one: its
    error is reported, and a result it has counts as truncation without being written.

    The exit status is the highest failed operand's status.  With no failure, it is 0 when any
    operand had a result and ``empty_exit`` otherwise.

    When a fetch raises or the run is cancelled, a truncation already found is recorded on the
    run's diagnostics before the error propagates, so the failed run still reports it.
    """
    shown: list[str] = []
    errors: list[str] = []
    error_exits: list[int] = []
    found = truncated = False
    try:
        for operand in operands:
            cursor = None
            while True:
                remaining = None if ceiling is None else ceiling - len(shown)
                page = await fetch(operand, limit=1 if remaining == 0 else remaining, cursor=cursor)
                if isinstance(page, ExecResult):
                    errors.append(page.stderr)
                    error_exits.append(page.exit_code)
                    break
                lines, cursor = page
                found = found or bool(lines)
                if remaining == 0:
                    truncated = truncated or bool(lines)
                    break
                shown.extend(lines)
                if cursor is None:
                    break
                if ceiling is not None and len(shown) >= ceiling:
                    truncated = True
                    break
    except BaseException:
        if truncated:
            _note_truncation(verb, count=len(shown), diagnostics=diagnostics)
        raise
    listing = _listing_output(shown, verb=verb, truncated=truncated, diagnostics=diagnostics, empty_exit=empty_exit)
    exit_code = max(error_exits, default=0 if found else empty_exit)
    return ExecResult(stdout=listing.stdout, stderr="".join(errors) + listing.stderr, exit_code=exit_code)


class _ContainedCommand:
    """Run one builtin so a per-file error it does not catch fails only that command.

    Many just-bash builtins catch only ``FileNotFoundError``; a denied or refused path or an
    unsupported operation escaping one would otherwise end the run.  The message has
    the form ``<command>: <path>: <reason>`` and the command exits 1.  A builtin that
    stops at the error loses the output of its later operands; one that catches the
    error itself (``cat``) goes on to them, as bash does.
    """

    def __init__(self, name: str, *, command: Any) -> None:
        self.name = name
        self._command = command

    async def execute(self, args: list[str], ctx: CommandContext) -> ExecResult:  # noqa: PLR0917
        try:
            return await self._command.execute(args, ctx)
        except (_SandboxDeniedError, _SandboxRefusedError) as exc:
            return ExecResult(stderr=f"{self.name}: {exc.filename}: {exc.strerror}\n", exit_code=1)


class _TouchCommand:
    """Replace bash ``touch``: create each missing file empty and leave an existing file unchanged.

    The VFS derives a file's modification time from its versions, so there is no time to set.
    ``-c`` skips a missing file, and ``-a`` and ``-m`` are accepted as no-ops.  Any other option,
    such as ``-d``, ``-t``, or ``-r``, exits 2.
    """

    def __init__(self, fs_port: FsPort, *, diagnostics: RunDiagnostics) -> None:
        self._fs = fs_port
        self._diagnostics = diagnostics

    @_ends_run_on_vfs_error
    async def execute(self, args: list[str], ctx: CommandContext) -> ExecResult:  # noqa: PLR0917
        parsed = _parse_options(args, verb="touch", supported=("-c",), no_ops=("-a", "-m"))
        if isinstance(parsed, ExecResult):
            return parsed
        flags, _values, operands = parsed
        if not operands:
            return ExecResult(stderr="touch: missing file operand\n", exit_code=1)
        errors: list[str] = []
        for operand in operands:
            path = resolve_path(operand, cwd=ctx.cwd)
            try:
                try:
                    await self._fs.stat(path=path)
                except NotFoundError:
                    if "-c" not in flags:
                        await self._fs.write(path=path, data=b"")
            except PermissionDeniedError:
                errors.append(f"touch: cannot touch '{operand}': Permission denied\n")
            except PathRefusedError as exc:
                errors.append(f"touch: cannot touch '{operand}': {exc}\n")
        return ExecResult(stderr="".join(errors), exit_code=1 if errors else 0)


class _LsCommand:
    """Replace bash ``ls`` with the ``ls`` verb of ``FsOperations``.

    ``-l`` is supported, and ``-1``, ``-a``, and ``-A`` are accepted as no-ops.  Any other option
    exits 2.  It always lists dot-named files.  With no operand, it lists the current directory.
    A path the principal may not read is reported as missing.  The listing is paged under the
    ``max_result_items`` ceiling.
    """

    def __init__(self, fs_ops: FsOperations, *, fs_port: FsPort, max_result_items: int | None) -> None:
        self._fs_ops = fs_ops
        self._diagnostics = fs_ops.diagnostics
        self._fs_port = fs_port
        self._ceiling = max_result_items

    @_ends_run_on_vfs_error
    async def execute(self, args: list[str], ctx: CommandContext) -> ExecResult:  # noqa: PLR0917
        parsed = _parse_options(args, verb="ls", supported=("-l",), no_ops=("-1", "-a", "-A"))
        if isinstance(parsed, ExecResult):
            return parsed
        flags, _values, operands = parsed
        cwd = ctx.cwd
        return await _paged_operands(
            operands or [cwd],
            verb="ls",
            fetch=lambda operand, *, limit, cursor: self._list(
                operand, path=resolve_path(operand, cwd=cwd), long="-l" in flags, limit=limit, cursor=cursor
            ),
            ceiling=self._ceiling,
            diagnostics=self._fs_ops.diagnostics,
            empty_exit=0,
        )

    async def _list(
        self, operand: str, *, path: str, long: bool, limit: int | None, cursor: str | None
    ) -> _OperandPage | ExecResult:
        # A path the principal may not read is reported like a missing one (InvisiblePruning).
        try:
            page = await self._fs_ops.ls(path, long=long, limit=limit, cursor=cursor)
            stat = None if page["items"] or cursor is not None else await self._fs_port.stat(path=path)
        except (NotFoundError, PermissionDeniedError):
            return ExecResult(stderr=f"ls: cannot access '{operand}': No such file or directory\n", exit_code=2)
        if stat is not None:
            return [f"- {stat.size} {operand}" if long else operand], None
        lines = [
            (f"d - {item['name']}" if item["is_dir"] else f"- {item['size']} {item['name']}") if long else item["name"]
            for item in page["items"]
        ]
        return lines, page["next_cursor"]


class _GrepCommand:
    """Replace bash ``grep`` with the ``grep`` verb of ``FsOperations``, which searches the VFS index.

    ``-r`` and ``-R`` are supported, and ``-n``, ``-H``, and ``-E`` are accepted as no-ops.  Any
    other option exits 2.  Output lines carry the path and, when known, the line number.

    With no path operand and without ``-r`` or ``-R``, it matches the lines of its standard input (none when
    nothing was piped) and never reaches the FS-port; the ``max_result_items`` ceiling still
    applies.  With ``-r`` or ``-R`` and no path operand, it searches the current directory.
    """

    def __init__(self, fs_ops: FsOperations, *, max_result_items: int | None) -> None:
        self._fs_ops = fs_ops
        self._diagnostics = fs_ops.diagnostics
        self._ceiling = max_result_items

    @_ends_run_on_vfs_error
    async def execute(self, args: list[str], ctx: CommandContext) -> ExecResult:  # noqa: PLR0917
        parsed = _parse_options(args, verb="grep", supported=("-r", "-R"), no_ops=("-n", "-H", "-E"))
        if isinstance(parsed, ExecResult):
            return parsed
        flags, _values, operands = parsed
        if not operands:
            return ExecResult(stderr="grep: missing pattern\n", exit_code=2)
        pattern, paths = operands[0], operands[1:]
        if not paths and not flags:
            return self._filter(pattern, stdin=ctx.stdin)
        cwd = ctx.cwd
        return await _paged_operands(
            paths or [cwd],
            verb="grep",
            fetch=lambda operand, *, limit, cursor: self._search(
                pattern, path=resolve_path(operand, cwd=cwd), limit=limit, cursor=cursor
            ),
            ceiling=self._ceiling,
            diagnostics=self._fs_ops.diagnostics,
            empty_exit=1,
        )

    def _filter(self, pattern: str, *, stdin: str) -> ExecResult:
        try:
            compiled = compile_line_regex(pattern)
        except RegexCompileError:
            return ExecResult(exit_code=1)
        matches = [line for line in stdin.splitlines() if compiled.search(line)]
        shown = matches if self._ceiling is None else matches[: self._ceiling]
        return _listing_output(
            shown, verb="grep", truncated=len(shown) < len(matches), diagnostics=self._fs_ops.diagnostics, empty_exit=1
        )

    async def _search(self, pattern: str, *, path: str, limit: int | None, cursor: str | None) -> _OperandPage:
        page = await self._fs_ops.grep(pattern, path, limit=limit, cursor=cursor)
        lines = [
            f"{item['path']}:{item['line_number']}:{item['match_context']}"
            if item.get("line_number") is not None
            else f"{item['path']}:{item['match_context']}"
            for item in page["items"]
        ]
        return lines, page["next_cursor"]


class _FindCommand:
    """Replace bash ``find`` with the ``find`` verb of ``FsOperations``.

    Only ``-name PATTERN`` is supported.  Any other option exits 2.  With no operand, it searches
    the current directory.
    """

    def __init__(self, fs_ops: FsOperations, *, max_result_items: int | None) -> None:
        self._fs_ops = fs_ops
        self._diagnostics = fs_ops.diagnostics
        self._ceiling = max_result_items

    @_ends_run_on_vfs_error
    async def execute(self, args: list[str], ctx: CommandContext) -> ExecResult:  # noqa: PLR0917
        parsed = _parse_options(args, verb="find", valued=("-name",), combined=False)
        if isinstance(parsed, ExecResult):
            return parsed
        _flags, values, operands = parsed
        cwd = ctx.cwd
        predicates = {"name": values["-name"]} if "-name" in values else {}

        async def find(operand: str, *, limit: int | None, cursor: str | None) -> _OperandPage:
            page = await self._fs_ops.find(resolve_path(operand, cwd=cwd), limit=limit, cursor=cursor, **predicates)
            return [item["path"] for item in page["items"]], page["next_cursor"]

        return await _paged_operands(
            operands or [cwd],
            verb="find",
            fetch=find,
            ceiling=self._ceiling,
            diagnostics=self._fs_ops.diagnostics,
            empty_exit=0,
        )


class _GlobCommand:
    """Add a ``glob`` command, which bash does not have, over the ``glob`` verb of ``FsOperations``.

    It takes one pattern and matches it under the current directory.  It ignores operands after
    the first and accepts no options.
    """

    def __init__(self, fs_ops: FsOperations, *, max_result_items: int | None) -> None:
        self._fs_ops = fs_ops
        self._diagnostics = fs_ops.diagnostics
        self._ceiling = max_result_items

    @_ends_run_on_vfs_error
    async def execute(self, args: list[str], ctx: CommandContext) -> ExecResult:  # noqa: PLR0917
        parsed = _parse_options(args, verb="glob")
        if isinstance(parsed, ExecResult):
            return parsed
        _flags, _values, operands = parsed
        if not operands:
            return ExecResult(stderr="glob: missing pattern\n", exit_code=2)

        async def glob(operand: str, *, limit: int | None, cursor: str | None) -> _OperandPage:
            page = await self._fs_ops.glob(operand, path=ctx.cwd, limit=limit, cursor=cursor)
            return [item["path"] for item in page["items"]], page["next_cursor"]

        return await _paged_operands(
            operands[:1],
            verb="glob",
            fetch=glob,
            ceiling=self._ceiling,
            diagnostics=self._fs_ops.diagnostics,
            empty_exit=1,
        )


class _MvCommand:
    """Replace bash ``mv`` with ``FsPort.move``.

    Relative operands resolve against the shell's current directory.  ``-f`` permits replacing an existing
    destination.  Any other option exits 2, and so does an argument count other than two.  A refused move
    (missing source, occupied or reserved destination, lost race, permission denial) exits 1 with a message,
    as in POSIX ``mv``.
    """

    def __init__(self, fs_port: FsPort, *, diagnostics: RunDiagnostics) -> None:
        self._fs = fs_port
        self._diagnostics = diagnostics

    @_ends_run_on_vfs_error
    async def execute(self, args: list[str], ctx: CommandContext) -> ExecResult:  # noqa: PLR0917
        replace = "-f" in args
        unsupported = [arg for arg in args if arg.startswith("-") and arg != "-f"]
        if unsupported:
            return ExecResult(stderr=f"mv: unsupported option {unsupported[0]}\n", exit_code=2)
        positional = [arg for arg in args if not arg.startswith("-")]
        if len(positional) != 2:
            return ExecResult(stderr="mv: expected SRC and DST\n", exit_code=2)
        cwd = ctx.cwd
        try:
            await self._fs.move(
                src=resolve_path(positional[0], cwd=cwd), dst=resolve_path(positional[1], cwd=cwd), replace=replace
            )
        except PathRefusedError as exc:
            return ExecResult(stderr=f"mv: {exc}\n", exit_code=1)
        except NotFoundError:
            return ExecResult(stderr=f"mv: cannot stat '{positional[0]}': No such file or directory\n", exit_code=1)
        except (DestinationExistsError, ConflictError, PermissionDeniedError) as exc:
            message = f"mv: cannot move '{positional[0]}' to '{positional[1]}': {sandbox_view(exc)}\n"
            return ExecResult(stderr=message, exit_code=1)
        return ExecResult(exit_code=0)


class JustBashExecutionProvider:
    """Execution provider that runs bash through just-bash over the governed VFS.

    Each ``execute`` builds a new ``Bash`` that mounts the FS-port adapter and the command
    overrides, so the provider keeps no state between calls.
    """

    async def execute(
        self,
        *,
        code: str,
        fs_ops: FsOperations,
        fs_port: Any,
        resource_limits: ResourceLimits,
    ) -> ExecutionResult:
        """Implement ``ExecutionProvider.execute`` for bash.

        The working directory starts at ``fs_port.cwd``, or ``/`` when the port has none.
        ``ls``, ``grep``, ``find``, ``glob``, ``mv``, and ``touch`` are replaced by commands over
        ``fs_ops`` and ``fs_port``; every other builtin reads and writes through the FS-port adapter.
        The provider does not re-enforce the operation budget or the read and write limits, which
        ``fs_ops`` and ``fs_port`` enforce.  It reads ``max_result_items`` to share one ceiling
        across the operands of ``ls``, ``grep``, and ``find``.  just-bash's own ``ExecutionLimits``
        (call depth, command and loop counts) apply with their library defaults.

        A script that exits non-zero returns a failed result with ``error_type="nonzero_exit"``.

        Raises:
            VFSError: The first VFS error that ended the run.  ``RunDiagnostics.stderr`` holds the
                stderr the run wrote before it, and any truncation notices.
            PermissionDeniedError: An input redirect (``< file``) names a denied path.
                ``RunDiagnostics.stderr`` holds only the denial and the truncation notices.
        """
        cwd = getattr(fs_port, "cwd", "/")
        adapter = _JustBashFs(fs_port, diagnostics=fs_ops.diagnostics)

        # commands= replaces the builtin registry rather than merging, so rebuild the full set
        # and override on top.  ls, grep, find, and glob route to the VFS search through
        # FsOperations, which charges the operation budget and surfaces a cold index.
        # Every builtin runs in _ContainedCommand, so a denied or refused path fails only that
        # command, even where the builtin catches only FileNotFoundError.
        registry = create_command_registry()
        registry["ls"] = _LsCommand(fs_ops, fs_port=fs_port, max_result_items=resource_limits.max_result_items)
        registry["grep"] = _GrepCommand(fs_ops, max_result_items=resource_limits.max_result_items)
        registry["find"] = _FindCommand(fs_ops, max_result_items=resource_limits.max_result_items)
        registry["glob"] = _GlobCommand(fs_ops, max_result_items=resource_limits.max_result_items)
        registry["mv"] = _MvCommand(fs_port, diagnostics=fs_ops.diagnostics)
        registry["touch"] = _TouchCommand(fs_port, diagnostics=fs_ops.diagnostics)
        contained = {name: _ContainedCommand(name, command=command) for name, command in registry.items()}

        shell = Bash(fs=adapter, cwd=cwd, commands=contained)
        # A VFS error ends the run as an ``ExitError`` (see ``_ends_run_on_vfs_error``), so
        # ``shell.exec`` returns the run's output; the recorded error is re-raised below for
        # ``vfs.execute``'s translation table.
        try:
            result = await shell.exec(code)
        except _SandboxDeniedError as exc:
            # just-bash reads an input redirect (``< file``) outside any command, so a denial
            # there escapes the shell with its output lost.
            message = f"bash: {exc.filename}: Permission denied\n"
            fs_ops.diagnostics.stderr = _with_lost_notices(message, notices=fs_ops.diagnostics.notices)
            raise PermissionDeniedError(f"Access denied to {exc.filename}") from None
        stderr = _with_lost_notices(result.stderr, notices=fs_ops.diagnostics.notices)
        if fs_ops.diagnostics.failure is not None:
            fs_ops.diagnostics.stderr = stderr
            raise fs_ops.diagnostics.failure
        if result.exit_code == 0:
            return ExecutionResult(success=True, output=result.stdout, stderr=stderr, exit_code=0)
        # Non-zero exit: the script ran but signalled failure. Surface the exit code
        # and stderr so the caller can diagnose it instead of seeing a false success.
        # (bash stderr references VFS paths only — the host filesystem is never exposed.)
        message = stderr.strip() or f"Command exited with status {result.exit_code}"
        return ExecutionResult(
            success=False,
            output=result.stdout,
            error_type="nonzero_exit",
            error_message=message,
            stderr=stderr,
            exit_code=result.exit_code,
        )

    def capabilities(self) -> ExecutionCapabilities:
        """Implement ``ExecutionProvider.capabilities``: async bash, tier ``just-bash``, no memory limit."""
        return ExecutionCapabilities(
            supports_async=True, language="bash", tier="just-bash", enforces_memory_limit=False
        )

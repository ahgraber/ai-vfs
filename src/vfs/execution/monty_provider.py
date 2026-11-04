"""Monty: run sandboxed Python over the VFS.

``vfs.execute(code, ..., provider_name="monty")`` runs ``code`` in pydantic-monty, a sandboxed
Python interpreter.  The code reads and writes VFS files with ``open``, ``pathlib``, and ``os``,
and can call the shell verbs (``cd``, ``pwd``, ``cat``, ``head``, ``tail``, ``ls``, ``grep``,
``find``, ``glob``, and ``write``) as functions.  Each file operation runs on behalf of the
calling principal, with that principal's permissions, and a write creates a version.  The code
cannot reach the host filesystem.

To use this provider, install the ``monty`` extra: ``pip install 'ai-vfs[monty]'``.

On success, ``ExecutionResult.output`` holds the value of the code's last expression.  A VFS
error that ends the run comes back as a failed result, and ``error_type`` names it (for example
``"permission_denied"``).  A syntax error, an uncaught Python exception, or a Monty timeout or
memory limit comes back as ``error_type="provider_error"``, with a message that names no host path.

Notes:
    Monty enforces ``ResourceLimits.timeout_seconds`` and ``max_memory_bytes``.  The VFS enforces
    the operation budget and the read, write, and result-count limits, for the shell verbs and for
    file operations through ``open``, ``pathlib``, and ``os``.

See Also:
    VFS.execute: run code with a provider.
    execution: sandboxed execution as a whole.
    just_bash_provider: run Bash over the VFS instead.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Any

from pydantic_monty import Monty, MontyError, MontyRuntimeError, ResourceLimits as MontyResourceLimits

from vfs.errors import VFSError

if TYPE_CHECKING:
    from vfs.execution.fs_ops import FsOperations
    from vfs.protocols.execution import ExecutionCapabilities, ExecutionResult, ResourceLimits

_log = logging.getLogger(__name__)

# Shell-wrapper names exposed to the sandbox; each must match an FsOperations field.
_SHELL_FUNCTION_NAMES = (
    "cd",
    "pwd",
    "cat",
    "head",
    "tail",
    "ls",
    "grep",
    "find",
    "glob",
    "write",
)


class MontyExecutionProvider:
    """Implement ``ExecutionProvider`` with pydantic-monty.

    The provider holds no state: each ``execute`` call builds its own ``Monty`` runner.
    """

    async def execute(
        self,
        *,
        code: str,
        fs_ops: FsOperations,
        fs_port: Any,
        resource_limits: ResourceLimits,
    ) -> ExecutionResult:
        """Implement ``ExecutionProvider.execute``.

        The ``fs_ops`` callables are the sandbox's shell-verb functions, and ``fs_port`` is its
        filesystem (``MontyVfsOS``).

        Raises:
            VFSError: a VFS error from either surface ended the run.  The original error is
                re-raised, so ``VFS.execute`` can map it to its ``error_type``.  A VFS error that
                the script caught, followed by an unrelated failure, does not raise.

        Notes:
            Syntax errors, uncaught exceptions, and Monty timeout and memory limits return
            ``ExecutionResult(success=False, error_type="provider_error")``.
        """
        from vfs.execution.monty_os import MontyVfsOS
        from vfs.execution.sandbox_errors import sandbox_view
        from vfs.protocols.execution import ExecutionResult

        # Shared sentinel: first VFS error raised by any fs_ops callable OR by the
        # native filesystem mount during this execution.
        _vfs_error: list[VFSError] = []  # list used as mutable cell for nonlocal capture

        external_functions = {
            name: _keeping_vfs_errors(getattr(fs_ops, name), errors=_vfs_error) for name in _SHELL_FUNCTION_NAMES
        }
        mount = MontyVfsOS(fs_port, loop=asyncio.get_running_loop(), error_sink=_vfs_error)
        limits = _monty_limits(resource_limits)

        runner = Monty(code)
        try:
            output = await runner.run_async(
                external_functions=external_functions,
                os=mount,
                limits=limits if limits else None,
            )
        except MontyRuntimeError as exc:
            # Retrieve Monty's terminating inner exception first — needed for
            # the correspondence check below regardless of whether _vfs_error is set.
            inner = exc.exception()
            if _vfs_error:
                # Check the most recent VFS error: the script ran on past any earlier one, so it
                # caught that one.
                captured = _vfs_error[-1]
                # Re-raise the original VFS error only when Monty's terminating
                # exception corresponds to it.  If the sandbox *caught* the VFS
                # error and later failed for an unrelated reason (e.g. NameError),
                # inner will be that unrelated exception; we must NOT re-raise the
                # captured VFS error in that case — the correct result is
                # error_type="internal_error" (or whatever the unrelated exception maps to).
                #
                # Correspondence criteria (any one sufficient):
                # 1. Identity — same object (unlikely given Monty's downcast, but handled).
                # 2. Type name — pydantic-monty downcasts custom exceptions to their
                #    nearest built-in; the class name is stable even after downcast.
                # 3. Message — string representation matches the sandbox view the script saw.
                corresponds = (
                    inner is captured
                    or type(inner).__name__ == type(captured).__name__
                    or str(inner) == str(sandbox_view(captured))
                )
                if corresponds:
                    raise captured from exc
                # Sentinel VFS error was caught by the sandbox code; Monty failed
                # for an unrelated reason.  Fall through to provider_error handling.
            # Monty-internal runtime error (sandbox timeout, memory, etc.)
            safe_msg = _safe_error_message(exc, inner=inner)
            _log.debug("Monty runtime error: %s", safe_msg)
            return ExecutionResult(success=False, error_type="provider_error", error_message=safe_msg)
        except MontyError as exc:
            # Syntax / type errors in the code string itself
            safe_msg = _safe_error_message(exc, inner=None)
            _log.debug("Monty error: %s", safe_msg)
            return ExecutionResult(success=False, error_type="provider_error", error_message=safe_msg)

        return ExecutionResult(success=True, output=output)

    def capabilities(self) -> ExecutionCapabilities:
        """Implement ``ExecutionProvider.capabilities``."""
        from vfs.protocols.execution import ExecutionCapabilities

        return ExecutionCapabilities(supports_async=True, language="python", tier="monty", enforces_memory_limit=True)


def _keeping_vfs_errors(fn: Any, *, errors: list[VFSError]) -> Any:
    """Wrap an FsOperations callable so every VFS error a wrapped call raises is appended to ``errors``.

    The sandbox sees the error's sandbox view instead.
    """
    from vfs.execution.sandbox_errors import sandbox_view

    # Monty downcasts a custom exception to its nearest built-in, and a VFSError subclass
    # that extends no built-in becomes a bare ``Exception``, so its type is lost.  Keep each
    # VFSError in ``errors`` and re-raise the last one after ``run_async`` fails, so
    # ``vfs.execute`` translates the real type.  Reading the type from MontyRuntimeError
    # alone cannot recover it.

    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except VFSError as exc:
            errors.append(exc)
            # Monty sees the sandbox view; the original is re-raised after the run.
            raise sandbox_view(exc) from None

    return wrapped


def _monty_limits(resource_limits: ResourceLimits) -> MontyResourceLimits:
    """Return the Monty limits for ``resource_limits``.

    Only timeout and memory map to Monty limits.  The shared OperationCounter and the
    FsOperations and SessionFsPort wrappers enforce the other ResourceLimits fields.
    """
    limits: MontyResourceLimits = {}
    if resource_limits.timeout_seconds is not None:
        limits["max_duration_secs"] = float(resource_limits.timeout_seconds)
    if resource_limits.max_memory_bytes is not None:
        limits["max_memory"] = int(resource_limits.max_memory_bytes)
    return limits


# Matches dotted internal module paths such as ``vfs.models.VersionMeta`` or
# ``vfs.errors.PermissionDeniedError``.  Replaced by the bare class name (last
# component) so the token remains informative but leaks no module structure.
_MODULE_PATH_RE = re.compile(r"\bvfs\.[\w.]+")

# Matches absolute host-path-like sequences — POSIX ``/a/b``, ``~/a``, or Windows
# ``C:\a`` — anchored at a non-word boundary so quoted (``'/etc/x'``), mid-token
# (``at=/etc/x``), and drive-letter paths are caught, not only whitespace-leading
# ones.  Replaced by ``<path>`` so no host filesystem detail leaks.
_HOST_PATH_RE = re.compile(r"(?<!\w)(?:[A-Za-z]:\\|~/|/)[\w.\-][\w./\\-]*")


def _safe_error_message(exc: MontyError, *, inner: Exception | None) -> str:
    """Return the message of a Monty error, with host paths and VFS module paths removed.

    The message is ``ExcType: message`` from ``inner`` when given, else ``str(exc)``.  Each
    absolute path (POSIX, ``~/``, or Windows drive) becomes ``<path>``, and each dotted ``vfs.``
    module path becomes its last component.  Whitespace runs collapse to one space.  An empty
    result becomes ``"Sandbox execution error"``.
    """
    raw = str(exc) if inner is None else f"{type(inner).__name__}: {inner}"
    msg = _HOST_PATH_RE.sub("<path>", raw)
    msg = " ".join(msg.split()) or "Sandbox execution error"
    msg = _MODULE_PATH_RE.sub(lambda m: m.group(0).rsplit(".", 1)[-1], msg)
    return msg

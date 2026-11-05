"""Execution protocol: the contract for a sandbox that runs code over the VFS, and the types it exchanges.

A provider implements :class:`ExecutionProvider`.  :meth:`VFS.execute` builds the file-system
surface for one run, calls the provider's ``execute``, and returns the provider's
:class:`ExecutionResult`, or one it builds from an error.  :class:`ResourceLimits` bounds the run,
and :class:`ExecutionCapabilities` tells a caller what the provider guarantees.

Start with :class:`ExecutionProvider`.

See Also:
    execution: the shipped providers and sandboxed execution as a whole.
    protocols.fs_port: the file system a provider mounts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from vfs.paging import DEFAULT_PAGE_SIZE


@dataclass(frozen=True, kw_only=True)
class ExecutionResult:
    """What one sandboxed run returned.

    ``success`` is ``True`` when the code ran to completion, and ``output`` holds its value:
    the final value of the code for Python, the standard output for Bash.  ``success`` is
    ``False`` when the run failed.  ``error_type`` then names the failure, and ``error_message``
    describes it with no host path or traceback.

    ``error_type`` is one of these values:

    - ``"timeout"``: the VFS's end-to-end time limit expired.  A run that exceeds its time limit
      gets this value or ``"provider_error"``, whichever limit fires first.
    - ``"permission_denied"``: the principal lacks a permission on a path the code used.
    - ``"not_found"``: the code used a file that does not exist.
    - ``"destination_exists"``: a move or copy named a destination that exists.
    - ``"conflict"``: a write lost a race with another writer, or a transaction failed in a
      way that a retry can fix.
    - ``"budget_exceeded"``: the run passed ``max_operations``, or it passed ``max_read_bytes``,
      ``max_write_bytes``, or ``max_result_items`` through the mounted file system, through
      ``grep`` on one file, or through a refused Bash directory listing.  The injected ``cat``,
      ``head``, ``tail``, and ``write`` verbs report an oversized read or write as a structured
      error, and the run continues.
    - ``"search_unavailable"``: a search could not run, because its index is cold or
      unavailable, or because it read its allowance of files without a match.
    - ``"unsupported"``: the code used an operation or a search type that the VFS or its store
      does not support.
    - ``"path_refused"``: the code did not catch a refusal of a well-formed path, such as a write
      into the trash.  ``error_message`` is fixed and names no path; a script that catches the
      refusal can read its reason.
    - ``"nonzero_exit"``: a Bash script exited with a non-zero status.  ``output`` holds its
      standard output and ``error_message`` its standard error.
    - ``"provider_error"``: the Python interpreter failed: a syntax error, an exception the code
      did not handle, or a time or memory limit hit inside the Monty sandbox.
    - ``"internal_error"``: an unexpected exception.  The message is generic.

    A provider can return another value for a failure of its own.

    ``stderr`` holds the run's standard error, on success as well as on failure.
    ``output_truncated`` is ``True`` when a command in the run returned fewer results than existed
    because of ``max_result_items`` and had no cursor to continue.  Check it, because a pipeline
    or a zero exit status can hide the truncation.
    ``exit_code`` is the script's exit status when the run ended because the script exited, ``0``
    included.  It is ``None`` when the run ended another way, such as a timeout or a VFS error, and
    for a provider whose scripts have no exit status, such as Monty.  A run that the VFS fails
    after the script exits, such as a refused Bash listing, keeps the exit status, so a failed
    result can carry ``exit_code=0``.

    Raises:
        ValueError: ``error_type`` is set on a successful result or missing from a failed one, or
            ``error_type`` is ``"nonzero_exit"`` and ``exit_code`` is ``None`` or ``0``.  A provider
            that builds such a result fails its run with ``error_type="internal_error"``.
    """

    success: bool
    output: Any = None
    error_type: str | None = None
    error_message: str | None = None
    stderr: str = ""
    output_truncated: bool = False
    exit_code: int | None = None

    def __post_init__(self) -> None:
        if self.success != (self.error_type is None):
            raise ValueError(
                f"a result with success={self.success} must {'not ' if self.success else ''}name an error_type; "
                f"got error_type={self.error_type!r}"
            )
        if self.error_type == "nonzero_exit" and not self.exit_code:
            raise ValueError(f"a nonzero_exit result needs a non-zero exit_code; got {self.exit_code!r}")


@dataclass(frozen=True, kw_only=True)
class ExecutionCapabilities:
    """What an execution provider guarantees, as :meth:`ExecutionProvider.capabilities` reports it.

    ``supports_async`` is ``True`` when the provider can await coroutines from external functions
    on the host event loop.  ``language`` names the language the provider runs, such as
    ``"python"`` or ``"bash"``.  ``tier`` is a short identifier of the provider, such as
    ``"monty"``.

    ``enforces_memory_limit`` is ``True`` when the provider enforces
    ``ResourceLimits.max_memory_bytes`` inside the sandbox.  It defaults to ``False``.  A caller
    that needs a memory bound checks it, because the VFS enforces every other limit for any
    provider.
    """

    supports_async: bool
    language: str
    tier: str
    enforces_memory_limit: bool = False


@dataclass(kw_only=True)
class ResourceLimits:
    """Limits on one sandboxed run.

    ``None`` removes the bound for ``max_memory_bytes``, ``max_read_bytes``, ``max_write_bytes``,
    and ``max_result_items``.

    - ``timeout_seconds`` (default 30): wall-clock time for the whole run.  :meth:`VFS.execute`
      enforces it and fails the run with ``error_type="timeout"``; a provider can also use it as
      an inner limit.  The ``timeout`` argument of ``VFS.execute`` overrides it for that outer
      check.
    - ``max_memory_bytes`` (default ``None``): memory the sandbox may use.  The provider enforces
      it, and only when ``ExecutionCapabilities.enforces_memory_limit`` is ``True``.  Monty
      enforces it; just-bash does not.
    - ``max_operations`` (default 1000): calls into the VFS.  One call to a shell verb and one
      file operation on the mounted file system each count as one operation, and the two share
      one count.  The VFS enforces it, and a call past the limit fails the run with
      ``error_type="budget_exceeded"``.
    - ``max_read_bytes`` (default ``None``): size of the file one direct read may return, for
      ``cat``, ``head``, ``tail``, ``grep`` on one file, and a read on the mounted file system.
      The VFS refuses a larger read.  The injected verbs return a structured error; the mounted
      file system raises ``ResourceLimitExceededError``, which ends the run with
      ``error_type="budget_exceeded"``.
    - ``max_write_bytes`` (default ``None``): size of the data one write may carry.  The VFS
      refuses a larger write and stores nothing.  The injected ``write`` returns a structured
      error; the mounted file system raises ``ResourceLimitExceededError``.
    - ``max_result_items`` (default ``DEFAULT_PAGE_SIZE``): items one call returns from the
      ``ls``, ``grep``, ``find``, and ``glob`` verbs, and from the matching Bash builtins.  A
      call with more items returns a page with a cursor, or sets
      ``ExecutionResult.output_truncated`` when it has no cursor.  A directory listing on the
      mounted file system with more entries fails with ``error_type="budget_exceeded"``.

    A call to ``VFS.execute`` without limits uses ``VFSConfig.default_timeout_seconds`` and
    ``VFSConfig.default_max_operations``, and the defaults above for the other fields.
    """

    timeout_seconds: float = 30.0
    max_memory_bytes: int | None = None
    max_operations: int = 1000
    max_read_bytes: int | None = None
    max_write_bytes: int | None = None
    max_result_items: int | None = DEFAULT_PAGE_SIZE


@runtime_checkable
class ExecutionProvider(Protocol):
    """Runs code in a sandbox over the VFS.

    :meth:`VFS.execute` creates a provider for each call, by name, and calls its ``execute`` once.
    The provider keeps no state between calls.  The protocol is structural: a class needs no base
    class, only the two methods, each taking its parameters by keyword.

    The VFS enforces permissions, the operation budget, and the read, write, and result-count
    limits through ``fs_ops`` and ``fs_port``, so a provider that reaches the VFS only through
    them needs no checks of its own.
    """

    async def execute(
        self,
        *,
        code: str,
        fs_ops: Any,
        fs_port: Any,
        resource_limits: ResourceLimits,
    ) -> ExecutionResult:
        """Run ``code`` in the sandbox and return the outcome.

        ``fs_ops`` is a :class:`FsOperations`, the shell verbs bound to the caller's session.
        ``fs_port`` is the :class:`FsPort` that the provider mounts as the sandbox's file
        system.  :meth:`VFS.execute` builds both, and they share one operation count.

        The method returns a failed :class:`ExecutionResult` for a failure inside the sandbox,
        such as a syntax error.  A VFS error that reaches the provider, such as a denied path, may
        propagate: :meth:`VFS.execute` then turns it into a failed result with a matching
        ``error_type``.  :meth:`VFS.execute` also enforces the end-to-end timeout with
        ``asyncio.wait_for``, so a provider needs no timeout of its own.
        """
        ...

    def capabilities(self) -> ExecutionCapabilities:
        """Return what this provider guarantees: its language, tier, and memory-limit enforcement."""
        ...

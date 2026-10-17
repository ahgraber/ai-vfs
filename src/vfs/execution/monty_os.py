"""Monty's filesystem, backed by the FS-port: sandboxed ``open``, ``pathlib``, and ``os`` calls run through the VFS.

The sandbox never sees the host filesystem.  Monty intercepts the script's file operations and
calls ``MontyVfsOS``, which passes each one to the async FS-port, so the VFS permission and audit
checks apply.

Monty calls these methods from a worker thread, not the host event-loop thread.  Each method
submits its coroutine to the host loop with ``asyncio.run_coroutine_threadsafe`` and blocks the
worker thread on the result.

A VFS error raised in a bridged call is stored in a shared list, and the script receives the
``sandbox_view`` of it.  Monty converts exceptions to built-in types, which loses the VFS error
type.  The provider re-raises the stored error after the run, so ``VFS.execute`` reports the
real ``error_type``.
"""

from __future__ import annotations

import asyncio
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from pydantic_monty import AbstractOS, MontyFileHandle, StatResult
from pydantic_monty.os_access import path_from_arg

from vfs.errors import NotFoundError, VFSError
from vfs.execution.sandbox_errors import sandbox_view

if TYPE_CHECKING:
    from vfs.protocols.fs_port import FsPort


class MontyVfsOS(AbstractOS):
    """Monty's ``AbstractOS`` over an ``FsPort``.

    ``error_sink`` receives the first VFS error raised in a bridged call.
    ``loop`` is the host event loop that runs the FS-port coroutines.
    """

    def __init__(
        self,
        fs_port: FsPort,
        *,
        loop: asyncio.AbstractEventLoop,
        error_sink: list[VFSError],
    ) -> None:
        self._fs = fs_port
        self._loop = loop
        self._error_sink = error_sink

    # --- sync→async bridge -----------------------------------------------------

    def _await(self, coro: Any) -> Any:
        """Run ``coro`` on the host loop and block the calling worker thread until it finishes.

        Raises:
            VFSError: the ``sandbox_view`` of the error ``coro`` raised.  The first such error is also
                appended to ``error_sink``.
        """
        try:
            return asyncio.run_coroutine_threadsafe(coro, self._loop).result()
        except VFSError as exc:
            if not self._error_sink:
                self._error_sink.append(exc)
            raise sandbox_view(exc) from None

    @staticmethod
    def _path(arg: PurePosixPath | MontyFileHandle) -> str:
        return str(path_from_arg(arg))

    # --- queries ---------------------------------------------------------------

    def path_exists(self, path: PurePosixPath) -> bool:
        """Return True if ``path`` is an existing VFS file or directory prefix."""
        return self._await(self._fs.exists(path=str(path)))

    def path_is_file(self, path: PurePosixPath) -> bool:
        """Return True if ``path`` is an existing VFS file."""
        if not self._await(self._fs.exists(path=str(path))):
            return False
        return not self._await(self._fs.stat(path=str(path))).is_dir

    def path_is_dir(self, path: PurePosixPath) -> bool:
        """Return True if ``path`` is an implicit VFS directory prefix."""
        if not self._await(self._fs.exists(path=str(path))):
            return False
        return self._await(self._fs.stat(path=str(path))).is_dir

    def path_is_symlink(self, path: PurePosixPath) -> bool:  # noqa: ARG002 — VFS has no symlinks
        """Return False: the VFS has no symbolic links."""
        return False

    def path_stat(self, path: PurePosixPath) -> StatResult:
        """Return a Monty ``StatResult`` for a VFS file or directory prefix."""
        st = self._await(self._fs.stat(path=str(path)))
        return StatResult.dir_stat() if st.is_dir else StatResult.file_stat(size=st.size)

    def path_iterdir(self, path: PurePosixPath) -> list[PurePosixPath]:
        """Return the immediate children under ``path``."""
        return [PurePosixPath(child) for child in self._await(self._fs.list(path=str(path)))]

    # --- reads -----------------------------------------------------------------

    def path_read_bytes(self, path: PurePosixPath | MontyFileHandle) -> bytes:
        """Return the current bytes of ``path``."""
        return self._await(self._fs.read(path=self._path(path)))

    def path_read_text(self, path: PurePosixPath | MontyFileHandle) -> str:
        """Return the current content of ``path`` decoded as UTF-8."""
        return self._await(self._fs.read(path=self._path(path))).decode("utf-8")

    # --- writes ----------------------------------------------------------------

    def path_write_bytes(self, path: PurePosixPath | MontyFileHandle, data: bytes) -> int:  # noqa: PLR0917
        """Write ``data`` to ``path`` (last-writer-wins); return the byte count."""
        self._await(self._fs.write(path=self._path(path), data=data))
        return len(data)

    def path_write_text(self, path: PurePosixPath | MontyFileHandle, data: str) -> int:  # noqa: PLR0917
        """Write ``data`` as UTF-8 to ``path``; return the character count."""
        encoded = data.encode("utf-8")
        self._await(self._fs.write(path=self._path(path), data=encoded))
        return len(data)

    def path_append_text(self, path: PurePosixPath | MontyFileHandle, data: str) -> int:  # noqa: PLR0917
        """Append UTF-8 ``data`` to ``path``; return the character count.

        Monty routes every write to a file opened with ``open(path, 'w')`` or ``'a'`` through
        append, after ``path_open`` has truncated or created the file.  The FS-port has no append
        operation, so this reads the whole file and writes it back with ``data`` added.
        """
        self._append(self._path(path), data=data.encode("utf-8"))
        return len(data)

    def path_append_bytes(self, path: PurePosixPath | MontyFileHandle, data: bytes) -> int:  # noqa: PLR0917
        """Append ``data`` bytes to ``path``; return the byte count."""
        self._append(self._path(path), data=data)
        return len(data)

    def _append(self, path: str, *, data: bytes) -> None:
        try:
            existing = self._await(self._fs.read(path=path))
        except NotFoundError:
            existing = b""
        self._await(self._fs.write(path=path, data=existing + data))

    def path_open(self, path: PurePosixPath, mode: str) -> MontyFileHandle:  # noqa: PLR0917
        """Apply the open-time effect of ``open(path, mode)`` and return the handle.

        Mode ``r`` checks that the file exists.  Mode ``w`` truncates the file, or creates it empty.
        Mode ``a`` creates the file empty when it is missing.

        Raises:
            FileNotFoundError: mode is ``r`` and no file exists at ``path``.
            PermissionDeniedError: the principal lacks the grant a mode needs.  Mode ``r`` needs ``read``.
                Mode ``w`` needs ``write``.  Mode ``a`` needs ``read``, and ``write`` when it creates the file.
        """
        handle = MontyFileHandle(str(path), mode)
        action = handle.mode[0]
        if action == "r":
            if not self._await(self._fs.exists(path=str(path))):
                raise FileNotFoundError(f"[Errno 2] No such file or directory: {str(path)!r}")
        elif action == "w":
            # 'w' truncates/creates at open time (POSIX open semantics).
            self._await(self._fs.write(path=str(path), data=b""))
        else:  # 'a' — create if missing, leave existing content untouched
            if not self._await(self._fs.exists(path=str(path))):
                self._await(self._fs.write(path=str(path), data=b""))
        return handle

    # --- mutating directory / namespace ops -----------------------------------

    def path_mkdir(self, path: PurePosixPath, parents: bool, exist_ok: bool) -> None:  # noqa: ARG002, PLR0917
        """Create nothing, because a directory exists only as the prefix of a file.

        Raises:
            PermissionDeniedError: the principal has no ``write`` grant on ``path``.
        """
        self._await(self._fs.mkdir(path=str(path)))

    def path_rmdir(self, path: PurePosixPath) -> None:  # noqa: ARG002 — directories are implicit
        """No-op: directories are implicit prefixes; removing one removes nothing."""

    def path_unlink(self, path: PurePosixPath) -> None:
        """Delete the file at ``path`` by adding a tombstone version."""
        self._await(self._fs.delete(path=str(path)))

    def path_rename(self, path: PurePosixPath, target: PurePosixPath) -> None:  # noqa: PLR0917
        """Rename without replacing an occupied destination.

        ``Path.rename`` is the sandbox's only rename verb: the interpreter provides no
        ``Path.replace``, ``os.rename`` or ``os.replace``.  The replacing form is reached
        through ``FsPort.move(replace=True)`` or ``mv -f`` instead.
        """
        self._await(self._fs.move(src=str(path), dst=str(target), replace=False))

    # --- path normalization ----------------------------------------------------

    def path_resolve(self, path: PurePosixPath) -> str:
        """Resolve ``path`` to an absolute POSIX path."""
        return self.path_absolute(path)

    def path_absolute(self, path: PurePosixPath) -> str:
        """Return ``path`` as an absolute POSIX path."""
        p = PurePosixPath(path)
        return str(p if p.is_absolute() else PurePosixPath("/") / p)

    # --- environment isolation -------------------------------------------------

    def getenv(self, key: str, default: str | None = None) -> str | None:  # noqa: ARG002, PLR0917
        """Return ``default``: the sandbox sees no host environment."""
        return default

    def get_environ(self) -> dict[str, str]:
        """Return an empty environment: the host environment is not exposed."""
        return {}

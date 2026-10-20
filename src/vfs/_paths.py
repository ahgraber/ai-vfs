"""Path helpers shared by the facade, the metadata stores, the access compilers and the sandbox."""

from __future__ import annotations

import posixpath

from vfs.errors import PathRefusedError


def require_canonical(path: str, *, name: str = "path") -> None:
    """Check that ``path`` is absolute and canonical.

    A canonical path has no ``.`` or ``..`` segments and no repeated slashes.
    One trailing ``/`` (directory form) is allowed, and the root ``/`` is canonical.

    Raises:
        ValueError: ``path`` is not absolute or not canonical.  The message names the argument as ``name``.
    """
    if not path.startswith("/"):
        raise ValueError(f"{name} must be absolute, got {path!r}")
    check = path[:-1] if (path.endswith("/") and path != "/") else path
    if check != posixpath.normpath(check):
        raise ValueError(f"{name} must be canonical (no '..' or '.' segments, no repeated slashes); got {path!r}")


def require_file_path(path: str, *, name: str = "path") -> None:
    """Check that ``path`` is canonical and names a file: it has no trailing ``/``.

    Raises:
        ValueError: ``path`` is not absolute or not canonical.  The message names the argument as ``name``.
        PathRefusedError: ``path`` ends in ``/``, so it names a directory.  The sandbox fails
            only the command that passed it.
    """
    require_canonical(path, name=name)
    if path.endswith("/"):
        raise PathRefusedError(f"{name} names a file, so it cannot end in a trailing '/'; got {path!r}")


TRASH_PREFIX = "/.trash/"
"""The reserved prefix that holds displaced files; it is also the trash root's directory form."""


def in_trash(path: str) -> bool:
    """Return whether ``path`` is the reserved trash prefix ``/.trash`` or below it."""
    return dir_prefix(path).startswith(TRASH_PREFIX)


def parent_key(directory: str) -> str:
    """Return the stored ``parent_path`` key for a directory: ``/src/`` and ``/src`` give ``/src``."""
    return directory.rstrip("/") or "/"


def dir_prefix(path: str) -> str:
    """Return ``path`` with a trailing slash, the form a segment-boundary prefix match compares against."""
    return path if path.endswith("/") else path + "/"

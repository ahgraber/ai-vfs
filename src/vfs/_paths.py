"""Path helpers shared by the facade, the metadata stores, the access compilers and the sandbox."""

from __future__ import annotations

import posixpath


def require_canonical(path: str, name: str = "path") -> None:
    """Reject paths that are not absolute or not in canonical form.

    A canonical path starts with ``/`` and, after stripping at most one trailing ``/``
    (the root ``/`` is exempt from stripping), equals ``posixpath.normpath(path)``.
    This accepts the root ``/``, bare absolute paths like ``/foo``, and directory-style
    paths like ``/foo/``.  It rejects paths with ``..``, ``.`` segments, or repeated
    slashes anywhere in the path.

    Raises ValueError, whose message names the argument as ``name``.
    """
    if not path.startswith("/"):
        raise ValueError(f"{name} must be absolute, got {path!r}")
    check = path[:-1] if (path.endswith("/") and path != "/") else path
    if check != posixpath.normpath(check):
        raise ValueError(f"{name} must be canonical (no '..' or '.' segments, no repeated slashes); got {path!r}")


def in_trash(path: str) -> bool:
    """Return whether ``path`` is the reserved trash prefix ``/.trash`` or below it."""
    return path == "/.trash" or path.startswith("/.trash/")


def parent_key(directory: str) -> str:
    """Return the stored ``parent_path`` key for a directory: ``/src/`` and ``/src`` give ``/src``."""
    return directory.rstrip("/") or "/"


def dir_prefix(path: str) -> str:
    """Return ``path`` with a trailing slash, the form a segment-boundary prefix match compares against."""
    return path if path.endswith("/") else path + "/"

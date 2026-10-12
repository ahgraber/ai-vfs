"""Path helpers shared by the facade, the metadata stores, the access compilers and the sandbox."""

from __future__ import annotations

import posixpath


def require_canonical(path: str, name: str = "path") -> None:
    """Reject a path that is not absolute or not canonical: no ``.`` or ``..`` segments, no repeated slashes.

    One trailing ``/`` is allowed (directory form), and the root ``/`` is canonical.
    Raises ``ValueError`` whose message names the argument as ``name``.
    """
    if not path.startswith("/"):
        raise ValueError(f"{name} must be absolute, got {path!r}")
    check = path[:-1] if (path.endswith("/") and path != "/") else path
    if check != posixpath.normpath(check):
        raise ValueError(f"{name} must be canonical (no '..' or '.' segments, no repeated slashes); got {path!r}")


TRASH_PREFIX = "/.trash/"
"""The reserved prefix that holds displaced files; it is also the trash root's directory form."""


def in_trash(path: str) -> bool:
    """Return whether ``path`` is the reserved trash prefix ``/.trash`` or below it."""
    return dir_prefix(path).startswith(TRASH_PREFIX)


class PathRefusedError(ValueError):
    """The VFS refusing an operation on well-formed paths for where they lie or what they name.

    Examples are a write into the trash, a move of a directory into itself, and a search scope
    that names a file; a malformed path or argument raises a plain ``ValueError``.  Callers see a ``ValueError``; the sandbox matches this
    subtype so that a refusal fails only its command, while any other ``ValueError``, such as
    one a store raises, ends the run.
    """


def parent_key(directory: str) -> str:
    """Return the stored ``parent_path`` key for a directory: ``/src/`` and ``/src`` give ``/src``."""
    return directory.rstrip("/") or "/"


def dir_prefix(path: str) -> str:
    """Return ``path`` with a trailing slash, the form a segment-boundary prefix match compares against."""
    return path if path.endswith("/") else path + "/"

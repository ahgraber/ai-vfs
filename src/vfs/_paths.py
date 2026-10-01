"""Path helpers shared by the facade, the metadata stores, the access compilers and the sandbox."""

from __future__ import annotations


def in_trash(path: str) -> bool:
    """Return whether ``path`` is the reserved trash prefix ``/.trash`` or below it."""
    return path == "/.trash" or path.startswith("/.trash/")


def parent_key(directory: str) -> str:
    """Return the stored ``parent_path`` key for a directory: ``/src/`` and ``/src`` give ``/src``."""
    return directory.rstrip("/") or "/"


def dir_prefix(path: str) -> str:
    """Return ``path`` with a trailing slash, the form a segment-boundary prefix match compares against."""
    return path if path.endswith("/") else path + "/"

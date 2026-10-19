"""Opaque GC paging cursors shared by the metadata stores and the garbage collector.

Cursors are JSON arrays, so they hold any id text and store in any text column (PostgreSQL
text rejects the NUL byte). A NUL-separated cursor is still read, so a stored sweep
checkpoint in that form resumes.
"""

from __future__ import annotations

from datetime import datetime
import json

from vfs._timestamps import parse_stored_utc


def _parts(cursor: str) -> list:
    if cursor.startswith("["):
        try:
            parts = json.loads(cursor)
        except json.JSONDecodeError as exc:
            raise ValueError("invalid GC cursor") from exc
        if not isinstance(parts, list):
            raise ValueError("invalid GC cursor")
        return parts
    return cursor.split("\0")


def format_file_gc_cursor(*, namespace_id: str, file_id: str) -> str:
    """Encode the position after one whole file."""
    return json.dumps([namespace_id, file_id])


def parse_file_gc_cursor(cursor: str) -> tuple[str, str]:
    """Decode a position after one whole file into ``(namespace_id, file_id)``."""
    parts = _parts(cursor)
    if len(parts) != 2:
        raise ValueError("invalid GC cursor")
    return str(parts[0]), str(parts[1])


def format_version_gc_cursor(*, namespace_id: str, file_id: str, version_number: int | None) -> str:
    """Encode a position inside ``file_id`` below ``version_number``, or after the whole file when None."""
    if version_number is None:
        return format_file_gc_cursor(namespace_id=namespace_id, file_id=file_id)
    return json.dumps([namespace_id, file_id, version_number])


def parse_version_gc_cursor(cursor: str | None) -> tuple[str | None, str | None, int | None]:
    """Decode a cursor into ``(namespace_id, file_id, below_version_number)``."""
    if cursor is None:
        return None, None, None
    parts = _parts(cursor)
    if len(parts) == 2 or (len(parts) == 3 and parts[2] in ("", None)):
        return str(parts[0]), str(parts[1]), None
    if len(parts) != 3:
        raise ValueError("invalid GC cursor")
    try:
        return str(parts[0]), str(parts[1]), int(parts[2])
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid GC cursor") from exc


def format_tier_gc_cursor(*, namespace_id: str, file_id: str, created_at: datetime, version_number: int) -> str:
    """Encode a tier-GC position inside ``file_id`` after the version ``(created_at, version_number)``."""
    return json.dumps([namespace_id, file_id, created_at.isoformat(), version_number])


def parse_tier_gc_cursor(cursor: str | None) -> tuple[str | None, tuple[datetime, int] | None]:
    """Split a tier-GC checkpoint into the last file's cursor and, when inside it, the position.

    ``[namespace_id, file_id]`` means that file is done; ``[namespace_id, file_id,
    created_at, version_number]`` means the sweep stopped inside it after that version.
    """
    if cursor is None:
        return None, None
    parts = _parts(cursor)
    if len(parts) == 2:
        return format_file_gc_cursor(namespace_id=parts[0], file_id=parts[1]), None
    if len(parts) != 4:
        raise ValueError("invalid tier GC cursor")
    namespace_id, file_id, created_at, version_number = parts
    return format_file_gc_cursor(namespace_id=namespace_id, file_id=file_id), (
        parse_stored_utc(created_at),
        int(version_number),
    )

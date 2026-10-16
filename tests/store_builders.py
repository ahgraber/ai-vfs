"""Model builders shared by the store and search test suites."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ulid import ULID

from vfs.models import FileMeta, VersionMeta


def utc_now() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


async def create_file(store: Any, *, ns: str, path: str) -> FileMeta:
    """Create the file row that versions attach to, before its first version."""
    now = utc_now()
    file_meta = FileMeta(
        namespace_id=ns,
        path=path,
        current_version_id="",
        current_version_number=0,
        created_at=now,
        updated_at=now,
    )
    await store.put_file(file=file_meta)
    return file_meta


def make_version(
    ns: str,
    *,
    file_id: str,
    num: int,
    content_hash: str = "h1",
    is_tombstone: bool = False,
    size: int = 4,
    created_by: str = "p1",
    search_meta: dict | None = None,
) -> VersionMeta:
    """Build a version row for ``file_id``; the caller persists it."""
    return VersionMeta(
        id=str(ULID()),
        file_id=file_id,
        namespace_id=ns,
        version_number=num,
        content_hash=content_hash,
        size=size,
        created_at=utc_now(),
        created_by=created_by,
        is_tombstone=is_tombstone,
        search_meta=search_meta or {},
    )

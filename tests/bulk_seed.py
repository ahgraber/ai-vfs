"""Bulk-insert files and their current versions into a relational metadata store.

Work-bound search tests need scopes of thousands of files; writing them one by one through
``VFS.write`` would dominate the test time.  :func:`seed_files` inserts the ``files`` and
``versions`` rows directly, optionally with an identity-current ``ready`` native index
artifact so the per-page freshness check passes.  The caller indexes each distinct
content's text itself (``NativeTextSearch.index_text``).
"""

from __future__ import annotations

from datetime import datetime, timezone
import posixpath
from typing import Any

import sqlalchemy as sa
from ulid import ULID

from vfs.models import SearchArtifact
from vfs.stores.schema import files, versions


async def seed_files(store: Any, *, namespace_id: str, paths_to_hashes: dict[str, str], indexed: bool) -> None:
    """Insert one live file per path whose single current version holds the given content hash.

    With ``indexed=True`` each version carries a ``ready`` artifact for the store's native
    capability under its serving profile.
    """
    now = datetime.now(timezone.utc)
    nts = store.native_text_search() if indexed else None
    file_rows, version_rows = [], []
    for path, content_hash in paths_to_hashes.items():
        file_id, version_id = str(ULID()), str(ULID())
        search_meta: dict[str, Any] = {}
        if nts is not None:
            search_meta[nts.provider_key] = SearchArtifact(
                status="ready",
                schema_version=1,
                provider_key=nts.provider_key,
                provider_version="2",
                params_hash=nts.params_hash,
                content_hash=content_hash,
                created_at=now,
                storage="external",
                artifact_ref=f"{nts.provider_key}:{nts.params_hash}:{content_hash}",
            ).to_dict()
        file_rows.append(
            {
                "id": file_id,
                "namespace_id": namespace_id,
                "path": path,
                "parent_path": posixpath.dirname(path) or "/",
                "current_version_id": version_id,
                "current_version_number": 1,
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
                "is_deleted": False,
            }
        )
        version_rows.append(
            {
                "id": version_id,
                "file_id": file_id,
                "namespace_id": namespace_id,
                "version_number": 1,
                "content_hash": content_hash,
                "size": 1,
                "created_at": now.isoformat(),
                "created_by": "seed",
                "is_tombstone": False,
                "search_meta": search_meta,
            }
        )
    async with store._operation():
        await store._db.execute(sa.insert(files), file_rows)
        await store._db.execute(sa.insert(versions), version_rows)

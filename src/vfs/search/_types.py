"""The file entry the VFS's built-in search matches against."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, kw_only=True)
class SearchMetaEntry:
    """Snapshot of one visible file version for a single search.

    Carries what the built-in search needs: ``content_hash`` for blob retrieval by
    immutable hash; ``size`` and ``updated_at`` for predicate evaluation.
    """

    path: str
    content_hash: str
    size: int
    updated_at: datetime
    version_number: int
    is_deleted: bool = False

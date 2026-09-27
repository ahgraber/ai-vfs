"""Garbage collector for version and blob cleanup."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import time
from typing import Sequence

from ulid import ULID

from vfs.config import VFSConfig
from vfs.models import FileMeta, GCResult, RetentionPolicy, RetentionTier, VersionMeta
from vfs.observability.audit import audit_gc_run
from vfs.paging import DEFAULT_PAGE_SIZE
from vfs.stores._gc_cursor import format_file_gc_cursor, parse_file_gc_cursor

#: The single sweep lease every ``GarbageCollector.run`` must hold (``GCSweepLease``).
_GC_LEASE_NAME = "gc:*"


def evaluate_tier_retention(
    versions: Sequence[VersionMeta],
    policy: RetentionPolicy,
    now: datetime,
    current_version_id: str | None = None,
) -> set[str]:
    """Return the set of version IDs that are reclaimable under the tier rules of *policy*.

    The *versions* sequence may arrive in any order; the function is deterministic
    regardless of enumeration order.  ``now`` is the reference time for age
    calculations and must be injected by the caller — no ``datetime.now()`` call
    is made here, keeping the function a pure unit-testable computation.

    Always-keep rules:

    * ``keep_first_version`` — the version with the smallest (created_at, version_number)
      is never returned as reclaimable.
    * ``keep_current_version`` — the version identified by *current_version_id* is never
      returned as reclaimable.

    Tier rules (applied only when ``policy.tiers`` is non-empty):

    * Tiers are evaluated newest-first (ascending ``max_age``).  The band for tier *i* is
      ``[prev_max_age, tier.max_age)``, where *prev_max_age* is 0 for tier 0 and the
      previous tier's ``max_age`` for tier *i > 0*.
    * Within a band with ``keep_every=None``: all versions are kept.
    * Within a band with ``keep_every`` set: versions are grouped into consecutive windows
      of width ``keep_every`` anchored at *now* (``window_index = floor(age / keep_every)``).
      For each window the version with the smallest *created_at* (then *version_number* as a
      tie-breaker) is the survivor; the rest are reclaimable.
    * Versions whose age >= the last tier's ``max_age`` are outside all tiers and reclaimable
      (subject to the always-keep rules above).

    When ``policy.tiers`` is empty, only the always-keep rules apply; every other version
    is reclaimable.
    """
    ordered = sorted(versions, key=lambda v: (v.created_at, v.version_number))
    windows = _TierWindows(policy, now, current_version_id, keep_first=True)
    return {version.id for version in ordered if windows.reclaimable(version)}


class _TierWindows:
    """Decide tier reclamation one version at a time, in ascending (created_at, version_number).

    In that order a version's age never grows, so each ``keep_every`` window is visited as
    one run and its survivor, the oldest version in it, is the first one seen. The state is
    one window key, which bounds memory whatever the length of the history.
    """

    def __init__(
        self,
        policy: RetentionPolicy,
        now: datetime,
        current_version_id: str | None,
        *,
        keep_first: bool,
    ) -> None:
        self._policy = policy
        self._now = now
        self._current_version_id = current_version_id
        self._first_pending = keep_first and policy.keep_first_version
        self._last_window: tuple[int, int] | None = None

    def reclaimable(self, version: VersionMeta) -> bool:
        """Return whether ``version`` is reclaimable; call in ascending order only."""
        keep = self._first_pending
        self._first_pending = False
        if self._policy.keep_current_version and version.id == self._current_version_id:
            keep = True
        if not self._policy.tiers:
            return not keep
        age = self._now - version.created_at
        previous_max_age = timedelta(0)
        for index, tier in enumerate(self._policy.tiers):
            if previous_max_age <= age < tier.max_age:
                if tier.keep_every is None:
                    return False
                window = (index, int(age.total_seconds() / tier.keep_every.total_seconds()))
                survivor = window != self._last_window
                self._last_window = window
                return not (keep or survivor)
            previous_max_age = tier.max_age
        # Older than the last tier: reclaimable unless an always-keep rule holds.
        return not keep


def _parse_tier_cursor(cursor: str | None) -> tuple[str | None, tuple[datetime, int] | None]:
    """Split a tier-GC checkpoint into the last file's cursor and, when inside it, the position.

    ``[namespace_id, file_id]`` means that file is done; ``[namespace_id, file_id,
    created_at, version_number]`` means the sweep stopped inside it after that version.
    """
    if cursor is None:
        return None, None
    parts = json.loads(cursor) if cursor.startswith("[") else cursor.split("\0")
    if len(parts) == 2:
        return format_file_gc_cursor(parts[0], parts[1]), None
    if len(parts) != 4:
        raise ValueError("invalid tier GC cursor")
    namespace_id, file_id, created_at, version_number = parts
    return format_file_gc_cursor(namespace_id, file_id), (datetime.fromisoformat(created_at), int(version_number))


class GarbageCollector:
    """Two-phase garbage collector: version GC then blob GC."""

    def __init__(self, meta_store, blob_store, config: VFSConfig) -> None:
        self._meta = meta_store
        self._blob = blob_store
        self._config = config
        # (name, owner, ttl) of the sweep lease while ``run`` holds it.
        self._lease: tuple[str, str, timedelta] | None = None
        self._lease_renewed_at = 0.0

    async def run(self, namespace_id: str | None = None) -> GCResult:
        """Run version GC then blob GC; return counts of reclaimed items.

        The version GC path is selected based on ``VFSConfig.retention_tiers``:

        * **Simple path** (default, ``retention_tiers`` is ``None``): calls
          ``_version_gc``, which applies ``max_recent_versions`` via
          ``list_reclaimable_versions``. Backward-compatible; existing deployments
          that rely only on ``retention_max_recent`` are unaffected.
        * **Tier path** (``retention_tiers`` is a non-empty list of tier dicts):
          calls ``_tier_version_gc`` with a ``RetentionPolicy`` built from both
          ``retention_tiers`` and ``retention_max_recent``.  Tier GC never reclaims
          tombstone versions; for deleted files the last content version is treated
          as current (over-retention, never loss).

        Per-namespace ``Namespace.retention_policy`` overrides are not yet wired
        (no ``get_namespace`` on the ``MetadataStore`` protocol); that is a future
        extension. The config-level policy applies uniformly to all namespaces.
        """
        try:
            import setproctitle

            setproctitle.setproctitle("ai-vfs: gc")
        except ModuleNotFoundError:
            pass

        # One lease for every sweep, whatever its namespace scope: each sweep also runs the
        # global blob phase, and the contract allows one sweep at a time across all replicas.
        lease_name = _GC_LEASE_NAME
        owner = str(ULID())
        lease_ttl = timedelta(seconds=self._config.gc_claim_ttl_seconds)
        if not await self._meta.acquire_gc_lease(lease_name, owner, lease_ttl):
            return GCResult(
                versions_reclaimed=0,
                blobs_reclaimed=0,
                skipped=True,
                reason="lease held",
            )

        self._lease = (lease_name, owner, lease_ttl)
        self._lease_renewed_at = time.monotonic()
        try:
            if self._config.retention_tiers:
                policy = RetentionPolicy(
                    max_recent_versions=self._config.retention_max_recent,
                    tiers=[RetentionTier.model_validate(d) for d in self._config.retention_tiers],
                )
                versions_reclaimed = await self._tier_version_gc(namespace_id, policy)
            else:
                versions_reclaimed = await self._version_gc(namespace_id)
            blobs_reclaimed = await self._blob_gc(owner, lease_name, lease_ttl)
            await audit_gc_run(
                self._meta,
                namespace_id=namespace_id,
                versions_reclaimed=versions_reclaimed,
                blobs_reclaimed=blobs_reclaimed,
                audit_log_enabled=self._config.audit_log_enabled,
            )
            return GCResult(
                versions_reclaimed=versions_reclaimed,
                blobs_reclaimed=blobs_reclaimed,
            )
        finally:
            self._lease = None
            await self._meta.release_gc_lease(lease_name, owner)

    async def _version_gc(self, namespace_id: str | None) -> int:
        policy = RetentionPolicy(
            max_recent_versions=self._config.retention_max_recent,
        )
        cursor_name = f"gc:{namespace_id or '*'}:versions"
        after = await self._meta.get_gc_cursor(cursor_name)
        count = 0
        while True:
            reclaimable, next_cursor = await self._meta.list_reclaimable_versions(
                policy,
                namespace_id,
                after=after,
                limit=self._config.gc_batch_size,
            )
            ids = [version.id for version in reclaimable]
            for offset in range(0, len(ids), self._config.gc_batch_size):
                await self._renew_lease_if_due("version")
                batch = ids[offset : offset + self._config.gc_batch_size]
                await self._meta.delete_versions(batch)
                count += len(batch)
            await self._meta.set_gc_cursor(cursor_name, next_cursor)
            await self._renew_lease_or_stop("version")
            if next_cursor is None:
                return count
            after = next_cursor

    async def _tier_version_gc(
        self,
        namespace_id: str | None,
        policy: RetentionPolicy,
        now: datetime | None = None,
    ) -> int:
        """Run tier-based version GC and return the count of versions deleted.

        Files come from :meth:`~vfs.protocols.metadata.MetadataStore.list_files_for_gc` and
        each file's history from :meth:`~vfs.protocols.metadata.MetadataStore.iter_versions_for_gc`,
        evaluated as a stream with the injected *now*. A unit reads at most ``gc_batch_size``
        versions, deletes the reclaimable ones among them, and records its position, so the
        work per unit is bounded even inside one long history, and an interrupted sweep
        resumes inside the file it stopped in. A resumed file starts a fresh window, which
        can only keep more versions, never fewer.
        """
        if now is None:
            now = datetime.now(timezone.utc)
        cursor_name = f"gc:{namespace_id or '*'}:tier-versions"
        files_after, resume_position = _parse_tier_cursor(await self._meta.get_gc_cursor(cursor_name))
        count = 0
        if resume_position is not None:
            resumed = await self._meta.get_file_by_id(parse_file_gc_cursor(files_after)[1])
            if resumed is not None:
                count += await self._tier_gc_file(resumed, policy, now, cursor_name, resume_position)
        while True:
            page, next_files = await self._meta.list_files_for_gc(
                namespace_id, after=files_after, limit=self._config.gc_batch_size
            )
            for file_meta in page:
                count += await self._tier_gc_file(file_meta, policy, now, cursor_name, None)
            await self._renew_lease_or_stop("version")
            if next_files is None:
                await self._meta.set_gc_cursor(cursor_name, None)
                return count
            files_after = next_files

    async def _tier_gc_file(
        self,
        file_meta: FileMeta,
        policy: RetentionPolicy,
        now: datetime,
        cursor_name: str,
        after: tuple[datetime, int] | None,
    ) -> int:
        """Reclaim one file's history in units of at most ``gc_batch_size`` versions read."""
        file_cursor = format_file_gc_cursor(file_meta.namespace_id, file_meta.id)
        windows = _TierWindows(
            policy,
            now,
            await self._newest_content_version_id(file_meta.id),
            keep_first=after is None,
        )
        pending: list[str] = []
        read = 0
        deleted = 0
        async for version in self._meta.iter_versions_for_gc(file_meta.namespace_id, file_meta.id, after=after):
            read += 1
            if windows.reclaimable(version):
                pending.append(version.id)
            if read == self._config.gc_batch_size:
                await self._renew_lease_if_due("version")
                await self._meta.delete_versions(pending)
                deleted += len(pending)
                pending, read = [], 0
                position = [
                    file_meta.namespace_id,
                    file_meta.id,
                    version.created_at.isoformat(),
                    version.version_number,
                ]
                await self._meta.set_gc_cursor(cursor_name, json.dumps(position))
        await self._renew_lease_if_due("version")
        await self._meta.delete_versions(pending)
        await self._meta.set_gc_cursor(cursor_name, file_cursor)
        return deleted + len(pending)

    async def _newest_content_version_id(self, file_id: str) -> str | None:
        """Return the newest non-tombstone version, which tier GC always keeps as current."""
        after = None
        while True:
            page, has_more = await self._meta.list_versions(file_id, after=after, limit=DEFAULT_PAGE_SIZE)
            for version in page:
                if not version.is_tombstone:
                    return version.id
            if not has_more:
                return None
            after = page[-1].version_number

    async def _renew_lease_or_stop(self, phase: str) -> None:
        """Renew the sweep lease after a batch; stop the sweep if another replica may hold it.

        A no-op when no sweep lease is held, which is the case when a phase is driven
        directly rather than through :meth:`run`.
        """
        if self._lease is None:
            return
        name, owner, ttl = self._lease
        if not await self._meta.renew_gc_lease(name, owner, ttl):
            raise RuntimeError(f"GC lease expired during {phase} sweep")
        self._lease_renewed_at = time.monotonic()

    async def _renew_lease_if_due(self, phase: str) -> None:
        """Renew the sweep lease once a third of its lifetime has passed since the last renewal.

        Called before each unit of work inside a page, so a page that runs longer than the
        lease never lets a second replica start sweeping while this one continues.
        """
        if self._lease is None:
            return
        if time.monotonic() - self._lease_renewed_at >= self._lease[2].total_seconds() / 3:
            await self._renew_lease_or_stop(phase)

    async def _blob_gc(self, owner: str, lease_name: str, lease_ttl: timedelta) -> int:
        """Sweep registry-selected orphaned blobs under durable reclaim fences."""
        nts = self._meta.native_text_search()
        count = 0
        cursor_name = f"{lease_name}:blobs"
        after = await self._meta.get_gc_cursor(cursor_name)
        grace = timedelta(seconds=self._config.gc_blob_grace_seconds)
        claim_ttl = timedelta(seconds=self._config.gc_claim_ttl_seconds)
        while True:
            candidates = await self._meta.list_reclaimable_blobs(
                grace,
                after=after,
                limit=self._config.gc_batch_size,
            )
            if not candidates:
                await self._meta.set_gc_cursor(cursor_name, None)
                return count
            for content_hash in candidates:
                await self._renew_lease_if_due("blob")
                claimed = await self._meta.claim_blob_for_reclaim(
                    content_hash,
                    owner,
                    claim_ttl,
                    grace=grace,
                )
                if not claimed:
                    continue
                if await self._meta.has_version_references(content_hash):
                    await self._meta.clear_reclaim(content_hash, owner)
                    continue
                if not await self._meta.verify_and_renew_reclaim(content_hash, owner, claim_ttl):
                    continue
                try:
                    await asyncio.wait_for(
                        self._blob.delete(content_hash),
                        timeout=self._config.gc_blob_delete_timeout_seconds,
                    )
                except TimeoutError:
                    continue
                # Text goes only after the bytes, so a hash abandoned at any earlier step keeps
                # its text; a copy or rollback that finds the bytes also finds the text. The
                # fence check and the delete share a transaction: on a transactional store the
                # renewed fence row stays locked until the delete commits, so a writer cannot
                # take the hash in between, however long this worker stalls.
                if nts is not None:
                    async with self._meta.transaction():
                        if not await self._meta.verify_and_renew_reclaim(content_hash, owner, claim_ttl):
                            continue
                        await nts.delete_text_artifacts([content_hash], [])
                if await self._meta.delete_blob_row_if_owner(content_hash, owner):
                    count += 1
            after = candidates[-1]
            await self._meta.set_gc_cursor(cursor_name, after)
            await self._renew_lease_or_stop("blob")
            if len(candidates) < self._config.gc_batch_size:
                await self._meta.set_gc_cursor(cursor_name, None)
                return count

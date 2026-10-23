"""Garbage collection: reclaim old versions and unreferenced blobs.

A sweep does two things, in this order.  It deletes file versions that the retention policy
does not keep, and then it deletes blobs that no version references.  The ``models`` page
describes the retention rules (:class:`RetentionPolicy` and :class:`RetentionTier`).  Set
``retention_max_recent`` in :class:`VFSConfig` to keep the newest N versions of each file.  Set
``retention_tiers`` to thin older versions by age instead.

Call :meth:`VFS.run_gc` to run a sweep, for all namespaces or for one with ``namespace_id``.  It
returns a :class:`GCResult` with ``versions_reclaimed`` and ``blobs_reclaimed``.  The version phase
covers only the namespace you name, but the blob phase always covers every namespace, because a
blob can be shared.  When another replica holds the sweep lease, the call changes nothing and
returns a result with ``skipped=True`` and ``reason="lease held"``.

Three properties let a sweep run on a live system:

- A blob is reclaimable only when no version references it and it has gone untouched for
  ``gc_blob_grace_seconds`` (default 86400, one day).  A blob that a writer has just stored is not
  reclaimed before the writer publishes its version.
- One sweep runs at a time across all replicas.  A sweep holds a lease for
  ``gc_claim_ttl_seconds`` (default 300) and renews it as it works.  If the sweep cannot renew the
  lease, it stops with a ``RuntimeError``.
- A sweep saves its position in the metadata store after each batch of ``gc_batch_size`` items
  (default 1000), so an interrupted sweep resumes where it stopped.

Notes:
    GC deletes data for good.  A deleted version cannot be read or rolled back to.

See Also:
    VFS.run_gc: run a sweep.
    GCResult: the counts a sweep reports.
    models: the retention rules.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import time
from typing import Sequence

import setproctitle
from ulid import ULID

from vfs.config import VFSConfig
from vfs.models import FileMeta, GCResult, RetentionPolicy, RetentionTier, VersionMeta
from vfs.observability.audit import audit_gc_run
from vfs.paging import DEFAULT_PAGE_SIZE
from vfs.protocols.search import NativeTextSearch
from vfs.stores._gc_cursor import (
    format_file_gc_cursor,
    format_tier_gc_cursor,
    parse_file_gc_cursor,
    parse_tier_gc_cursor,
)

#: The single sweep lease every ``GarbageCollector.run`` must hold.
_GC_LEASE_NAME = "gc:*"


def evaluate_tier_retention(
    versions: Sequence[VersionMeta],
    *,
    policy: RetentionPolicy,
    now: datetime,
    current_version_id: str | None = None,
) -> set[str]:
    """Return the IDs of the versions that ``policy`` makes reclaimable at time ``now``.

    ``versions`` may arrive in any order.  ``now`` is the reference time for each version's age.
    ``current_version_id`` names the file's current version, which is always kept.  With no
    tiers in ``policy``, every version that an always-keep rule does not keep is reclaimable.
    When ``policy.keep_first_version`` is set, the version with the smallest ``(created_at, version_number)``
    is kept.

    See Also:
        RetentionPolicy: the tier and always-keep rules.
    """
    ordered = sorted(versions, key=lambda v: (v.created_at, v.version_number))
    windows = _TierWindows(policy, now=now, current_version_id=current_version_id, keep_first=True)
    return {version.id for version in ordered if windows.reclaimable(version)}


class _TierWindows:
    """Decide tier reclamation one version at a time, in ascending (created_at, version_number).

    In that order a version's age never grows, so each ``keep_every`` window is visited as
    one run and its survivor, the oldest version in it, is the first one seen.  The state is
    one window key, which bounds memory whatever the length of the history.

    With ``keep_first`` and ``policy.keep_first_version``, the first version passed to
    ``reclaimable`` is kept.  A caller that resumes mid-history passes ``keep_first=False``.
    """

    def __init__(
        self,
        policy: RetentionPolicy,
        *,
        now: datetime,
        current_version_id: str | None,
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
        if version.id == self._current_version_id:
            keep = True
        if not self._policy.tiers:
            return not keep
        # A version dated after the sweep (a writer clock ahead of this one) counts as age zero.
        age = max(self._now - version.created_at, timedelta(0))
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


class GarbageCollector:
    """Two-phase garbage collector: version GC, then blob GC.

    Construct it with a metadata store, a blob store, and a ``VFSConfig``.  Call ``run`` to sweep.
    """

    def __init__(self, meta_store, *, blob_store, config: VFSConfig) -> None:
        self._meta = meta_store
        self._blob = blob_store
        self._config = config
        # (name, owner, ttl) of the sweep lease while ``run`` holds it.
        self._lease: tuple[str, str, timedelta] | None = None
        self._lease_renewed_at = 0.0

    async def run(self, namespace_id: str | None = None) -> GCResult:
        """Run one GC sweep: reclaim old versions, then unreferenced blobs, and return the counts.

        The sweep holds the global GC lease for its whole run.  When another sweep holds it, the call
        returns at once with ``skipped=True`` and ``reason="lease held"``.

        ``namespace_id`` limits the version phase to one namespace; ``None`` sweeps every namespace.
        The blob phase always covers the whole store.

        ``VFSConfig.retention_tiers`` selects the version policy.  Without tiers, each file keeps its
        ``retention_max_recent`` newest versions.  With tiers, each file keeps the versions the tier
        windows select.  Tier GC never reclaims a tombstone, and for a deleted file it treats the last
        content version as current.  The policy applies to every namespace; ``Namespace.retention_policy``
        is not read.
        """
        setproctitle.setproctitle("ai-vfs: gc")

        # One lease for every sweep, whatever its namespace scope: each sweep also runs the
        # global blob phase, and only one sweep may run at a time across all replicas.
        owner = str(ULID())
        lease_ttl = timedelta(seconds=self._config.gc_claim_ttl_seconds)
        if not await self._meta.acquire_gc_lease(key=_GC_LEASE_NAME, owner=owner, ttl=lease_ttl):
            return GCResult(
                versions_reclaimed=0,
                blobs_reclaimed=0,
                skipped=True,
                reason="lease held",
            )

        self._lease = (_GC_LEASE_NAME, owner, lease_ttl)
        self._lease_renewed_at = time.monotonic()
        try:
            if self._config.retention_tiers:
                policy = RetentionPolicy(tiers=[RetentionTier.model_validate(d) for d in self._config.retention_tiers])
                versions_reclaimed = await self._tier_version_gc(namespace_id, policy=policy)
            else:
                versions_reclaimed = await self._version_gc(namespace_id)
            blobs_reclaimed = await self._blob_gc(owner)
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
            await self._meta.release_gc_lease(key=_GC_LEASE_NAME, owner=owner)

    async def _version_gc(self, namespace_id: str | None) -> int:
        policy = RetentionPolicy(
            max_recent_versions=self._config.retention_max_recent,
        )
        cursor_name = f"gc:{namespace_id or '*'}:versions"
        after = await self._meta.get_gc_cursor(key=cursor_name)
        count = 0
        while True:
            reclaimable, next_cursor = await self._meta.list_reclaimable_versions(
                policy=policy,
                namespace_id=namespace_id,
                after=after,
                limit=self._config.gc_batch_size,
            )
            ids = [version.id for version in reclaimable]
            for offset in range(0, len(ids), self._config.gc_batch_size):
                await self._renew_lease_if_due("version")
                batch = ids[offset : offset + self._config.gc_batch_size]
                count += await self._meta.delete_versions(version_ids=batch)
            await self._meta.set_gc_cursor(key=cursor_name, cursor=next_cursor)
            await self._renew_lease_or_stop("version")
            if next_cursor is None:
                return count
            after = next_cursor

    async def _tier_version_gc(
        self,
        namespace_id: str | None,
        *,
        policy: RetentionPolicy,
        now: datetime | None = None,
    ) -> int:
        """Delete the versions that tier ``policy`` makes reclaimable, and return how many.

        Files come from ``MetadataStore.list_files_for_gc`` and each file's history from
        ``MetadataStore.iter_versions_for_gc``.  ``now`` defaults to the current UTC time.  A unit
        reads at most ``gc_batch_size`` versions, deletes the reclaimable ones among them, and
        records its position, so the work per unit is bounded even inside one long history, and an
        interrupted sweep resumes inside the file it stopped in.  A resumed file starts a fresh
        window, which can only keep more versions, never fewer.
        """
        if now is None:
            now = datetime.now(timezone.utc)
        cursor_name = f"gc:{namespace_id or '*'}:tier-versions"
        files_after, resume_position = parse_tier_gc_cursor(await self._meta.get_gc_cursor(key=cursor_name))
        count = 0
        if resume_position is not None:
            resumed = await self._meta.get_file_by_id(file_id=parse_file_gc_cursor(files_after)[1])
            if resumed is not None:
                count += await self._tier_gc_file(
                    resumed, policy=policy, now=now, cursor_name=cursor_name, after=resume_position
                )
        while True:
            page, next_files = await self._meta.list_files_for_gc(
                namespace_id=namespace_id, after=files_after, limit=self._config.gc_batch_size
            )
            for file_meta in page:
                count += await self._tier_gc_file(
                    file_meta, policy=policy, now=now, cursor_name=cursor_name, after=None
                )
            await self._renew_lease_or_stop("version")
            if next_files is None:
                await self._meta.set_gc_cursor(key=cursor_name, cursor=None)
                return count
            files_after = next_files

    async def _tier_gc_file(
        self,
        file_meta: FileMeta,
        *,
        policy: RetentionPolicy,
        now: datetime,
        cursor_name: str,
        after: tuple[datetime, int] | None,
    ) -> int:
        """Reclaim one file's history in units of at most ``gc_batch_size`` versions read."""
        file_cursor = format_file_gc_cursor(namespace_id=file_meta.namespace_id, file_id=file_meta.id)
        windows = _TierWindows(
            policy,
            now=now,
            current_version_id=await self._newest_content_version_id(file_meta.id),
            keep_first=after is None,
        )
        pending: list[str] = []
        read = 0
        deleted = 0
        async for version in self._meta.iter_versions_for_gc(
            namespace_id=file_meta.namespace_id, file_id=file_meta.id, after=after
        ):
            read += 1
            if windows.reclaimable(version):
                pending.append(version.id)
            if read == self._config.gc_batch_size:
                await self._renew_lease_if_due("version")
                deleted += await self._meta.delete_versions(version_ids=pending)
                pending, read = [], 0
                position = format_tier_gc_cursor(
                    namespace_id=file_meta.namespace_id,
                    file_id=file_meta.id,
                    created_at=version.created_at,
                    version_number=version.version_number,
                )
                await self._meta.set_gc_cursor(key=cursor_name, cursor=position)
        await self._renew_lease_if_due("version")
        deleted += await self._meta.delete_versions(version_ids=pending)
        await self._meta.set_gc_cursor(key=cursor_name, cursor=file_cursor)
        return deleted

    async def _newest_content_version_id(self, file_id: str) -> str | None:
        """Return the newest non-tombstone version, which tier GC always keeps as current."""
        after = None
        while True:
            page, has_more = await self._meta.list_versions(file_id=file_id, after=after, limit=DEFAULT_PAGE_SIZE)
            for version in page:
                if not version.is_tombstone:
                    return version.id
            if not has_more:
                return None
            after = page[-1].version_number

    async def _renew_lease_or_stop(self, phase: str) -> None:
        """Renew the sweep lease after a batch.

        Does nothing when no sweep lease is held, which is the case when a phase is driven
        directly rather than through ``run``.

        Raises:
            RuntimeError: the renewal fails, so another replica may hold the lease.
        """
        if self._lease is None:
            return
        name, owner, ttl = self._lease
        if not await self._meta.renew_gc_lease(key=name, owner=owner, ttl=ttl):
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

    async def _blob_gc(self, owner: str) -> int:
        """Delete unreferenced blobs older than ``gc_blob_grace_seconds``, and return how many were deleted.

        ``owner`` is the sweep's lease owner; it also owns each candidate's reclaim claim.  A
        candidate is skipped when its claim fails, when it has a version reference after the claim
        (the claim is then cleared), when the claim cannot be renewed, or when the byte delete exceeds
        ``gc_blob_delete_timeout_seconds``.  When the metadata store has native text search, the
        sweep renews the claim again and deletes the text artifacts; if that renewal fails, the bytes
        are already deleted and the blob row stays for a later sweep.  A blob counts only when
        ``delete_blob_row_if_owner`` returns true.
        """
        nts = self._meta.native_text_search()
        count = 0
        cursor_name = f"{_GC_LEASE_NAME}:blobs"
        after = await self._meta.get_gc_cursor(key=cursor_name)
        grace = timedelta(seconds=self._config.gc_blob_grace_seconds)
        claim_ttl = timedelta(seconds=self._config.gc_claim_ttl_seconds)
        while True:
            candidates = await self._meta.list_reclaimable_blobs(
                grace=grace,
                after=after,
                limit=self._config.gc_batch_size,
            )
            if not candidates:
                await self._meta.set_gc_cursor(key=cursor_name, cursor=None)
                return count
            for content_hash in candidates:
                await self._renew_lease_if_due("blob")
                if await self._reclaim_blob(content_hash, owner=owner, grace=grace, claim_ttl=claim_ttl, nts=nts):
                    count += 1
            after = candidates[-1]
            await self._meta.set_gc_cursor(key=cursor_name, cursor=after)
            await self._renew_lease_or_stop("blob")
            if len(candidates) < self._config.gc_batch_size:
                await self._meta.set_gc_cursor(key=cursor_name, cursor=None)
                return count

    async def _reclaim_blob(
        self,
        content_hash: str,
        *,
        owner: str,
        grace: timedelta,
        claim_ttl: timedelta,
        nts: NativeTextSearch | None,
    ) -> bool:
        """Claim, check, and delete one candidate blob; return whether its blob row was deleted."""
        claimed = await self._meta.claim_blob_for_reclaim(
            content_hash=content_hash,
            owner=owner,
            ttl=claim_ttl,
            grace=grace,
        )
        if not claimed:
            return False
        if await self._meta.has_version_references(content_hash=content_hash):
            await self._meta.clear_reclaim(content_hash=content_hash, owner=owner)
            return False
        if not await self._meta.verify_and_renew_reclaim(content_hash=content_hash, owner=owner, ttl=claim_ttl):
            return False
        try:
            await asyncio.wait_for(
                self._blob.delete(content_hash=content_hash),
                timeout=self._config.gc_blob_delete_timeout_seconds,
            )
        except TimeoutError:
            return False
        # Text goes only after the bytes, so a hash abandoned at any earlier step keeps
        # its text; a copy or rollback that finds the bytes also finds the text. The
        # fence check and the text delete share a transaction: on a transactional store the
        # renewed fence row stays locked until the delete commits, so a writer cannot
        # take the hash in between, however long this worker stalls.
        if nts is not None:
            async with self._meta.transaction():
                if not await self._meta.verify_and_renew_reclaim(
                    content_hash=content_hash, owner=owner, ttl=claim_ttl
                ):
                    return False
                await nts.delete_text_artifacts(content_hashes=[content_hash], retired_params_hashes=[])
        return await self._meta.delete_blob_row_if_owner(content_hash=content_hash, owner=owner)

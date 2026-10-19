"""Versioning ``TierBasedRetention``: tiers replace the count rule, are checked at load, and keep future-dated versions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from tests.store_builders import create_file, make_version
from ulid import ULID

from vfs.config import VFSConfig
from vfs.gc import GarbageCollector, evaluate_tier_retention
from vfs.models import RetentionPolicy, RetentionTier, VersionMeta
from vfs.stores.local_blob import LocalFSBlobStore
from vfs.stores.sqlite_metadata import SQLiteMetadataStore

HOUR = 3600
DAY = 24 * HOUR


@pytest.mark.asyncio
async def test_count_rule_ignored_with_tiers(tmp_path):
    """CountRuleIgnoredWithTiers: a tier that keeps every recent version keeps all 20, whatever ``max_recent``."""
    meta = SQLiteMetadataStore(":memory:")
    await meta.initialize()
    try:
        file_meta = await create_file(meta, ns="ns1", path="/a.md")
        for number in range(1, 21):
            version = make_version("ns1", file_id=file_meta.id, num=number, content_hash=f"h{number}")
            await meta.put_version(version=version, expected_version=None if number == 1 else number - 1)
        config = VFSConfig(
            retention_max_recent=2,
            retention_tiers=[{"max_age": DAY, "keep_every": None}],
            audit_log_enabled=False,
        )

        result = await GarbageCollector(meta, blob_store=LocalFSBlobStore(tmp_path), config=config).run("ns1")

        assert result.versions_reclaimed == 0
        history, _ = await meta.list_versions(file_id=file_meta.id, limit=100)
        assert len(history) == 20
    finally:
        await meta.close()


@pytest.mark.parametrize(
    "tiers",
    [
        pytest.param(
            [{"max_age": 7 * DAY, "keep_every": HOUR}, {"max_age": DAY, "keep_every": None}], id="descending"
        ),
        pytest.param([{"max_age": DAY, "keep_every": None}, {"max_age": DAY, "keep_every": HOUR}], id="equal"),
        pytest.param([{"max_age": 0, "keep_every": None}], id="zero max_age"),
        pytest.param([{"max_age": -HOUR, "keep_every": None}], id="negative max_age"),
        pytest.param([{"max_age": DAY, "keep_every": 0}], id="zero keep_every"),
        pytest.param([{"max_age": DAY, "keep_every": -HOUR}], id="negative keep_every"),
    ],
)
def test_invalid_tiers_refused(tiers):
    """InvalidTiersRefused: the configuration refuses tiers that do not ascend or that thin by a non-positive width."""
    with pytest.raises(ValueError, match="max_age|keep_every"):
        VFSConfig(retention_tiers=tiers)


def test_retention_policy_refuses_unordered_tiers():
    """A policy built directly holds tiers to the same rule as the configuration."""
    with pytest.raises(ValueError, match="max_age"):
        RetentionPolicy(
            tiers=[
                RetentionTier(max_age=timedelta(days=7), keep_every=None),
                RetentionTier(max_age=timedelta(days=1), keep_every=None),
            ]
        )


def test_future_dated_version_kept():
    """FutureDatedVersionKept: a version dated after the sweep's ``now`` counts as age zero and the newest tier keeps it."""
    now = datetime(2026, 10, 17, 12, 0, tzinfo=timezone.utc)
    policy = RetentionPolicy(tiers=[RetentionTier(max_age=timedelta(hours=24), keep_every=None)])

    def version(number: int, *, at: datetime) -> VersionMeta:
        return VersionMeta(
            id=str(ULID()),
            file_id="f",
            namespace_id="ns1",
            version_number=number,
            content_hash=f"h{number}",
            size=1,
            created_at=at,
            created_by="p1",
        )

    history = [version(n, at=now - timedelta(hours=5 - n)) for n in range(1, 5)]
    future = version(5, at=now + timedelta(hours=1))
    current = version(6, at=now)

    reclaimable = evaluate_tier_retention(
        [*history, current, future], policy=policy, now=now, current_version_id=current.id
    )

    assert future.id not in reclaimable
    assert reclaimable == set()

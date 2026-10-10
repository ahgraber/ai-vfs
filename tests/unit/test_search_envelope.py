"""Tests for the SearchArtifact envelope and the search manifest a version publishes.

Covers: SearchArtifactEnvelope/* (usability, round-trip, external record),
        SearchMetadataExtensible/ManifestReferencesExternalTextRecord and EmptySearchMetaByDefault.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from tests.store_builders import utc_now

from vfs.models import SearchArtifact

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _artifact(
    *,
    status: str = "ready",
    content_hash: str = "abcdef",
    params_hash: str = "params1",
    storage: str = "inline",
    artifact_ref: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> SearchArtifact:
    return SearchArtifact(
        status=status,
        schema_version=1,
        provider_key="test-provider",
        provider_version="0.1.0",
        params_hash=params_hash,
        content_hash=content_hash,
        created_at=utc_now(),
        storage=storage,
        artifact_ref=artifact_ref,
        error_code=error_code,
        error_message=error_message,
    )


# ---------------------------------------------------------------------------
# SearchArtifact usability helper (SearchArtifactEnvelope/*)
# ---------------------------------------------------------------------------


class TestSearchArtifactUsability:
    def test_ready_matching_is_usable(self):
        """ReadyArtifactUsable: ready + matching hashes → is_usable() is True."""
        art = _artifact(status="ready", content_hash="abc", params_hash="p1")
        assert art.is_usable(current_content_hash="abc", accepted_params_hashes={"p1"}) is True

    def test_content_hash_mismatch_is_stale(self):
        """ContentHashMismatchIsStale: ready but wrong content_hash → is_usable() is False."""
        art = _artifact(status="ready", content_hash="old", params_hash="p1")
        assert art.is_usable(current_content_hash="new", accepted_params_hashes={"p1"}) is False

    def test_params_hash_mismatch_is_stale(self):
        """ParamsHashMismatchIsStale: ready but wrong params_hash → is_usable() is False."""
        art = _artifact(status="ready", content_hash="abc", params_hash="old-params")
        assert art.is_usable(current_content_hash="abc", accepted_params_hashes={"new-params"}) is False

    def test_failed_status_is_not_usable(self):
        art = _artifact(status="failed")
        assert art.is_usable(current_content_hash="abcdef", accepted_params_hashes={"params1"}) is False

    def test_unsupported_status_is_not_usable(self):
        art = _artifact(status="unsupported")
        assert art.is_usable(current_content_hash="abcdef", accepted_params_hashes={"params1"}) is False

    def test_external_ready_matching_is_usable(self):
        """An external `ready` artifact with matching hashes is usable.

        The text record is content-addressed and resident in the metadata store, so an
        identity-current artifact's record is always present (blob GC never sweeps a
        live-referenced content_hash).
        """
        art = _artifact(status="ready", storage="external", artifact_ref="sha256:abc")
        assert art.is_usable(current_content_hash="abcdef", accepted_params_hashes={"params1"}) is True

    def test_accepted_previous_profile_is_fresh(self):
        art = _artifact(content_hash="abcdef", params_hash="previous")

        assert (
            art.is_usable(
                current_content_hash="abcdef",
                accepted_params_hashes={"serving", "previous"},
            )
            is True
        )

    def test_retired_profile_is_stale(self):
        art = _artifact(content_hash="abcdef", params_hash="retired")

        assert (
            art.is_usable(
                current_content_hash="abcdef",
                accepted_params_hashes={"serving"},
            )
            is False
        )


# ---------------------------------------------------------------------------
# SearchArtifact round-trip serialization
# ---------------------------------------------------------------------------


class TestSearchArtifactRoundTrip:
    def test_all_fields_survive_round_trip(self):
        """All envelope fields must survive to_dict() → from_dict() unchanged."""
        now = datetime(2025, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        art = SearchArtifact(
            status="failed",
            schema_version=2,
            provider_key="fts-sqlite",
            provider_version="1.2.3",
            params_hash="ph-xyz",
            content_hash="ch-xyz",
            created_at=now,
            storage="blob",
            payload={"raw_text": "hello"},
            artifact_ref="ref-1",
            error_code="DECODE_ERROR",
            error_message="UTF-8 decode failed",
        )
        restored = SearchArtifact.from_dict(art.to_dict())
        assert restored == art

    def test_created_at_serialized_as_iso_string(self):
        """to_dict() stores created_at as an ISO-8601 string, not a datetime object."""
        now = datetime(2025, 6, 1, 0, 0, 0, tzinfo=timezone.utc)
        art = SearchArtifact(
            status="ready",
            schema_version=1,
            provider_key="p",
            provider_version="0.1",
            params_hash="ph",
            content_hash="ch",
            created_at=now,
            storage="inline",
        )
        d = art.to_dict()
        assert isinstance(d["created_at"], str), "created_at must be a string in the serialized dict"
        assert "T" in d["created_at"], "created_at must be ISO-8601 (contains 'T')"

    def test_from_dict_accepts_preparsed_datetime(self):
        """from_dict() is idempotent: it accepts an already-parsed datetime for created_at."""
        now = datetime(2025, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        art = _artifact()
        d = art.to_dict()
        d["created_at"] = now  # pre-parsed
        restored = SearchArtifact.from_dict(d)
        assert restored.created_at == now

    def test_error_fields_round_trip(self):
        """error_code and error_message survive serialization."""
        art = _artifact(
            status="failed",
            error_code="DECODE_ERROR",
            error_message="invalid UTF-8 at offset 42",
        )
        restored = SearchArtifact.from_dict(art.to_dict())
        assert restored.error_code == "DECODE_ERROR"
        assert restored.error_message == "invalid UTF-8 at offset 42"

    def test_none_optional_fields_survive(self):
        """Optional fields default to None and survive round-trip as None."""
        art = SearchArtifact(
            status="ready",
            schema_version=1,
            provider_key="p",
            provider_version="0.1",
            params_hash="ph",
            content_hash="ch",
            created_at=utc_now(),
            storage="inline",
        )
        restored = SearchArtifact.from_dict(art.to_dict())
        assert restored.payload is None
        assert restored.artifact_ref is None
        assert restored.error_code is None
        assert restored.error_message is None

    def test_external_artifact_in_search_meta_manifest(self):
        """ManifestReferencesExternalTextRecord: external artifact round-trips via search_meta dict."""
        art = SearchArtifact(
            status="ready",
            schema_version=1,
            provider_key="fts-sqlite",
            provider_version="0.1.0",
            params_hash="ph1",
            content_hash="ch1",
            created_at=utc_now(),
            storage="external",
            artifact_ref="sha256:abcdef0123456789",
        )
        # Simulate how search_meta is stored: {provider_key: artifact.to_dict()}
        manifest: dict[str, Any] = {art.provider_key: art.to_dict()}

        restored = SearchArtifact.from_dict(manifest["fts-sqlite"])
        assert restored.storage == "external"
        assert restored.artifact_ref == "sha256:abcdef0123456789"
        assert restored.provider_key == "fts-sqlite"
        assert restored.status == "ready"


async def _no_capability_vfs(vfs, monkeypatch):
    """Return ``(namespace, principal)`` on ``vfs`` with its store's native search capability removed."""
    from tests.vfs_world import self_admin

    monkeypatch.setattr(vfs._meta, "native_text_search", lambda: None)
    return await self_admin(vfs, {"read", "write"}, admin_name="manifest-admin", namespace_name="manifest-ns")


@pytest.mark.asyncio
async def test_write_publishes_empty_search_meta_without_capability(vfs_no_audit, monkeypatch):
    """EmptySearchMetaByDefault (write): without NativeTextSearch the written version's manifest is empty."""
    ns, p = await _no_capability_vfs(vfs_no_audit, monkeypatch)
    version = await vfs_no_audit.write(ns.id, "/a.txt", b"text", principal_id=p.id)
    stored = await vfs_no_audit._meta.get_version(version.file_id)
    assert (version.search_meta, stored.search_meta) == ({}, {})


@pytest.mark.asyncio
async def test_copy_publishes_empty_search_meta_without_capability(vfs_no_audit, monkeypatch):
    """EmptySearchMetaByDefault (copy): a source manifest written while the capability existed is not copied."""
    from tests.store_probes import set_search_meta

    ns, p = await _no_capability_vfs(vfs_no_audit, monkeypatch)
    source = await vfs_no_audit.write(ns.id, "/a.txt", b"text", principal_id=p.id)
    await set_search_meta(vfs_no_audit._meta, source.id, {"vfs.sqlite_fts5": {"status": "ready"}})

    copied = await vfs_no_audit.copy(ns.id, "/a.txt", "/b.txt", principal_id=p.id)

    assert copied.search_meta == {}
    assert (await vfs_no_audit._meta.get_version(copied.file_id)).search_meta == {}


@pytest.mark.asyncio
async def test_rollback_publishes_empty_search_meta_without_capability(vfs_no_audit, monkeypatch):
    """EmptySearchMetaByDefault (rollback): the target version's manifest is not copied forward."""
    from tests.store_probes import set_search_meta

    ns, p = await _no_capability_vfs(vfs_no_audit, monkeypatch)
    target = await vfs_no_audit.write(ns.id, "/a.txt", b"one", principal_id=p.id)
    await vfs_no_audit.write(ns.id, "/a.txt", b"two", principal_id=p.id)
    await set_search_meta(vfs_no_audit._meta, target.id, {"vfs.sqlite_fts5": {"status": "ready"}})

    restored = await vfs_no_audit.rollback(ns.id, "/a.txt", 1, principal_id=p.id)

    assert restored.search_meta == {}
    assert (await vfs_no_audit._meta.get_version(restored.file_id)).search_meta == {}

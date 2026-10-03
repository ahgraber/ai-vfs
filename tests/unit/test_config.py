"""Tests for VFSConfig."""

from __future__ import annotations

import pytest


class TestVFSConfigDefaults:
    """Default configuration values."""

    def test_metadata_store_uri_default(self):
        from vfs.config import VFSConfig

        config = VFSConfig()
        assert config.metadata_store_uri == "sqlite:///./aifs.db"

    def test_blob_store_uri_default(self):
        from vfs.config import VFSConfig

        config = VFSConfig()
        assert config.blob_store_uri == "file:///./aifs_blobs/"

    def test_otel_enabled_default(self):
        from vfs.config import VFSConfig

        config = VFSConfig()
        assert config.otel_enabled is True

    def test_audit_log_enabled_default(self):
        from vfs.config import VFSConfig

        config = VFSConfig()
        assert config.audit_log_enabled is True

    def test_search_providers_default(self):
        from vfs.config import VFSConfig

        config = VFSConfig()
        assert config.search_providers == ["default"]

    def test_blob_cache_enabled_default_none(self):
        from vfs.config import VFSConfig

        config = VFSConfig()
        assert config.blob_cache_enabled is None

    def test_retention_max_recent_matches_retention_policy_default(self):
        """retention_max_recent must equal RetentionPolicy.max_recent_versions so GC and config stay aligned."""
        from vfs.config import VFSConfig
        from vfs.models import RetentionPolicy

        assert VFSConfig().retention_max_recent == RetentionPolicy().max_recent_versions

    def test_negative_retention_max_recent_rejected(self):
        """A negative count of recent versions has no meaning; zero keeps only first and current."""
        from pydantic import ValidationError

        from vfs.config import VFSConfig

        assert VFSConfig(retention_max_recent=0).retention_max_recent == 0
        with pytest.raises(ValidationError):
            VFSConfig(retention_max_recent=-1)

    def test_scale_hardening_defaults(self):
        """Validates: bounded storage operations have safe default limits."""
        from vfs.config import VFSConfig

        config = VFSConfig()

        assert config.gc_blob_grace_seconds == 86400
        assert config.gc_batch_size == 1000
        assert config.gc_claim_ttl_seconds == 300
        assert config.gc_blob_delete_timeout_seconds == 10
        assert config.metadata_pool_size == 10

    def test_page_size_defaults(self):
        """Validates: one page-size pair governs every collection operation."""
        from vfs.config import VFSConfig

        config = VFSConfig()
        assert config.page_size == 100
        assert config.page_max == 10000

    def test_page_size_settings_from_environment(self, monkeypatch):
        from vfs.config import VFSConfig

        monkeypatch.setenv("AIFS_PAGE_SIZE", "25")
        monkeypatch.setenv("AIFS_PAGE_MAX", "500")
        config = VFSConfig()
        assert config.page_size == 25
        assert config.page_max == 500

    @pytest.mark.parametrize("setting", ["page_size", "page_max"])
    def test_page_size_settings_must_be_positive(self, setting):
        """A page of zero entries cannot make progress, so it is refused."""
        from pydantic import ValidationError

        from vfs.config import VFSConfig

        with pytest.raises(ValidationError):
            VFSConfig(**{setting: 0})


class TestVFSConfigEnvOverride:
    """Environment variable overrides."""

    def test_env_prefix_overrides(self, monkeypatch):
        from vfs.config import VFSConfig

        monkeypatch.setenv("AIFS_METADATA_STORE_URI", "sqlite:///custom.db")
        config = VFSConfig()
        assert config.metadata_store_uri == "sqlite:///custom.db"

    def test_env_blob_store_override(self, monkeypatch):
        from vfs.config import VFSConfig

        monkeypatch.setenv("AIFS_BLOB_STORE_URI", "s3://my-bucket/")
        config = VFSConfig()
        assert config.blob_store_uri == "s3://my-bucket/"

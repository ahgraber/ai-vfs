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


class TestRemovedSettings:
    """PydanticSettingsConfig: a removed setting fails construction instead of being ignored."""

    @pytest.mark.parametrize(
        ("variable", "setting"),
        [
            ("AIFS_SEARCH_PROVIDERS", "search_providers"),
            ("AIFS_EXECUTION_PROVIDERS", "execution_providers"),
            ("aifs_search_providers", "search_providers"),
        ],
    )
    def test_removed_provider_variable_fails_construction(self, monkeypatch, variable, setting):
        """RemovedProviderVariableFailsConstruction."""
        from vfs.config import VFSConfig

        monkeypatch.setenv(variable, '["default"]')
        with pytest.raises(ValueError, match=f"{setting} was removed"):
            VFSConfig()

    @pytest.mark.parametrize(
        ("setting", "value"), [("search_providers", ["default"]), ("execution_providers", ["monty"])]
    )
    def test_removed_provider_argument_fails_construction(self, setting, value):
        """RemovedProviderArgumentFailsConstruction."""
        from vfs.config import VFSConfig

        with pytest.raises(ValueError, match=f"{setting} was removed"):
            VFSConfig(**{setting: value})


def test_every_setting_is_read():
    """PydanticSettingsConfig: every setting is read by the VFS, so none is accepted and ignored.

    A setting counts as read when the source accesses it as an attribute of a name ending
    in ``config`` (``config.x``, ``self._config.x``); comments and docstrings do not count.
    """
    import ast
    from pathlib import Path

    from vfs.config import VFSConfig

    def base_name(node: ast.expr) -> str:
        return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""

    src = Path(__file__).resolve().parents[2] / "src" / "vfs"
    read = {
        node.attr
        for path in src.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Attribute) and base_name(node.value).endswith("config")
    }
    unread = sorted(name for name in VFSConfig.model_fields if name not in read)
    assert unread == []

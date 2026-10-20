"""VFS configuration via pydantic-settings."""

from __future__ import annotations

import os
from typing import Any

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from vfs.models import RetentionPolicy, RetentionTier
from vfs.paging import DEFAULT_PAGE_SIZE

#: Removed settings, each mapped to the reason it was removed.  Passing one, or
#: setting its ``AIFS_`` environment variable, fails construction: pydantic-settings ignores an
#: unknown prefixed variable, so a stale deployment would otherwise start with a setting that
#: does nothing.
_REMOVED_SETTINGS: dict[str, str] = {
    "search_providers": "search dispatches by the store's NativeTextSearch capability",
    "execution_providers": "vfs.execute resolves the provider named on each call",
}


class VFSConfig(BaseSettings):
    """The settings that configure a :class:`VFS`: its stores, blob cache, retention, garbage collection, and limits.

    Every setting can come from an environment variable named ``AIFS_`` plus the setting name in
    capitals (``AIFS_METADATA_STORE_URI``), or from a keyword argument of the same name as the
    setting.  An argument wins over the environment, and a setting that neither gives keeps its
    default.  A value that is out of range raises pydantic's ``ValidationError``.  A removed setting raises
    ``ValueError``.

    The settings most deployments change:

    - ``metadata_store_uri``: where metadata is stored.  Default ``sqlite:///./aifs.db``.
    - ``blob_store_uri``: where file content is stored.  Default ``./aifs_blobs/``, a directory under
      the working directory.  A ``file:///data/blobs/`` URI names an absolute directory, and an
      ``s3://bucket/prefix`` URI names an S3 location.

    ``page_size`` (default 100) and ``page_max`` (default 10000) set the default and the largest
    page of a collection call; see ``paging``.  ``default_timeout_seconds`` (30) and
    ``default_max_operations`` (1000) set the limits of a call to ``execute`` that passes no limits.

    ``retention_tiers`` (default ``None``) switches garbage collection from the count rule of
    ``retention_max_recent`` to tiers, given as :class:`RetentionTier` fields in ascending
    ``max_age`` order; tiers that :class:`RetentionPolicy` would refuse fail construction.

    Examples:
        ```python
        config = VFSConfig(metadata_store_uri="sqlite:///./app.db", blob_store_uri="./blobs/")
        vfs = VFS(config)
        ```
    """

    model_config = SettingsConfigDict(env_prefix="AIFS_")

    metadata_store_uri: str = "sqlite:///./aifs.db"
    blob_store_uri: str = "./aifs_blobs/"
    blob_cache_enabled: bool | None = None
    blob_cache_max_size_mb: int = 1024
    blob_cache_dir: str | None = None
    retention_max_recent: int = Field(default=50, ge=0)
    retention_tiers: list[dict] | None = None
    gc_blob_grace_seconds: int = 86400
    gc_batch_size: int = 1000
    gc_claim_ttl_seconds: int = 300
    gc_blob_delete_timeout_seconds: int = 10
    metadata_pool_size: int = 10
    page_size: int = Field(default=DEFAULT_PAGE_SIZE, ge=1)
    page_max: int = Field(default=10000, ge=1)
    otel_enabled: bool = True
    audit_log_enabled: bool = True
    default_timeout_seconds: float = 30.0
    default_max_operations: int = 1000

    def __init__(self, **values: Any) -> None:
        """Take every setting by name.

        The inherited constructor takes the settings library's options (``_env_file`` and others)
        by position; this one passes them through by name only.
        """
        super().__init__(**values)

    @field_validator("retention_tiers")
    @classmethod
    def _tiers_form_a_policy(cls, tiers: list[dict] | None) -> list[dict] | None:
        """Refuse tiers that garbage collection could not apply.

        Raises:
            ValueError: a ``max_age`` or ``keep_every`` is zero or negative, or a tier's ``max_age``
                is not greater than the previous tier's.
        """
        if tiers:
            RetentionPolicy(tiers=[RetentionTier.model_validate(tier) for tier in tiers])
        return tiers

    @model_validator(mode="before")
    @classmethod
    def _refuse_removed_settings(cls, data: Any) -> Any:
        """Refuse a removed setting, whether passed as an argument or set in the environment.

        Raises:
            ValueError: A removed setting is present.  The message names the setting.
        """
        variables = {name.upper() for name in os.environ}
        for name, reason in _REMOVED_SETTINGS.items():
            variable = f"{cls.model_config['env_prefix']}{name.upper()}"
            if (isinstance(data, dict) and name in data) or variable in variables:
                raise ValueError(f"{name} was removed: {reason}; unset {variable} and pass no {name} argument")
        return data

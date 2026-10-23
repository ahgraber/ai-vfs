"""Tests for VFS URI resolution and lifecycle."""

from __future__ import annotations

import importlib.metadata
import importlib.util

import pytest
from tests import store_collection_contract

from vfs.config import VFSConfig
from vfs.stores._adapters import BLOB_ADAPTERS, METADATA_ADAPTERS, load_optional_adapter
from vfs.stores.cached_blob import CachedBlobStore
from vfs.stores.local_blob import LocalFSBlobStore
from vfs.stores.sqlite_metadata import SQLiteMetadataStore
from vfs.vfs import VFS

_ALL_OPTIONAL = {**METADATA_ADAPTERS, **BLOB_ADAPTERS}


class TestVFSURIResolution:
    """VFS structure and URI resolution."""

    def test_sqlite_uri_resolves(self, tmp_path):
        config = VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path}/test.db",
            blob_store_uri=f"file://{tmp_path}/blobs/",
        )
        vfs = VFS(config)
        assert isinstance(vfs._meta, SQLiteMetadataStore)

    def test_file_uri_resolves(self, tmp_path):
        config = VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path}/test.db",
            blob_store_uri=f"file://{tmp_path}/blobs/",
        )
        vfs = VFS(config)
        assert isinstance(vfs._blob, LocalFSBlobStore)

    def test_cache_disabled_for_local_fs(self, tmp_path):
        config = VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path}/test.db",
            blob_store_uri=f"file://{tmp_path}/blobs/",
            blob_cache_enabled=None,
        )
        vfs = VFS(config)
        assert isinstance(vfs._blob, LocalFSBlobStore)
        assert not isinstance(vfs._blob, CachedBlobStore)

    def test_cache_enabled_explicitly(self, tmp_path):
        config = VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path}/test.db",
            blob_store_uri=f"file://{tmp_path}/blobs/",
            blob_cache_enabled=True,
        )
        vfs = VFS(config)
        assert isinstance(vfs._blob, CachedBlobStore)

    def test_unknown_metadata_uri_raises(self, tmp_path):
        config = VFSConfig(
            metadata_store_uri="badscheme://whatever",
            blob_store_uri=f"file://{tmp_path}/blobs/",
        )
        with pytest.raises(ValueError, match="Unsupported metadata URI"):
            VFS(config)

    def test_unknown_blob_uri_raises(self, tmp_path):
        config = VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path}/test.db",
            blob_store_uri="badscheme://whatever",
        )
        with pytest.raises(ValueError, match="Unsupported blob URI"):
            VFS(config)


class TestOptionalAdapterResolution:
    """URIBasedStoreResolution / MissingExtraRaises: the optional schemes resolve to optional
    adapters and raise an actionable, dependency-naming error when the extra is absent."""

    @pytest.mark.parametrize(
        ("uri_key", "uri", "extra", "driver"),
        [
            ("metadata_store_uri", "postgresql://localhost/aifs", "postgres", "asyncpg"),
            ("metadata_store_uri", "mongodb://localhost/aifs", "mongo", "motor"),
            ("blob_store_uri", "s3://my-bucket/aifs", "s3", "aiobotocore"),
        ],
    )
    def test_missing_extra_raises_naming_dependency(self, tmp_path, monkeypatch, uri_key, uri, extra, driver):
        """MissingExtraRaises: the driver is hidden, so the path runs whether or not the extra is installed."""
        real_find_spec = importlib.util.find_spec
        monkeypatch.setattr(
            importlib.util, "find_spec", lambda name, *args: None if name == driver else real_find_spec(name, *args)
        )
        kwargs = {
            "metadata_store_uri": f"sqlite:///{tmp_path}/test.db",
            "blob_store_uri": f"file://{tmp_path}/blobs/",
            uri_key: uri,
        }
        config = VFSConfig(**kwargs)
        with pytest.raises(ImportError) as excinfo:
            VFS(config)
        message = str(excinfo.value)
        assert driver in message  # names the missing optional dependency
        assert extra in message  # names the installable extra

    def test_unknown_scheme_raises_value_error(self, tmp_path):
        """A genuinely unknown scheme is a ValueError, distinct from a missing extra."""
        config = VFSConfig(
            metadata_store_uri="redis://localhost",
            blob_store_uri=f"file://{tmp_path}/blobs/",
        )
        with pytest.raises(ValueError, match="Unsupported metadata URI"):
            VFS(config)

    @pytest.mark.parametrize("scheme", sorted(_ALL_OPTIONAL))
    def test_optional_extra_is_declared_and_names_its_driver(self, scheme):
        """Each scheme the resolver points at via 'pip install ai-vfs[extra]' is a real,
        installable extra that requires the named driver — so the error's remediation works."""
        extra, driver, _adapter_module, _class_name = _ALL_OPTIONAL[scheme]
        provides_extra = importlib.metadata.metadata("ai-vfs").get_all("Provides-Extra") or []
        assert extra in provides_extra, f"extra {extra!r} is not declared in package metadata"
        requirements = importlib.metadata.requires("ai-vfs") or []
        gated = [r for r in requirements if f"extra == '{extra}'" in r or f'extra == "{extra}"' in r]
        assert any(driver in req for req in gated), f"extra {extra!r} does not require {driver!r}"

    def test_optional_adapter_missing_module_raises_clear_error(self):
        """When the driver is present but the adapter module is absent, the error
        is an actionable 'not available' message rather than a raw ModuleNotFoundError."""
        # 'json' stands in for an installed driver so the driver check passes.
        spec = ("fake", "json", "vfs.stores.does_not_exist", "Missing")
        with pytest.raises(ImportError, match="not available in this build"):
            load_optional_adapter("fake://", spec=spec)

    @pytest.mark.skipif(
        importlib.util.find_spec("asyncpg") is None,
        reason="requires the 'postgres' extra (asyncpg) to import the adapter",
    )
    def test_postgresql_uri_resolves_to_postgres_store(self, tmp_path):
        """PostgresURIResolution: with the postgres extra installed, a postgresql:// URI
        resolves to PostgresMetadataStore. Construction must not open a connection."""
        from vfs.stores.postgres_metadata import PostgresMetadataStore

        config = VFSConfig(
            metadata_store_uri="postgresql://localhost/aifs",
            blob_store_uri=f"file://{tmp_path}/blobs/",
        )
        vfs = VFS(config)
        assert isinstance(vfs._meta, PostgresMetadataStore)
        # No connection opened at construction time.
        assert vfs._meta._engine is None

    @pytest.mark.skipif(
        importlib.util.find_spec("asyncpg") is None,
        reason="requires the 'postgres' extra (asyncpg) to import the adapter",
    )
    @pytest.mark.parametrize("uri", ["postgres://localhost/aifs", "postgresql+asyncpg://localhost/aifs"])
    def test_postgres_aliases_resolve_to_postgres_store(self, tmp_path, uri):
        """PostgresURIResolution: the ``postgres`` alias and the ``+asyncpg`` driver form resolve too."""
        from vfs.stores.postgres_metadata import PostgresMetadataStore

        vfs = VFS(VFSConfig(metadata_store_uri=uri, blob_store_uri=f"file://{tmp_path}/blobs/"))
        assert isinstance(vfs._meta, PostgresMetadataStore)

    @pytest.mark.skipif(
        importlib.util.find_spec("motor") is None,
        reason="requires the 'mongo' extra (motor) to import the adapter",
    )
    def test_mongodb_srv_uri_resolves_to_mongo_store(self, tmp_path):
        """MongoURIResolution: a ``mongodb+srv://`` URI resolves to MongoMetadataStore, with the URI as given."""
        from vfs.stores.mongo_metadata import MongoMetadataStore

        uri = "mongodb+srv://cluster.example.net/aifs"
        vfs = VFS(VFSConfig(metadata_store_uri=uri, blob_store_uri=f"file://{tmp_path}/blobs/"))
        assert isinstance(vfs._meta, MongoMetadataStore)
        assert vfs._meta._uri == uri

    def test_empty_blob_uri_refused(self, tmp_path, monkeypatch):
        """An empty blob store URI, such as an empty ``AIFS_BLOB_STORE_URI``, names no directory."""
        monkeypatch.chdir(tmp_path)
        with pytest.raises(ValueError, match="empty"):
            VFS(VFSConfig(metadata_store_uri=f"sqlite:///{tmp_path}/t.db", blob_store_uri=""))

    @pytest.mark.parametrize("prefix", ["file://", "file://localhost", "file://LOCALHOST", "file:"])
    def test_file_uri_names_absolute_directory(self, tmp_path, monkeypatch, prefix):
        """FileURINamesAbsoluteDirectory: ``file:///abs/`` names ``/abs/`` whatever the working directory."""
        monkeypatch.chdir(tmp_path)
        blobs = tmp_path / "elsewhere" / "blobs"
        vfs = VFS(VFSConfig(metadata_store_uri=f"sqlite:///{tmp_path}/t.db", blob_store_uri=f"{prefix}{blobs}/"))
        assert isinstance(vfs._blob, LocalFSBlobStore)
        assert vfs._blob._base == blobs

    def test_plain_path_names_directory_under_working_directory(self, tmp_path, monkeypatch):
        """PlainPathNamesLocalDirectory: a relative path names a directory under the working directory."""
        monkeypatch.chdir(tmp_path)
        vfs = VFS(VFSConfig(metadata_store_uri=f"sqlite:///{tmp_path}/t.db", blob_store_uri="./aifs_blobs/"))
        assert isinstance(vfs._blob, LocalFSBlobStore)
        assert vfs._blob._base == tmp_path / "aifs_blobs"

    @pytest.mark.parametrize(
        "uri",
        [
            "file:///./aifs_blobs/",
            "file:////data/blobs/",
            "file://otherhost/data/",
            "file:///data/../x/",
            "file:///a/%2E%2E/b/",
            "file:///a%2F..%2Fb/",
            "file:///%2Fdata/",
            "file:",
            "file://",
            "file://localhost",
            "file:blobs/",
            "file:///data/blobs/?mode=ro",
            "file:///data/blobs/#frag",
        ],
    )
    def test_ambiguous_file_uri_refused(self, tmp_path, monkeypatch, uri):
        """AmbiguousFileURIRefused: the refusal names the spelling to use, and no directory is created."""
        monkeypatch.chdir(tmp_path)
        with pytest.raises(ValueError, match="instead"):
            VFS(VFSConfig(metadata_store_uri=f"sqlite:///{tmp_path}/t.db", blob_store_uri=uri))
        assert {p.name for p in tmp_path.iterdir()} <= {"t.db"}

    @pytest.mark.skipif(
        importlib.util.find_spec("motor") is None,
        reason="requires the 'mongo' extra (motor) to import the adapter",
    )
    def test_mongodb_uri_resolves_to_mongo_store(self, tmp_path):
        """MongoURIResolution: with the mongo extra installed, a mongodb:// URI resolves to
        MongoMetadataStore. Construction must not open a client/connection."""
        from vfs.stores.mongo_metadata import MongoMetadataStore

        config = VFSConfig(
            metadata_store_uri="mongodb://localhost/aifs",
            blob_store_uri=f"file://{tmp_path}/blobs/",
        )
        vfs = VFS(config)
        assert isinstance(vfs._meta, MongoMetadataStore)
        # No client/connection opened at construction time.
        assert vfs._meta._client is None

    @pytest.mark.skipif(
        importlib.util.find_spec("aiobotocore") is None,
        reason="requires the 's3' extra (aiobotocore) to import the adapter",
    )
    def test_s3_uri_resolves_to_s3_store(self, tmp_path):
        """S3URIResolution: with the s3 extra installed, an s3:// URI resolves to
        S3BlobStore. Construction must not open a client/connection, and with the cache
        explicitly disabled the store is returned unwrapped."""
        from vfs.stores.s3_blob import S3BlobStore

        config = VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path}/test.db",
            blob_store_uri="s3://test-bucket/aifs",
            blob_cache_enabled=False,
        )
        vfs = VFS(config)
        assert isinstance(vfs._blob, S3BlobStore)
        assert not isinstance(vfs._blob, CachedBlobStore)
        # No client/connection opened at construction time.
        assert vfs._blob._client is None

    @pytest.mark.skipif(
        importlib.util.find_spec("aiobotocore") is None,
        reason="requires the 's3' extra (aiobotocore) to import the adapter",
    )
    def test_cache_auto_enabled_for_s3(self, tmp_path):
        """BlobCaching/RemoteAutoEnable: with ``blob_cache_enabled=None`` (auto) and an
        ``s3://`` URI, the resolver wraps the S3BlobStore in a CachedBlobStore."""
        from vfs.stores.s3_blob import S3BlobStore

        config = VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path}/test.db",
            blob_store_uri="s3://test-bucket/aifs",
            blob_cache_enabled=None,
        )
        vfs = VFS(config)
        assert isinstance(vfs._blob, CachedBlobStore)
        assert isinstance(vfs._blob._inner, S3BlobStore)
        # Cache wrapping must not open the inner store's connection at construction time.
        assert vfs._blob._inner._client is None


class TestProcessIdentification:
    """ProcessIdentification: VFS.initialize sets the process title when running as a service."""

    @pytest.mark.asyncio
    async def test_initialize_sets_process_title(self, tmp_path, monkeypatch):
        import setproctitle

        captured: list[str] = []
        monkeypatch.setattr(setproctitle, "setproctitle", lambda t: captured.append(t))
        config = VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path}/test.db",
            blob_store_uri=f"file://{tmp_path}/blobs/",
            otel_enabled=False,
        )
        vfs = VFS(config)
        try:
            await vfs.initialize(set_proc_title=True)
        finally:
            await vfs.close()
        assert "ai-vfs: service" in captured

    @pytest.mark.asyncio
    async def test_initialize_default_does_not_set_process_title(self, tmp_path, monkeypatch):
        import setproctitle

        captured: list[str] = []
        monkeypatch.setattr(setproctitle, "setproctitle", lambda t: captured.append(t))
        config = VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path}/test.db",
            blob_store_uri=f"file://{tmp_path}/blobs/",
            otel_enabled=False,
        )
        vfs = VFS(config)
        try:
            await vfs.initialize()  # default set_proc_title=False
        finally:
            await vfs.close()
        assert captured == []


class TestVFSCloseDispatches:
    """``VFS.close()`` closes the metadata store."""

    @pytest.mark.asyncio
    async def test_vfs_close_closes_metadata_store(self, tmp_path):
        """StoreClosedWithVfs (SQLite): the store's ``close()`` ran once and the engine is disposed."""
        vfs = VFS(
            VFSConfig(
                metadata_store_uri=f"sqlite:///{tmp_path}/test.db",
                blob_store_uri=f"file://{tmp_path}/blobs/",
                otel_enabled=False,
            )
        )
        await vfs.initialize()
        await store_collection_contract.check_vfs_close_closes_metadata_store(
            vfs, released=lambda store: store._engine is None
        )


@pytest.mark.skipif(
    importlib.util.find_spec("aiobotocore") is None,
    reason="requires the 's3' extra (aiobotocore) to import the adapter",
)
def test_s3_key_no_prefix_omits_leading_slash():
    """``_key`` with no prefix must produce no leading slash."""
    from vfs.stores.s3_blob import S3BlobStore

    store = S3BlobStore("s3://test-bucket")
    h = "abcdef1234" + "0" * 54
    key = store._key(h)
    assert not key.startswith("/")
    assert key == f"ab/cd/{h}"


@pytest.mark.skipif(
    importlib.util.find_spec("aiobotocore") is None,
    reason="requires the 's3' extra (aiobotocore) to import the adapter",
)
class TestS3PutPropagatesNon404HeadError:
    """A non-404 ``head_object`` error during ``put`` must propagate AND prevent the
    ``put_object`` write — the idempotence short-circuit must not swallow real errors."""

    @pytest.mark.asyncio
    async def test_non_404_head_propagates_and_skips_put(self):
        from unittest.mock import AsyncMock, MagicMock

        from botocore.exceptions import ClientError

        from vfs.stores.s3_blob import S3BlobStore

        store = S3BlobStore("s3://test-bucket/aifs")
        fake_client = MagicMock()
        fake_client.head_object = AsyncMock(
            side_effect=ClientError(
                {"Error": {"Code": "500", "Message": "Internal Server Error"}},
                "HeadObject",
            )
        )
        fake_client.put_object = AsyncMock()

        async def _stub_ensure_client():
            return fake_client

        store._ensure_client = _stub_ensure_client  # type: ignore[assignment]

        content_hash = "abcdef1234" + "0" * 54
        with pytest.raises(ClientError):
            await store.put(content_hash=content_hash, data=b"data")
        fake_client.put_object.assert_not_called()

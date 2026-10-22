"""A SQLite store that publishes a competing version on demand, to drive a publish down its retry path."""

from __future__ import annotations

from collections.abc import AsyncGenerator
import contextlib
from pathlib import Path

from tests.store_builders import make_version

from vfs.config import VFSConfig
from vfs.errors import ConflictError
from vfs.models import FileMeta, VersionMeta
from vfs.stores.sqlite_metadata import SQLiteMetadataStore
from vfs.vfs import VFS

PATH = "/a.md"


class ArmedRaceStore(SQLiteMetadataStore):
    """A SQLite store that, once armed, publishes a competing version the next time ``PATH`` is read.

    Set ``competitor_is_tombstone`` to arm it: ``True`` publishes a tombstone, as a concurrent
    delete would, and ``False`` a content version.  ``lost_publishes`` counts the conditional
    publishes that found another version current.  With ``replaced_after_race``, every read of
    ``PATH`` after the race reports another file there.
    """

    def __init__(self, db_path: str) -> None:
        super().__init__(db_path)
        self.competitor_is_tombstone: bool | None = None
        self.replaced_after_race = False
        self.raced = False
        self.lost_publishes = 0

    async def put_version(
        self, *, version: VersionMeta, expected_version: int | None = None, expected_path: str | None = None
    ) -> None:
        try:
            await super().put_version(version=version, expected_version=expected_version, expected_path=expected_path)
        except ConflictError:
            self.lost_publishes += 1
            raise

    async def get_file(self, *, namespace_id: str, path: str) -> FileMeta | None:
        result = await super().get_file(namespace_id=namespace_id, path=path)
        if path == PATH and result is not None and self.raced and self.replaced_after_race:
            return result.model_copy(update={"id": "another-file"})
        if path == PATH and result is not None and self.competitor_is_tombstone is not None:
            competitor = make_version(
                namespace_id,
                file_id=result.id,
                num=result.current_version_number + 1,
                content_hash="" if self.competitor_is_tombstone else "race",
                size=0 if self.competitor_is_tombstone else 4,
                is_tombstone=self.competitor_is_tombstone,
                created_by="racer",
            )
            self.competitor_is_tombstone = None
            self.raced = True
            await super().put_version(version=competitor, expected_version=result.current_version_number)
        return result


@contextlib.asynccontextmanager
async def racing_world(tmp_path: Path) -> AsyncGenerator[tuple[VFS, str, str, str]]:
    """Yield a VFS over an ``ArmedRaceStore``, a namespace, a principal with read, write, and delete on ``/``, and its admin."""
    vfs = VFS(
        VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path / 'meta.db'}",
            blob_store_uri=f"file://{tmp_path / 'blobs'}/",
            otel_enabled=False,
        )
    )
    vfs._meta = ArmedRaceStore(str(tmp_path / "meta.db"))
    await vfs.initialize()
    try:
        admin = await vfs.create_principal("admin")
        ns = await vfs.create_namespace("ns", principal_id=admin.id)
        await vfs.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
        agent = await vfs.create_principal("agent")
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=agent.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write", "delete"},
        )
        yield vfs, ns.id, agent.id, admin.id
    finally:
        await vfs.close()

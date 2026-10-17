"""Ephemeral VFS lifecycle for the demo: built in a temp directory, deleted on exit.

The store is a SQLite metadata store and a local blob store under the temp directory.
It is seeded with a copy of this repo's specs, so the agent never reaches the real files.
Nothing persists across restarts.
"""

from __future__ import annotations

from dataclasses import dataclass
import pathlib
import shutil
import tempfile

from vfs import VFS, Session, VFSConfig


@dataclass(kw_only=True)
class DemoWorld:
    """The live objects the server shares across every request and inspector call."""

    vfs: VFS
    namespace_id: str
    admin_id: str  # full-visibility principal used by the read-only inspector
    agent_id: str  # constrained principal the LLM acts as
    tmp_dir: str


async def build_world(repo_root: pathlib.Path) -> DemoWorld:
    """Build the ephemeral VFS with an admin and an agent principal, and seed it with the repo's specs.

    The agent principal has every operation the admin has except `admin`.
    """
    tmp_dir = tempfile.mkdtemp(prefix="vfs-demo-")
    config = VFSConfig(
        metadata_store_uri=f"sqlite:///{tmp_dir}/demo.db",
        blob_store_uri=f"file:///{tmp_dir}/blobs/",
        otel_enabled=False,
        audit_log_enabled=False,
        blob_cache_enabled=False,
    )
    vfs = VFS(config)
    await vfs.initialize()

    ns = await vfs.create_namespace("demo", principal_id="system")
    admin = await vfs.create_principal("admin", principal_type="user")
    await vfs.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
    await vfs.grant(
        grantor_id=admin.id,
        grantee_id=admin.id,
        namespace_id=ns.id,
        path_prefix="/",
        operations={"admin", "read", "write", "delete", "execute"},
    )

    agent_principal = await vfs.create_principal("agent", principal_type="agent")
    await vfs.grant(
        grantor_id=admin.id,
        grantee_id=agent_principal.id,
        namespace_id=ns.id,
        path_prefix="/",
        operations={"read", "write", "delete", "execute"},
    )

    await _seed_specs(vfs, namespace_id=ns.id, principal_id=admin.id, repo_root=repo_root)

    return DemoWorld(vfs=vfs, namespace_id=ns.id, admin_id=admin.id, agent_id=agent_principal.id, tmp_dir=tmp_dir)


async def _seed_specs(vfs: VFS, *, namespace_id: str, principal_id: str, repo_root: pathlib.Path) -> list[str]:
    """Write `NORTH-STAR.md` and each `specs/*/spec.md` into the VFS; return the VFS paths written.

    Skips a missing source file.
    """
    session = Session(vfs, namespace_id=namespace_id, principal_id=principal_id)
    sources: list[tuple[pathlib.Path, str]] = [(repo_root / ".specs" / "NORTH-STAR.md", "/NORTH-STAR.md")]
    for spec in sorted((repo_root / ".specs" / "specs").glob("*/spec.md")):
        sources.append((spec, f"/specs/{spec.parent.name}/spec.md"))

    written: list[str] = []
    for src, vfs_path in sources:
        if not src.is_file():
            continue
        await session.write(vfs_path, data=src.read_bytes())
        written.append(vfs_path)
    return written


async def teardown_world(world: DemoWorld) -> None:
    """Close the VFS and delete the temp directory that `build_world` created."""
    await world.vfs.close()
    shutil.rmtree(world.tmp_dir, ignore_errors=True)

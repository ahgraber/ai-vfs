"""Tests that the Alembic initial migration matches the shared Core schema."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import posixpath
import shutil
import subprocess
import sys

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
import pytest
import sqlalchemy as sa

from vfs.stores.schema import metadata

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _alembic_config(db_url: str) -> Config:
    cfg = Config(str(_REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


@pytest.fixture
def db_url(tmp_path):
    return f"sqlite:///{tmp_path}/migrated.db"


def test_initial_migration_matches_core_schema(db_url):
    """After upgrading to head, the live database has no differences from the Core schema.

    ``compare_metadata`` inspects tables, columns, types, nullability, constraints, and
    indexes, so a non-empty diff means the migration has drifted from ``schema.py``.
    """
    command.upgrade(_alembic_config(db_url), "head")

    engine = sa.create_engine(db_url)
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(connection)
            diff = compare_metadata(context, metadata)
    finally:
        engine.dispose()

    assert diff == [], f"migration drifted from schema.py: {diff}"


def test_migrations_run_through_an_async_driver_url(tmp_path):
    """The runtime drivers are async-only (``asyncpg``), so ``alembic upgrade head`` must
    accept the same async URL the store uses; ``aiosqlite`` exercises that path locally."""
    command.upgrade(_alembic_config(f"sqlite+aiosqlite:///{tmp_path}/async.db"), "head")

    engine = sa.create_engine(f"sqlite:///{tmp_path}/async.db")
    try:
        with engine.connect() as connection:
            revision = connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar()
    finally:
        engine.dispose()

    assert revision == ScriptDirectory.from_config(_alembic_config("sqlite://")).get_current_head()


def test_running_migrations_in_process_leaves_the_library_loggers_enabled(db_url):
    """Alembic's ``fileConfig`` disables every existing logger by default, which would
    silence the library's warnings for the rest of a process that migrates in-process."""
    import vfs.vfs  # noqa: F401 — creates the library logger before the migration runs

    command.upgrade(_alembic_config(db_url), "head")

    assert logging.getLogger("vfs.vfs").disabled is False


def test_migration_downgrade_drops_all_tables(db_url):
    """Downgrading to base removes every schema table (only alembic bookkeeping remains)."""
    cfg = _alembic_config(db_url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")

    engine = sa.create_engine(db_url)
    try:
        remaining = [t for t in sa.inspect(engine).get_table_names() if t != "alembic_version"]
    finally:
        engine.dispose()

    assert remaining == []


def test_core_schema_declares_file_identity_contract():
    """Validates: SQL metadata keys versions by stable file identity."""
    files = metadata.tables["files"]
    versions = metadata.tables["versions"]

    assert set(files.primary_key.columns.keys()) == {"id"}
    assert {"namespace_id", "path", "parent_path", "former_path"} <= set(files.c.keys())
    assert "file_id" in versions.c
    assert "file_path" not in versions.c
    assert any(set(constraint.columns.keys()) == {"file_id", "version_number"} for constraint in versions.constraints)


def test_core_schema_declares_gc_and_index_coordination_tables():
    """Validates: registry, lease, progress, and profile state is durable metadata."""
    assert {"blobs", "gc_leases", "gc_progress", "reindex_progress", "index_profiles"} <= set(metadata.tables)
    assert {
        "content_hash",
        "first_seen_at",
        "last_touched_at",
        "reclaim_owner",
        "reclaim_expires_at",
    } <= set(metadata.tables["blobs"].c.keys())


def test_0003_backfills_file_identity_and_parent_path(db_url):
    """Validates: legacy path-keyed rows upgrade to stable file identities."""
    cfg = _alembic_config(db_url)
    command.upgrade(cfg, "0002_search_text_artifacts")
    engine = sa.create_engine(db_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO files "
                    "(namespace_id, path, current_version_id, current_version_number, created_at, updated_at, is_deleted) "
                    "VALUES ('ns', '/notes/a.md', 'v2', 2, '2026-01-01T00:00:00+00:00', "
                    "'2026-01-02T00:00:00+00:00', 0)"
                )
            )
            for version_id, version_number in (("v1", 1), ("v2", 2)):
                connection.execute(
                    sa.text(
                        "INSERT INTO versions "
                        "(id, file_path, namespace_id, version_number, content_hash, size, created_at, "
                        "created_by, is_tombstone, search_meta, parent_version_id) "
                        "VALUES (:id, '/notes/a.md', 'ns', :number, :hash, 1, "
                        "'2026-01-01T00:00:00+00:00', 'p', 0, '{}', NULL)"
                    ),
                    {"id": version_id, "number": version_number, "hash": f"hash-{version_number}"},
                )

        command.upgrade(cfg, "0003_file_identity")

        with engine.connect() as connection:
            file_row = connection.execute(sa.text("SELECT id, path, parent_path FROM files")).mappings().one()
            version_rows = (
                connection.execute(sa.text("SELECT file_id FROM versions ORDER BY version_number")).mappings().all()
            )
    finally:
        engine.dispose()

    assert len(file_row["id"]) == 26
    assert file_row["parent_path"] == posixpath.dirname(file_row["path"])
    assert [row["file_id"] for row in version_rows] == [file_row["id"], file_row["id"]]


def test_0004_seeds_blobs_and_index_profiles(db_url):
    """Validates: existing content and native-search profiles enter their registries."""
    cfg = _alembic_config(db_url)
    command.upgrade(cfg, "0003_file_identity")
    engine = sa.create_engine(db_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO files "
                    "(id, namespace_id, path, parent_path, former_path, current_version_id, "
                    "current_version_number, created_at, updated_at, is_deleted) "
                    "VALUES ('01JQXYZFILE00000000000000', 'ns', '/a', '/', NULL, 'v1', 1, "
                    "'2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', 0)"
                )
            )
            connection.execute(
                sa.text(
                    "INSERT INTO versions "
                    "(id, file_id, namespace_id, version_number, content_hash, size, created_at, "
                    "created_by, is_tombstone, search_meta, parent_version_id) "
                    "VALUES ('v1', '01JQXYZFILE00000000000000', 'ns', 1, 'hash-a', 1, "
                    "'2026-01-01T00:00:00+00:00', 'p', 0, '{}', NULL)"
                )
            )

        command.upgrade(cfg, "0004_gc_and_index_tables")

        with engine.connect() as connection:
            blob_hashes = connection.execute(sa.text("SELECT content_hash FROM blobs")).scalars().all()
            profiles = dict(
                connection.execute(sa.text("SELECT provider_key, serving_params_hash FROM index_profiles")).all()
            )
    finally:
        engine.dispose()

    assert blob_hashes == ["hash-a"]
    assert profiles == {
        "vfs.postgres_fts": "2decf778355a69e3",
        "vfs.sqlite_fts5": "2c7b6da619d5404f",
    }


@pytest.fixture(scope="module")
def installed_wheel(tmp_path_factory) -> Path:
    """Build the wheel and install it, without dependencies, into a bare target directory."""
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("requires uv to build the wheel")
    dist = tmp_path_factory.mktemp("dist")
    target = tmp_path_factory.mktemp("installed")
    subprocess.run(  # noqa: S603 — fixed argv, no shell
        [uv, "build", "--wheel", "--out-dir", str(dist)], cwd=_REPO_ROOT, check=True, capture_output=True
    )
    (wheel,) = dist.glob("*.whl")
    subprocess.run(  # noqa: S603 — fixed argv, no shell
        [uv, "pip", "install", "--no-deps", "--target", str(target), "--python", sys.executable, str(wheel)],
        check=True,
        capture_output=True,
    )
    return target


@pytest.mark.parametrize("start_revision", [None, "0003_file_identity"], ids=["fresh", "earlier-revision"])
def test_installed_wheel__ai_vfs_migrate_outside_the_checkout__reaches_the_required_revision(
    installed_wheel, tmp_path, start_revision
):
    """PackagedMigrationsUpgradeDatabase: the wheel carries the scripts and the console script,
    and they run with no checkout on the path or in the working directory."""
    from vfs.stores.postgres_metadata import REQUIRED_SCHEMA_REVISION

    db_path = tmp_path / "installed.db"
    if start_revision is not None:
        command.upgrade(_alembic_config(f"sqlite:///{db_path}"), start_revision)
    env = {k: v for k, v in os.environ.items() if k not in {"ALEMBIC_DB_URL", "PYTHONPATH"}}
    env |= {"PYTHONPATH": str(installed_wheel), "AIFS_METADATA_STORE_URI": f"sqlite:///{db_path}"}
    imported_from = subprocess.run(  # noqa: S603 — fixed argv, no shell
        [sys.executable, "-c", "import vfs; print(vfs.__file__)"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    ).stdout

    result = subprocess.run(  # noqa: S603 — fixed argv, no shell
        [str(installed_wheel / "bin" / "ai-vfs-migrate")], cwd=tmp_path, env=env, capture_output=True, text=True
    )

    assert Path(imported_from.strip()).is_relative_to(installed_wheel)
    assert result.returncode == 0, result.stderr
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as connection:
            revision = connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar()
    finally:
        engine.dispose()
    assert revision == REQUIRED_SCHEMA_REVISION


def test_postgres_store_expects_the_latest_migration():
    """MetadataStoreProtocol (MigratedSchemaRequired): the revision PostgreSQL startup demands
    is the scripts' head.  The store carries the revision as a constant; this keeps a new migration from shipping without updating it, which would
    make startup refuse every correctly migrated database."""
    from vfs.stores.postgres_metadata import REQUIRED_SCHEMA_REVISION

    head = ScriptDirectory.from_config(_alembic_config("sqlite://")).get_current_head()

    assert head == REQUIRED_SCHEMA_REVISION

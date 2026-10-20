"""Tests for ``ai-vfs-migrate`` (MetadataStoreProtocol: PackagedMigrationsUpgradeDatabase,
UnversionedSchemaRefused), run in-process against SQLite."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa

from vfs.stores.postgres_metadata import REQUIRED_SCHEMA_REVISION
from vfs.stores.schema import metadata

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _revision(db_path: Path) -> str | None:
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as connection:
            if not sa.inspect(connection).has_table("alembic_version"):
                return None
            return connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar()
    finally:
        engine.dispose()


def _table_names(db_path: Path) -> set[str]:
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        return set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()


@pytest.fixture
def migrate(monkeypatch, tmp_path):
    """Run the command's entry point from a directory outside the checkout; return its exit code."""
    from vfs.migrate import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AIFS_METADATA_STORE_URI", raising=False)
    monkeypatch.delenv("ALEMBIC_DB_URL", raising=False)

    def run() -> int:
        with pytest.raises(SystemExit) as exit_info:
            main([])
        return exit_info.value.code

    return run


def test_migrate__fresh_database__reaches_the_required_revision(migrate, monkeypatch, tmp_path):
    db_path = tmp_path / "fresh.db"
    monkeypatch.setenv("AIFS_METADATA_STORE_URI", f"sqlite:///{db_path}")

    exit_code = migrate()

    assert exit_code == 0
    assert _revision(db_path) == REQUIRED_SCHEMA_REVISION


def test_migrate__database_at_an_earlier_revision__reaches_the_required_revision(migrate, monkeypatch, tmp_path):
    db_path = tmp_path / "older.db"
    older = Config(str(_REPO_ROOT / "alembic.ini"))
    older.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(older, "0003_file_identity")
    monkeypatch.setenv("AIFS_METADATA_STORE_URI", f"sqlite:///{db_path}")

    exit_code = migrate()

    assert exit_code == 0
    assert _revision(db_path) == REQUIRED_SCHEMA_REVISION


def test_migrate__metadata_store_uri_unset__fails_without_creating_the_default_database(migrate, tmp_path, capsys):
    exit_code = migrate()

    assert exit_code != 0
    assert "AIFS_METADATA_STORE_URI" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "uri", ["postgresql://u@h/db", "postgres://u@h/db", "postgresql+asyncpg://u@h/db"], ids=lambda u: u.split(":")[0]
)
def test_migrate__every_postgres_uri_form__targets_the_asyncpg_driver(uri):
    """URIBasedStoreResolution: the command accepts every PostgreSQL URI form that the VFS accepts."""
    from vfs.migrate import _database_url

    url = _database_url(uri)

    assert (url.drivername, url.host, url.database) == ("postgresql+asyncpg", "h", "db")


@pytest.mark.parametrize("uri", ["mongodb://localhost/aifs", "mongodb+srv://cluster.example.net/aifs"])
def test_migrate__every_mongodb_uri_form__has_nothing_to_migrate(uri):
    """Both MongoDB URI forms name the document backend, which has no migrations."""
    from vfs.migrate import _database_url, _MigrateError

    with pytest.raises(_MigrateError, match="no schema migrations"):
        _database_url(uri)


def test_migrate__document_store_uri__fails_naming_the_backend(migrate, monkeypatch, capsys):
    monkeypatch.setenv("AIFS_METADATA_STORE_URI", "mongodb://localhost/aifs")

    exit_code = migrate()

    assert exit_code != 0
    assert "mongodb" in capsys.readouterr().err


def test_migrate__alembic_db_url_set__migrates_the_configured_database(migrate, monkeypatch, tmp_path):
    configured = tmp_path / "configured.db"
    elsewhere = tmp_path / "elsewhere.db"
    monkeypatch.setenv("AIFS_METADATA_STORE_URI", f"sqlite:///{configured}")
    monkeypatch.setenv("ALEMBIC_DB_URL", f"sqlite:///{elsewhere}")

    exit_code = migrate()

    assert exit_code == 0
    assert _revision(configured) == REQUIRED_SCHEMA_REVISION
    assert not elsewhere.exists()


def test_migrate__percent_in_database_url__is_passed_through_unchanged(migrate, monkeypatch, tmp_path):
    """A URL-encoded password carries ``%``, which Alembic's ini interpolation would reject."""
    db_path = tmp_path / "pct%41.db"
    monkeypatch.setenv("AIFS_METADATA_STORE_URI", f"sqlite:///{db_path}")

    exit_code = migrate()

    assert exit_code == 0
    assert _revision(db_path) == REQUIRED_SCHEMA_REVISION


def test_migrate__tables_without_a_version_record__refused_without_change(migrate, monkeypatch, tmp_path, capsys):
    db_path = tmp_path / "unversioned.db"
    engine = sa.create_engine(f"sqlite:///{db_path}")
    metadata.create_all(engine)
    engine.dispose()
    tables_before = _table_names(db_path)
    monkeypatch.setenv("AIFS_METADATA_STORE_URI", f"sqlite:///{db_path}")

    exit_code = migrate()

    assert exit_code != 0
    assert _table_names(db_path) == tables_before
    err = capsys.readouterr().err
    assert "stamp" in err
    assert "0002_search_text_artifacts" in err


def test_migrate__run__sets_the_process_title(migrate, monkeypatch, tmp_path):
    import setproctitle

    captured: list[str] = []
    monkeypatch.setattr(setproctitle, "setproctitle", lambda title: captured.append(title))
    monkeypatch.setenv("AIFS_METADATA_STORE_URI", f"sqlite:///{tmp_path / 'titled.db'}")

    migrate()

    assert captured == ["ai-vfs: migrate"]

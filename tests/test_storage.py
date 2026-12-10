"""The database schema grows with migrations, on SQLite and on PostgreSQL alike."""

import sqlite3
from contextlib import closing

from flarepost import storage


def test_a_sqlite_database_from_before_draft_owners_is_upgraded(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as old:
        old.executescript(storage.SCHEMA)
    monkeypatch.setenv("FLAREPOST_DB", str(path))

    with closing(storage.connect()) as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(drafts)")}
        version = storage.schema_version(conn)

    assert "owner" in columns
    assert version == len(storage.MIGRATIONS)


def test_connecting_again_does_not_apply_a_migration_twice():
    with closing(storage.connect()):
        pass

    with closing(storage.connect()) as conn:
        assert storage.schema_version(conn) == len(storage.MIGRATIONS)


def test_a_file_path_means_sqlite(tmp_path, monkeypatch):
    monkeypatch.setenv("FLAREPOST_DB", str(tmp_path / "flarepost.db"))

    with closing(storage.connect()) as conn:
        assert not conn.postgres


def test_a_postgresql_url_is_shown_without_its_password(monkeypatch):
    monkeypatch.setenv("FLAREPOST_DB", "postgresql://flarepost:s3cret@postgres:5432/flarepost")

    assert storage.describe() == "postgresql://flarepost@postgres:5432/flarepost"
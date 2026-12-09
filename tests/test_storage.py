"""The database schema grows with migrations, so databases made by older versions keep working."""

import sqlite3
from contextlib import closing

from flarepost import storage


def test_a_database_from_before_draft_owners_is_upgraded(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as old:
        old.executescript(storage.SCHEMA)
    monkeypatch.setenv("FLAREPOST_DB", str(path))

    with closing(storage.connect()) as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(drafts)")}
        version = conn.execute("PRAGMA user_version").fetchone()[0]

    assert "owner" in columns
    assert version == len(storage.MIGRATIONS)


def test_connecting_again_does_not_apply_a_migration_twice():
    with closing(storage.connect()):
        pass

    with closing(storage.connect()) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]

    assert version == len(storage.MIGRATIONS)
"""Where Flarepost keeps incidents, their timeline and drafts: SQLite on one machine, PostgreSQL when shared.

FLAREPOST_DB chooses the engine. A file path, by default ~/.flarepost/flarepost.db,
means SQLite: one person running Flarepost over stdio. A postgresql:// URL means
PostgreSQL: every deployment where several instances share the same data. The
SQL is written once, with ? for each parameter, and runs on both.
"""

import atexit
import os
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from flarepost.domain import EntryKind, Incident, Severity, Status, StatusUpdateDraft, TimelineEntry

DB_ENV = "FLAREPOST_DB"
DEFAULT_DB_PATH = Path.home() / ".flarepost" / "flarepost.db"
POSTGRES_SCHEMES = ("postgresql://", "postgres://")
# Connections each instance keeps to PostgreSQL. A tool call holds one for milliseconds.
POOL_SIZE = 5
# Names the lock every instance takes while it migrates. Any number works, if all use the same one.
MIGRATION_LOCK = 4_310_917

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    service TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('sev1', 'sev2', 'sev3', 'sev4')),
    status TEXT NOT NULL CHECK (status IN ('open', 'investigating', 'mitigated', 'resolved')),
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS timeline (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL REFERENCES incidents (id),
    kind TEXT NOT NULL CHECK (kind IN ('created', 'status', 'severity', 'note')),
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drafts (
    id TEXT PRIMARY KEY,
    incident_id INTEGER NOT NULL REFERENCES incidents (id),
    message TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
"""

# The same tables in PostgreSQL's own types: identity columns and real timestamps.
POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    title TEXT NOT NULL,
    service TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('sev1', 'sev2', 'sev3', 'sev4')),
    status TEXT NOT NULL CHECK (status IN ('open', 'investigating', 'mitigated', 'resolved')),
    description TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS timeline (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    incident_id BIGINT NOT NULL REFERENCES incidents (id),
    kind TEXT NOT NULL CHECK (kind IN ('created', 'status', 'severity', 'note')),
    message TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS drafts (
    id TEXT PRIMARY KEY,
    incident_id BIGINT NOT NULL REFERENCES incidents (id),
    message TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);
"""

# Changes to databases that already exist, in order, on both engines. CREATE TABLE
# IF NOT EXISTS never touches a table that is already there, so every later change
# goes here. SQLite counts the applied ones in PRAGMA user_version, PostgreSQL in
# the schema_version table.
MIGRATIONS = [
    # A draft remembers who started it (the token's sub), so nobody else can use its handle.
    "ALTER TABLE drafts ADD COLUMN owner TEXT",
]

_pools: dict[str, ConnectionPool] = {}
_pools_lock = threading.Lock()


class Database:
    """One open connection, to SQLite or to PostgreSQL. Closing it gives it back."""

    def __init__(self, connection, postgres: bool, release: Callable[[object], None]):
        self._connection = connection
        self.postgres = postgres
        self._release = release

    def execute(self, sql: str, params=()):
        """Run one statement, written with ? for each parameter as SQLite expects. PostgreSQL gets %s."""
        if self.postgres:
            sql = sql.replace("?", "%s")
        return self._connection.execute(sql, params)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Everything inside is saved together, or nothing is.

        psycopg's own `with connection:` would also close the connection, so
        PostgreSQL uses an explicit transaction block instead.
        """
        if self.postgres:
            with self._connection.transaction():
                yield
        else:
            with self._connection:
                yield

    def timestamp(self, moment: datetime):
        """How a moment is stored: a real timestamp in PostgreSQL, ISO 8601 text in SQLite."""
        return moment if self.postgres else moment.isoformat()

    def close(self) -> None:
        self._release(self._connection)


def describe() -> str:
    """Where the data lives, safe to print: a PostgreSQL URL loses its password."""
    where = os.environ.get(DB_ENV) or str(DEFAULT_DB_PATH)
    if not where.startswith(POSTGRES_SCHEMES):
        return where
    url = urlsplit(where)
    host = url.hostname or ""
    if url.port:
        host = f"{host}:{url.port}"
    user = f"{url.username}@" if url.username else ""
    return urlunsplit((url.scheme, user + host, url.path, "", ""))


def connect() -> Database:
    """A connection to the configured database, with its schema up to date."""
    where = os.environ.get(DB_ENV) or str(DEFAULT_DB_PATH)
    if where.startswith(POSTGRES_SCHEMES):
        pool = _pool(where)
        return Database(pool.getconn(), postgres=True, release=pool.putconn)
    path = Path(where)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _migrate(conn)
    return Database(conn, postgres=False, release=lambda connection: connection.close())


def schema_version(conn: Database) -> int:
    """How many of the MIGRATIONS this database has."""
    if conn.postgres:
        row = conn.execute("SELECT version FROM schema_version").fetchone()
        return row["version"] if row else 0
    return conn.execute("PRAGMA user_version").fetchone()[0]


def create_incident(
    conn: Database,
    title: str,
    service: str,
    severity: Severity,
    description: str = "",
) -> Incident:
    now = datetime.now(UTC)
    with conn.transaction():
        incident_id = conn.execute(
            "INSERT INTO incidents "
            "(title, service, severity, status, description, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (title, service, severity, Status.OPEN, description, conn.timestamp(now), conn.timestamp(now)),
        ).fetchall()[0]["id"]
        _add_entry(conn, incident_id, EntryKind.CREATED, f"Incident opened as {severity}", now)
    return Incident(
        id=incident_id,
        title=title,
        service=service,
        severity=severity,
        status=Status.OPEN,
        description=description,
        created_at=now,
        updated_at=now,
    )


def get_incident(conn: Database, incident_id: int) -> Incident | None:
    row = conn.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
    return _to_incident(row) if row else None


def list_incidents(
    conn: Database,
    status: Status | None = None,
    service: str | None = None,
    severity: Severity | None = None,
    before_id: int | None = None,
    limit: int | None = None,
) -> list[Incident]:
    conditions: list[str] = []
    params: list[object] = []
    if status is not None:
        conditions.append("status = ?")
        params.append(status)
    if service is not None:
        conditions.append("service = ?")
        params.append(service)
    if severity is not None:
        conditions.append("severity = ?")
        params.append(severity)
    if before_id is not None:
        conditions.append("id < ?")
        params.append(before_id)

    query = "SELECT * FROM incidents"
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY id DESC"
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)
    return [_to_incident(row) for row in conn.execute(query, params)]


def unresolved_incidents(conn: Database) -> list[Incident]:
    """Every incident that is not resolved yet, oldest first.

    The one place that says which incidents still need attention: the daily
    digest posts them and the incident board shows them.
    """
    rows = conn.execute("SELECT * FROM incidents WHERE status <> ? ORDER BY id", (Status.RESOLVED,))
    return [_to_incident(row) for row in rows]


def incident_ids_starting_with(
    conn: Database, prefix: str, limit: int
) -> tuple[list[int], int]:
    """Ids whose digits start with prefix, newest first, and how many match in total."""
    pattern = f"{prefix}%"
    total = conn.execute(
        "SELECT COUNT(*) AS total FROM incidents WHERE CAST(id AS TEXT) LIKE ?", (pattern,)
    ).fetchone()["total"]
    rows = conn.execute(
        "SELECT id FROM incidents WHERE CAST(id AS TEXT) LIKE ? ORDER BY id DESC LIMIT ?",
        (pattern, limit),
    )
    return [row["id"] for row in rows], total


def update_incident(
    conn: Database,
    incident_id: int,
    status: Status | None = None,
    severity: Severity | None = None,
    note: str | None = None,
) -> Incident | None:
    current = get_incident(conn, incident_id)
    if current is None:
        return None

    now = datetime.now(UTC)
    new_status = status or current.status
    new_severity = severity or current.severity
    with conn.transaction():
        conn.execute(
            "UPDATE incidents SET status = ?, severity = ?, updated_at = ? WHERE id = ?",
            (new_status, new_severity, conn.timestamp(now), incident_id),
        )
        if new_status != current.status:
            message = f"Status changed from {current.status} to {new_status}"
            _add_entry(conn, incident_id, EntryKind.STATUS, message, now)
        if new_severity != current.severity:
            message = f"Severity changed from {current.severity} to {new_severity}"
            _add_entry(conn, incident_id, EntryKind.SEVERITY, message, now)
        if note:
            _add_entry(conn, incident_id, EntryKind.NOTE, note, now)
    return get_incident(conn, incident_id)


def resolve_incident(conn: Database, incident_id: int, summary: str) -> Incident | None:
    """Resolve an incident and record what fixed it, in a single transaction."""
    current = get_incident(conn, incident_id)
    if current is None:
        return None

    now = datetime.now(UTC)
    with conn.transaction():
        conn.execute(
            "UPDATE incidents SET status = ?, updated_at = ? WHERE id = ?",
            (Status.RESOLVED, conn.timestamp(now), incident_id),
        )
        _add_entry(
            conn, incident_id, EntryKind.STATUS,
            f"Status changed from {current.status} to {Status.RESOLVED}", now,
        )
        _add_entry(conn, incident_id, EntryKind.NOTE, f"Resolution: {summary}", now)
    return get_incident(conn, incident_id)


def add_note(conn: Database, incident_id: int, message: str) -> TimelineEntry:
    now = datetime.now(UTC)
    with conn.transaction():
        entry_id = _add_entry(conn, incident_id, EntryKind.NOTE, message, now)
    return TimelineEntry(
        id=entry_id,
        incident_id=incident_id,
        kind=EntryKind.NOTE,
        message=message,
        created_at=now,
    )


def get_timeline(conn: Database, incident_id: int) -> list[TimelineEntry]:
    rows = conn.execute(
        "SELECT * FROM timeline WHERE incident_id = ? ORDER BY created_at, id",
        (incident_id,),
    )
    return [_to_entry(row) for row in rows]


def create_draft(
    conn: Database, incident_id: int, message: str, expires_at: datetime, owner: str | None
) -> StatusUpdateDraft:
    """Save a draft under a new id that is opaque and impossible to guess (128 random bits).

    owner is who started it: the sub of their token, or None without OAuth.
    """
    draft_id = f"drf_{secrets.token_urlsafe(16)}"
    with conn.transaction():
        conn.execute(
            "INSERT INTO drafts (id, incident_id, message, expires_at, owner) VALUES (?, ?, ?, ?, ?)",
            (draft_id, incident_id, message, conn.timestamp(expires_at), owner),
        )
    return StatusUpdateDraft(
        draft_id=draft_id, incident_id=incident_id, message=message, expires_at=expires_at
    )


def get_draft(conn: Database, draft_id: str, owner: str | None) -> StatusUpdateDraft | None:
    """The draft, only if this owner started it. Someone else's draft looks exactly like a missing one."""
    # IS NOT DISTINCT FROM is = that also matches NULL with NULL, so drafts made without OAuth still match.
    row = conn.execute(
        "SELECT * FROM drafts WHERE id = ? AND owner IS NOT DISTINCT FROM ?", (draft_id, owner)
    ).fetchone()
    return _to_draft(row) if row else None


def revise_draft(
    conn: Database, draft_id: str, owner: str | None, message: str, expires_at: datetime
) -> StatusUpdateDraft | None:
    with conn.transaction():
        conn.execute(
            "UPDATE drafts SET message = ?, expires_at = ? WHERE id = ? AND owner IS NOT DISTINCT FROM ?",
            (message, conn.timestamp(expires_at), draft_id, owner),
        )
    return get_draft(conn, draft_id, owner)


def delete_draft(conn: Database, draft_id: str, owner: str | None) -> None:
    with conn.transaction():
        conn.execute("DELETE FROM drafts WHERE id = ? AND owner IS NOT DISTINCT FROM ?", (draft_id, owner))


def finish_draft(conn: Database, draft_id: str, owner: str | None, note: str) -> TimelineEntry:
    """Record a published draft in the timeline and use it up, in a single transaction."""
    draft = get_draft(conn, draft_id, owner)
    now = datetime.now(UTC)
    with conn.transaction():
        entry_id = _add_entry(conn, draft.incident_id, EntryKind.NOTE, note, now)
        conn.execute("DELETE FROM drafts WHERE id = ? AND owner IS NOT DISTINCT FROM ?", (draft_id, owner))
    return TimelineEntry(
        id=entry_id,
        incident_id=draft.incident_id,
        kind=EntryKind.NOTE,
        message=note,
        created_at=now,
    )


def _pool(url: str) -> ConnectionPool:
    """One pool per URL, opened and migrated the first time anything needs it."""
    with _pools_lock:
        pool = _pools.get(url)
        if pool is None:
            pool = ConnectionPool(
                url,
                min_size=1,
                max_size=POOL_SIZE,
                # Each statement commits on its own unless it runs inside conn.transaction(),
                # so a connection never goes back to the pool in the middle of a transaction.
                kwargs={"autocommit": True, "row_factory": dict_row},
                # A connection broken by a PostgreSQL restart is replaced before anyone gets it.
                check=ConnectionPool.check_connection,
                open=True,
            )
            # Close the connections in order when the process exits, as when Kubernetes stops a pod.
            atexit.register(pool.close)
            with pool.connection() as conn:
                _migrate_postgres(conn)
            _pools[url] = pool
        return pool


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring a SQLite database up to date with every change in MIGRATIONS it does not have yet.

    BEGIN IMMEDIATE takes the write lock before reading the version, so when
    several processes start at once only one applies each change; the others
    wait, see the new version and skip it. SQLite rolls back the changes and
    the version together if anything fails.
    """
    if conn.execute("PRAGMA user_version").fetchone()[0] >= len(MIGRATIONS):
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        done = conn.execute("PRAGMA user_version").fetchone()[0]
        for statement in MIGRATIONS[done:]:
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {len(MIGRATIONS)}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _migrate_postgres(conn) -> None:
    """Create the tables and apply every change in MIGRATIONS, once, however many instances start together.

    pg_advisory_xact_lock makes the other instances wait until this
    transaction ends, so they find the work done. PostgreSQL rolls back the
    tables, the changes and the version together if anything fails.
    """
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
        conn.execute(POSTGRES_SCHEMA)
        row = conn.execute("SELECT version FROM schema_version").fetchone()
        done = row["version"] if row else 0
        for statement in MIGRATIONS[done:]:
            conn.execute(statement)
        if row is None:
            conn.execute("INSERT INTO schema_version (version) VALUES (%s)", (len(MIGRATIONS),))
        else:
            conn.execute("UPDATE schema_version SET version = %s", (len(MIGRATIONS),))


def _add_entry(
    conn: Database,
    incident_id: int,
    kind: EntryKind,
    message: str,
    now: datetime,
) -> int:
    return conn.execute(
        "INSERT INTO timeline (incident_id, kind, message, created_at) VALUES (?, ?, ?, ?) RETURNING id",
        (incident_id, kind, message, conn.timestamp(now)),
    ).fetchall()[0]["id"]


def _moment(value) -> datetime:
    """A stored moment as a UTC datetime: PostgreSQL gives a datetime, SQLite gives ISO text."""
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return moment.astimezone(UTC)


def _to_incident(row) -> Incident:
    return Incident(
        id=row["id"],
        title=row["title"],
        service=row["service"],
        severity=Severity(row["severity"]),
        status=Status(row["status"]),
        description=row["description"],
        created_at=_moment(row["created_at"]),
        updated_at=_moment(row["updated_at"]),
    )


def _to_entry(row) -> TimelineEntry:
    return TimelineEntry(
        id=row["id"],
        incident_id=row["incident_id"],
        kind=EntryKind(row["kind"]),
        message=row["message"],
        created_at=_moment(row["created_at"]),
    )


def _to_draft(row) -> StatusUpdateDraft:
    return StatusUpdateDraft(
        draft_id=row["id"],
        incident_id=row["incident_id"],
        message=row["message"],
        expires_at=_moment(row["expires_at"]),
    )
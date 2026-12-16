"""Storage on SQLite (local, tests) or Postgres (production, e.g. Neon), same SQL for both.

connect() takes a file path for SQLite or a postgresql:// URL. The few places where the
two databases differ are handled here: placeholders, auto-increment ids, the write lock
in claim_shift, and resetting the demo. Everything else is plain SQL both understand.
The booking claim is the one place that must be correct under concurrency."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS caregivers (
    id {PK}, name TEXT NOT NULL, phone TEXT UNIQUE NOT NULL,
    lat DOUBLE PRECISION NOT NULL, lon DOUBLE PRECISION NOT NULL, skills TEXT NOT NULL, languages TEXT NOT NULL,
    reliability DOUBLE PRECISION NOT NULL, max_weekly_hours DOUBLE PRECISION NOT NULL DEFAULT 40,
    opted_out INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS clients (
    id {PK}, name TEXT NOT NULL, area TEXT NOT NULL, lat DOUBLE PRECISION NOT NULL, lon DOUBLE PRECISION NOT NULL,
    needs TEXT NOT NULL, language TEXT NOT NULL, preferred TEXT NOT NULL, blocked TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shifts (
    id {PK}, client_id INTEGER NOT NULL REFERENCES clients(id),
    caregiver_id INTEGER REFERENCES caregivers(id), start TEXT NOT NULL, "end" TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('assigned', 'open', 'filled', 'escalated'))
);
CREATE INDEX IF NOT EXISTS shifts_by_caregiver ON shifts(caregiver_id, start);
CREATE TABLE IF NOT EXISTS callouts (
    id {PK}, shift_id INTEGER NOT NULL REFERENCES shifts(id),
    cancelled_by INTEGER REFERENCES caregivers(id), reason TEXT, status TEXT NOT NULL,
    created_at TEXT NOT NULL, resolved_at TEXT, summary TEXT
);
CREATE TABLE IF NOT EXISTS outreach (
    callout_id INTEGER NOT NULL REFERENCES callouts(id), caregiver_id INTEGER NOT NULL,
    PRIMARY KEY (callout_id, caregiver_id)
);
CREATE TABLE IF NOT EXISTS messages (
    id {PK}, callout_id INTEGER, caregiver_id INTEGER, direction TEXT NOT NULL,
    body TEXT NOT NULL, intent TEXT, at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_by_callout ON messages(callout_id);
CREATE INDEX IF NOT EXISTS callouts_by_status ON callouts(status);
CREATE TABLE IF NOT EXISTS inbound_seen (sid TEXT PRIMARY KEY, at TEXT NOT NULL);
"""
SCHEMA_VERSION = 2
TABLES = ["inbound_seen", "messages", "outreach", "callouts", "shifts", "clients", "caregivers"]
CHECKPOINT_TABLES = ["checkpoint_writes", "checkpoint_blobs", "checkpoints", "checkpoint_migrations"]


def is_postgres(target: str | Path) -> bool:
    return str(target).startswith(("postgres://", "postgresql://"))


class Row(dict):
    """A dict that also allows row[0], like sqlite3.Row, so callers never care which database they hit."""

    def __getitem__(self, key: Any) -> Any:
        return list(self.values())[key] if isinstance(key, int) else super().__getitem__(key)


class PgConnection:
    """Postgres connection borrowed from a pool, with the sqlite3 calls the code uses."""

    is_postgres = True

    def __init__(self, pool: Any) -> None:
        self._pool, self._conn = pool, pool.getconn()

    def execute(self, sql: str, params: tuple | list = ()) -> Any:
        return self._conn.execute(sql.replace("%", "%%").replace("?", "%s"), params)  # psycopg uses %s, so a literal % becomes %%

    def executescript(self, sql: str) -> None:
        self._conn.execute(sql)

    def close(self) -> None:
        if self._conn is not None:
            self._pool.putconn(self._conn)
            self._conn = None


_pools: dict[str, Any] = {}
_pools_lock = threading.Lock()


def _row_factory(cursor: Any) -> Any:
    names = [c.name for c in cursor.description or []]
    return lambda values: Row(zip(names, values, strict=True))


def pool(url: str, **kwargs: Any) -> Any:
    """One pool per database URL: opening a TLS connection to a cloud database costs far more than a query."""
    from psycopg_pool import ConnectionPool

    key = url + repr(sorted(kwargs))
    with _pools_lock:
        if key not in _pools:
            _pools[key] = ConnectionPool(url, min_size=1, max_size=25, open=True, kwargs={
                "autocommit": True, "prepare_threshold": None, **kwargs})
        return _pools[key]


def connect(path: str | Path) -> Any:
    if is_postgres(path):
        return PgConnection(pool(str(path), row_factory=_row_factory))
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")  # readers never block the writer
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init(conn: Any) -> None:
    """Create tables, then apply migrations for databases made by older versions."""
    if getattr(conn, "is_postgres", False):
        conn.executescript(SCHEMA.replace("{PK}", "INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"))
        conn.execute("ALTER TABLE caregivers ADD COLUMN IF NOT EXISTS opted_out INTEGER NOT NULL DEFAULT 0")
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(caregivers)")}
    if columns and "opted_out" not in columns:  # v1 -> v2
        conn.execute("ALTER TABLE caregivers ADD COLUMN opted_out INTEGER NOT NULL DEFAULT 0")
    conn.executescript(SCHEMA.replace("{PK}", "INTEGER PRIMARY KEY"))
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def is_empty(conn: Any) -> bool:
    init(conn)
    return conn.execute("SELECT 1 FROM caregivers LIMIT 1").fetchone() is None


def drop_all(url: str) -> None:
    """Demo reset on Postgres: drop the agency and the agent's saved state."""
    c = connect(url)
    try:
        c.execute("DROP TABLE IF EXISTS " + ", ".join(TABLES + CHECKPOINT_TABLES) + " CASCADE")
    finally:
        c.close()


def first_time_seen(conn: Any, sid: str, at: datetime) -> bool:
    """Twilio retries webhooks. Record each MessageSid once so a retry is not handled twice."""
    cur = conn.execute("INSERT INTO inbound_seen (sid, at) VALUES (?, ?) ON CONFLICT DO NOTHING", (sid, at.isoformat()))
    return cur.rowcount == 1


def normalize_phone(raw: str) -> str:
    """'+1 (555) 010-0001' -> '+15550100001'. Numbers without a country code are assumed to be US."""
    digits = "".join(ch for ch in raw if ch.isdigit())
    if raw.strip().startswith("+"):
        return "+" + digits
    return "+1" + digits if len(digits) == 10 else "+" + digits


def load_json(row: Any, *fields: str) -> dict:
    data = dict(row)
    for f in fields:
        data[f] = json.loads(data[f])
    return data


def claim_shift(conn: Any, shift_id: int, caregiver_id: int) -> str:
    """Book an open shift for one caregiver. Returns 'booked', 'taken' or 'conflict'.

    BEGIN IMMEDIATE takes SQLite's write lock before reading, so two caregivers who
    reply YES at the same instant are serialised: the first commits, the second sees
    status != 'open' and gets 'taken'. The overlap check runs inside the same
    transaction, so a caregiver can never end up in two places at once.
    Postgres locks only the shift row instead of the whole database: SELECT ... FOR UPDATE
    makes the second claim wait until the first commits, then it reads status = 'filled'.
    """
    pg = getattr(conn, "is_postgres", False)
    conn.execute("BEGIN" if pg else "BEGIN IMMEDIATE")
    try:
        lock = " FOR UPDATE" if pg else ""
        shift = conn.execute('SELECT start, "end", status FROM shifts WHERE id = ?' + lock, (shift_id,)).fetchone()
        if shift is None or shift["status"] != "open":
            conn.execute("ROLLBACK")
            return "taken"
        clash = conn.execute(
            """SELECT 1 FROM shifts WHERE caregiver_id = ? AND status IN ('assigned', 'filled')
               AND start < ? AND "end" > ? LIMIT 1""",
            (caregiver_id, shift["end"], shift["start"]),
        ).fetchone()
        if clash:
            conn.execute("ROLLBACK")
            return "conflict"
        cur = conn.execute(
            "UPDATE shifts SET caregiver_id = ?, status = 'filled' WHERE id = ? AND status = 'open'",
            (caregiver_id, shift_id),
        )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return "taken"
        conn.execute("COMMIT")
        return "booked"
    except Exception:
        conn.execute("ROLLBACK")
        raise


def log_message(conn: Any, callout_id: int | None, caregiver_id: int | None, direction: str,
                body: str, at: datetime, intent: str | None = None) -> None:
    conn.execute(
        "INSERT INTO messages (callout_id, caregiver_id, direction, body, intent, at) VALUES (?, ?, ?, ?, ?, ?)",
        (callout_id, caregiver_id, direction, body, intent, at.isoformat()),
    )

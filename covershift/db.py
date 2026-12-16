"""SQLite storage. The booking claim is the one place that must be correct under concurrency."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS caregivers (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, phone TEXT UNIQUE NOT NULL,
    lat REAL NOT NULL, lon REAL NOT NULL, skills TEXT NOT NULL, languages TEXT NOT NULL,
    reliability REAL NOT NULL, max_weekly_hours REAL NOT NULL DEFAULT 40,
    opted_out INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, area TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL,
    needs TEXT NOT NULL, language TEXT NOT NULL, preferred TEXT NOT NULL, blocked TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shifts (
    id INTEGER PRIMARY KEY, client_id INTEGER NOT NULL REFERENCES clients(id),
    caregiver_id INTEGER REFERENCES caregivers(id), start TEXT NOT NULL, "end" TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('assigned', 'open', 'filled', 'escalated'))
);
CREATE INDEX IF NOT EXISTS shifts_by_caregiver ON shifts(caregiver_id, start);
CREATE TABLE IF NOT EXISTS callouts (
    id INTEGER PRIMARY KEY, shift_id INTEGER NOT NULL REFERENCES shifts(id),
    cancelled_by INTEGER REFERENCES caregivers(id), reason TEXT, status TEXT NOT NULL,
    created_at TEXT NOT NULL, resolved_at TEXT, summary TEXT
);
CREATE TABLE IF NOT EXISTS outreach (
    callout_id INTEGER NOT NULL REFERENCES callouts(id), caregiver_id INTEGER NOT NULL,
    PRIMARY KEY (callout_id, caregiver_id)
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, callout_id INTEGER, caregiver_id INTEGER, direction TEXT NOT NULL,
    body TEXT NOT NULL, intent TEXT, at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_by_callout ON messages(callout_id);
CREATE INDEX IF NOT EXISTS callouts_by_status ON callouts(status);
CREATE TABLE IF NOT EXISTS inbound_seen (sid TEXT PRIMARY KEY, at TEXT NOT NULL);
"""
SCHEMA_VERSION = 2


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")  # readers never block the writer
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init(conn: sqlite3.Connection) -> None:
    """Create tables, then apply migrations for databases made by older versions."""
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(caregivers)")}
    if columns and "opted_out" not in columns:  # v1 -> v2
        conn.execute("ALTER TABLE caregivers ADD COLUMN opted_out INTEGER NOT NULL DEFAULT 0")
    conn.executescript(SCHEMA)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def first_time_seen(conn: sqlite3.Connection, sid: str, at: datetime) -> bool:
    """Twilio retries webhooks. Record each MessageSid once so a retry is not handled twice."""
    cur = conn.execute("INSERT OR IGNORE INTO inbound_seen (sid, at) VALUES (?, ?)", (sid, at.isoformat()))
    return cur.rowcount == 1


def normalize_phone(raw: str) -> str:
    """'+1 (555) 010-0001' -> '+15550100001'. Numbers without a country code are assumed to be US."""
    digits = "".join(ch for ch in raw if ch.isdigit())
    if raw.strip().startswith("+"):
        return "+" + digits
    return "+1" + digits if len(digits) == 10 else "+" + digits


def load_json(row: sqlite3.Row, *fields: str) -> dict:
    data = dict(row)
    for f in fields:
        data[f] = json.loads(data[f])
    return data


def claim_shift(conn: sqlite3.Connection, shift_id: int, caregiver_id: int) -> str:
    """Book an open shift for one caregiver. Returns 'booked', 'taken' or 'conflict'.

    BEGIN IMMEDIATE takes SQLite's write lock before reading, so two caregivers who
    reply YES at the same instant are serialised: the first commits, the second sees
    status != 'open' and gets 'taken'. The overlap check runs inside the same
    transaction, so a caregiver can never end up in two places at once.
    On Postgres the same logic is SELECT ... FOR UPDATE on the shift row.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        shift = conn.execute('SELECT start, "end", status FROM shifts WHERE id = ?', (shift_id,)).fetchone()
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


def log_message(conn: sqlite3.Connection, callout_id: int | None, caregiver_id: int | None, direction: str,
                body: str, at: datetime, intent: str | None = None) -> None:
    conn.execute(
        "INSERT INTO messages (callout_id, caregiver_id, direction, body, intent, at) VALUES (?, ?, ?, ?, ?, ?)",
        (callout_id, caregiver_id, direction, body, intent, at.isoformat()),
    )

"""SQLite schema and connection helpers.

All monetary and weight quantities are stored as decimal TEXT. SQLite's
INTEGER is 64-bit, while the specification allows arbitrary positive
integers; keeping them as text keeps the ledger exact for very large values.
Arithmetic is done in Python (arbitrary precision) and validated on the way in.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS donors (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    suspended  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS donations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    donor_id   INTEGER NOT NULL REFERENCES donors(id),
    project_id INTEGER NOT NULL REFERENCES projects(id),
    amount     TEXT NOT NULL,
    revoked_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_donations_project
    ON donations(project_id, revoked_at);

CREATE TABLE IF NOT EXISTS publications (
    version      INTEGER PRIMARY KEY,
    available    TEXT NOT NULL,
    total_weight TEXT NOT NULL,
    allocated    TEXT NOT NULL,
    retained     TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('open', 'closed')),
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS allocations (
    version    INTEGER NOT NULL REFERENCES publications(version),
    project_id INTEGER NOT NULL REFERENCES projects(id),
    weight     TEXT NOT NULL,
    amount     TEXT NOT NULL,
    PRIMARY KEY (version, project_id)
);

CREATE TABLE IF NOT EXISTS receipts (
    id         TEXT PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    version    INTEGER NOT NULL,
    amount     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (project_id, version)
);
"""


def connect(db_path: str) -> sqlite3.Connection:
    # isolation_level=None puts the driver in autocommit mode so that the
    # explicit BEGIN IMMEDIATE issued by write_txn is the only transaction
    # boundary; otherwise the driver would open an implicit one first.
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path: str) -> None:
    if db_path != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)

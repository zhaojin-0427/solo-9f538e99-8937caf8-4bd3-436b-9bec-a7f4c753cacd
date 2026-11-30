"""SQLite 存取层：金额一律使用整数分。"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sponsors (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    quota_cents INTEGER NOT NULL CHECK (quota_cents >= 0),
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sponsor_projects (
    sponsor_id INTEGER NOT NULL REFERENCES sponsors(id),
    project    TEXT NOT NULL,
    PRIMARY KEY (sponsor_id, project)
);

CREATE TABLE IF NOT EXISTS donations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    donor_name    TEXT NOT NULL,
    project       TEXT NOT NULL,
    amount_cents  INTEGER NOT NULL CHECK (amount_cents > 0),
    created_at    TEXT NOT NULL,
    refunded_at   TEXT,
    refund_reason TEXT
);

CREATE TABLE IF NOT EXISTS trials (
    id            TEXT PRIMARY KEY,
    state_version INTEGER NOT NULL,
    created_at    TEXT NOT NULL,
    total_cents   INTEGER NOT NULL,
    payload       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vouchers (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    donation_id            INTEGER NOT NULL UNIQUE REFERENCES donations(id),
    trial_id               TEXT NOT NULL REFERENCES trials(id),
    state_version_at_issue INTEGER NOT NULL,
    total_cents            INTEGER NOT NULL CHECK (total_cents > 0),
    donor_name             TEXT NOT NULL,
    project                TEXT NOT NULL,
    donation_amount_cents  INTEGER NOT NULL,
    created_at             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS voucher_lines (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id   INTEGER NOT NULL REFERENCES vouchers(id),
    sponsor_id   INTEGER NOT NULL REFERENCES sponsors(id),
    sponsor_name TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    released_at  TEXT,
    UNIQUE (voucher_id, sponsor_id)
);

CREATE INDEX IF NOT EXISTS idx_sponsor_projects_project
    ON sponsor_projects(project);
CREATE INDEX IF NOT EXISTS idx_voucher_lines_sponsor
    ON voucher_lines(sponsor_id, released_at);
"""


class Database:
    """单连接 + 进程内锁。单场 API 的读改写都串行化，避免额度被并发透支。"""

    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)

        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)
        self._conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('state_version', '0')"
        )
        self._conn.commit()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def get_state_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM meta WHERE key = 'state_version'"
    ).fetchone()
    return int(row["value"])


def bump_state_version(conn: sqlite3.Connection) -> int:
    conn.execute(
        "UPDATE meta SET value = CAST(value AS INTEGER) + 1 "
        "WHERE key = 'state_version'"
    )
    return get_state_version(conn)

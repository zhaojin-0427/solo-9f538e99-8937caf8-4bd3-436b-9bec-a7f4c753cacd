"""SQLite 存取层：金额一律使用整数分。

试算结果不再按「每次试算一整份 JSON」存放，而是拆成规范化快照：

- ``trial_snapshots``         每次试算对应的快照头（按 state_version + 内容去重）；
- ``trial_snapshot_donations`` 快照内逐笔捐款的明细；
- ``trial_snapshot_lines``     快照内「捐款 × 赞助方」的出资明细；
- ``trial_snapshot_sponsors``  快照当时的赞助方余额。

同一 state_version 下的多次试算内容必然相同，共用同一份快照；每次提交仍各得
一个 ``trials.id``。凭试算开单时用 ``(snapshot_id, donation_id)`` 主键直取该笔
明细，不读取、也不反序列化同快照中的其他捐款。

旧版卷（``trials`` 表带 ``payload`` 列）在启动时一次性迁移：旧试算号原样保留，
快照拆分入库，之后查询与开单都走新结构。
"""

from __future__ import annotations

import hashlib
import json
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

CREATE TABLE IF NOT EXISTS trial_snapshots (
    id            TEXT PRIMARY KEY,
    state_version INTEGER NOT NULL,
    total_cents   INTEGER NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trials (
    id            TEXT PRIMARY KEY,
    state_version INTEGER NOT NULL,
    snapshot_id   TEXT NOT NULL REFERENCES trial_snapshots(id),
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trial_snapshot_donations (
    snapshot_id  TEXT NOT NULL REFERENCES trial_snapshots(id),
    donation_id  INTEGER NOT NULL,
    position     INTEGER NOT NULL,
    donor_name   TEXT NOT NULL,
    project      TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    matched_cents INTEGER NOT NULL CHECK (matched_cents >= 0),
    PRIMARY KEY (snapshot_id, donation_id)
);

CREATE TABLE IF NOT EXISTS trial_snapshot_lines (
    snapshot_id  TEXT NOT NULL,
    donation_id  INTEGER NOT NULL,
    sponsor_id   INTEGER NOT NULL,
    sponsor_name TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    PRIMARY KEY (snapshot_id, donation_id, sponsor_id),
    FOREIGN KEY (snapshot_id, donation_id)
        REFERENCES trial_snapshot_donations(snapshot_id, donation_id)
);

CREATE TABLE IF NOT EXISTS trial_snapshot_sponsors (
    snapshot_id     TEXT NOT NULL REFERENCES trial_snapshots(id),
    sponsor_id      INTEGER NOT NULL,
    sponsor_name    TEXT NOT NULL,
    available_cents INTEGER NOT NULL,
    used_cents      INTEGER NOT NULL,
    remaining_cents INTEGER NOT NULL,
    PRIMARY KEY (snapshot_id, sponsor_id)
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
CREATE INDEX IF NOT EXISTS idx_trials_snapshot
    ON trials(snapshot_id);
"""

# 旧版卷的 trials 表：payload 里装一整份 JSON 快照。
_LEGACY_TRIAL_COLUMNS = {"id", "state_version", "created_at", "total_cents", "payload"}


def snapshot_id_for(state_version: int, payload: dict) -> str:
    """内容摘要：同 state_version + 同内容必然得到同一快照 id。"""

    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    digest = hashlib.sha256(f"{state_version}\n{canonical}".encode("utf-8"))
    return digest.hexdigest()


class Database:
    """单连接 + 进程内锁。单场 API 的读改写都串行化，避免额度被并发透支。"""

    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)

        self._lock = threading.RLock()
        # 自动提交模式：事务边界由 tx() / 迁移显式 BEGIN、COMMIT 控制。
        self._conn = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._create_schema_or_migrate()
        self._conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('state_version', '0')"
        )
        self._conn.commit()

    # ---------- 初始化 / 迁移 ----------

    def _table_columns(self, table: str) -> set:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {row["name"] for row in rows}

    def _table_exists(self, table: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        return row is not None

    def _create_schema_or_migrate(self) -> None:
        legacy = (
            self._table_exists("trials")
            and "payload" in self._table_columns("trials")
        )
        if not legacy:
            self._conn.executescript(SCHEMA)
            return
        self._migrate_legacy_trials()

    def _migrate_legacy_trials(self) -> None:
        """把旧 trials.payload 拆成规范化快照；旧试算号与单据引用保持不变。"""

        conn = self._conn
        conn.execute("PRAGMA foreign_keys = OFF")
        # 避免 RENAME 改写 vouchers.trial_id 的外键目标。
        conn.execute("PRAGMA legacy_alter_table = ON")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ALTER TABLE trials RENAME TO trials_legacy")
            for statement in _split_statements(SCHEMA):
                conn.execute(statement)

            rows = conn.execute(
                "SELECT id, state_version, created_at, total_cents, payload "
                "FROM trials_legacy ORDER BY rowid"
            ).fetchall()
            for row in rows:
                payload = json.loads(row["payload"])
                sid = snapshot_id_for(row["state_version"], payload)
                if not conn.execute(
                    "SELECT 1 FROM trial_snapshots WHERE id = ?", (sid,)
                ).fetchone():
                    conn.execute(
                        "INSERT INTO trial_snapshots"
                        "(id, state_version, total_cents, created_at) "
                        "VALUES (?, ?, ?, ?)",
                        (
                            sid,
                            row["state_version"],
                            row["total_cents"],
                            row["created_at"],
                        ),
                    )
                    for position, donation in enumerate(payload["donations"]):
                        conn.execute(
                            "INSERT INTO trial_snapshot_donations"
                            "(snapshot_id, donation_id, position, donor_name, "
                            " project, amount_cents, matched_cents) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (
                                sid,
                                donation["donation_id"],
                                position,
                                donation["donor_name"],
                                donation["project"],
                                donation["amount_cents"],
                                donation["matched_cents"],
                            ),
                        )
                        for line in donation["lines"]:
                            conn.execute(
                                "INSERT INTO trial_snapshot_lines"
                                "(snapshot_id, donation_id, sponsor_id, "
                                " sponsor_name, amount_cents) "
                                "VALUES (?, ?, ?, ?, ?)",
                                (
                                    sid,
                                    donation["donation_id"],
                                    line["sponsor_id"],
                                    line["sponsor_name"],
                                    line["amount_cents"],
                                ),
                            )
                    for sponsor in payload["sponsors"]:
                        conn.execute(
                            "INSERT INTO trial_snapshot_sponsors"
                            "(snapshot_id, sponsor_id, sponsor_name, "
                            " available_cents, used_cents, remaining_cents) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (
                                sid,
                                sponsor["sponsor_id"],
                                sponsor["sponsor_name"],
                                sponsor["available_cents"],
                                sponsor["used_cents"],
                                sponsor["remaining_cents"],
                            ),
                        )
                conn.execute(
                    "INSERT INTO trials(id, state_version, snapshot_id, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (row["id"], row["state_version"], sid, row["created_at"]),
                )

            conn.execute("DROP TABLE trials_legacy")
            broken = conn.execute("PRAGMA foreign_key_check").fetchall()
            if broken:
                raise sqlite3.IntegrityError(
                    "旧卷迁移后外键校验失败："
                    + repr([tuple(row) for row in broken[:3]])
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA legacy_alter_table = OFF")
            conn.execute("PRAGMA foreign_keys = ON")

    # ---------- 事务 ----------

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _split_statements(script: str) -> list[str]:
    return [part.strip() for part in script.split(";") if part.strip()]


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

"""旧版 SQLite 卷（trials.payload 整份 JSON）启动迁移后可继续使用。"""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.main import app

LEGACY_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE sponsors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    quota_cents INTEGER NOT NULL CHECK (quota_cents >= 0),
    created_at TEXT NOT NULL
);
CREATE TABLE sponsor_projects (
    sponsor_id INTEGER NOT NULL REFERENCES sponsors(id),
    project TEXT NOT NULL,
    PRIMARY KEY (sponsor_id, project)
);
CREATE TABLE donations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    donor_name TEXT NOT NULL,
    project TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    created_at TEXT NOT NULL,
    refunded_at TEXT,
    refund_reason TEXT
);
CREATE TABLE trials (
    id TEXT PRIMARY KEY,
    state_version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    total_cents INTEGER NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE vouchers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    donation_id INTEGER NOT NULL UNIQUE REFERENCES donations(id),
    trial_id TEXT NOT NULL REFERENCES trials(id),
    state_version_at_issue INTEGER NOT NULL,
    total_cents INTEGER NOT NULL CHECK (total_cents > 0),
    donor_name TEXT NOT NULL,
    project TEXT NOT NULL,
    donation_amount_cents INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE voucher_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id INTEGER NOT NULL REFERENCES vouchers(id),
    sponsor_id INTEGER NOT NULL REFERENCES sponsors(id),
    sponsor_name TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    released_at TEXT,
    UNIQUE (voucher_id, sponsor_id)
);
"""


def _payload(version, donations, sponsors, total):
    return {
        "total_cents": total,
        "donations": donations,
        "sponsors": sponsors,
    }


def _donation_entry(donation_id, donor, project, amount, lines):
    return {
        "donation_id": donation_id,
        "donor_name": donor,
        "project": project,
        "amount_cents": amount,
        "matched_cents": sum(l["amount_cents"] for l in lines),
        "lines": lines,
    }


def _sponsor_entry(sid, name, available, used):
    return {
        "sponsor_id": sid,
        "sponsor_name": name,
        "available_cents": available,
        "used_cents": used,
        "remaining_cents": available - used,
    }


@pytest.fixture()
def legacy_volume(tmp_path, monkeypatch):
    path = tmp_path / "matching.db"
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.execute("INSERT INTO meta(key, value) VALUES ('state_version', '2')")
    conn.execute(
        "INSERT INTO sponsors(name, quota_cents, created_at) "
        "VALUES ('甲', 1000, '2026-01-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO sponsors(name, quota_cents, created_at) "
        "VALUES ('乙', 400, '2026-01-01T00:00:00+00:00')"
    )
    conn.executemany(
        "INSERT INTO sponsor_projects(sponsor_id, project) VALUES (?, ?)",
        [(1, "p1"), (2, "p1")],
    )
    conn.execute(
        "INSERT INTO donations(donor_name, project, amount_cents, created_at) "
        "VALUES ('捐款人', 'p1', 500, '2026-01-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO donations(donor_name, project, amount_cents, created_at) "
        "VALUES ('另一人', 'p1', 300, '2026-01-01T00:00:00+00:00')"
    )
    # 旧试算：两笔捐款共用一份全场快照，各有一个试算号。
    don1 = _donation_entry(
        1, "捐款人", "p1", 500,
        [{"sponsor_id": 1, "sponsor_name": "甲", "amount_cents": 300},
         {"sponsor_id": 2, "sponsor_name": "乙", "amount_cents": 200}],
    )
    don2 = _donation_entry(2, "另一人", "p1", 300, [])
    payload = _payload(
        2, [don1, don2],
        [_sponsor_entry(1, "甲", 1000, 300), _sponsor_entry(2, "乙", 400, 200)],
        500,
    )
    conn.execute(
        "INSERT INTO trials(id, state_version, created_at, total_cents, payload) "
        "VALUES (?, ?, ?, ?, ?)",
        ("old-a", 2, "2026-01-01T00:00:00+00:00", 500, json.dumps(payload)),
    )
    conn.execute(
        "INSERT INTO trials(id, state_version, created_at, total_cents, payload) "
        "VALUES (?, ?, ?, ?, ?)",
        ("old-b", 2, "2026-01-01T00:00:01+00:00", 500, json.dumps(payload)),
    )
    # 旧卷里已有一张单据（用旧试算号开出的），迁移后仍可查、可登记释放。
    conn.execute(
        "INSERT INTO vouchers(donation_id, trial_id, state_version_at_issue, "
        "total_cents, donor_name, project, donation_amount_cents, created_at) "
        "VALUES (2, 'old-a', 2, 300, '另一人', 'p1', 300, "
        "'2026-01-01T00:00:02+00:00')"
    )
    conn.execute(
        "INSERT INTO voucher_lines(voucher_id, sponsor_id, sponsor_name, amount_cents) "
        "VALUES (1, 1, '甲', 300)"
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("MATCHING_DB_PATH", str(path))
    return path


def test_legacy_volume_migrates_and_stays_queryable(legacy_volume):
    with TestClient(app) as client:
        for tid in ("old-a", "old-b"):
            got = client.get(f"/trials/{tid}")
            assert got.status_code == 200
            body = got.json()
            assert body["state_version"] == 2
            assert body["total_cents"] == 500
            assert [d["donation_id"] for d in body["donations"]] == [1, 2]
            assert body["donations"][0]["lines"] == [
                {"sponsor_id": 1, "sponsor_name": "甲", "amount_cents": 300},
                {"sponsor_id": 2, "sponsor_name": "乙", "amount_cents": 200},
            ]

        # 旧单据照查；旧试算号此刻仍有效（旧卷里当时没有更晚的额度变动）。
        assert client.get("/vouchers/1").json()["lines"][0]["amount_cents"] == 300
        issue = client.post(
            "/vouchers", json={"trial_id": "old-b", "donation_id": 1}
        )
        assert issue.status_code == 201, issue.text
        assert issue.json()["total_cents"] == 500
        assert issue.json()["lines"] == [
            {"sponsor_id": 1, "sponsor_name": "甲", "amount_cents": 300,
             "released": False, "released_at": None},
            {"sponsor_id": 2, "sponsor_name": "乙", "amount_cents": 200,
             "released": False, "released_at": None},
        ]

        # 两个旧试算号迁移后共用一份快照。
        conn = sqlite3.connect(legacy_volume)
        try:
            assert conn.execute(
                "SELECT COUNT(*) FROM trial_snapshots"
            ).fetchone()[0] == 1
            assert conn.execute(
                "SELECT COUNT(*) FROM trial_snapshot_donations"
            ).fetchone()[0] == 2
            # 旧 payload 列已消失。
            cols = [r[1] for r in conn.execute("PRAGMA table_info(trials)")]
            assert "payload" not in cols
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        finally:
            conn.close()


def test_legacy_volume_survives_second_start(legacy_volume):
    with TestClient(app) as client:
        assert client.get("/trials/old-a").status_code == 200
    # 二次启动不重复迁移，数据保持。
    with TestClient(app) as client:
        got = client.get("/trials/old-a")
        assert got.status_code == 200
        assert got.json()["total_cents"] == 500
        conn = sqlite3.connect(legacy_volume)
        try:
            assert conn.execute(
                "SELECT COUNT(*) FROM trials"
            ).fetchone()[0] == 2
        finally:
            conn.close()


def test_empty_legacy_volume_migrates(tmp_path, monkeypatch):
    path = tmp_path / "empty.db"
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.execute("INSERT INTO meta(key, value) VALUES ('state_version', '0')")
    conn.execute(
        "INSERT INTO sponsors(name, quota_cents, created_at) "
        "VALUES ('甲', 1000, '2026-01-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO sponsor_projects(sponsor_id, project) VALUES (1, 'p1')"
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("MATCHING_DB_PATH", str(path))
    with TestClient(app) as client:
        donation = client.post(
            "/donations",
            json={"donor_name": "D", "project": "p1", "amount_cents": 400},
        ).json()
        t = client.post("/trials").json()
        assert t["total_cents"] == 400
        assert client.post(
            "/vouchers", json={"trial_id": t["id"], "donation_id": donation["id"]}
        ).status_code == 201
        conn = sqlite3.connect(path)
        try:
            assert conn.execute(
                "SELECT COUNT(*) FROM trial_snapshots"
            ).fetchone()[0] == 1
        finally:
            conn.close()

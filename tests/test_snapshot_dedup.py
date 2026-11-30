"""快照去重、单笔开单读量、写入失败原子性。"""

from __future__ import annotations

import sqlite3

import pytest

from conftest import add_donation, add_sponsor, issue, trial, trial_entry


def _snapshot_counts(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return {
            "snapshots": conn.execute(
                "SELECT COUNT(*) FROM trial_snapshots"
            ).fetchone()[0],
            "trials": conn.execute("SELECT COUNT(*) FROM trials").fetchone()[0],
            "donations": conn.execute(
                "SELECT COUNT(*) FROM trial_snapshot_donations"
            ).fetchone()[0],
            "lines": conn.execute(
                "SELECT COUNT(*) FROM trial_snapshot_lines"
            ).fetchone()[0],
        }
    finally:
        conn.close()


def test_same_state_version_trials_share_snapshot(client, tmp_path):
    add_sponsor(client, "甲", 1000, ["p1"])
    add_sponsor(client, "乙", 1000, ["p1"])
    d1 = add_donation(client, "p1", 400)
    add_donation(client, "p1", 200)
    d3 = add_donation(client, "p1", 100)

    t1 = trial(client)
    t2 = trial(client)
    t3 = trial(client)
    assert len({t1["id"], t2["id"], t3["id"]}) == 3
    counts = _snapshot_counts(tmp_path / "matching.db")
    # 三个试算号，只有一份快照、一组明细。
    assert counts == {"snapshots": 1, "trials": 3, "donations": 3, "lines": 3}

    # 凭任一试算号，单笔开单拿到同一份明细。
    issued = [issue(client, t["id"], d1["id"]) for t in (t2, t3)]
    assert all(r.status_code == 200 or r.status_code == 201 for r in issued)
    assert issued[0].json()["id"] == issued[1].json()["id"]
    assert issued[1].json()["lines"] == issued[0].json()["lines"]


def test_issue_reads_only_requested_donations_detail(client, tmp_path):
    add_sponsor(client, "甲", 100_000, ["p1"])
    target = add_donation(client, "p1", 500)
    for _ in range(50):
        add_donation(client, "p1", 300)
    t = trial(client)

    db_path = tmp_path / "matching.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT sponsor_id, sponsor_name, amount_cents "
            "FROM trial_snapshot_lines "
            "WHERE snapshot_id = ? AND donation_id = ? ORDER BY sponsor_id",
            ("snap", target["id"]),
        ).fetchall()
        detail = " ".join(row["detail"] for row in plan)
        # 走 (snapshot_id, donation_id) 联合主键索引，不整表扫描。
        assert "SCAN trial_snapshot_lines" not in detail
        assert "USING INDEX" in detail or "USING COVERING INDEX" in detail
    finally:
        conn.close()

    r = issue(client, t["id"], target["id"])
    assert r.status_code == 201
    assert [l["sponsor_id"] for l in r.json()["lines"]] == [1]
    assert sum(l["amount_cents"] for l in r.json()["lines"]) == 500


def test_get_any_trial_after_issue_returns_original_snapshot(client):
    add_sponsor(client, "甲", 1000, ["p1"])
    d1 = add_donation(client, "p1", 300)
    d2 = add_donation(client, "p1", 200)
    t1 = trial(client)
    t2 = trial(client)

    assert issue(client, t1["id"], d1["id"]).status_code == 201
    # 开单会让 state_version 前进，两个旧试算号都仍可查到当时的全场结果。
    for tid in (t1["id"], t2["id"]):
        got = client.get(f"/trials/{tid}")
        assert got.status_code == 200
        body = got.json()
        assert {d["donation_id"] for d in body["donations"]} == {d1["id"], d2["id"]}
        assert body["total_cents"] == t1["total_cents"]
        assert trial_entry(body, d1["id"])["matched_cents"] == 300

    # 再凭 t2（此刻已失效）给 d2 开单 -> 409；d1 同笔重报 -> 原单。
    assert issue(client, t2["id"], d2["id"]).status_code == 409
    replay = issue(client, t2["id"], d1["id"])
    assert replay.status_code == 200
    assert replay.json()["id"] == 1


def test_trial_write_failure_leaves_no_partial_trial(
    client_factory, tmp_path, monkeypatch
):
    from app.service import MatchingService

    c1 = client_factory()
    add_sponsor(c1, "甲", 1000, ["p1"])
    d1 = add_donation(c1, "p1", 300)
    add_donation(c1, "p1", 200)
    t1 = trial(c1)
    before = _snapshot_counts(tmp_path / "matching.db")

    def _version():
        conn = sqlite3.connect(tmp_path / "matching.db")
        try:
            return conn.execute(
                "SELECT value FROM meta WHERE key = 'state_version'"
            ).fetchone()[0]
        finally:
            conn.close()

    version_before = _version()

    original_children = MatchingService._write_snapshot_children

    def boom(self, conn, snapshot_id, payload):
        # 先写进一部分明细，再失败：验证整个事务回滚。
        conn.execute(
            "INSERT INTO trial_snapshot_donations"
            "(snapshot_id, donation_id, position, donor_name, project, "
            " amount_cents, matched_cents) VALUES (?, ?, 0, '残缺', 'p1', 1, 0)",
            (snapshot_id, 999999),
        )
        raise RuntimeError("模拟写入失败")

    # 关掉同 state_version 的快照去重，确保走到明细写入分支。
    monkeypatch.setattr(
        "app.service.snapshot_id_for", lambda version, payload: "fresh-" + str(id(payload))
    )
    monkeypatch.setattr(MatchingService, "_write_snapshot_children", boom)
    with pytest.raises(RuntimeError):
        c1.post("/trials")
    monkeypatch.setattr(MatchingService, "_write_snapshot_children", original_children)

    # 没有残缺的新试算、没有新快照，也没有半截明细。
    assert _snapshot_counts(tmp_path / "matching.db") == before
    assert _version() == version_before

    # 失败前签发的试算号照查、开单资格照旧（state_version 未被推进）。
    assert c1.get(f"/trials/{t1['id']}").status_code == 200
    r = issue(c1, t1["id"], d1["id"])
    assert r.status_code == 201
    assert r.json()["total_cents"] == 300

from __future__ import annotations

from conftest import add_donation, add_sponsor, issue, trial, trial_entry


def test_max_total_takes_priority_over_local_choice(client):
    # A 只能配 p1；B 两个项目都能配。D1 拿 A 或 B 都是 1000，
    # 但要让总额达到 2000，必须 A 配 D1、B 配 D2。
    a = add_sponsor(client, "A基金", 1000, ["p1"])
    b = add_sponsor(client, "B基金", 1000, ["p1", "p2"])
    d1 = add_donation(client, "p1", 1000)
    d2 = add_donation(client, "p2", 1000)

    t = trial(client)
    assert t["total_cents"] == 2000
    assert {l["sponsor_id"] for l in trial_entry(t, d1["id"])["lines"]} == {a["id"]}
    assert {l["sponsor_id"] for l in trial_entry(t, d2["id"])["lines"]} == {b["id"]}


def test_beats_order_greedy(client):
    # 按入账顺序贪心会用 A 配 D1，D2 无赞助方可配，总额只有 1000。
    # 最优是 B 配 D1、A 配 D2，总额 2000。
    a = add_sponsor(client, "A基金", 1000, ["p1", "p2"])
    b = add_sponsor(client, "B基金", 1000, ["p1"])
    d1 = add_donation(client, "p1", 1000)
    d2 = add_donation(client, "p2", 1000)

    t = trial(client)
    assert t["total_cents"] == 2000
    assert {l["sponsor_id"] for l in trial_entry(t, d1["id"])["lines"]} == {b["id"]}
    assert {l["sponsor_id"] for l in trial_entry(t, d2["id"])["lines"]} == {a["id"]}


def test_tie_breaks_by_donation_order(client):
    # 两家都只能配 p1，合计额度 1000；两笔捐款各 800。
    # 总额都是 1000，应优先把先入账的 D1 配满。
    add_sponsor(client, "甲", 600, ["p1"])
    add_sponsor(client, "乙", 400, ["p1"])
    d1 = add_donation(client, "p1", 800)
    d2 = add_donation(client, "p1", 800)

    t = trial(client)
    assert t["total_cents"] == 1000
    assert trial_entry(t, d1["id"])["matched_cents"] == 800
    assert trial_entry(t, d2["id"])["matched_cents"] == 200


def test_cap_at_donation_amount_and_split_sponsors(client):
    add_sponsor(client, "甲", 300, ["p1"])
    add_sponsor(client, "乙", 300, ["p1"])
    d1 = add_donation(client, "p1", 500)

    t = trial(client)
    e = trial_entry(t, d1["id"])
    assert {l["sponsor_id"] for l in e["lines"]} == {1, 2}
    assert e["matched_cents"] == 500  # 不超过原捐款额
    assert sum(l["amount_cents"] for l in e["lines"]) == 500
    assert t["total_cents"] == 500


def test_unmatched_project_excluded(client):
    add_sponsor(client, "甲", 1000, ["p1"])
    add_donation(client, "p1", 500)
    d2 = add_donation(client, "p2", 500)

    t = trial(client)
    assert trial_entry(t, d2["id"])["matched_cents"] == 0
    assert t["total_cents"] == 500


def test_refunded_and_issued_excluded_from_trial(client):
    add_sponsor(client, "甲", 1000, ["p1"])
    d1 = add_donation(client, "p1", 300)
    d2 = add_donation(client, "p1", 300)
    d3 = add_donation(client, "p1", 300)

    client.post(f"/donations/{d3['id']}/refund", json={})
    t = trial(client)
    assert {d["donation_id"] for d in t["donations"]} == {d1["id"], d2["id"]}

    r = issue(client, t["id"], d1["id"])
    assert r.status_code == 201
    t2 = trial(client)
    assert {d["donation_id"] for d in t2["donations"]} == {d2["id"]}
    assert t2["total_cents"] == 300

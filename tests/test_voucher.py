from __future__ import annotations

from conftest import add_donation, add_sponsor, issue, trial, trial_entry


def test_issue_locks_amounts_without_recomputing(client):
    add_sponsor(client, "甲", 500, ["p1"])
    add_sponsor(client, "乙", 500, ["p1"])
    d1 = add_donation(client, "p1", 400)

    t = trial(client)
    r = issue(client, t["id"], d1["id"])
    assert r.status_code == 201, r.text
    voucher = r.json()
    assert voucher["total_cents"] == 400
    assert voucher["donation_amount_cents"] == 400
    assert sum(l["amount_cents"] for l in voucher["lines"]) == 400
    assert voucher["trial_id"] == t["id"]

    # 开单后再看单据：金额与试算一致，未被后来者改变。
    add_donation(client, "p1", 900)
    again = client.get(f"/vouchers/{voucher['id']}").json()
    assert again["lines"] == voucher["lines"]


def test_stale_trial_cannot_issue_new_voucher(client):
    add_sponsor(client, "甲", 1000, ["p1"])
    d1 = add_donation(client, "p1", 300)
    add_donation(client, "p1", 300)
    t = trial(client)

    # 待配捐款变动 -> 旧试算失效
    add_donation(client, "p1", 100)
    r = issue(client, t["id"], d1["id"])
    assert r.status_code == 409
    assert "过期" in r.json()["detail"]


def test_stale_after_refund_and_after_release(client):
    add_sponsor(client, "甲", 1000, ["p1"])
    d1 = add_donation(client, "p1", 300)
    d2 = add_donation(client, "p1", 300)
    d3 = add_donation(client, "p1", 300)

    t1 = trial(client)
    client.post(f"/donations/{d3['id']}/refund", json={})
    assert issue(client, t1["id"], d1["id"]).status_code == 409

    t2 = trial(client)
    v = issue(client, t2["id"], d1["id"])
    assert v.status_code == 201
    v = v.json()

    # 可用额度变动（释放）-> 旧试算失效
    t3 = trial(client)
    r = client.post(
        f"/vouchers/{v['id']}/releases",
        json={"sponsor_id": v["lines"][0]["sponsor_id"]},
    )
    assert r.status_code == 200
    assert issue(client, t3["id"], d2["id"]).status_code == 409


def test_same_donation_reissue_returns_original(client):
    add_sponsor(client, "甲", 1000, ["p1"])
    d1 = add_donation(client, "p1", 300)
    t = trial(client)
    first = issue(client, t["id"], d1["id"])
    assert first.status_code == 201

    # 旧试算开单失败后，同笔重报仍取原单
    add_donation(client, "p1", 100)
    replay = issue(client, t["id"], d1["id"])
    assert replay.status_code == 200
    assert replay.headers.get("x-idempotent-replay") == "true"
    assert replay.json()["id"] == first.json()["id"]
    assert replay.json()["lines"] == first.json()["lines"]


def test_donation_not_in_trial_rejected(client):
    add_sponsor(client, "甲", 1000, ["p1"])
    d1 = add_donation(client, "p1", 300)
    add_donation(client, "p1", 300)
    t = trial(client)
    v = issue(client, t["id"], d1["id"])
    assert v.status_code == 201
    # 已开单的捐款不在新试算内
    t2 = trial(client)
    r = issue(client, t2["id"], d1["id"])
    # 已有原单 -> 幂等返回原单
    assert r.status_code == 200
    assert r.json()["id"] == v.json()["id"]


def test_unknown_trial_or_donation(client):
    add_sponsor(client, "甲", 1000, ["p1"])
    d1 = add_donation(client, "p1", 300)
    assert issue(client, "nope", d1["id"]).status_code == 404
    t = trial(client)
    assert issue(client, t["id"], 9999).status_code == 404


def test_trial_invalid_after_sponsor_registered(client):
    add_sponsor(client, "甲", 1000, ["p1"])
    d1 = add_donation(client, "p1", 300)
    t = trial(client)
    add_sponsor(client, "乙", 500, ["p1"])  # 可用额度变动
    assert issue(client, t["id"], d1["id"]).status_code == 409


def test_zero_match_donation_cannot_issue(client):
    add_sponsor(client, "甲", 1000, ["p1"])
    d1 = add_donation(client, "p2", 300)  # 无赞助方可配
    t = trial(client)
    assert trial_entry(t, d1["id"])["matched_cents"] == 0
    r = issue(client, t["id"], d1["id"])
    assert r.status_code == 409
    assert "没有可配捐额度" in r.json()["detail"]

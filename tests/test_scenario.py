from __future__ import annotations

from conftest import add_donation, add_sponsor, issue, trial, trial_entry


def _sponsor(client, name):
    return next(s for s in client.get("/sponsors").json() if s["name"] == name)


def test_crossed_quotas_full_scenario(client):
    """配额交叉：A 只能配 p1，B 可配 p1/p2；D2 只能靠 B。"""
    a = add_sponsor(client, "A基金", 1000, ["p1"])
    b = add_sponsor(client, "B基金", 600, ["p1", "p2"])
    d1 = add_donation(client, "p1", 700)  # 先入账
    d2 = add_donation(client, "p2", 600)
    d3 = add_donation(client, "p1", 400)

    t1 = trial(client)
    # 总额受总配额限制：1000 + 600 = 1600（捐款合计 1700）。
    assert t1["total_cents"] == 1600
    # 逐笔：D1 先配满 700，D2 靠 B 配满 600，D3 只剩 A 的 300。
    assert trial_entry(t1, d1["id"])["matched_cents"] == 700
    assert trial_entry(t1, d2["id"])["matched_cents"] == 600
    assert trial_entry(t1, d3["id"])["matched_cents"] == 300
    assert [l["sponsor_id"] for l in trial_entry(t1, d1["id"])["lines"]] == [a["id"]]
    assert [l["sponsor_id"] for l in trial_entry(t1, d2["id"])["lines"]] == [b["id"]]

    v1 = issue(client, t1["id"], d1["id"])
    assert v1.status_code == 201, v1.text
    v1 = v1.json()
    assert v1["total_cents"] == 700

    # 开单后 A 已占用 700，新试算只看剩余待配 D2/D3。
    assert _sponsor(client, "A基金")["available_cents"] == 300
    t2 = trial(client)
    assert {d["donation_id"] for d in t2["donations"]} == {d2["id"], d3["id"]}
    assert t2["total_cents"] == 900
    assert trial_entry(t2, d3["id"])["matched_cents"] == 300

    # 退捐 + 登记 A 收回 -> A 额度释放，旧试算作废。
    assert client.post(f"/donations/{d1['id']}/refund", json={}).status_code == 200
    stale = issue(client, t2["id"], d2["id"])
    assert stale.status_code == 409

    rel = client.post(
        f"/vouchers/{v1['id']}/releases", json={"sponsor_id": a["id"]}
    )
    assert rel.status_code == 200
    assert rel.json()["sponsor_available_cents"] == 1000

    t3 = trial(client)
    assert t3["total_cents"] == 1000
    assert trial_entry(t3, d3["id"])["matched_cents"] == 400
    assert trial_entry(t3, d2["id"])["matched_cents"] == 600

    v3 = issue(client, t3["id"], d3["id"])
    assert v3.status_code == 201
    v3 = v3.json()
    assert v3["total_cents"] == 400
    assert v3["lines"][0]["sponsor_id"] == a["id"]

    # 原单退捐后仍可查
    got = client.get(f"/vouchers/{v1['id']}")
    assert got.status_code == 200
    assert got.json()["donation_refunded"] is True
    assert got.json()["lines"][0]["released"] is True


def test_release_each_party_in_both_orders(client):
    """两笔单、两家赞助方，先退 A 后退 B，再反向验证不重复释放。"""
    a = add_sponsor(client, "甲", 1000, ["p1"])
    b = add_sponsor(client, "乙", 1000, ["p1"])

    d1 = add_donation(client, "p1", 600)
    t1 = trial(client)
    # 甲先登记，额度先用；乙补足。
    e1 = trial_entry(t1, d1["id"])
    assert e1["matched_cents"] == 600
    v1 = issue(client, t1["id"], d1["id"]).json()
    lines1 = {l["sponsor_id"]: l["amount_cents"] for l in v1["lines"]}
    assert sum(lines1.values()) == 600

    d2 = add_donation(client, "p1", 900)
    t2 = trial(client)
    v2 = issue(client, t2["id"], d2["id"]).json()
    lines2 = {l["sponsor_id"]: l["amount_cents"] for l in v2["lines"]}
    assert sum(lines2.values()) == 900

    def avail(name):
        return _sponsor(client, name)["available_cents"]

    total_a = lines1.get(a["id"], 0) + lines2.get(a["id"], 0)
    total_b = lines1.get(b["id"], 0) + lines2.get(b["id"], 0)
    assert avail("甲") == 1000 - total_a
    assert avail("乙") == 1000 - total_b

    # 先退甲（凡有甲出资的单各一次），再退乙。
    for v, lines in ((v1, lines1), (v2, lines2)):
        if a["id"] not in lines:
            continue
        r = client.post(
            f"/vouchers/{v['id']}/releases", json={"sponsor_id": a["id"]}
        )
        assert r.status_code == 200
        assert r.json()["already_released"] is False
    assert avail("甲") == 1000
    # 乙仍被占用
    assert avail("乙") == 1000 - total_b

    for v, lines in ((v1, lines1), (v2, lines2)):
        if b["id"] not in lines:
            continue
        r = client.post(
            f"/vouchers/{v['id']}/releases", json={"sponsor_id": b["id"]}
        )
        assert r.status_code == 200
    assert avail("乙") == 1000

    # 全部重报一遍：不重复释放，可用额度不变。
    for v, lines in ((v1, lines1), (v2, lines2)):
        for sponsor in (a, b):
            if sponsor["id"] not in lines:
                continue
            r = client.post(
                f"/vouchers/{v['id']}/releases",
                json={"sponsor_id": sponsor["id"]},
            )
            assert r.status_code == 200
            assert r.json()["already_released"] is True
    assert avail("甲") == 1000
    assert avail("乙") == 1000
    assert client.get(f"/vouchers/{v1['id']}").json()["fully_released"] is True
    assert client.get(f"/vouchers/{v2['id']}").json()["fully_released"] is True


def test_released_quota_can_be_used_again_without_double_count(client):
    a = add_sponsor(client, "甲", 500, ["p1"])
    add_sponsor(client, "乙", 500, ["p1"])
    d1 = add_donation(client, "p1", 700)
    t1 = trial(client)
    assert trial_entry(t1, d1["id"])["matched_cents"] == 700
    v1 = issue(client, t1["id"], d1["id"]).json()
    a_line = next(l for l in v1["lines"] if l["sponsor_id"] == a["id"])

    client.post(f"/vouchers/{v1['id']}/releases", json={"sponsor_id": a["id"]})
    assert _sponsor(client, "甲")["available_cents"] == 500

    # 释放的额度可用于新捐款，但同一单上不能重复计入。
    d2 = add_donation(client, "p1", 300)
    t2 = trial(client)
    assert trial_entry(t2, d2["id"])["matched_cents"] == 300
    v2 = issue(client, t2["id"], d2["id"]).json()
    assert sum(l["amount_cents"] for l in v2["lines"]) == 300
    assert a_line["amount_cents"] == sum(
        l["amount_cents"] for l in v1["lines"] if l["sponsor_id"] == a["id"]
    )

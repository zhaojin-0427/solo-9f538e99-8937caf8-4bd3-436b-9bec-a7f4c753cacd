from __future__ import annotations

from conftest import add_donation, add_sponsor, issue, trial


def _sponsor_by_name(client, name):
    return next(s for s in client.get("/sponsors").json() if s["name"] == name)


def test_release_only_named_sponsor_and_idempotent(client):
    a = add_sponsor(client, "甲", 1000, ["p1"])
    b = add_sponsor(client, "乙", 1000, ["p1"])
    assert b["id"] != a["id"]
    d1 = add_donation(client, "p1", 400)

    t = trial(client)
    v = issue(client, t["id"], d1["id"]).json()
    a_line = next(l for l in v["lines"] if l["sponsor_id"] == a["id"])

    r = client.post(
        f"/vouchers/{v['id']}/releases", json={"sponsor_id": a["id"]}
    )
    assert r.status_code == 200
    out = r.json()
    assert out["released"] is True
    assert out["already_released"] is False

    # 甲释放了 a_line 的额度，乙仍被占用
    assert _sponsor_by_name(client, "甲")["available_cents"] == 1000
    assert (
        _sponsor_by_name(client, "乙")["available_cents"]
        == 1000 - (v["total_cents"] - a_line["amount_cents"])
    )

    # 重复登记不重复释放
    before = _sponsor_by_name(client, "甲")["available_cents"]
    r2 = client.post(
        f"/vouchers/{v['id']}/releases", json={"sponsor_id": a["id"]}
    )
    assert r2.status_code == 200
    assert r2.json()["already_released"] is True
    assert _sponsor_by_name(client, "甲")["available_cents"] == before


def test_release_unknown_line_rejected(client):
    add_sponsor(client, "甲", 1000, ["p1"])
    d1 = add_donation(client, "p1", 400)
    t = trial(client)
    v = issue(client, t["id"], d1["id"]).json()
    r = client.post(f"/vouchers/{v['id']}/releases", json={"sponsor_id": 999})
    assert r.status_code == 404
    assert client.post("/vouchers/999/releases", json={"sponsor_id": 1}).status_code == 404


def test_refund_after_issue_voucher_still_queryable(client):
    add_sponsor(client, "甲", 1000, ["p1"])
    d1 = add_donation(client, "p1", 400)
    t = trial(client)
    v = issue(client, t["id"], d1["id"]).json()

    r = client.post(f"/donations/{d1['id']}/refund", json={"reason": "捐赠人撤回"})
    assert r.status_code == 200
    assert r.json()["status"] == "已退捐"

    got = client.get(f"/vouchers/{v['id']}")
    assert got.status_code == 200
    body = got.json()
    assert body["donation_refunded"] is True
    assert body["lines"] == v["lines"]
    # 退捐不自动释放赞助方额度，仍需登记收回。
    assert _sponsor_by_name(client, "甲")["available_cents"] == 1000 - v["total_cents"]


def test_double_refund_rejected(client):
    add_sponsor(client, "甲", 1000, ["p1"])
    d1 = add_donation(client, "p1", 400)
    assert client.post(f"/donations/{d1['id']}/refund", json={}).status_code == 200
    assert client.post(f"/donations/{d1['id']}/refund", json={}).status_code == 409


def test_release_survives_restart(client_factory):
    c1 = client_factory()
    a = add_sponsor(c1, "甲", 1000, ["p1"])
    add_sponsor(c1, "乙", 1000, ["p1"])
    d1 = add_donation(c1, "p1", 400)
    t = trial(c1)
    v = issue(c1, t["id"], d1["id"]).json()
    assert any(l["sponsor_id"] == a["id"] for l in v["lines"])

    # 模拟重启：关闭 app，重新进入 lifespan，同一个 SQLite 文件。
    client_factory.stop(c1)
    c2 = client_factory()

    got = c2.get(f"/vouchers/{v['id']}")
    assert got.status_code == 200
    r = c2.post(f"/vouchers/{v['id']}/releases", json={"sponsor_id": a["id"]})
    assert r.status_code == 200
    assert r.json()["already_released"] is False
    assert _sponsor_by_name(c2, "甲")["available_cents"] == 1000

    r2 = c2.post(f"/vouchers/{v['id']}/releases", json={"sponsor_id": a["id"]})
    assert r2.json()["already_released"] is True
    assert _sponsor_by_name(c2, "甲")["available_cents"] == 1000

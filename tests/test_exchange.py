"""自测：规则纯函数 + API 端到端。

重点覆盖：两张不重叠的换地单先后办理；后一单按最新地界重新判断；
园门 / 植株 / 非本组 / 数量不等 / 换后走不通等退回条件；被退回不改地界。
"""

from __future__ import annotations

import importlib
import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    from app import db, main

    importlib.reload(db)
    importlib.reload(main)
    with TestClient(main.app) as c:
        yield c


# 演示园地 10×6：x<=4 属 A（29 格），x>=5 属 B（29 格），
# 园门 (0,2) 属 A、 (9,4) 属 B 均为公共格；
# 植株：(2,1) 迷迭香、(7,3) 百里香、(1,5) 薄荷。
#
# 两单各换一对十字相邻的格位：自己交出的格子不是对方接收格的唯一通道，
# 换主后双方都能经由未参与交换的邻格回连本组。
ORDER_ONE = {"cells_from_a": [{"x": 4, "y": 1}], "cells_from_b": [{"x": 5, "y": 0}]}
ORDER_TWO = {"cells_from_a": [{"x": 4, "y": 3}], "cells_from_b": [{"x": 5, "y": 4}]}


def _owned(client, owner):
    r = client.get("/api/garden/cells", params={"owner": owner})
    assert r.status_code == 200
    return {(c["x"], c["y"]) for c in r.json()["cells"]}


def test_demo_seed_is_connected(client):
    conn = client.get("/api/connectivity")
    assert conn.status_code == 200
    body = conn.json()
    assert body["all_connected"] is True
    assert body["groups"]["A"]["owned"] == 29
    assert body["groups"]["B"]["owned"] == 29
    garden = client.get("/api/garden").json()
    assert garden["counts"] == {"A": 29, "B": 29, "public": 2}
    assert garden["version"] == 1


def test_two_disjoint_orders_processed_in_sequence(client):
    r1 = client.post("/api/exchanges", json=ORDER_ONE)
    assert r1.status_code == 201, r1.text
    o1 = r1.json()
    assert o1["status"] == "accepted", o1["reasons"]
    assert {(t["x"], t["y"]) for t in o1["transferred"]} == {(4, 1), (5, 0)}
    assert next(t for t in o1["transferred"] if (t["x"], t["y"]) == (4, 1))["to"] == "B"
    assert next(t for t in o1["transferred"] if (t["x"], t["y"]) == (5, 0))["to"] == "A"

    # 第二单换的是别的格子；必须按第一单落库后的新地界重新走通检查。
    # 若沿用第一单之前的地界判断，这一单会误判为可行/不可行。
    r2 = client.post("/api/exchanges", json=ORDER_TWO)
    assert r2.status_code == 201, r2.text
    o2 = r2.json()
    assert o2["status"] == "accepted", o2["reasons"]
    assert o2["order_id"] == o1["order_id"] + 1
    assert o2["state_version"] == o1["state_version"] + 1

    listing = client.get("/api/exchanges").json()
    assert listing["count"] == 2
    assert [o["order_id"] for o in listing["orders"]] == [o2["order_id"], o1["order_id"]]

    a, b = _owned(client, "A"), _owned(client, "B")
    assert (4, 1) in b and (5, 0) in a
    assert (4, 3) in b and (5, 4) in a
    assert not ((4, 1) in a or (5, 0) in b or (4, 3) in a or (5, 4) in b)

    conn = client.get("/api/connectivity").json()
    assert conn["all_connected"] is True
    assert conn["groups"]["A"]["owned"] == conn["groups"]["A"]["reachable"] == 29
    assert conn["groups"]["B"]["owned"] == conn["groups"]["B"]["reachable"] == 29


def test_reject_unequal_counts_and_keep_land(client):
    before = client.get("/api/garden").json()
    r = client.post(
        "/api/exchanges",
        json={"cells_from_a": [{"x": 4, "y": 0}, {"x": 4, "y": 1}],
              "cells_from_b": [{"x": 5, "y": 0}]},
    )
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "rejected"
    assert body["transferred"] == []
    assert any("数量不等" in x for x in body["reasons"])
    after = client.get("/api/garden").json()
    assert after["version"] == before["version"]
    assert after["counts"] == before["counts"]
    assert client.get("/api/exchanges").json()["orders"][0]["status"] == "rejected"


def test_reject_plant_cell(client):
    before = _owned(client, "B")
    r = client.post(
        "/api/exchanges",
        json={"cells_from_a": [{"x": 4, "y": 0}], "cells_from_b": [{"x": 7, "y": 3}]},
    )
    body = r.json()
    assert body["status"] == "rejected"
    assert any("植株" in x for x in body["reasons"])
    assert _owned(client, "B") == before


def test_reject_gate_wrong_owner_and_overlap(client):
    # 园门格不能换。
    body = client.post(
        "/api/exchanges",
        json={"cells_from_a": [{"x": 0, "y": 2}], "cells_from_b": [{"x": 5, "y": 0}]},
    ).json()
    assert body["status"] == "rejected"
    assert any("园门" in x for x in body["reasons"])

    # 拿对方的格子当自己交出的格子。
    body = client.post(
        "/api/exchanges",
        json={"cells_from_a": [{"x": 5, "y": 0}], "cells_from_b": [{"x": 4, "y": 0}]},
    ).json()
    assert body["status"] == "rejected"
    assert any("不属于" in x for x in body["reasons"])

    # 同一格被两组同时列出。
    body = client.post(
        "/api/exchanges",
        json={"cells_from_a": [{"x": 4, "y": 0}], "cells_from_b": [{"x": 4, "y": 0}]},
    ).json()
    assert body["status"] == "rejected"
    assert any("同时列出" in x for x in body["reasons"])


def test_reject_when_walkthrough_broken(client):
    # A 以十字相邻方式换 (4,1)↔(5,0) 可通过；但若 A 只交出 (4,0) 而接收
    # B 深处一格 (8,0)，(8,0) 四周全是 B，A 无法从园门走到它。
    body = client.post(
        "/api/exchanges",
        json={"cells_from_a": [{"x": 4, "y": 0}], "cells_from_b": [{"x": 8, "y": 0}]},
    ).json()
    assert body["status"] == "rejected"
    assert any("走不到" in x or "无法" in x for x in body["reasons"])
    assert (4, 0) in _owned(client, "A") and (8, 0) in _owned(client, "B")


def test_second_order_rechecked_against_first(client):
    """第一单办成后，第二单必须按新地界判断，即便两单换的是不同格子。"""
    # 第一单把 A 的 (4,1) 与 B 的 (5,0) 对调，办成。
    assert client.post("/api/exchanges", json=ORDER_ONE).json()["status"] == "accepted"

    # A 现在持有 (5,0)。A 把它和 B 的 (6,0) 对调：A 交出的 (5,0) 若换走，
    # A 在 B 区域再无别的邻格，收回的 (6,0) 孤立——必须退回。
    body = client.post(
        "/api/exchanges",
        json={"cells_from_a": [{"x": 5, "y": 0}], "cells_from_b": [{"x": 6, "y": 0}]},
    ).json()
    assert body["status"] == "rejected"
    assert any("走不到" in x or "无法" in x for x in body["reasons"])

    # 换成第二张不重叠的单仍能办成。
    assert client.post("/api/exchanges", json=ORDER_TWO).json()["status"] == "accepted"
    assert client.get("/api/connectivity").json()["all_connected"] is True


def test_plant_registered_between_orders_blocks_later_order(client):
    assert client.post("/api/exchanges", json=ORDER_ONE).json()["status"] == "accepted"

    # 核对期间给 B 现在持有的 (4,1) 登记植株；登记立即生效。
    rp = client.post("/api/plants", json={"x": 4, "y": 1, "species": "鼠尾草"})
    assert rp.status_code == 201, rp.text

    # 之后任何想换 (4,1) 的单都必须查得到植株。
    body = client.post(
        "/api/exchanges",
        json={"cells_from_a": [{"x": 4, "y": 0}], "cells_from_b": [{"x": 4, "y": 1}]},
    ).json()
    assert body["status"] == "rejected"
    assert any("植株" in x for x in body["reasons"])

    # 换别的格子仍能办成。
    assert client.post("/api/exchanges", json=ORDER_TWO).json()["status"] == "accepted"
    # 植株登记原样保留。
    plants = client.get("/api/plants").json()["plants"]
    assert any(p["x"] == 4 and p["y"] == 1 and p["species"] == "鼠尾草" for p in plants)


def test_reject_duplicate_cells(client):
    body = client.post(
        "/api/exchanges",
        json={
            "cells_from_a": [{"x": 4, "y": 0}, {"x": 4, "y": 0}],
            "cells_from_b": [{"x": 5, "y": 0}, {"x": 5, "y": 1}],
        },
    ).json()
    assert body["status"] == "rejected"
    assert any("重复" in x for x in body["reasons"])
    assert (4, 0) in _owned(client, "A") and (5, 0) in _owned(client, "B")


def test_note_is_persisted(client):
    body = client.post(
        "/api/exchanges", json=dict(ORDER_ONE, note="春分互换")
    ).json()
    assert body["status"] == "accepted"
    detail = client.get(f"/api/exchanges/{body['order_id']}").json()
    assert detail["note"] == "春分互换"
    assert detail["cells_from_a"] == ORDER_ONE["cells_from_a"]


def test_preview_does_not_mutate(client):
    before = client.get("/api/garden").json()
    r = client.post("/api/exchanges/preview", json=ORDER_ONE)
    assert r.json()["would_accept"] is True
    after = client.get("/api/garden").json()
    assert before["version"] == after["version"]
    assert client.get("/api/exchanges").json()["count"] == 0


def test_garden_create_and_limits(client, tmp_path, monkeypatch):
    # 演示园地已存在，默认拒绝覆盖。
    payload = {
        "width": 4, "height": 1,
        "group_a": {"name": "甲", "gate_x": 0, "gate_y": 0},
        "group_b": {"name": "乙", "gate_x": 3, "gate_y": 0},
        "cells_a": [{"x": 1, "y": 0}],
        "cells_b": [{"x": 2, "y": 0}],
    }
    assert client.post("/api/garden", json=payload).status_code == 409

    r = client.post("/api/garden", json=dict(payload, replace=True))
    assert r.status_code == 201, r.text
    assert r.json()["counts"] == {"A": 1, "B": 1, "public": 2}
    assert client.get("/api/connectivity").json()["all_connected"] is True

    # 上限 200：越界由参数校验挡下。
    assert client.post("/api/plants", json={"x": 200, "y": 0, "species": "x"}).status_code == 422


def test_gate_listed_as_owned_is_rejected(client):
    payload = {
        "width": 3, "height": 1,
        "group_a": {"name": "甲", "gate_x": 0, "gate_y": 0},
        "group_b": {"name": "乙", "gate_x": 2, "gate_y": 0},
        "cells_a": [{"x": 0, "y": 0}],
        "cells_b": [{"x": 2, "y": 0}],
        "replace": True,
    }
    r = client.post("/api/garden", json=payload)
    assert r.status_code == 400
    assert "园门" in r.json()["detail"]

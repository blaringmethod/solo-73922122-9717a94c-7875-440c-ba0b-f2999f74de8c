"""自测：批量补录移栽回执。

覆盖：两株对调、成链、成环整组办理；相连组内一株受阻则整组搁置而其余
照常入账；编号 / 原格 / 目标格重复、原格与目标格相同、跨组、园门、无登记
等退回条件；补录后植株编号 / 品种 / 登记时间不变、腾空格可再换地、植株
格仍受保护；写库出错整批回滚；preview 不落库。
"""

from __future__ import annotations

import importlib
import os
import sqlite3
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


# 演示园地 10×6，A 占 x<=4，B 占 x>=5；园门 (0,2)/(9,4) 是公共格；植株
# (2,1) 迷迭香、(7,3) 百里香、(1,5) 薄荷。下面用 A 组的普通空格做补录。
ROSEMARY_AT = (2, 1)
OTHER_A_1 = (3, 1)


def _plants(client):
    return {p["id"]: p for p in client.get("/api/plants").json()["plants"]}


def _add_plant(client, x, y, species):
    r = client.post("/api/plants", json={"x": x, "y": y, "species": species})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _owned(client, owner):
    return {
        (c["x"], c["y"])
        for c in client.get("/api/garden/cells", params={"owner": owner}).json()["cells"]
    }


def _transplant(client, group, items, **extra):
    payload = {"group": group, "items": [
        {"plant_id": pid, "from_cell": {"x": f[0], "y": f[1]},
         "to_cell": {"x": t[0], "y": t[1]}}
        for pid, f, t in items
    ], **extra}
    return client.post("/api/transplants", json=payload)


def test_swap_two_plants(client):
    rosemary = _plants(client)[1]
    assert (rosemary["x"], rosemary["y"]) == ROSEMARY_AT
    sage = _add_plant(client, *OTHER_A_1, "鼠尾草")
    before = _plants(client)

    r = _transplant(client, "A", [
        (1, ROSEMARY_AT, OTHER_A_1),
        (sage, OTHER_A_1, ROSEMARY_AT),
    ])
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "accepted", body["reasons"]
    assert body["applied_count"] == 2 and body["held_count"] == 0
    assert body["state_version_after"] == body["state_version_before"] + 1

    after = _plants(client)
    # 坐标对调。
    assert (after[1]["x"], after[1]["y"]) == OTHER_A_1
    assert (after[sage]["x"], after[sage]["y"]) == ROSEMARY_AT
    # 编号、品种、登记时间原样保留。
    for pid in (1, sage):
        assert after[pid]["species"] == before[pid]["species"]
        assert after[pid]["created_at"] == before[pid]["created_at"]
        assert after[pid]["id"] == pid


def test_chain_moves_through_and_lands_in_empty_cell(client):
    m = _add_plant(client, 4, 2, "迷迭香")
    n = _add_plant(client, 4, 3, "百里香")
    # m: (4,2) -> (4,3)，n: (4,3) -> (3,3) 空位；两株相连成链。
    r = _transplant(client, "A", [
        (m, (4, 2), (4, 3)),
        (n, (4, 3), (3, 3)),
    ])
    body = r.json()
    assert r.status_code == 201, r.text
    assert body["status"] == "accepted", body["reasons"]
    assert body["state_version_after"] == body["state_version_before"] + 1
    plants = _plants(client)
    assert (plants[m]["x"], plants[m]["y"]) == (4, 3)
    assert (plants[n]["x"], plants[n]["y"]) == (3, 3)
    # 腾空的 (4,2) 仍属 A，可以按换地规则换出；有种的 (3,3) 受保护。
    assert (4, 2) in _owned(client, "A")
    freed = client.post("/api/exchanges", json={
        "cells_from_a": [{"x": 4, "y": 2}],
        "cells_from_b": [{"x": 5, "y": 1}],
    }).json()
    assert freed["status"] == "accepted", freed["reasons"]
    blocked = client.post("/api/exchanges", json={
        "cells_from_a": [{"x": 3, "y": 3}],
        "cells_from_b": [{"x": 5, "y": 2}],
    }).json()
    assert blocked["status"] == "rejected"
    assert any("植株" in x for x in blocked["reasons"])


def test_cycle_is_handled_as_one_group(client):
    p = _add_plant(client, 3, 1, "迷迭香")
    q = _add_plant(client, 4, 1, "百里香")
    s = _add_plant(client, 4, 2, "薄荷")
    # 三株成环：(3,1)->(4,1), (4,1)->(4,2), (4,2)->(3,1)。
    r = _transplant(client, "A", [
        (p, (3, 1), (4, 1)),
        (q, (4, 1), (4, 2)),
        (s, (4, 2), (3, 1)),
    ])
    body = r.json()
    assert r.status_code == 201, r.text
    assert body["status"] == "accepted", body["reasons"]
    plants = _plants(client)
    assert (plants[p]["x"], plants[p]["y"]) == (4, 1)
    assert (plants[q]["x"], plants[q]["y"]) == (4, 2)
    assert (plants[s]["x"], plants[s]["y"]) == (3, 1)


def test_blocked_chain_is_held_while_others_apply(client):
    a = _add_plant(client, 2, 2, "迷迭香")
    b = _add_plant(client, 3, 2, "百里香")
    c = _add_plant(client, 2, 3, "薄荷")
    d = _add_plant(client, 3, 3, "鼠尾草")
    # 链 a->b 的终点 (3,2) 被 b 自己腾出、链尾 b 要进 (4,2)——先占住它。
    _add_plant(client, 4, 2, "牛至")
    # 另一组互不相连的 c<->d 对调，应照常入账。
    r = _transplant(client, "A", [
        (a, (2, 2), (3, 2)),
        (b, (3, 2), (4, 2)),
        (c, (2, 3), (3, 3)),
        (d, (3, 3), (2, 3)),
    ])
    body = r.json()
    assert r.status_code == 201, r.text
    assert body["status"] == "partial", body
    assert body["applied_count"] == 2 and body["held_count"] == 2
    held_ids = {h["plant_id"] for h in body["held"]}
    assert held_ids == {a, b}
    for h in body["held"]:
        assert any("相连" in x for x in h["reasons"])
    plants = _plants(client)
    # a、b 原地不动。
    assert (plants[a]["x"], plants[a]["y"]) == (2, 2)
    assert (plants[b]["x"], plants[b]["y"]) == (3, 2)
    # c、d 已对调。
    assert (plants[c]["x"], plants[c]["y"]) == (3, 3)
    assert (plants[d]["x"], plants[d]["y"]) == (2, 3)
    assert body["state_version_after"] == body["state_version_before"] + 1


def test_cycle_with_outsider_holding_a_slot_is_held(client):
    a = _add_plant(client, 2, 2, "迷迭香")
    # (3,2) 上登记的是编号 b，但回执里 b 不是这一环的成员。
    b = _add_plant(client, 3, 2, "百里香")
    c = _add_plant(client, 2, 3, "薄荷")
    # 申报 a: (2,2)->(3,2)、c: (2,3)->(2,2)、b 不在单里 → 不成环，
    # b 未腾出，a 受阻，c 的目标格是 a 的原格但 a 没动，整条相连组搁置。
    r = _transplant(client, "A", [
        (a, (2, 2), (3, 2)),
        (c, (2, 3), (2, 2)),
    ])
    body = r.json()
    assert body["status"] == "rejected", body
    assert body["applied_count"] == 0 and body["held_count"] == 2
    plants = _plants(client)
    assert (plants[a]["x"], plants[a]["y"]) == (2, 2)
    assert (plants[c]["x"], plants[c]["y"]) == (2, 3)


def test_shape_validation(client):
    pid = _add_plant(client, 2, 2, "迷迭香")
    # 编号重复。
    body = _transplant(client, "A", [
        (pid, (2, 2), (3, 2)),
        (pid, (2, 2), (2, 3)),
    ]).json()
    assert body["status"] == "rejected"
    assert any("编号" in x and "重复" in x or "出现了" in x for x in body["reasons"])
    # 原格与目标格相同。
    body = _transplant(client, "A", [(pid, (2, 2), (2, 2))]).json()
    assert body["status"] == "rejected"
    assert any("不能相同" in x for x in body["reasons"])
    # 原格重复（即使编号不同）。
    other = _add_plant(client, 3, 2, "百里香")
    body = _transplant(client, "A", [
        (pid, (2, 2), (3, 3)),
        (other, (2, 2), (2, 3)),
    ]).json()
    assert body["status"] == "rejected"
    assert any("原格" in x and "出现了" in x for x in body["reasons"])
    # 目标格重复。
    body = _transplant(client, "A", [
        (pid, (2, 2), (3, 3)),
        (other, (3, 2), (3, 3)),
    ]).json()
    assert body["status"] == "rejected"
    assert any("目标格" in x and "出现了" in x for x in body["reasons"])
    # 超过 100 株由请求模型挡下。
    too_many = [
        {"plant_id": i + 1,
         "from_cell": {"x": 2, "y": 2}, "to_cell": {"x": 3, "y": 2}}
        for i in range(101)
    ]
    r = client.post("/api/transplants", json={"group": "A", "items": too_many})
    assert r.status_code == 422


def test_wrong_group_gate_and_missing_plant(client):
    pid = _add_plant(client, 5, 2, "迷迭香")  # 在 B 区
    body = _transplant(client, "A", [(pid, (5, 2), (6, 2))]).json()
    assert body["status"] == "rejected"
    assert any("不属于所选" in x for x in body["reasons"])

    bpid = _add_plant(client, 6, 2, "百里香")
    body = _transplant(client, "B", [(bpid, (6, 2), (9, 4))]).json()  # 目标是 B 园门
    assert body["status"] == "rejected"
    assert any("园门" in x for x in body["reasons"])

    body = _transplant(client, "B", [(bpid, (8, 1), (8, 2))]).json()  # 原格无此株
    assert body["status"] == "rejected"
    assert any("没有植株登记" in x for x in body["reasons"])

    body = _transplant(client, "B", [(9999, (5, 2), (6, 2))]).json()
    assert body["status"] == "rejected"
    assert any("不是 9999" in x for x in body["reasons"])


def test_batch_of_exactly_100_is_accepted(client):
    # 建一块 20×5 的 A 区园地，登记 100 株，50 对横向相邻两株互换。
    cells = [{"x": x, "y": y} for y in range(5) for x in range(20)]
    r = client.post("/api/garden", json={
        "width": 21, "height": 6,
        "group_a": {"name": "甲", "gate_x": 20, "gate_y": 0},
        "group_b": {"name": "乙", "gate_x": 20, "gate_y": 4},
        "cells_a": cells,
        "cells_b": [{"x": 20, "y": y} for y in (1, 2, 3, 5)],
        "replace": True,
    })
    assert r.status_code == 201, r.text
    items = []
    for pair in range(50):
        x, y = (pair * 2) % 20, (pair * 2) // 20
        a = _add_plant(client, x, y, f"甲{pair}")
        b = _add_plant(client, x + 1, y, f"乙{pair}")
        items.extend([(a, (x, y), (x + 1, y)), (b, (x + 1, y), (x, y))])
    assert len(items) == 100
    body = _transplant(client, "A", items).json()
    assert body["status"] == "accepted", body["reasons"]
    assert body["applied_count"] == 100 and body["held_count"] == 0


def test_single_move_to_empty_cell(client):
    pid = _add_plant(client, 2, 2, "迷迭香")
    before = _plants(client)
    body = _transplant(client, "A", [(pid, (2, 2), (3, 2))]).json()
    # 目标格 (3,2) 未被占用，可以。
    assert body["status"] == "accepted", body["reasons"]
    after = _plants(client)
    assert (after[pid]["x"], after[pid]["y"]) == (3, 2)
    assert after[pid]["created_at"] == before[pid]["created_at"]


def test_write_failure_rolls_back_entire_batch(client):
    """写库中途出错时，本批已写入的移动与批次订单都要撤回。"""
    from app import db
    from app.exchange import load_state
    from app.transplant import TransplantItemInput, apply_batch

    pid = _add_plant(client, 2, 2, "迷迭香")
    before = _plants(client)
    version_before = client.get("/api/garden").json()["version"]

    # 在批次记录落库时触发数据库错误：此时植株坐标已被写入；因为事务
    # 尚未提交，必须整体回滚。
    path = os.environ["DATABASE_PATH"]
    raw = sqlite3.connect(path)
    raw.execute(
        "CREATE TRIGGER fail_batch BEFORE INSERT ON transplant_batches "
        "BEGIN SELECT RAISE(ABORT, '磁盘写入失败（模拟）'); END"
    )
    raw.commit()
    raw.close()

    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction() as conn:
            state = load_state(conn)
            apply_batch(
                conn, state, "A",
                [TransplantItemInput(pid, (2, 2), (3, 2))],
            )

    raw = sqlite3.connect(path)
    raw.execute("DROP TRIGGER fail_batch")
    raw.commit()
    raw.close()

    after = _plants(client)
    assert (after[pid]["x"], after[pid]["y"]) == (2, 2)
    assert after[pid]["created_at"] == before[pid]["created_at"]
    assert client.get("/api/garden").json()["version"] == version_before
    assert client.get("/api/transplants").json()["count"] == 0

    # 故障排除后同一批可以正常落库。
    ok = _transplant(client, "A", [(pid, (2, 2), (3, 2))])
    assert ok.json()["status"] == "accepted", ok.text
    assert _plants(client)[pid]["x"] == 3


def test_preview_does_not_mutate(client):
    pid = _add_plant(client, 2, 2, "迷迭香")
    before = client.get("/api/garden").json()["version"]
    r = client.post("/api/transplants/preview", json={
        "group": "A",
        "items": [{"plant_id": pid,
                   "from_cell": {"x": 2, "y": 2},
                   "to_cell": {"x": 3, "y": 2}}],
    })
    assert r.status_code == 200
    assert r.json()["would_accept"] is True
    assert client.get("/api/garden").json()["version"] == before
    assert _plants(client)[pid]["x"] == 2
    assert client.get("/api/transplants").json()["count"] == 0


def test_batch_history_and_detail(client):
    pid = _add_plant(client, 2, 2, "迷迭香")
    body = _transplant(
        client, "A", [(pid, (2, 2), (3, 2))], note="三月回执"
    ).json()
    detail = client.get(f"/api/transplants/{body['batch_id']}").json()
    assert detail["note"] == "三月回执"
    assert detail["group"] == "A"
    assert detail["items"][0]["plant_id"] == pid
    assert detail["items"][0]["from_cell"] == {"x": 2, "y": 2}
    assert detail["items"][0]["to_cell"] == {"x": 3, "y": 2}
    assert detail["items"][0]["status"] == "applied"
    listing = client.get("/api/transplants", params={"group": "A"}).json()
    assert listing["count"] == 1
    assert client.get(f"/api/transplants/{body['batch_id'] + 99}").status_code == 404

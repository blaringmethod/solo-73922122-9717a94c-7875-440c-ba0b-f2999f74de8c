"""换地规则本体：纯函数 + 一次事务内的校验与落库。

规则约定
--------
* 园地是 W×H 的矩形，起点 (0,0)，x 向右、y 向下。
* 每组有一个园门格；两组的园门格都是公共边角地（不属于任何一组），
  也不允许参与换地。
* 地块归属只有 A、B、None 三种；None 表示公共地/无人认领地，不能换出。
* 多年生植株同处一格；种有植株的格子不能换出。
* 一单换地：A 交出 cells_from_a、B 交出 cells_from_b，两份必须等量且
  互不重叠，办理成功后互相易主。
* 办结后必须同时满足：每组从自家园门出发，只经过本组地块的四邻格子
  （共边相邻），能走遍本组每一个格子。
* 每单在“落库瞬间”的已提交状态上判定；其他单即使换的是别的格子，
  也会改变连通性，因此必须重新做全图遍历，不能缓存连通结果。
"""

from __future__ import annotations

import json
import sqlite3
from collections import deque
from dataclasses import dataclass, field
from typing import Iterable, Optional

GROUPS = ("A", "B")


@dataclass
class PlantRecord:
    id: int
    species: str
    created_at: str


@dataclass
class GardenState:
    width: int
    height: int
    version: int
    gates: dict[str, tuple[int, int]]
    owner: dict[tuple[int, int], Optional[str]]
    plants: dict[tuple[int, int], str] = field(default_factory=dict)
    plant_records: dict[tuple[int, int], PlantRecord] = field(default_factory=dict)
    plants_by_id: dict[int, PlantRecord] = field(default_factory=dict)


def load_state(conn: sqlite3.Connection) -> GardenState:
    garden = conn.execute(
        "SELECT width, height, version FROM garden WHERE id = 1"
    ).fetchone()
    if garden is None:
        raise RuntimeError("园地尚未初始化")
    gates: dict[str, tuple[int, int]] = {}
    for row in conn.execute("SELECT id, gate_x, gate_y FROM groups"):
        gates[row["id"]] = (row["gate_x"], row["gate_y"])
    owner: dict[tuple[int, int], Optional[str]] = {}
    for row in conn.execute("SELECT x, y, owner FROM cells"):
        owner[(row["x"], row["y"])] = row["owner"]
    plants: dict[tuple[int, int], str] = {}
    plant_records: dict[tuple[int, int], PlantRecord] = {}
    plants_by_id: dict[int, PlantRecord] = {}
    for row in conn.execute("SELECT id, x, y, species, created_at FROM plants"):
        plants[(row["x"], row["y"])] = row["species"]
        record = PlantRecord(
            id=row["id"], species=row["species"], created_at=row["created_at"]
        )
        plant_records[(row["x"], row["y"])] = record
        plants_by_id[row["id"]] = record
    return GardenState(
        width=garden["width"],
        height=garden["height"],
        version=garden["version"],
        gates=gates,
        owner=owner,
        plants=plants,
        plant_records=plant_records,
        plants_by_id=plants_by_id,
    )


def _check_positions(
    state: GardenState,
    positions: Iterable[tuple[int, int]],
    side: str,
) -> list[str]:
    """检查交出的格位本身：在园内、属于交出方、不是园门、无植株。"""
    reasons: list[str] = []
    seen: set[tuple[int, int]] = set()
    for x, y in positions:
        pos = (x, y)
        label = f"{side} 方交出 ({x},{y})"
        if pos in seen:
            reasons.append(f"{label}：同一格重复列出")
            continue
        seen.add(pos)
        if not (0 <= x < state.width and 0 <= y < state.height):
            reasons.append(f"{label}：超出园地范围（{state.width}×{state.height}）")
            continue
        if pos in state.gates.values():
            reasons.append(f"{label}：是园门格，不能换")
            continue
        if state.owner.get(pos) != side:
            current = state.owner.get(pos)
            holder = f"属于 {current} 方" if current else "是公共地"
            reasons.append(f"{label}：{holder}，不属于 {side} 方，不能换出")
            continue
        if pos in state.plants:
            reasons.append(
                f"{label}：种有多年生植株（{state.plants[pos]}），不能换"
            )
    return reasons


def _reachable(
    state: GardenState,
    gates: dict[str, tuple[int, int]],
    owner: dict[tuple[int, int], Optional[str]],
) -> dict[str, set[tuple[int, int]]]:
    """从各组园门出发，只走本组地块的四邻格子（共边相邻）。

    园门格本身不是本组地块，因此从与园门共边的本组格子起步。
    """
    result: dict[str, set[tuple[int, int]]] = {g: set() for g in GROUPS}
    for group in GROUPS:
        gate = gates[group]
        origin = origin_cells(gate, state.width, state.height)
        queue = deque(
            pos for pos in origin
            if pos in owner and owner[pos] == group
        )
        visited = set(queue)
        while queue:
            x, y = queue.popleft()
            for nb in neighbors(x, y, state.width, state.height):
                if nb in visited:
                    continue
                if owner.get(nb) != group:
                    continue
                visited.add(nb)
                queue.append(nb)
        result[group] = visited
    return result


def neighbors(x: int, y: int, width: int, height: int) -> list[tuple[int, int]]:
    out = []
    if x > 0:
        out.append((x - 1, y))
    if x + 1 < width:
        out.append((x + 1, y))
    if y > 0:
        out.append((x, y - 1))
    if y + 1 < height:
        out.append((x, y + 1))
    return out


def origin_cells(gate: tuple[int, int], width: int, height: int) -> list[tuple[int, int]]:
    """园门格共边的本园格子；园门自身若是本组地块也一并算作起点。"""
    gx, gy = gate
    cells = neighbors(gx, gy, width, height)
    if 0 <= gx < width and 0 <= gy < height:
        cells.append((gx, gy))
    return cells


def _connectivity_reasons(
    state: GardenState,
    new_owner: dict[tuple[int, int], Optional[str]],
) -> list[str]:
    """换地后每组都必须从自家园门走遍本组全部地块。"""
    reach = _reachable(state, state.gates, new_owner)
    reasons: list[str] = []
    for group in GROUPS:
        owned = {pos for pos, who in new_owner.items() if who == group}
        unreachable = owned - reach[group]
        if unreachable:
            sample = sorted(unreachable)[:5]
            shown = "、".join(f"({x},{y})" for x, y in sample)
            more = f" 等 {len(unreachable)} 格" if len(unreachable) > 5 else ""
            reasons.append(
                f"{group} 方换地后有格子无法从自家园门经本组共边相邻格走到："
                f"{shown}{more}"
            )
    return reasons


def evaluate_order(
    state: GardenState,
    cells_from_a: list[tuple[int, int]],
    cells_from_b: list[tuple[int, int]],
) -> list[str]:
    """在给定状态上判定一单换地，返回退回原因（空表示可以办理）。"""
    reasons: list[str] = []

    if not cells_from_a and not cells_from_b:
        reasons.append("两组都没有交出格位，换地单为空")
        return reasons
    if len(cells_from_a) != len(cells_from_b):
        reasons.append(
            f"两组交出的格位数量不等：A 方 {len(cells_from_a)} 格，"
            f"B 方 {len(cells_from_b)} 格"
        )
    a_set = set(map(tuple, cells_from_a))
    b_set = set(map(tuple, cells_from_b))
    for side, raw, unique in (
        ("A", cells_from_a, a_set),
        ("B", cells_from_b, b_set),
    ):
        if len(raw) != len(unique):
            reasons.append(f"{side} 方交出的格位列表内有重复格位")
    overlap = a_set & b_set
    if overlap:
        sample = sorted(overlap)[:5]
        shown = "、".join(f"({x},{y})" for x, y in sample)
        reasons.append(f"同一格被两组同时列出：{shown}")
    # 即便数量不等或重叠，也继续检查单侧格位，便于一次性返回全部问题。
    reasons.extend(_check_positions(state, a_set, "A"))
    reasons.extend(_check_positions(state, b_set, "B"))
    if reasons:
        return _dedupe(reasons)

    new_owner = dict(state.owner)
    for pos in a_set:
        new_owner[pos] = "B"
    for pos in b_set:
        new_owner[pos] = "A"
    reasons.extend(_connectivity_reasons(state, new_owner))
    return _dedupe(reasons)


def _dedupe(items: list[str]) -> list[str]:
    out: list[str] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def apply_exchange(
    conn: sqlite3.Connection,
    state: GardenState,
    cells_from_a: list[tuple[int, int]],
    cells_from_b: list[tuple[int, int]],
    note: Optional[str] = None,
) -> dict:
    """在调用方开启的写事务内：重新判定，通过则易主并记录订单。"""
    reasons = evaluate_order(state, cells_from_a, cells_from_b)
    status = "rejected" if reasons else "accepted"
    transferred: list[dict] = []
    if status == "accepted":
        for pos in cells_from_a:
            conn.execute(
                "UPDATE cells SET owner = 'B' WHERE x = ? AND y = ?", pos
            )
            transferred.append({"x": pos[0], "y": pos[1], "from": "A", "to": "B"})
        for pos in cells_from_b:
            conn.execute(
                "UPDATE cells SET owner = 'A' WHERE x = ? AND y = ?", pos
            )
            transferred.append({"x": pos[0], "y": pos[1], "from": "B", "to": "A"})
        conn.execute("UPDATE garden SET version = version + 1 WHERE id = 1")
    cur = conn.execute(
        """
        INSERT INTO orders
            (status, cells_from_a, cells_from_b, transferred, reasons,
             note, state_version, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        """,
        (
            status,
            _dump_cells(cells_from_a),
            _dump_cells(cells_from_b),
            json.dumps(transferred, ensure_ascii=False),
            json.dumps(reasons, ensure_ascii=False),
            note,
            state.version,
        ),
    )
    return {
        "order_id": cur.lastrowid,
        "status": status,
        "transferred": transferred,
        "reasons": reasons,
        "state_version": state.version,
    }


def _dump_cells(cells: Iterable[tuple[int, int]]) -> str:
    return json.dumps(
        [{"x": x, "y": y} for x, y in cells], ensure_ascii=False
    )

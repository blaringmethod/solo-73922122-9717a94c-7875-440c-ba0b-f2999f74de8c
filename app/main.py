"""FastAPI 入口：社区菜园换地 API。

交互式文档：启动后访问 /docs。所有业务判定都在 SQLite 写事务内基于
已提交状态完成，因此换地核对期间仍可登记植株或提交其他换地单。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import asynccontextmanager
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, field_validator

from . import db
from .exchange import (
    GROUPS,
    GardenState,
    apply_exchange,
    evaluate_order,
    load_state,
    _dedupe,
    _reachable,
)
from .transplant import (
    MAX_ITEMS as MAX_TRANSPLANT_ITEMS,
    TransplantItemInput,
    apply_batch,
    evaluate_batch,
)

MAX_SIDE = 200


# --------------------------------------------------------------------------
# 请求 / 响应模型
# --------------------------------------------------------------------------


class Cell(BaseModel):
    x: int = Field(..., ge=0, le=MAX_SIDE - 1, description="列，0 起")
    y: int = Field(..., ge=0, le=MAX_SIDE - 1, description="行，0 起")


class GroupSpec(BaseModel):
    name: str = Field(..., min_length=1, max_length=50)
    gate_x: int = Field(..., ge=0, le=MAX_SIDE - 1)
    gate_y: int = Field(..., ge=0, le=MAX_SIDE - 1)


class GardenCreate(BaseModel):
    width: int = Field(..., ge=1, le=MAX_SIDE, description="园地宽，至多 200")
    height: int = Field(..., ge=1, le=MAX_SIDE, description="园地高，至多 200")
    group_a: GroupSpec
    group_b: GroupSpec
    cells_a: list[Cell] = Field(default_factory=list, description="初始属于 A 的格位")
    cells_b: list[Cell] = Field(default_factory=list, description="初始属于 B 的格位")
    replace: bool = Field(False, description="已有园地时是否整体重建")
    note: Optional[str] = None

    @field_validator("cells_a", "cells_b")
    @classmethod
    def _limit_cells(cls, v: list[Cell]) -> list[Cell]:
        if len(v) > MAX_SIDE * MAX_SIDE:
            raise ValueError("格位数量超过园地容量")
        return v


class PlantCreate(BaseModel):
    x: int = Field(..., ge=0, le=MAX_SIDE - 1)
    y: int = Field(..., ge=0, le=MAX_SIDE - 1)
    species: str = Field(..., min_length=1, max_length=100, description="多年生植株品种")
    note: Optional[str] = None


class ExchangeCreate(BaseModel):
    cells_from_a: list[Cell] = Field(
        ..., min_length=0, description="A 方交出的格位（须属于 A、非园门、无植株）"
    )
    cells_from_b: list[Cell] = Field(
        ..., min_length=0, description="B 方交出的格位（须属于 B、非园门、无植株）"
    )
    note: Optional[str] = None


class ExchangeResult(BaseModel):
    order_id: int
    status: Literal["accepted", "rejected"]
    transferred: list[dict]
    reasons: list[str]
    state_version: int


class TransplantItem(BaseModel):
    plant_id: int = Field(..., ge=1, description="植株编号（plants.id）")
    from_cell: Cell = Field(..., description="原格：补录前植株登记所在格")
    to_cell: Cell = Field(..., description="目标格：实际移入的格")


class TransplantCreate(BaseModel):
    group: Literal["A", "B"] = Field(..., description="所选小组，全批同属一组")
    items: list[TransplantItem] = Field(
        ...,
        min_length=1,
        max_length=MAX_TRANSPLANT_ITEMS,
        description="至多 100 株；编号、原格、目标格各自不得重复",
    )
    note: Optional[str] = None


class TransplantResult(BaseModel):
    batch_id: int
    group: Literal["A", "B"]
    status: Literal["accepted", "partial", "rejected"]
    applied_count: int
    held_count: int
    applied: list[dict]
    held: list[dict]
    reasons: list[str]
    state_version_before: int
    state_version_after: int


# --------------------------------------------------------------------------
# 演示数据
# --------------------------------------------------------------------------


DEMO = {
    "width": 10,
    "height": 6,
    "group_a": {"name": "东篱组", "gate_x": 0, "gate_y": 2},
    "group_b": {"name": "南圃组", "gate_x": 9, "gate_y": 4},
}
DEMO_PLANTS = [
    {"x": 2, "y": 1, "species": "迷迭香"},
    {"x": 7, "y": 3, "species": "百里香"},
    {"x": 1, "y": 5, "species": "薄荷"},
]


def _demo_cells() -> tuple[list[dict], list[dict]]:
    gates = {
        (DEMO["group_a"]["gate_x"], DEMO["group_a"]["gate_y"]),
        (DEMO["group_b"]["gate_x"], DEMO["group_b"]["gate_y"]),
    }
    a: list[dict] = []
    b: list[dict] = []
    for y in range(DEMO["height"]):
        for x in range(DEMO["width"]):
            if (x, y) in gates:
                continue
            (a if x <= 4 else b).append({"x": x, "y": y})
    return a, b


def seed_demo(conn: sqlite3.Connection) -> None:
    """清空并写入演示园地：A 居左、B 居右，园门为各自边界上的公共格。"""
    for table in (
        "transplant_items", "transplant_batches", "plants", "orders",
        "cells", "groups", "garden",
    ):
        conn.execute(f"DELETE FROM {table}")
    conn.execute(
        "INSERT INTO garden (id, width, height, version, created_at) "
        "VALUES (1, ?, ?, 1, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
        (DEMO["width"], DEMO["height"]),
    )
    conn.execute(
        "INSERT INTO groups (id, name, gate_x, gate_y) VALUES ('A', ?, ?, ?)",
        (DEMO["group_a"]["name"], DEMO["group_a"]["gate_x"], DEMO["group_a"]["gate_y"]),
    )
    conn.execute(
        "INSERT INTO groups (id, name, gate_x, gate_y) VALUES ('B', ?, ?, ?)",
        (DEMO["group_b"]["name"], DEMO["group_b"]["gate_x"], DEMO["group_b"]["gate_y"]),
    )
    cells_a, cells_b = _demo_cells()
    for y in range(DEMO["height"]):
        for x in range(DEMO["width"]):
            conn.execute(
                "INSERT INTO cells (x, y, owner) VALUES (?, ?, NULL)", (x, y)
            )
    for owner, cells in (("A", cells_a), ("B", cells_b)):
        conn.executemany(
            "UPDATE cells SET owner = ? WHERE x = ? AND y = ?",
            [(owner, c["x"], c["y"]) for c in cells],
        )
    conn.executemany(
        "INSERT INTO plants (x, y, species, created_at) "
        "VALUES (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
        [(p["x"], p["y"], p["species"]) for p in DEMO_PLANTS],
    )


def ensure_seeded() -> None:
    # 在写事务内再查一次，避免多 worker 同时启动时重复播种。
    with db.transaction() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM garden").fetchone()
        if row["n"] == 0:
            seed_demo(conn)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    ensure_seeded()
    yield


app = FastAPI(
    title="社区菜园换地 API",
    description=(
        "两块相邻菜园换地。园地是至多 200×200 的格子，每格归属 A/B 或公共；"
        "两组各有园门格。换地单须由两组交出等量格位；园门格、种有多年生植株的格位、"
        "不属于交出方的格位不能换。办结后每组必须能从自家园门，只经本组共边相邻格，"
        "走到本组每一格。每单按落库瞬间的地界和植株登记判定，其他换地单改动任何"
        "格位都会重新做全图走通检查。\n\n"
        "另提供批量补录移栽回执：园务员选 A 或 B 组，填报至多 100 株的编号、"
        "原格与目标格；相连的移栽（一株要移入另一株报的原格）成链或成环整组办理，"
        "受阻则整组搁置、其余照常入账。补录只移动植株、不改地块归属，"
        "植株编号、品种与登记时间保持不变。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/docs")


# --------------------------------------------------------------------------
# 园地
# --------------------------------------------------------------------------


@app.post("/api/garden", status_code=201, tags=["园地"], summary="新建园地")
def create_garden(body: GardenCreate):
    if (body.group_a.gate_x, body.group_a.gate_y) == (
        body.group_b.gate_x,
        body.group_b.gate_y,
    ):
        raise HTTPException(400, "两组园门不能是同一格")
    for name, g in (("A", body.group_a), ("B", body.group_b)):
        if g.gate_x >= body.width or g.gate_y >= body.height:
            raise HTTPException(
                400, f"{name} 方园门 ({g.gate_x},{g.gate_y}) 超出园地范围"
            )

    a_set = {(c.x, c.y) for c in body.cells_a}
    b_set = {(c.x, c.y) for c in body.cells_b}
    if len(a_set) != len(body.cells_a) or len(b_set) != len(body.cells_b):
        raise HTTPException(400, "同一方交出的格位列表内有重复")
    overlap = a_set & b_set
    if overlap:
        raise HTTPException(400, f"同一格不能同时属于两组：{sorted(overlap)[:5]}")
    gates = {(body.group_a.gate_x, body.group_a.gate_y),
             (body.group_b.gate_x, body.group_b.gate_y)}
    gate_owned = sorted(gates & (a_set | b_set))
    if gate_owned:
        raise HTTPException(
            400, f"园门格不能同时属于任何一组：{gate_owned}"
        )

    for label, cells in (("A", a_set), ("B", b_set)):
        out = [(x, y) for x, y in cells if not (0 <= x < body.width and 0 <= y < body.height)]
        if out:
            raise HTTPException(400, f"{label} 方有格位超出园地范围：{out[:5]}")
        if not cells:
            raise HTTPException(400, f"{label} 方至少要有 1 格")

    state = GardenState(
        width=body.width,
        height=body.height,
        version=1,
        gates={
            "A": (body.group_a.gate_x, body.group_a.gate_y),
            "B": (body.group_b.gate_x, body.group_b.gate_y),
        },
        owner={},
    )
    for y in range(body.height):
        for x in range(body.width):
            pos = (x, y)
            state.owner[pos] = "A" if pos in a_set else "B" if pos in b_set else None

    reach = _reachable(state, state.gates, state.owner)
    problems = []
    for group in GROUPS:
        owned = {p for p, who in state.owner.items() if who == group}
        missing = owned - reach[group]
        if missing:
            sample = sorted(missing)[:5]
            problems.append(
                f"{group} 方初始有 {len(missing)} 格从园门走不到，例如 {sample}"
            )
    if problems:
        raise HTTPException(400, "初始地界不连通：" + "；".join(problems))

    with db.transaction() as conn:
        existing = conn.execute("SELECT COUNT(*) AS n FROM garden").fetchone()["n"]
        if existing:
            if not body.replace:
                raise HTTPException(
                    409, "园地已存在；重建请传 replace=true（植株与订单将清空）"
                )
            for table in (
                "transplant_items", "transplant_batches", "plants", "orders",
                "cells", "groups", "garden",
            ):
                conn.execute(f"DELETE FROM {table}")
        conn.execute(
            "INSERT INTO garden (id, width, height, version, created_at) "
            "VALUES (1, ?, ?, 1, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (body.width, body.height),
        )
        conn.execute(
            "INSERT INTO groups (id, name, gate_x, gate_y) VALUES ('A', ?, ?, ?)",
            (body.group_a.name, body.group_a.gate_x, body.group_a.gate_y),
        )
        conn.execute(
            "INSERT INTO groups (id, name, gate_x, gate_y) VALUES ('B', ?, ?, ?)",
            (body.group_b.name, body.group_b.gate_x, body.group_b.gate_y),
        )
        conn.executemany(
            "INSERT INTO cells (x, y, owner) VALUES (?, ?, ?)",
            [(x, y, None) for y in range(body.height) for x in range(body.width)],
        )
        for owner, cells in (("A", a_set), ("B", b_set)):
            conn.executemany(
                "UPDATE cells SET owner = ? WHERE x = ? AND y = ?",
                [(owner, x, y) for x, y in cells],
            )
    return {
        "width": body.width,
        "height": body.height,
        "gates": {"A": [body.group_a.gate_x, body.group_a.gate_y],
                  "B": [body.group_b.gate_x, body.group_b.gate_y]},
        "counts": {"A": len(a_set), "B": len(b_set),
                   "public": body.width * body.height - len(a_set) - len(b_set)},
    }


def _ascii_map(state: GardenState) -> str:
    rows = []
    gates = {pos: group for group, pos in state.gates.items()}
    for y in range(state.height):
        row = []
        for x in range(state.width):
            pos = (x, y)
            if pos in gates:
                row.append(gates[pos].lower())
            elif pos in state.plants:
                row.append("*")
            else:
                row.append({"A": "A", "B": "B", None: "."}[state.owner.get(pos)])
        rows.append("".join(row))
    return "\n".join(rows)


@app.get("/api/garden", tags=["园地"], summary="园地概况与示意地图")
def get_garden():
    conn = db.connect()
    try:
        state = load_state(conn)
    finally:
        conn.close()
    counts = {"A": 0, "B": 0, "public": 0}
    for who in state.owner.values():
        counts[who or "public"] += 1
    return {
        "width": state.width,
        "height": state.height,
        "version": state.version,
        "gates": {g: {"x": p[0], "y": p[1]} for g, p in state.gates.items()},
        "counts": counts,
        "plants": [
            {"x": x, "y": y, "species": species}
            for (x, y), species in sorted(state.plants.items())
        ],
        "map": _ascii_map(state) if state.width * state.height <= 3600 else None,
        "map_legend": {"A": "A 方", "B": "B 方", ".": "公共地",
                       "a/b": "A/B 方园门", "*": "多年生植株"},
    }


@app.get("/api/garden/cells", tags=["园地"], summary="按归属列出格位")
def list_cells(owner: Optional[Literal["A", "B", "public"]] = None):
    conn = db.connect()
    try:
        if owner is None:
            rows = conn.execute("SELECT x, y, owner FROM cells ORDER BY y, x").fetchall()
        elif owner == "public":
            rows = conn.execute(
                "SELECT x, y, owner FROM cells WHERE owner IS NULL ORDER BY y, x"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT x, y, owner FROM cells WHERE owner = ? ORDER BY y, x", (owner,)
            ).fetchall()
    finally:
        conn.close()
    return {
        "count": len(rows),
        "cells": [{"x": r["x"], "y": r["y"], "owner": r["owner"]} for r in rows],
    }


@app.get("/api/connectivity", tags=["园地"], summary="检查两组从园门出发的连通性")
def connectivity():
    conn = db.connect()
    try:
        state = load_state(conn)
    finally:
        conn.close()
    reach = _reachable(state, state.gates, state.owner)
    result = {"all_connected": True, "groups": {}}
    for group in GROUPS:
        owned = {pos for pos, who in state.owner.items() if who == group}
        missing = sorted(owned - reach[group])
        result["groups"][group] = {
            "owned": len(owned),
            "reachable": len(reach[group]),
            "connected": not missing,
            "unreachable": [{"x": x, "y": y} for x, y in missing[:50]],
            "unreachable_total": len(missing),
        }
        if missing:
            result["all_connected"] = False
    return result


# --------------------------------------------------------------------------
# 植株登记
# --------------------------------------------------------------------------


@app.post("/api/plants", status_code=201, tags=["植株"], summary="登记多年生植株")
def create_plant(body: PlantCreate):
    with db.transaction() as conn:
        garden = conn.execute("SELECT width, height FROM garden WHERE id = 1").fetchone()
        if garden is None:
            raise HTTPException(404, "园地尚未建立")
        if body.x >= garden["width"] or body.y >= garden["height"]:
            raise HTTPException(400, "格位超出园地范围")
        gate = conn.execute(
            "SELECT id FROM groups WHERE gate_x = ? AND gate_y = ?", (body.x, body.y)
        ).fetchone()
        if gate:
            raise HTTPException(400, "园门格不能登记植株")
        exists = conn.execute(
            "SELECT id FROM plants WHERE x = ? AND y = ?", (body.x, body.y)
        ).fetchone()
        if exists:
            raise HTTPException(409, f"格位 ({body.x},{body.y}) 已登记植株")
        cur = conn.execute(
            "INSERT INTO plants (x, y, species, created_at) "
            "VALUES (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (body.x, body.y, body.species),
        )
        plant_id = cur.lastrowid
    return {
        "id": plant_id,
        "x": body.x,
        "y": body.y,
        "species": body.species,
        "message": "植株已登记；自登记提交起，该格位不能再参与换地。",
    }


@app.get("/api/plants", tags=["植株"], summary="列出植株登记")
def list_plants():
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT id, x, y, species, created_at FROM plants ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    return {"count": len(rows), "plants": [dict(r) for r in rows]}


# --------------------------------------------------------------------------
# 换地单
# --------------------------------------------------------------------------


@app.post(
    "/api/exchanges",
    status_code=201,
    response_model=ExchangeResult,
    tags=["换地"],
    summary="提交换地单（办成列换主格位，退回说明原因）",
)
def create_exchange(body: ExchangeCreate):
    cells_a = [(c.x, c.y) for c in body.cells_from_a]
    cells_b = [(c.x, c.y) for c in body.cells_from_b]

    with db.transaction() as conn:
        garden = conn.execute("SELECT 1 FROM garden WHERE id = 1").fetchone()
        if garden is None:
            raise HTTPException(404, "园地尚未建立")
        # 关键：写锁内读取最新已提交地界与植株登记，再做全图走通检查。
        state = load_state(conn)
        result = apply_exchange(conn, state, cells_a, cells_b, body.note)

    return ExchangeResult(**result)


def _order_row(row: sqlite3.Row) -> dict:
    return {
        "order_id": row["id"],
        "status": row["status"],
        "cells_from_a": json.loads(row["cells_from_a"]),
        "cells_from_b": json.loads(row["cells_from_b"]),
        "transferred": json.loads(row["transferred"]),
        "reasons": json.loads(row["reasons"]),
        "note": row["note"],
        "state_version": row["state_version"],
        "created_at": row["created_at"],
    }


@app.get("/api/exchanges", tags=["换地"], summary="换地单列表")
def list_exchanges(
    limit: int = Query(20, ge=1, le=200),
    status: Optional[Literal["accepted", "rejected"]] = None,
):
    conn = db.connect()
    try:
        if status:
            rows = conn.execute(
                "SELECT * FROM orders WHERE status = ? ORDER BY id DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM orders ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
    finally:
        conn.close()
    return {"count": len(rows), "orders": [_order_row(r) for r in rows]}


@app.get("/api/exchanges/{order_id}", tags=["换地"], summary="单张换地单详情")
def get_exchange(order_id: int):
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(404, "换地单不存在")
    return _order_row(row)


@app.post(
    "/api/exchanges/preview",
    tags=["换地"],
    summary="只核对不落库（用于演示当前状态下的判定）",
)
def preview_exchange(body: ExchangeCreate):
    cells_a = [(c.x, c.y) for c in body.cells_from_a]
    cells_b = [(c.x, c.y) for c in body.cells_from_b]
    conn = db.connect()
    try:
        state = load_state(conn)
    finally:
        conn.close()
    reasons = evaluate_order(state, cells_a, cells_b)
    return {
        "would_accept": not reasons,
        "reasons": reasons,
        "state_version": state.version,
    }


# --------------------------------------------------------------------------
# 批量补录移栽回执
# --------------------------------------------------------------------------


def _transplant_inputs(body: TransplantCreate) -> list[TransplantItemInput]:
    return [
        TransplantItemInput(
            plant_id=item.plant_id,
            from_cell=(item.from_cell.x, item.from_cell.y),
            to_cell=(item.to_cell.x, item.to_cell.y),
        )
        for item in body.items
    ]


@app.post(
    "/api/transplants",
    status_code=201,
    response_model=TransplantResult,
    tags=["补录"],
    summary="批量补录移栽回执（按组链/环整组办理，互不相连的照常入账）",
)
def create_transplants(body: TransplantCreate):
    items = _transplant_inputs(body)
    with db.transaction() as conn:
        garden = conn.execute("SELECT 1 FROM garden WHERE id = 1").fetchone()
        if garden is None:
            raise HTTPException(404, "园地尚未建立")
        # 写锁内读取最新地界与植株登记：判定严格按落库瞬间的状态进行。
        state = load_state(conn)
        outcome = apply_batch(conn, state, body.group, items, body.note)
        # apply_batch 抛出的任何异常都会让 transaction() 回滚，本批改动不落库。
    return TransplantResult(
        batch_id=outcome.batch_id,
        group=outcome.group,
        status=outcome.status,
        applied_count=len(outcome.applied),
        held_count=len(outcome.held),
        applied=outcome.applied,
        held=outcome.held,
        reasons=outcome.reasons,
        state_version_before=outcome.state_version_before,
        state_version_after=outcome.state_version_after,
    )


@app.post(
    "/api/transplants/preview",
    tags=["补录"],
    summary="只核对不落库（规则同正式补录）",
)
def preview_transplants(body: TransplantCreate):
    items = _transplant_inputs(body)
    conn = db.connect()
    try:
        state = load_state(conn)
    finally:
        conn.close()
    comps, own, batch_reasons = evaluate_batch(state, body.group, items)
    held = [
        {
            "index": i + 1,
            "plant_id": item.plant_id,
            "from_cell": {"x": item.from_cell[0], "y": item.from_cell[1]},
            "to_cell": {"x": item.to_cell[0], "y": item.to_cell[1]},
            "reasons": _dedupe(own[i] + batch_reasons),
        }
        for i, item in enumerate(items)
        if own[i] or batch_reasons
    ]
    return {
        "would_accept": not held,
        "components": [
            {"members": [i + 1 for i in comp]} for comp in comps
        ],
        "held": held,
        "reasons": _dedupe(
            batch_reasons
            + [r for i in sorted(own) if own[i] for r in own[i]]
        ),
        "state_version": state.version,
    }


def _transplant_batch_row(row: sqlite3.Row) -> dict:
    return {
        "batch_id": row["id"],
        "group": row["group_id"],
        "status": row["status"],
        "applied_count": row["applied_count"],
        "held_count": row["held_count"],
        "applied": json.loads(row["applied"]),
        "held": json.loads(row["held"]),
        "note": row["note"],
        "state_version_before": row["state_version_before"],
        "state_version_after": row["state_version_after"],
        "created_at": row["created_at"],
    }


@app.get("/api/transplants", tags=["补录"], summary="补录批次列表")
def list_transplants(
    limit: int = Query(20, ge=1, le=200),
    group: Optional[Literal["A", "B"]] = None,
    status: Optional[Literal["accepted", "partial", "rejected"]] = None,
):
    clauses: list[str] = []
    params: list = []
    if group:
        clauses.append("group_id = ?")
        params.append(group)
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    conn = db.connect()
    try:
        rows = conn.execute(
            f"SELECT * FROM transplant_batches {where}ORDER BY id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
    finally:
        conn.close()
    return {"count": len(rows), "batches": [_transplant_batch_row(r) for r in rows]}


@app.get("/api/transplants/{batch_id}", tags=["补录"], summary="补录批次详情（逐株）")
def get_transplant_batch(batch_id: int):
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM transplant_batches WHERE id = ?", (batch_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "补录批次不存在")
        items = conn.execute(
            "SELECT * FROM transplant_items WHERE batch_id = ? ORDER BY id",
            (batch_id,),
        ).fetchall()
    finally:
        conn.close()
    body = _transplant_batch_row(row)
    body["items"] = [
        {
            "plant_id": item["plant_id"],
            "from_cell": {"x": item["from_x"], "y": item["from_y"]},
            "to_cell": {"x": item["to_x"], "y": item["to_y"]},
            "status": item["status"],
            "component": item["component"],
            "species": item["species"],
            "plant_created_at": item["plant_created_at"],
            "reasons": json.loads(item["reasons"]),
        }
        for item in items
    ]
    return body


# --------------------------------------------------------------------------
# 演示
# --------------------------------------------------------------------------


@app.post("/api/demo/reset", tags=["演示"], summary="重置为演示园地（清空订单与植株）")
def reset_demo():
    with db.transaction() as conn:
        seed_demo(conn)
        state = load_state(conn)
    return {
        "message": "演示园地已重置",
        "width": state.width,
        "height": state.height,
        "gates": {g: {"x": p[0], "y": p[1]} for g, p in state.gates.items()},
        "plants": [
            {"x": x, "y": y, "species": s}
            for (x, y), s in sorted(state.plants.items())
        ],
    }

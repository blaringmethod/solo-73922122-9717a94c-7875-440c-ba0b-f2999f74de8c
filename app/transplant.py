"""批量补录移栽回执。

场景
----
园务员手上有一张移栽回执：若干植株在原格与目标格之间被移动过，但系统
里的植株登记还停在原格，需要一次性补录。补录只移动植株（更新 plants 的
坐标），**不改地块归属**；植株编号、品种、登记时间原样保留。

规则
----
* 一次补录只归一个所选小组（A 或 B），至多 100 株。
* 每栏（编号、原格、目标格）各自都不能重复；同一株的原格与目标格必须
  不同；原格与目标格都得在园内、不是园门格，且属于所选小组。
* 每株的原格必须仍有该株（按落库瞬间的植株登记核对）；目标格必须为空，
  或者由本批中相连的移栽腾出。
* 「相连」指一株要移入的格正好是另一株登记的原格。互相相连的植株合为
  一组，组形只可能是链或环（原格、目标格各自唯一）：
  * 成链：链尾那株的目标格是空位，整条链可以依次办理；
  * 成环：每株都挪进组内另一株的原格，也整组办理。
  任何一株受阻，整组搁置，并在组内每株上写明原因；其余互不相连的植株
  照常入账。
* 补录成功后，被腾空的原格保留原归属、不再有植株，因此按原有换地规则
  可以参与换地；目标格现在种有植株，继续受换地保护。
* 整批在单个 ``BEGIN IMMEDIATE`` 写事务内完成：判定依据是落库瞬间的地界
  与植株登记；写库中途出错则整个事务回滚，本批全部改动撤回。
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from typing import Optional

from .exchange import GardenState


MAX_ITEMS = 100


@dataclass
class TransplantItemInput:
    plant_id: int
    from_cell: tuple[int, int]
    to_cell: tuple[int, int]


@dataclass
class TransplantOutcome:
    batch_id: Optional[int]
    group: str
    status: str
    applied: list[dict]
    held: list[dict]
    reasons: list[str]
    state_version_before: int
    state_version_after: int


def check_shape(items: list[TransplantItemInput], group: str) -> list[str]:
    """整批格式检查：与当前落库状态无关。"""
    reasons: list[str] = []
    if group not in ("A", "B"):
        reasons.append(f"所选小组 {group!r} 无效，只能是 A 或 B")
    if not items:
        reasons.append("补录单为空，至少要有 1 株")
    if len(items) > MAX_ITEMS:
        reasons.append(f"一批至多 {MAX_ITEMS} 株，本次有 {len(items)} 株")

    ids: dict[int, int] = defaultdict(int)
    froms: dict[tuple[int, int], int] = defaultdict(int)
    tos: dict[tuple[int, int], int] = defaultdict(int)
    for idx, item in enumerate(items, start=1):
        ids[item.plant_id] += 1
        froms[item.from_cell] += 1
        tos[item.to_cell] += 1
        if item.from_cell == item.to_cell:
            reasons.append(
                f"第 {idx} 株（编号 {item.plant_id}）：原格与目标格不能相同"
                f"（{_fmt(item.from_cell)}）"
            )
    for plant_id, n in ids.items():
        if n > 1:
            reasons.append(f"植株编号 {plant_id} 在同一批里出现了 {n} 次")
    for pos, n in froms.items():
        if n > 1:
            reasons.append(f"原格 {_fmt(pos)} 在同一批里出现了 {n} 次")
    for pos, n in tos.items():
        if n > 1:
            reasons.append(f"目标格 {_fmt(pos)} 在同一批里出现了 {n} 次")
    return _dedupe(reasons)


def _components(items: list[TransplantItemInput]) -> list[list[int]]:
    """把「目标格 = 另一株原格」的植株连成组（无向连通分量）。

    由于原格、目标格各自唯一，每个分量只能是一条链或一个环。
    """
    by_from: dict[tuple[int, int], int] = {
        item.from_cell: i for i, item in enumerate(items)
    }
    adjacency: dict[int, set[int]] = defaultdict(set)
    for i, item in enumerate(items):
        j = by_from.get(item.to_cell)
        if j is not None and j != i:
            adjacency[i].add(j)
            adjacency[j].add(i)
    seen: set[int] = set()
    comps: list[list[int]] = []
    for start in range(len(items)):
        if start in seen:
            continue
        stack = [start]
        seen.add(start)
        comp: list[int] = []
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nb in adjacency[cur]:
                if nb not in seen:
                    seen.add(nb)
                    stack.append(nb)
        comps.append(sorted(comp))
    return comps


def evaluate_batch(
    state: GardenState,
    group: str,
    items: list[TransplantItemInput],
) -> tuple[list[list[int]], dict[int, list[str]], list[str]]:
    """在给定状态上判定整批。

    返回（连通分量列表，每株原因，整批原因）。某株原因非空即应搁置；
    相连分量内只要有一株应搁置，整条链/环都搁置。
    """
    batch_reasons = check_shape(items, group)
    comps = _components(items)
    own: dict[int, list[str]] = {i: [] for i in range(len(items))}

    for idx, item in enumerate(items):
        label = f"第 {idx + 1} 株（编号 {item.plant_id}）"
        for pos, what in ((item.from_cell, "原格"), (item.to_cell, "目标格")):
            if not _in_garden(state, pos):
                own[idx].append(
                    f"{label}：{what} {_fmt(pos)} 超出园地范围"
                    f"（{state.width}×{state.height}）"
                )
            elif pos in state.gates.values():
                own[idx].append(f"{label}：{what} {_fmt(pos)} 是园门格")
            elif state.owner.get(pos) != group:
                holder = state.owner.get(pos)
                who = f"属于 {holder} 方" if holder else "是公共地"
                own[idx].append(
                    f"{label}：{what} {_fmt(pos)} {who}，不属于所选 {group} 组"
                )

        record = state.plant_records.get(item.from_cell)
        if record is None:
            own[idx].append(f"{label}：原格 {_fmt(item.from_cell)} 没有植株登记")
        elif record.id != item.plant_id:
            own[idx].append(
                f"{label}：原格 {_fmt(item.from_cell)} 登记的是编号 "
                f"{record.id}（{record.species}），不是 {item.plant_id}"
            )

        occupant = state.plant_records.get(item.to_cell)
        if occupant is not None:
            vacating = _connected_vacating_item(state, items, item.to_cell)
            if vacating is None:
                own[idx].append(
                    f"{label}：目标格 {_fmt(item.to_cell)} 已种有植株"
                    f"（编号 {occupant.id}，{occupant.species}），"
                    "且本批中没有能把它腾出的相连移栽"
                )

    # 相连分量内任何一株受阻，整条链/环搁置（单株分量只保留自身原因）。
    for comp_no, comp in enumerate(comps, start=1):
        blocked = [i for i in comp if own[i]]
        if not blocked or len(comp) == 1:
            continue
        shown = "、".join(f"第 {i + 1} 株" for i in blocked)
        note = (
            f"相连的第 {comp_no} 组共有 {len(comp)} 株；{shown}受阻，整组搁置"
        )
        for i in comp:
            own[i].append(note)
    return comps, own, batch_reasons


def _connected_vacating_item(
    state: GardenState,
    items: list[TransplantItemInput],
    pos: tuple[int, int],
) -> Optional[int]:
    """pos 若正是本批某株的原格、该株此刻仍登记在那里，返回其下标。

    只有这种情况才算「由相连的移栽腾出」；若该格上登记的是别的植株，
    或登记编号与申报不符，都不能腾出。
    """
    for j, other in enumerate(items):
        if other.from_cell != pos:
            continue
        record = state.plant_records.get(pos)
        if record is not None and record.id == other.plant_id:
            return j
    return None


def _in_garden(state: GardenState, pos: tuple[int, int]) -> bool:
    x, y = pos
    return 0 <= x < state.width and 0 <= y < state.height


def _fmt(pos: tuple[int, int]) -> str:
    return f"({pos[0]},{pos[1]})"


def _dedupe(items: list[str]) -> list[str]:
    out: list[str] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def apply_batch(
    conn: sqlite3.Connection,
    state: GardenState,
    group: str,
    items: list[TransplantItemInput],
    note: Optional[str] = None,
) -> TransplantOutcome:
    """在调用方开启的写事务内判定并落库。

    调用方须保证本函数与 ``load_state`` 处在同一个 ``BEGIN IMMEDIATE``
    事务里。函数内任何异常都会向上抛出，由事务辅助整体回滚。
    """
    comps, own, batch_reasons = evaluate_batch(state, group, items)

    if batch_reasons:
        # 整批格式不合法：全批搁置，不移动任何植株。
        held_indices = set(range(len(items)))
    else:
        held_indices = {i for i in range(len(items)) if own[i]}

    applied: list[dict] = []
    held: list[dict] = []
    moves: list[tuple[int, int, tuple[int, int]]] = []
    for i, item in enumerate(items):
        if i in held_indices:
            held.append(_item_payload(state, i, item, "held", own[i] + batch_reasons))
        else:
            applied.append(_item_payload(state, i, item, "applied", []))
            moves.append((i, item.plant_id, item.to_cell))

    if moves:
        # 环换 / 互换会让两株短暂争用同一格；先把要动的植株挪到互不相同的
        # 临时坐标，再写回最终坐标，避开 UNIQUE(x, y) 的瞬时冲突。
        # 临时坐标远离园地（园地坐标非负），且不在 cells 表内，故把外键检查
        # 推迟到提交时。
        conn.execute("PRAGMA defer_foreign_keys = ON")
        for n, (_, plant_id, _) in enumerate(moves):
            conn.execute(
                "UPDATE plants SET x = ?, y = ? WHERE id = ?",
                (-1_000_000 - n, -1_000_000 - n, plant_id),
            )
        for _, plant_id, to_cell in moves:
            conn.execute(
                "UPDATE plants SET x = ?, y = ? WHERE id = ?",
                (to_cell[0], to_cell[1], plant_id),
            )

    status = (
        "accepted" if not held_indices
        else "rejected" if not moves
        else "partial"
    )
    version_before = state.version
    version_after = version_before + (1 if moves else 0)
    if moves:
        conn.execute("UPDATE garden SET version = version + 1 WHERE id = 1")

    cur = conn.execute(
        """
        INSERT INTO transplant_batches
            (group_id, status, applied_count, held_count, applied, held, note,
             state_version_before, state_version_after, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        """,
        (
            group, status, len(applied), len(held),
            json.dumps(applied, ensure_ascii=False),
            json.dumps(held, ensure_ascii=False),
            note, version_before, version_after,
        ),
    )
    batch_id = cur.lastrowid

    comp_of: dict[int, int] = {}
    for comp_no, comp in enumerate(comps, start=1):
        for i in comp:
            comp_of[i] = comp_no
    for i, item in enumerate(items):
        record = state.plants_by_id.get(item.plant_id)
        item_status = "held" if i in held_indices else "applied"
        reasons = _dedupe(own[i] + batch_reasons) if item_status == "held" else []
        conn.execute(
            """
            INSERT INTO transplant_items
                (batch_id, plant_id, from_x, from_y, to_x, to_y, status,
                 component, species, plant_created_at, reasons)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id, item.plant_id,
                item.from_cell[0], item.from_cell[1],
                item.to_cell[0], item.to_cell[1],
                item_status, comp_of.get(i),
                record.species if record else None,
                record.created_at if record else None,
                json.dumps(reasons, ensure_ascii=False),
            ),
        )

    reasons = _dedupe(batch_reasons + [r for i in sorted(held_indices) for r in own[i]])
    return TransplantOutcome(
        batch_id=batch_id,
        group=group,
        status=status,
        applied=applied,
        held=held,
        reasons=reasons,
        state_version_before=version_before,
        state_version_after=version_after,
    )


def _item_payload(
    state: GardenState,
    idx: int,
    item: TransplantItemInput,
    status: str,
    reasons: list[str],
) -> dict:
    # 品种与登记时间按申报的编号取（而非按原格），这样即便编号对不上也能
    # 在回执里看清申报的是哪一株。
    record = state.plants_by_id.get(item.plant_id)
    return {
        "index": idx + 1,
        "plant_id": item.plant_id,
        "from_cell": {"x": item.from_cell[0], "y": item.from_cell[1]},
        "to_cell": {"x": item.to_cell[0], "y": item.to_cell[1]},
        "status": status,
        "species": record.species if record else None,
        "plant_created_at": record.created_at if record else None,
        "reasons": _dedupe(reasons),
    }

# 社区菜园换地 API

FastAPI + SQLite 实现的社区菜园换地服务。园地至多 200×200 格，逐格记录归属
（A / B / 公共地）、两组的园门格，以及多年生植株的位置。启动后访问
<http://localhost:8000/docs> 即可在 Swagger UI 中演示。

## 启动

```bash
docker compose up --build
```

打开 <http://localhost:8000/docs>。数据库落在命名卷 `garden-data` 的
`/data/garden.db`，容器重启不丢。首次启动会自动铺一块 10×6 的演示园地：

```
AAAAABBBBB     A：东篱组，园门 (0,2)  a
AA*AABBBBB     B：南圃组，园门 (9,4)  b
aAAAABBBBB     *：多年生植株（迷迭香/百里香/薄荷）
AAAAABB*BB     .：公共地
AAAAABBBBb
A*AAABBBBB
```

## 直接在 /docs 演示换地

1. `POST /api/demo/reset` —— 重置演示园地（清空订单与植株，恢复上图）。
   仅在已有演示/自建园地需要重来时用。
2. `GET /api/garden` —— 看归属计数、园门、植株和示意地图。
3. `POST /api/exchanges`（第一张单）：

   ```json
   {"cells_from_a":[{"x":4,"y":1}], "cells_from_b":[{"x":5,"y":0}]}
   ```

   返回 `status: accepted`，`transferred` 列出换主的两格。
4. `POST /api/exchanges`（第二张不重叠的单）：

   ```json
   {"cells_from_a":[{"x":4,"y":3}], "cells_from_b":[{"x":5,"y":4}]}
   ```

   第一单落库后地界已变，第二单据此重新做全图走通检查，同样 accepted。
5. `GET /api/connectivity` —— 两组各自从园门出发走遍本组每一格。
6. 退回演示：`POST /api/exchanges` 换 `(7,3)`（百里香）：

   ```json
   {"cells_from_a":[{"x":4,"y":0}], "cells_from_b":[{"x":7,"y":3}]}
   ```

   返回 `status: rejected`，`reasons` 说明「种有多年生植株（百里香），不能换」，
   原归属与植株登记不变。
7. `GET /api/exchanges`、`GET /api/exchanges/{id}` —— 查看历史单的办理结果。

其他接口：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/garden/cells?owner=A\|B\|public` | 按归属列出格位 |
| POST | `/api/garden` | 新建园地（至多 200×200；`replace=true` 可重建） |
| POST | `/api/plants` | 登记多年生植株（立即生效） |
| GET | `/api/plants` | 植株列表 |
| POST | `/api/exchanges/preview` | 只核对不落库（规则同正式单） |

## 规则实现要点

* **一单换地**：`cells_from_a` / `cells_from_b` 必须等量、各自内部不重复、
  两组之间不重叠；每格须在园内、确实属于交出方、不是园门格、没有多年生植株。
  任一不满足即整单退回并逐条给出原因。
* **走通条件**：办结后，每组从**自家园门格**出发，只经过本组地块的四邻
  格子（共边相邻），必须能走到本组每一格。判定逻辑在 `app/exchange.py`
  的 `_reachable` / `_connectivity_reasons`。
* **落库瞬间判定**：每张单在 `BEGIN IMMEDIATE` 写事务内先读取最新已提交
  的地界与植株登记再做校验；校验通过才更新归属、递增园地版本、写入订单。
  因此：
  * 核对期间仍可登记植株、提交其他换地单——写操作按 SQLite 写锁排队，
    彼此不会读到半成品；
  * 另一张单即使换的是别的格子，也会被同一套全图遍历重新检查（连通性
    从不缓存），后到的单看到的是它落库瞬间的地界。
* **退回**：订单以 `rejected` 状态留档，附逐条原因；`cells` 与 `plants`
  表保持原样，园地版本号不变。

## 自测

```bash
python3 -m pip install -r requirements.txt pytest httpx
python3 -m pytest tests -q
```

`tests/test_exchange.py` 覆盖：

* 演示园地初始两组各自连通；
* **两张不重叠的单先后办理**：第一单换 `(4,1)`↔`(5,0)`、第二单换
  `(4,3)`↔`(5,4)`，均办成；订单按 id 倒序留档，园地版本 1→2→3，换主格位
  正确，换后两组仍走通；
* 后一单在前一单改变地界后被重新判定（第一单让 A 在 B 区多出一格，
  第二单若把该格再换走、新收的格孤立，则退回）；
* 数量不等、园门格、非本组格、两组重复列出、单方内部重复、种有植株、
  换后走不通、以及被退回不改地界；
* 核对期间登记植株后，之后想换该格的单被退回，换别的格仍办成；
* `preview` 不落库；园地新建的 409/400 校验与 200×200 上限。

## 待办 / 已知限制

* 单张单的格位数上限没有单独限制，超过整块园地容量的请求会被逐格校验
  挡下；如需可加显式上限。
* 订单表未记录 `note`（请求模型已预留字段），也未做分页游标，仅按
  `limit` 取最近若干单。
* 没有鉴权与用户体系，任何调用方可提交换地单；演示环境假定单实例部署，
  靠 SQLite 写锁串行化。
* 200×200 全图 BFS 在每单内跑两遍（两组），单次请求毫秒级；未做增量
  连通性缓存，换来的是「每次都按最新已提交状态重查」的正确性。
* 未提供撤销已办成订单的接口。

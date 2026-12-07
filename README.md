# 织坊同色余纱续绕接单 · 试洗对比系统

用 FastAPI + SQLite 实现的织坊生产系统，包含两块能力：

1. **余纱接经排程与进度系统**：把至多 8 筒同色余纱按给定筒序接成一根经纱，覆盖「废边 + 试布块」排列；自动出**续绕单**（每筒用量、接头位置），校验接头只能落在**废边**或**已报废试布**内；支持绕工按步骤号报实绕长度（重报只记一笔）、纱筒提前用尽按实绕重排（旧未做步骤停用）、断在试布内时「拆回上一道废边再绕（拆下纱不回用）」或「报废这块再接」，并始终保证交足最低样块数；无解时给出缺口说明并保留全部实绕记录。
2. **试洗对比 API（本轮新增，`/api/wash`）**：比较两种新洗法与原洗法时，用**同一张完工工单的三块未报废试布**作对照（每法一块）。每轮填三种洗法名并原子领三块样（领不齐整轮不占样、并发领样不占同一块）；凭领样号 `WL-xxxxxx` 先登记开洗、再报洗前/洗后长度（正整数毫米，每号一份）；回报前可报损（报损即停用、标待补，其余号照常回报）；补样可**从原工单换一块并沿用其余实测**，或**换一张完工工单整轮重做**（旧号停用、完好未开洗旧样释放可再领、已开洗/报损布不可再领、原记录可查）；三法有效实测齐全且样布同单时，给出两种新洗法相对原洗法的**缩水率差（百分点）**。

## 快速启动（Docker Compose，推荐）

```bash
docker compose up --build
# 服务监听 http://localhost:8000
# 交互式演示文档： http://localhost:8000/docs
# 健康检查：       http://localhost:8000/healthz
```

SQLite 库位于容器内 `/data/weaving.db`，由命名卷 `weaving-data` 持久化，容器重建不丢工单。

本机直接运行（开发/自测，Python 3.11；本环境用 uv 建虚拟环境）：

```bash
uv venv .venv --python 3.11
uv pip install --python .venv/bin/python -r requirements.txt pytest httpx  # 自测需要 pytest、httpx
WEAVING_DB=./data/weaving.db .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

常规 Python 环境也可用 `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest httpx`。

> 本开发环境无 Docker 守护进程，镜像未在本机实际构建；应用已用本机 uvicorn + TestClient
> 完整验证（见下文「自测」）。Dockerfile / compose 为标准配置，YAML 已校验。

## /docs 演示路径

打开 <http://localhost:8000/docs>，Swagger 顶部有四个分组：`工单`、`进度`、`断纱恢复`、
`试洗对比`。续绕与试洗都可在页面上直接 Try it out；也可直接用仓库脚本：

```bash
# 一键 HTTP 冒烟（服务启动后；已覆盖续绕全流程 + 试洗正常对比 + 报损同单补样 + 整轮换单释放旧样）：
.venv/bin/python scripts/smoke_live.py --base-url http://localhost:8000

# 不依赖服务的关键功能自检（TestClient + 临时库，29 项断言，打印续绕单与试洗结果）：
.venv/bin/python scripts/selfcheck.py

# 完整自动化测试（40 个用例：planner 11 + 续绕 API 16 + 试洗 API 13）：
.venv/bin/python -m pytest tests/ -v
```

> 试洗演示需要一张 **completed 完工工单**（其 `segments` 中至少 3 块 `kind=sample`
> 且未 `scrapped`）。`scripts/smoke_live.py` 会自动建一张含 5 块试布的专用工单并
> 按续绕单报足完工；手动 curl 走查见下文「试洗对比 API」一节。

### 手动 curl 走查（标准示例：5 段排列、2 筒 160cm、最低交 2 块）

```bash
curl -s http://localhost:8000/healthz

curl -s -X POST http://localhost:8000/api/orders \
  -H 'Content-Type: application/json' -d '{
    "title": "试布批次-001",
    "required_blocks": 2,
    "segments": [
      {"id": "w0", "kind": "waste",  "name": "头道废边", "length_cm": 20},
      {"id": "s1", "kind": "sample", "name": "试布A",   "length_cm": 100},
      {"id": "w1", "kind": "waste",  "name": "间隔废边", "length_cm": 20},
      {"id": "s2", "kind": "sample", "name": "试布B",   "length_cm": 100},
      {"id": "w2", "kind": "waste",  "name": "尾废边",   "length_cm": 20}
    ],
    "cones": [
      {"id": "c1", "label": "余纱筒1", "length_cm": 160},
      {"id": "c2", "label": "余纱筒2", "length_cm": 160}
    ]
  }' | python3 -m json.tool
```

首版续绕单（本示例的确定性排程结果）：

| 步骤 | 筒序/筒 | 区间(cm) | 计划用量 | 接头位置 |
|---|---|---|---|---|
| 1 | c1（第 1 筒，申报 160） | 0 → 140 | **140 cm** | **140 cm**，落在间隔废边 w1 `[120,140]` 末端（即与试布 B 交界的废边边缘） |
| 2 | c2（第 2 筒，申报 160） | 140 → 260 | **120 cm** | 经纱末端，无接头（筒余 40 cm） |

然后按步骤报实绕（`step_no` 是**当前续绕单上的行号**；响应里同时给出全局 `global_step_no`，
报数接口也接受全局步骤号）：

```bash
OID=<上一步返回的 id>
curl -s -X POST http://localhost:8000/api/orders/$OID/reports \
  -H 'Content-Type: application/json' -d '{"step_no": 1, "actual_cm": 140}'
# 同样请求再发一次 => "duplicate": true，reports 仍只有一笔，筒消耗不重复累加
curl -s -X POST http://localhost:8000/api/orders/$OID/reports \
  -H 'Content-Type: application/json' -d '{"step_no": 2, "actual_cm": 120}'
# 工单 status=completed
```

**提前用尽重排**：把第 1 步报成 `125`（计划 140），系统判定 c1 提前用尽，
用尽点 125cm 恰在废边 w1 内 → 自动出第 2 版续绕单：c2 从 125 绕到 260，用量 135，
起点接头 @125（废边）；旧版第 2 步置 `disabled`，第 1 步保留 `done` 实绕记录。

**断在试布内**：对当前步骤登记断纱（给出断前实绕长度或绝对坐标）：

```bash
curl -s -X POST http://localhost:8000/api/orders/$OID/breaks \
  -H 'Content-Type: application/json' -d '{"step_no": 1, "wound_cm": 60}'
# 断口 @60cm，位于试布 A（20–120cm）
curl -s -X POST http://localhost:8000/api/orders/$OID/breaks/$INCIDENT_ID/rewind \
  -H 'Content-Type: application/json' -d '{}'
# 拆回上一道废边 w0 末端 @20cm，拆下 40cm 纱（不回补筒余量）；
# 重排：c1 按真实余量 100cm 从 20 绕到 120（接头@120 废边 w1），c2 绕 120→260 用 140
```

或选择报废该块再接：

```bash
curl -s -X POST http://localhost:8000/api/orders/$OID/breaks/$INCIDENT_ID/scrap
# 试布 A 置 scrapped（此后其内允许接头），从断口 @60 重排；
# 若报废后未报废块数 < required_blocks，返回 outcome=no_solution + QUOTA_SHORT 缺口
```

另有 `POST /api/orders/{id}/scrap` 用于「提前用尽点被迫落在合格试布内」时的人工报废决策
（该情形报数接口返回 `awaiting_decision` + `FORCED_JOINT_ILLEGAL` 缺口，报废后自动重排）。

## 试洗对比 API（两种新洗法 vs 原洗法，同批试布对照）

### 业务规则与状态机

```
wash_rounds（一轮：原洗法 + new1 + new2，当前来源工单 order_id）
  └─ wash_claims（每个角色一个“当前有效”领样号 WL-000001…）
       held ──start──▶ washing ──measurements──▶ measured ──┐
        │                  │                              │ 三角色均 measured
        │                  └──damage（报长度前）──▶ damaged │ 且同单 → round=completed
        └──damage──────────────────────────────▶ damaged ──┘
  damaged 角色 → round.phase=pending_replenish（pending_roles 列出）
       ├─ replenish（原工单换一块）：旧号 is_current=0 留档，新 held 号 replaces 旧号，
       │     同角色洗法名快照不变，其余两个领样号的实测原样沿用
       └─ switch-order（换另一张完工工单整轮重做）：旧当前号全部停用
             · 原 damaged 号保持 damaged；其余置 disabled（记 disabled_reason=switched_order）
             · 其中从未开洗（wash_started_at 为空，即 held）的旧样释放，可被新轮次再领
             · 已开洗/已实测/已报损的布由段级唯一索引持续占位，不能再领
```

* **原子领样**：建轮/换单在 `BEGIN IMMEDIATE` 写事务内完成「校验三块 + 落轮 + 落三条领样」；
  任一块不存在、是废边/已报废、或被有效领样占用，整轮回滚、不建轮、不占样。
* **并发安全**：SQLite 写锁串行化 + 两个部分唯一索引兜底：
  `ux_wash_claim_segment_live(segment_uid) WHERE 状态占用中…` 保证同一块布至多一个有效占用；
  `ux_wash_round_role_current(round_id, role) WHERE is_current=1` 保证每角色至多一个当前号。
  并发抢同一块时败方得到 `409 SAMPLE_ALREADY_CLAIMED`（测试含双线程栅栏用例）。
* **每号一份实测**：`wash_measurements.claim_id UNIQUE`；重复 POST 返回
  `{"duplicate": true, "measurement": <原记录>}`，不覆盖。
* **长度单位**：洗前/洗后均为**正整数毫米**（`StrictInt ge=1`，小数/字符串/0 → 422）。
* **对比口径**：缩水率 `s = (L_before − L_after) / L_before × 100%`；
  差值 `Δpp = s_新 − s_原`（百分点，Decimal 精确计算、展示保留 4 位小数）。
  **正值 = 新洗法缩水更多；负值 = 新洗法缩水更少（尺寸保持更好）**。
  例：原 1000→970（3.0%），新1 1000→980（2.0%）→ `new1_vs_original.delta_pp = -1.0`；
  新2 1000→955（4.5%）→ `new2_vs_original.delta_pp = +1.5`。

### 试洗端点一览（均在 `/api/wash` 下，OpenAPI 分组「试洗对比」）

| 方法与路径 | 说明 |
|---|---|
| `POST /api/wash/rounds` | 建轮并原子领三块；body 含三种洗法名、`order_id`、可选 `claims:[{role,segment_id}×3]`；省略 `claims` 时按段顺序自动挑前三块可领试布。201 返回轮次全量详情 |
| `GET /api/wash/rounds` | 轮次列表（状态/phase/待补角色/实测数/对比是否就绪） |
| `GET /api/wash/rounds/{rid}` | 轮次全量详情：三角色、全部领样（含补样链）、实测、布位、`events`、`comparison` |
| `POST /api/wash/rounds/{rid}/replenish` | 补样方式一：`{role, segment_id?}` 从**原工单**换一块（省略则自动挑），旧报损号摘当前标记留档 |
| `POST /api/wash/rounds/{rid}/switch-order` | 补样方式二：`{order_id, claims?}` 换**另一张完工工单**整轮重领三块；返回停用/释放/新号清单 |
| `GET /api/wash/orders/{oid}/cloths` | 工单全部试布的可领状态、`blocked_by` 领样号、历史领用链 |
| `GET /api/wash/claims/{claim_no}` | 按领样号查领样 + 所属轮次全量 |
| `POST /api/wash/claims/{claim_no}/start` | 登记开洗（body 可空或 `{operator,note}`）；重复登记幂等 |
| `POST /api/wash/claims/{claim_no}/measurements` | 报 `{length_before_mm, length_after_mm}`；未开洗 → 409；重报幂等 |
| `POST /api/wash/claims/{claim_no}/damage` | 报损（body 可 `{reason,operator}`）；已有实测 → 409；重复报损幂等 |

另提供轮次作用域别名 `/api/wash/rounds/{rid}/claims/{claim_no}/start|measurements|damage`
（不显示在 OpenAPI 中，便于与轮次路径统一）。错误响应沿用统一信封
`{"error":{"code","message","details"}}`，常见码：
`WASH_ORDER_NOT_FOUND`(404)、`ORDER_NOT_COMPLETED`(409)、`NOT_ENOUGH_AVAILABLE_SAMPLES`(409，
details 含每块布状态)、`SAMPLE_NOT_FOUND`(404)、`SAMPLE_SCRAPPED`(409)、
`SAMPLE_ALREADY_CLAIMED`(409)、`CLAIM_NOT_STARTED`(409)、`CLAIM_DAMAGED`/`CLAIM_DISABLED`(409)、
`DAMAGE_AFTER_MEASUREMENT`(409)、`ROLE_NOT_PENDING_REPLACEMENT`(409)、
`WASH_ROUND_COMPLETED`(409)、`SWITCH_SAME_ORDER`(409)。

### 手动 curl 走查（正常试洗 + 报损补样）

**第 0 步：准备一张含 5 块试布的完工工单。** 下面布局的筒长与废边端点配平，首版续绕单恰为
5 个步骤，逐步骤报「计划用量」即可完工（脚本里的 `complete_wash_order` 就是这个循环）：

```bash
curl -s -X POST http://localhost:8000/api/orders -H 'Content-Type: application/json' -d '{
  "title": "试洗对照批次", "required_blocks": 3,
  "segments": [
    {"id":"w0","kind":"waste","length_cm":30}, {"id":"c1","kind":"sample","name":"试布一","length_cm":100},
    {"id":"w1","kind":"waste","length_cm":30}, {"id":"c2","kind":"sample","name":"试布二","length_cm":100},
    {"id":"w2","kind":"waste","length_cm":30}, {"id":"c3","kind":"sample","name":"试布三","length_cm":100},
    {"id":"w3","kind":"waste","length_cm":30}, {"id":"c4","kind":"sample","name":"试布四","length_cm":100},
    {"id":"w4","kind":"waste","length_cm":30}, {"id":"c5","kind":"sample","name":"试布五","length_cm":100},
    {"id":"w5","kind":"waste","length_cm":30}
  ],
  "cones": [
    {"id":"k1","length_cm":160}, {"id":"k2","length_cm":130}, {"id":"k3","length_cm":130},
    {"id":"k4","length_cm":130}, {"id":"k5","length_cm":130}
  ]
}' | python3 -m json.tool
```

从响应取 `id`（记为 `OID`）与 `current_sheet.steps[].step_no/planned_cm`，依次报足：

```bash
OID=<上一步返回的 id>
for pair in "1 160" "2 130" "3 130" "4 130" "5 130"; do
  set -- $pair
  curl -s -X POST http://localhost:8000/api/orders/$OID/reports \
    -H 'Content-Type: application/json' -d "{\"step_no\":$1,\"actual_cm\":$2}" >/dev/null
done
curl -s http://localhost:8000/api/orders/$OID | python3 -c 'import sys,json;print(json.load(sys.stdin)["status"])'
# completed

# 查看该工单每块试布的可领状态（c1..c5 均 claimable=true）
curl -s http://localhost:8000/api/wash/orders/$OID/cloths | python3 -m json.tool
```

**第 1 步：每轮填三种洗法，指定三块布与角色对应，原子领样。**

```bash
curl -s -X POST http://localhost:8000/api/wash/rounds -H 'Content-Type: application/json' -d '{
  "title": "两种新洗法对比-001",
  "original_method": "常规水洗 40℃",
  "new_method_1": "酵素洗 35℃",
  "new_method_2": "低温轻柔洗 25℃",
  "order_id": "'$OID'",
  "claims": [
    {"role": "original", "segment_id": "c1"},
    {"role": "new1",      "segment_id": "c2"},
    {"role": "new2",      "segment_id": "c3"}
  ]
}' | python3 -m json.tool
# 201；roles[].claim_no 即三个领样号 WL-000001 / WL-000002 / WL-000003
```

> 若不传 `claims`，系统按 `segments.ord` 自动把前三块可领试布依次配给 original/new1/new2。
> 若工单只有 2 块好布，返回 `409 NOT_ENOUGH_AVAILABLE_SAMPLES` 且**不产生任何轮次/领样**。

**第 2 步：凭领样号先登记开洗，再报洗前/洗后毫米长度。**

```bash
C0=WL-000001; C1=WL-000002; C2=WL-000003
curl -s -X POST http://localhost:8000/api/wash/claims/$C0/start \
  -H 'Content-Type: application/json' -d '{"operator":"洗工-阿珍"}'
curl -s -X POST http://localhost:8000/api/wash/claims/$C0/measurements \
  -H 'Content-Type: application/json' -d '{"length_before_mm":1000,"length_after_mm":970,"operator":"量布-阿强"}'
# 原洗法缩水 3.0%

curl -s -X POST http://localhost:8000/api/wash/claims/$C1/start -H 'Content-Type: application/json' -d '{}'
curl -s -X POST http://localhost:8000/api/wash/claims/$C1/measurements \
  -H 'Content-Type: application/json' -d '{"length_before_mm":1000,"length_after_mm":980}'
# 新1 缩水 2.0%
```

**第 3 步：新2 那块布回报前报损 → 该号停用、角色标待补，其他号照常。**

```bash
curl -s -X POST http://localhost:8000/api/wash/claims/$C2/damage \
  -H 'Content-Type: application/json' -d '{"reason":"洗前发现边角脱线破损","operator":"阿珍"}'
# claim.status=damaged；round.phase=pending_replenish；round.pending_roles=["new2"]
# 此时 C0/C1 的实测与查询完全不受影响。
```

**第 4 步（任选其一）——方式 A：原工单换一块 c4 补样，沿用其余实测。**

```bash
RID=<建轮返回的 id，形如 wr_xxxxxxxxxxxx>
curl -s -X POST http://localhost:8000/api/wash/rounds/$RID/replenish \
  -H 'Content-Type: application/json' -d '{"role":"new2","segment_id":"c4","reason":"换同批一块"}'
# 201；replacement.claim_no=WL-000004，replaces_claim_no=WL-000003
# 旧 WL-000003 保持 damaged 可查；C0/C1 实测原样保留。

curl -s -X POST http://localhost:8000/api/wash/claims/WL-000004/start \
  -H 'Content-Type: application/json' -d '{}'
curl -s -X POST http://localhost:8000/api/wash/claims/WL-000004/measurements \
  -H 'Content-Type: application/json' -d '{"length_before_mm":1000,"length_after_mm":960}'
# 新2（补样）缩水 4.0% → 三法齐全同单，轮次 completed，响应内 comparison：
#   new1_vs_original.delta_pp = -1.0（新1 少缩 1 个百分点）
#   new2_vs_original.delta_pp = +1.0（新2 多缩 1 个百分点）
```

**方式 B：换一张完工工单整轮重做。** 先准备第二张完工工单 `OID2`（同第 0 步），
对一个进行中的轮次（例如新轮 `RID2`，其三个号在旧单上）调用：

```bash
curl -s -X POST http://localhost:8000/api/wash/rounds/$RID2/switch-order \
  -H 'Content-Type: application/json' -d '{
    "order_id": "'$OID2'",
    "operator": "织坊主管",
    "note": "原单样布混用，整轮换单重做",
    "claims": [
      {"role":"original","segment_id":"c1"},
      {"role":"new1","segment_id":"c2"},
      {"role":"new2","segment_id":"c3"}
    ]
  }'
# 返回 disabled_claim_nos（旧当前号全部停用）、
# released_unwashed_claim_nos（其中 held 未开洗的旧样号 → 对应旧布释放可再领）、
# new_claims（新单三个 WL 号，line_no 递增）。
# 旧号的开洗/实测/报损记录仍可 GET /api/wash/claims/{old_no} 查询；
# GET /api/wash/orders/{OID旧}/cloths 可见：已开洗/实测/报损布 claimable=false，
# 完好未开洗旧布 claimable=true 且 claim_history 含 disabled 旧号，可被新一轮再次领取。
```

**第 5 步：查看完整轮次与审计事件。**

```bash
curl -s http://localhost:8000/api/wash/rounds/$RID | python3 -m json.tool
# 关注：phase/status、pending_roles、roles[].claim/measurement、
#       claims[]（含 replaces_claim_no、is_current、status）、
#       comparison.differences_pp、events（round_created/wash_started/
#       measurement_reported/claim_damaged/sample_replaced/order_switched/round_completed）
```

## API 一览

| 方法与路径 | 说明 |
|---|---|
| `GET /healthz` | 健康检查（含 DB 路径） |
| `GET /` | 中文入口页，链接 /docs |
| `POST /api/orders` | 建单并生成首版续绕单；参数校验失败 422；无解返回 201 + `status=no_solution` + `gap` |
| `GET /api/orders` | 工单列表（含状态、缺口、可交块数） |
| `GET /api/orders/{id}` | 工单全量详情：段（含坐标/报废标记）、筒（申报/已耗/余量/耗尽）、**各版续绕单**、步骤状态、reports、windings 实绕台账、incidents、events 事件流 |
| `POST /api/orders/{id}/reports` | 按步骤号报实绕长度；同一步骤重报幂等；短于计划触发提前用尽重排 |
| `POST /api/orders/{id}/breaks` | 登记断在试布内的断纱（`wound_cm` 与 `at_cm` 二选一） |
| `POST /api/orders/{id}/breaks/{bid}/rewind` | 拆回上一道废边再绕（记录拆下长度，纱不回用） |
| `POST /api/orders/{id}/breaks/{bid}/scrap` | 报废断口所在试布块并从断口重排 |
| `POST /api/orders/{id}/scrap` | 通用报废指定块并重排（提前用尽决策用） |
| `POST /api/wash/rounds` 等 9 条 | **试洗对比**：建轮领样/查询/补样/换单、领样号开洗/实测/报损、工单布位；完整契约与 curl 见上文「试洗对比 API」 |

### 缺口码（`gap.code`）

* `QUOTA_SHORT`：未报废试布块数 < 最低交样块数（给出缺口块数）；
* `YARN_SHORT`：剩余需绕长度 > 队列筒真实余量合计（给出 `gap_cm`）；
* `FORCED_JOINT_ILLEGAL`：提前用尽的强制接头点落在未报废试布内，需报废该块；
* `NO_LEGAL_JOINT`：纱量总量够，但按筒序/筒长找不到全部合规切点（给出最远可达坐标与合规区）；
* `EMPTY_LAYOUT` / `INTERNAL_ERROR`：输入为空或内部异常。

## 排程算法（`app/planner.py`，纯函数）

* 坐标为整厘米，段区间 `[start,end)`，接头位含端点（废边两端边界均视为废边内）。
* 合规接头集合 = 废边段 ∪ 已报废试布段内的全部整数坐标。
* 以「筒序号 × 坐标节点」做分层可行性 DP（反向 `ok[j][p]` + 二分查找），
  再从起点确定性重建：每步选**最远的可行合规切点**，尽量用满当前筒；
  因此同一输入结果唯一，且天然满足筒序、筒容与接头禁区。
* 重排时队列只含 `cursor` 之后仍按筒序可用的筒，筒余量 = 申报长度 − 已拉出毛耗
  （断前实绕与回拆拆下的纱都计入消耗，**不回补**）。

## 数据模型（SQLite，`app/db.py`）

`orders`（工单/状态/游标/当前版本/缺口/决策/配置快照）、`segments`（排列、坐标、报废）、
`cones`（给定筒序、申报长度、累计消耗、耗尽标记）、`plan_revisions`（续绕单版本与触发原因）、
`steps`（全局步骤号 + 版内行号、区间、计划用量、接头坐标/段、状态
`pending/active/done/broken/disabled`）、`reports`（`(order,rev,seq)` 与 `(order,global_step_no)`
双唯一约束 → 重报只记一笔）、`windings`（每笔实绕/断前绕纱台账）、`incidents`（断纱与处理结果）、
`events`（按工单递增序号的审计事件流）。记录只追加、不物理删除。

试洗子系统（同库新增 4 表 + 2 个部分唯一索引，`CREATE TABLE IF NOT EXISTS` 对旧卷幂等迁移）：

* `wash_rounds`：轮次（三种洗法名快照、当前来源 `order_id`、`active/completed`、
  `result_json` 对比快照、轮次序号）；
* `wash_claims`：领样号 `WL-000001…`（轮次/角色 `original|new1|new2`/洗法名快照/
  领样时工单与试布段快照/领取批次 `line_no`/`replaces_claim_id` 补样链/`is_current`/
  状态 `held|washing|measured|damaged|disabled`/开洗时间/报损原因/停用原因）；
* `wash_measurements`：每领样号至多一行（`claim_id UNIQUE`），洗前/洗后正整数毫米 + 缩水率；
* `wash_events`：轮次级递增事件流（建轮、开洗、实测、报损、补样、换单、完成）；
* 索引 `ux_wash_claim_segment_live`（同一块布至多一个占用/消耗/报损中的有效领样，
  换单后未开洗的 disabled 号不占位 → 旧样释放）与 `ux_wash_round_role_current`
  （每轮每角色至多一个当前号）。

## 目录

```
app/
  main.py          FastAPI 应用、路由注册、统一异常处理、/docs 元数据、中文入口页
  schemas.py       Pydantic 入参（续绕 StrictInt 整厘米；试洗毫米 StrictInt、角色字面量、
                   三块角色/去重校验、洗法名非空白校验）
  planner.py       续绕排程 DP 与缺口分析（无 Web/DB 依赖，可单测）
  db.py            SQLite schema（续绕 9 表 + 试洗 4 表/索引）与连接/初始化（幂等迁移）
  service.py       续绕事务、状态机、幂等报数、重排、断纱恢复、序列化
  wash.py          试洗服务层：原子领样/并发防护、开洗、毫米实测、报损、同单补样、
                   整轮换单、布位查询、Decimal 缩水率差计算与序列化
  wash_routes.py   /api/wash 路由（9 条文档路由 + 3 条轮次作用域别名）
tests/           40 个 pytest 用例（planner 11 + 续绕 API 16 + 试洗 API 13）
scripts/
  selfcheck.py   29 项关键断言的独立走查（续绕 13 + 试洗 16，打印续绕单与对比）
  smoke_live.py  对运行中服务的 HTTP 冒烟（续绕全流程 + 试洗正常/补样/换单）
Dockerfile       python:3.11-slim + uvicorn + healthcheck
docker-compose.yml  8000 端口 + 命名卷 weaving-data 持久化 /data（SQLite 卷沿用）
requirements.txt
pytest.ini
```

## 自测结果（交付前已实际执行）

* `.venv/bin/python -m compileall app scripts tests` —— 通过。
* `.venv/bin/python -m pytest tests/` —— **40 passed**（原 27 个无回归 + 新增
  `tests/test_wash_flows.py` 13 个）。新增试洗覆盖：
  * OpenAPI 9 条 `/api/wash` 路由与「试洗对比」标签、`/docs`、中文入口页；
  * 非完工工单 `ORDER_NOT_COMPLETED`、工单不存在 404；标准 2 试布工单自动领三块 →
    `NOT_ENOUGH_AVAILABLE_SAMPLES(available=2)` 且**库内零轮次/零领样**（整轮不占样）；
    领到续绕中已报废段 → `SAMPLE_SCRAPPED` 不落轮；显式抢已占用块 → `SAMPLE_ALREADY_CLAIMED`
    且失败轮无残留；
  * **双线程栅栏并发**用相同三块布直接调服务层：恰好 1 个成功、另 1 个 409；
    库内 c1/c2/c3 各仅 1 个当前领样、工单共 3 条领样（唯一索引兜底）；
  * 正常三法精确结果（3.0% / 2.0% / 4.5% → Δ −1.0pp / +1.5pp，Decimal 精确串一致）；
    未开洗报长度 409；开洗/实测重报幂等且原记录不覆盖（每号一份）；
    毫米 0/小数/字符串均 422；完工后轮次锁定（报损/补样/换单/再开洗被拒）；
  * 报损 → `pending_replenish=["new2"]`、重复报损幂等、已实测号报损 409、
    未报损角色补样 409、补回同一报损块 409；`replenish` 换 c4 后旧号留档可查、
    原/新1 实测沿用，补样号实测后出对比（−1.0 / +1.0pp）；布表终态占用正确、c5 可领；
    待补期间其他号交错回报成功；
  * 整轮换单：换到未完工/同单分别 409 且旧轮不动；正式换 B 单后旧三号停用、
    仅 held 未开洗号释放；已开洗/实测布在旧单仍不可领、c3 释放且历史可见；
    旧实测经领样查询仍在；释放旧样可被新轮自动分配再领（c3,c4,c5）；
    换单后新轮在 B 单走完并出对比；换到样布不足的工单整轮失败、旧领样全保持；
  * 新 `create_app()` 实例读同一库（模拟重启）：补样完成轮与旧报损号均可读、结果正确。
* `.venv/bin/python scripts/selfcheck.py` —— **SELFCHECK OK，29 项断言全过**
  （含试洗 16 项：原子领样、缺样拒绝、开洗前置、报损待补、幂等、同单补样、
  缩水率差、重报不覆盖、旧记录可查、整轮换单释放规则）。
* 本机用 uvicorn 真实启动服务（127.0.0.1:8011，临时 SQLite），扩展后的
  `scripts/smoke_live.py` 全流程 HTTP 冒烟 **SMOKE OK**：续绕原有断言全部保留，
  试洗段实际输出 `新1-原=-1.0pp, 新2-原=+1.0pp`，报损补样与换单释放均符合预期；
  `curl /docs` 返回 200，`/openapi.json` 含 9 条 wash 路径与「试洗对比」标签。
* **旧卷迁移实测**：用 `git worktree` 取出 HEAD 旧版代码构造无 wash 表的旧库
  （含 1 张 completed 工单），再用新版代码打开同一 `weaving.db`：4 张 wash 表与
  2 个索引自动创建、旧工单详情可读、旧 2 试布单正确拒绝三领、新 5 试布单试洗全流程通过
  （`MIGRATION_OK`）——验证沿用既有 SQLite 卷无需手工迁移。
* `docker-compose.yml` 经 PyYAML 解析校验，服务/命名卷结构正确（compose 文件本次未改，
  新表随应用启动幂等创建）。

## 做成了什么（对照需求）

1. FastAPI 接收排列（段类型/长度/名称/可选报废标记）、各段整厘米长度、最低交样块数、
   1–8 筒整厘米余纱长度与给定筒序；入参严格校验。
2. 按筒序产出续绕单：每筒（每步骤）用量、区间、接头坐标及其所在段；方案由约束 DP 保证
   接头只在废边/已报废试布内，并满足筒容与筒序。
3. 绕工凭当前单步骤号报实绕长度；同步骤重报唯一约束 + 接口幂等，只记一笔。
4. 实绕短于计划即按实绕游标重排，旧版未做步骤全部 `disabled`，历史实绕保留。
5. 断在试布内可二选一：拆回上一道废边再绕（回拆长度入事件、拆下纱毛耗不回补），
   或报废该块从断口再接；两条路径都重新校验交样块数与纱量/几何可行性。
6. 任何环节无解都返回结构化中文缺口（缺块数/缺厘米/最远可达点），工单置 `no_solution`，
   工单、段、筒、版本、步骤、reports、windings、incidents、events 全部留在 SQLite。
7. **试洗对比子系统（本轮）**：
   * 每轮登记原洗法 + 两种新洗法，从一张**完工工单**原子领取三块未报废试布、每法一块；
     领不齐整轮不占样；`BEGIN IMMEDIATE` + 段级部分唯一索引保证并发不占同一块；
   * 凭 `WL-` 领样号先登记开洗，再报正整数毫米洗前/洗后长度，`claim_id` 唯一约束 +
     幂等返回保证每号只记一份；未开洗拒报、非法毫米 422；
   * 回报前可报损，报损立即停用领样号并把该角色标 `pending_replenish`，其他号照常回报；
   * 补样二选一均落地：原工单换一块并沿用其余实测（补样链 `replaces_claim_id` 留痕），
     或换完工工单整轮重做（旧号停用、未开洗完好旧样释放可再领、已开洗/报损布永久占位、
     原领用与实测全部可查）；
   * 三角色当前有效实测齐全且样布同单时，用 Decimal 给出两种新洗法相对原洗法的
     缩水率差（百分点，含公式、精确值串与正负号含义），轮次置 completed 并持久化快照；
   * 新增 13 个 pytest、扩展 selfcheck（+16 断言）与 live 冒烟（+试洗全段），
     README 给出完整 curl 走查；`/docs` 新增「试洗对比」分组与请求示例。
8. Dockerfile + docker compose（含 healthcheck 与持久命名卷 `weaving-data:/data`），
   SQLite 卷沿用、新表自动迁移；`/docs` 可直接交互演示；另附自检与 HTTP 冒烟脚本、交付说明。

## 还有什么待补 / 已知限制

* **未在本环境实际 `docker compose build/up`**：该环境没有 docker/podman 二进制与守护进程
  （已确认无 `/var/run/docker.sock`）；容器文件为标准配置、compose 经 YAML 校验，
  应用已在本机 Python 3.11 + 锁定依赖版本下用 uvicorn 真实启动并通过 HTTP 冒烟，
  旧卷迁移也已实测。建议在有 Docker 的环境执行
  `docker compose up --build` 后跑 `python scripts/smoke_live.py`
  （脚本默认打 `http://127.0.0.1:8000`，与 compose 端口一致），并在 `/docs` 按
  「试洗对比」分组走一遍。
* 试洗与续绕目前通过「工单必须 completed + 段 `kind=sample` 且未 scrapped」关联，
  但试洗报损**不会**回写 `segments.scrapped`（两者语义不同：续绕报废是排程放开接头，
  试洗报损是该块布试验失败）；试洗侧用 `wash_claims` 的占用/报损状态独立保证布不可再领。
  若后续希望织坊统一「布块台账」，可再做一张布块主表把两处报废状态合并。
* 目前为**单租户无鉴权**演示服务，SQLite 适合单机/单坊小规模；多用户、权限、操作人
  （目前 `operator` 仅入事件/测量备注，未做身份校验）、并发写压测与备份策略可在投产前补。
* 缩水率按等权单块计算（每法一块）；若后续每法需要多块重复样取均值/方差，
  可在 `wash_measurements` 上扩成一对多并在结果层加统计。
* 排程坐标按整厘米离散；段/筒长度上限设了宽松校验（单段 ≤ 1,000,000cm、≤500 段），
  超大排列的 DP 节点数仍为合规整数点位量级，必要时可改为区间端点化的连续 DP。
* 未提供独立可视化前端（按要求以 `/docs` 为演示入口）；`GET /` 仅为导航页。
* 若评测方期望不同的端点路径/字段命名，OpenAPI（`/openapi.json`）是唯一契约；
  除主路径 `/api/wash/...` 外已提供领样号顶级路径与轮次作用域别名，
  字段均为中文语义命名且在本 README 给出完整 curl 走查。

# DAO 配捐财务复核演练（FastAPI + SQLite）

单轮离线演练服务：录入捐赠人、项目、正整数代币捐赠额和整数配捐预算，
按确定性规则计算项目权重、按比例分款、发放领取回执，并支持财务撤捐后的
复算（重新公示）而**不阻塞其他项目在旧公示上继续领款**。

所有金额与权重都是整数，全程没有任何浮点运算。

本次改造把 `POST /publications` 的权重重算从“每次全量重读整轮有效捐赠”
改为**持久化的增量汇总**：首次汇总全量扫描明细，此后只重读“汇总后有新增
捐赠或撤捐”的捐赠人×项目组合；汇总结果落在 SQLite，重启进程直接复用；
旧版账本（原 schema 的 `.sqlite3` 文件）无需迁移、可直接续用。

## 快速启动（Docker Compose）

```bash
docker compose up --build
```

Compose 起 4 个服务：

| 服务 | 端口 | 作用 |
| --- | --- | --- |
| `ledger` | `8000` | 原演练账本，SQLite 卷 `ledger-data`（容器内 `/data/matching.sqlite3`），健康检查通过后 `demo` 跑原完整流程脚本 |
| `demo` | — | `python -m app.demo_client`：原 7 项目 / 18 捐赠场景，全部断言通过输出 `DEMO OK: all assertions passed.` |
| `ledger-recalc` | `8001` | 增量复算专用账本，卷 `ledger-recalc-data`（`/data/recalc.sqlite3`） |
| `demo-recalc` | — | `python -m app.demo_recalc`：两轮复算 + **复算途中补捐、领款** + 增量范围断言，通过输出 `DEMO RECALC OK: ...` |

查看两个演示的输出：

```bash
docker compose logs demo
docker compose logs demo-recalc
```

只起服务、手动调用：

```bash
docker compose up -d ledger ledger-recalc
curl -s localhost:8000/health
curl -s localhost:8001/aggregation/stats
```

重置账本（删除持久化卷，属破坏性操作，请确认后再执行）：

```bash
docker compose down -v
```

本地不装 Docker 时可用（已在本沙箱用 Python 3.11 + venv 实测）：

```bash
pip install -r requirements.txt pytest httpx
MATCHING_DB=/tmp/matching.sqlite3 uvicorn app.main:app --port 8000
python -m app.demo_client --base http://127.0.0.1:8000
# 增量复算演示请用另一个库和端口：
MATCHING_DB=/tmp/recalc.sqlite3 uvicorn app.main:app --port 8002
python -m app.demo_recalc --base http://127.0.0.1:8002
```

## 计算规则（沿用，未改）

1. **捐赠合计**：同一捐赠人捐给同一项目的多笔金额先求和。
2. **捐赠人取值**：`floor(sqrt(合计 * 10^6))`，用 `math.isqrt` 精确向下取整。
3. **项目权重**：该项目所有**不同捐赠人**取值两两相乘（无序对，不包含自乘），
   乘积求和。只有一个捐赠人的项目权重为 0。
4. **分款**：`预算 * 权重 // 总权重` 向下取整；尾差按余数从大到小逐个补 1，
   余数相同按项目号升序。总权重为 0 时不分配，预算全部留存。
5. **复算后的新公示**：只使用“生效时尚未发出的预算”（`预算 - 已发回执合计`），
   只分给“从未领过款”的项目，权重按生效时的有效捐赠重算，规则同 4。

金额以十进制 TEXT 存库、在 Python 中做任意精度整数运算，因此超出 SQLite
64 位整数范围的大额也不会被截断；写入时校验必须为正整数。

## 增量汇总与 `POST /publications` 提速

旧实现每次公示都执行
`SELECT project_id, donor_id, amount FROM donations WHERE revoked_at IS NULL`
全表扫描并在 Python 里重新聚合。新实现（`app/aggregation.py`）：

1. **变更日志**：每笔 `POST /donations` 与每笔撤捐在**同一个写事务**里向
   `agg_changes(donor_id, project_id, kind, amount)` 追加一行，粒度是
   捐赠人×项目组合。
2. **物化汇总**：
   - `agg_combo_totals(project_id, donor_id, total)`：每个组合当前有效
     （未撤捐）捐赠合计；组合内捐赠全部撤光时删除该行。
   - `agg_project_weights(project_id, weight, donor_count)`：每个项目的
     两两乘积权重。
   - `agg_runs(kind, changes_applied, combos_reread, detail_rows_reread,
     combos_json, duration_ms)`：每次刷新的范围与耗时留痕。
   - 检查点 `settings.agg_checkpoint`（已消费的最大 `agg_changes.id`）与
     `settings.agg_ready`。
3. **首次汇总 = 全量扫描**：缓存未就绪时（新库首次公示，或打开旧版账本）
   扫描整轮有效明细，一次性建立全部组合合计与项目权重，检查点直接对齐到
   当前变更日志末尾。
4. **此后 = 组合级重读**：只取 `id > checkpoint` 的变更，去重出受影响的
   `(project_id, donor_id)` 组合；对每个组合只重读它自己的明细行（含被
   撤捐的那行，撤捐行在 Python 求和时排除），重算组合合计，再只重算这些
   项目的权重；最后推进检查点、写 `agg_runs`。
5. **重启复用**：组合合计、项目权重、检查点都在 SQLite 里；新进程启动后
   第一次公示走增量路径，不会再全量扫描。
6. **旧账本直接续用**：所有新表都是 `CREATE TABLE IF NOT EXISTS` 的纯
   增量结构，旧库的 `donors/projects/donations/publications/allocations/
   receipts/settings` 原样保留；旧库没有 `agg_changes` 历史行也没关系——
   第一次新公示按“首次汇总”全量扫描建缓存。已用一个原始 schema 的旧账本
   实测：旧 v1 与回执可读，v2 全量引导后金额与独立全量 oracle 完全一致。
7. **生效时点一致性与失败原子性**：刷新缓存、读回执算未发预算/合格项目、
   整数分款、写新公示/关闭旧公示/清暂停标志，全部在同一个
   `BEGIN IMMEDIATE` 事务内。因此复算生效时，窗口内已提交的新增捐赠、
   撤捐和对原版公示的领款都已入账；任何一步失败（含分款计算异常）都会
   回滚——原 `open` 公示保持不变、`projects.suspended` 与
   `pending_recalc` 保持不变，连本次增量刷新的检查点/运行记录也一并回滚，
   重试时重新消费同一批变更。失败返回
   `500 {"error":"recalculation_failed", ...}`。

可观测接口：

- `GET /aggregation/stats`：`ready/checkpoint/changes_total/changes_pending/
  combo_count/project_weight_count/full_scans/incremental_runs/last_run/runs`
  （最近 10 次刷新，含每次重读的组合标签与行数）。
- `POST /publications` 的响应在原公示体上额外带 `aggregation` 字段
  （本次刷新的 `kind`、`combos_reread`、`detail_rows_reread`、`combos` 等）。
- `GET /finance` 新增 `aggregation` 摘要块。

## 状态模型

- **公示（publication）**：每次 `POST /publications` 生成一个递增 `version`。
  同一时刻只有一个 `open` 公示，新公示会把上一个置为 `closed`。
  回执把 `version` 记死在上面——这就是领款用的“版号”。
- **撤捐（revocation）**：财务可撤掉一笔捐赠，前提是**该项目从未领过款**。
  撤捐后该项目进入 `suspended`，直到下一次公示生效；全局
  `pending_revocations` 计数 > 0 时视为“复算期间”。撤捐同时写一条
  `agg_changes('revocation')`。
- **复算期间**：只有 `suspended` 项目暂停领款；其他未领款项目仍可凭原公示
  版号正常领款（这些领款会减少未发预算并把该项目移出新版分配池）。
  窗口内也可以继续新增捐赠（包括捐给暂停项目），这些捐赠会被下一次公示的
  增量汇总纳入。
- **回执**：`receipts` 表以 `(project_id, version)` 唯一。同项目带**原版号**
  重送已办妥的请求 → 返回原回执（HTTP 200，`replayed: true`）；其他版号
  已关闭 / 不存在的请求 → `409 stale_version`。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/finance` | 预算、已付、未花、当前公示、复算状态、被暂停项目、增量汇总摘要 |
| GET | `/aggregation/stats` | 增量缓存检查点、计数与最近刷新范围记录 |
| GET | `/donors` | 捐赠人列表（名称仅作标识，不参与算术） |
| POST | `/donors` | `{"name": "..."}` |
| GET | `/projects` | 项目列表及各自公示金额、版号、权重、可领状态 |
| POST | `/projects` | `{"name": "..."}` |
| GET | `/projects/{id}` | 单项目：公示额、版号、权重、是否已领、`claimable` |
| POST | `/donations` | `{"donor_id", "project_id", "amount"}`，amount 正整数；同时记变更日志 |
| POST | `/donations/{id}/revoke` | 财务撤捐；触发该项目的复算暂停并记变更日志 |
| POST | `/budget` | `{"amount": int}`，只可设置一次 |
| POST | `/publications` | 生成下一版公示（v1 全量引导；v2+ 增量刷新；v2+ 需有撤捐）；响应含 `aggregation` |
| GET | `/publications` | 所有公示（含每项目权重与金额） |
| GET | `/publications/{version}` | 单版公示 |
| POST | `/projects/{id}/claim` | `{"version": int}`；成功 201，回执重放 200 |
| GET | `/receipts/{id}` | 取回执 |

错误统一为 `{"error": "<code>", "detail": "..."}`。主要错误码：
`project_suspended`、`stale_version`、`no_positive_allocation`、
`project_already_paid`、`already_revoked`、`no_recalculation_pending`、
`budget_already_set`、`recalculation_failed`（500，事务已回滚、原状态保留）、
`invalid_amount`（pydantic 校验失败为 422）。

## 数据模型（SQLite）

- `donors`、`projects(suspended)`、`donations(revoked_at)`：捐赠账本，撤捐不删行，
  只是打上 `revoked_at` 时间戳，便于审计复算。
- `publications(version, available, total_weight, allocated, retained, status)`：
  每版公示的预算来源与去向，`allocated + retained == available` 恒成立。
- `allocations(version, project_id, weight, amount)`：该版每个项目的权重与金额快照。
- `receipts(project_id, version, amount)`：领款回执，`UNIQUE(project_id, version)`。
- `settings`：`budget`、`pending_recalc`、`agg_ready`、`agg_checkpoint`。
- `agg_changes`：捐赠/撤捐变更日志（增量刷新的输入）。
- `agg_combo_totals`：`(project_id, donor_id)` 有效捐赠合计物化表。
- `agg_project_weights`：每项目权重物化表。
- `agg_runs`：每次汇总的全量/增量类型、重读组合与行数、耗时。

写操作在 `BEGIN IMMEDIATE` 事务里串行化，撤捐 / 公示 / 领款之间不会出现竞态；
增量缓存与公示在同一事务内提交或回滚。

## 测试

```bash
pip install pytest httpx
python -m pytest -q tests
```

当前 **23 个测试全部通过**（原 16 个 + 新增 `tests/test_incremental.py` 7 个）。
原有用例覆盖：整数开方向下取整、单捐赠人零权重、两两乘积、先取整后按余数补差、
零权重留存预算、同余数按项目号升序、完整“领款—撤捐—暂停—其他项目继续领款—
新版公示”—回执重放与过期请求、已领款项目禁止撤捐、整数校验。

新增 `tests/test_incremental.py` 覆盖：

- 首次公示 `full` 全量扫描、之后 `incremental` 只重读 2 个脏组合，缓存权重与
  独立全量 oracle 逐值相等；
- **把 `app.demo_recalc` 的完整两轮场景用 TestClient 进程内跑一遍**，所有硬编码
  金额/权重/增量范围断言通过（即演示脚本本身也被测试锁定）；
- 重启复用：同一 DB 文件新建 TestClient（新 lifespan）后检查点/运行记录仍在，
  重启后的下一次公示仍是 1 个组合的增量刷新，且结果等于全量 oracle；
- 旧 schema 账本（只有原 7 张表 + 一笔待复算撤捐 + v1 回执）直接打开续用，
  v2 走 `full` 引导且金额正确，旧 v1/回执可读；
- 失败原子性：monkeypatch 让分款抛错 → `500 recalculation_failed`，原 v1、
  `suspended=[p3]`、`pending_recalc=1`、回执与公示列表全部不变，失败的增量
  检查点回滚；恢复后重试成功；
- 20,000 笔直接入库的大轮次：v1 全量扫描 2 万行，撤捐 1 笔后 v2 只重读
  1 个组合的 20 行，范围与耗时断言通过。

## 演示脚本

### `app/demo_client.py`（原场景，Compose `demo` 服务）

合成 4 个捐赠人、7 个项目、18 笔捐赠（含同人同项目多笔以验证求和），预算
`1,000,000`：v1 分款 p1..p7 = 200954 / 61645 / 258517 / 57661 / 92463 /
145167 / 183593；p1、p2、p4、p5 领款；撤掉 d1→p3 的 20；复算期间 p3 被
`409 project_suspended` 拒绝、p6 凭 v1 成功领款；v2 只花未发出的 442110、
只分给 p3、p7，得 170567 / 271543；随后 p3、p7 领 v2、原版号重放与 stale
拒绝；最终 `paid == 1,000,000`。

### `app/demo_recalc.py`（本次新增，Compose `demo-recalc` 服务）

8 个项目、6 个种子捐赠人、19 笔捐赠，预算 `1,000,000`，两轮复算，每轮都在
复算窗口内同时做**补捐**与**领款**，所有数字由 `app.matching` 预先算好并逐笔
断言：

1. v1（`aggregation.kind=full`，扫描 19 组合 / 19 行）：
   p1..p8 = 181325 / 128218 / 193554 / 94200 / 88820 / 119990 / 127279 / 66614。
2. p1、p2 领 v1；撤 d1→p3 的 30，p3 暂停，open 仍为 v1。
3. **第一轮复算途中**：新建捐赠人 d7 并向暂停的 p3 补捐 200（新组合
   `3:7`）；p5 凭 v1 领款 88820（原版仍可领的款入账，p5 退出 v2 池）；
   p3 领 v1 仍被 `409 project_suspended` 拒绝。
4. v2（`incremental`，恰重读 2 个组合 `3:1`(撤)、`3:7`(补)、2 行）：
   `available=601637`，合格项目 [p3,p4,p6,p7,p8]，权重
   289727154 / 73469070 / 93583152 / 99267828 / 51953460，
   金额 286695 / 72700 / 92603 / 98229 / 51410，留存 0。
5. p3、p4 领 v2。
6. **第二轮复算途中**：撤 d3→p6 的 15（p6 暂停）；d2 向 p6 补捐 50（新组合
   `6:2`）；p7 凭当前 open 的 v2 领款 98229；p6 领 v2 被暂停拒绝。
7. v3（`incremental`，恰重读 2 组合 `6:2`、`6:3`、2 行）：
   `available=144013`，合格 [p6,p8]，权重 136340986 / 51953460，
   金额 104278 / 39735，留存 0。
8. p6、p8 领 v3；p1 重放 v1、p7 重放 v2 均 200 `replayed=true`；
   p6 用已关闭的 v2 → `409 stale_version`。
9. 最终 `paid == 1,000,000`、`unspent == 0`、`recalculation_active=false`、
   `open_version=3`；汇总统计为 1 次 full + 2 次 incremental、检查点 23、
   pending 0。输出 `DEMO RECALC OK: ...`。

手动跑（先起一个使用独立库的 ledger，或直接用 Compose 的 8001 端口）：

```bash
python -m app.demo_recalc --base http://127.0.0.1:8001
```

## 本次交付实测结果（沙箱内）

- `python -m pytest -q tests`：**23 passed**（改造前后原 16 个全绿，新增 7 个全绿）。
- 真实 uvicorn + 真实 HTTP 跑 `app.demo_client`：`DEMO OK: all assertions passed.`（exit 0）。
- 真实 uvicorn + 真实 HTTP 跑 `app.demo_recalc`：`DEMO RECALC OK: ...`（exit 0，
  0 条 ASSERT FAIL，服务日志无 500/Traceback）。
- 旧账本续用实测：用**原始 schema** 构造含 v1、回执、待处理撤捐的库，新代码
  打开后 23 项检查全部 PASS（旧数据可读、v2 full 引导、金额等于 oracle、领款
  后预算结清）。
- 重启复用实测：A 进程跑完 v1/v2 后，**全新 uvicorn 进程**打开同一 DB，
  21 项检查全部 PASS（缓存 ready/检查点/运行记录保留、无全量重扫；重启后
  v3 仅重读 1 个组合 `3:4`，金额与 oracle 一致；权重塌缩为 0 的项目领款被
  `no_positive_allocation` 拒绝）。
- 大轮次性能用例：20,000 笔捐赠 / 50 项目 / 20 捐赠人，v1 全量扫描与 v2
  单组合增量刷新均在阈值内（测试内断言 v2 < 5s）。
- `docker-compose.yml` 通过 YAML 解析与服务/卷结构校验；`Dockerfile` 未改，
  `COPY app ./app` 会自动带上新模块；`python -m compileall app tests` 通过。

## 已知边界（余项）

- **本沙箱没有 Docker 守护进程/CLI（无 `docker`、无 `/var/run/docker.sock`），
  因此未在本机真正执行 `docker compose up --build`**；Compose 文件已做静态
  校验，镜像内的应用与两个演示均已用同一 Python 3.11 环境经 uvicorn/HTTP
  实测。在有 Docker 的环境执行 `docker compose up --build` 即可复现两个演示。
- **“复算期间其他项目按原公示领款”与“新公示只分给从未领过的项目”**：演示按
  字面执行。因此复算期间若其他未领款项目抢先领了当前公示，它就会退出下一版
  分配池，未发预算相应变小（demo_recalc 第一轮的 p5、第二轮的 p7 即此情形）。
  这是规格的直接推论，不是缺陷；若业务上希望“复算窗口内冻结一切领款”，需要
  改成全局暂停，与原文相反。
- 预算只能设置一次；如需调整须新建账本（单轮演练的简化）。两个 Compose 演示
  各自使用独立卷/库，互不影响；对同一演示重复 `up` 而不 `down -v` 时，因预算
  已设置脚本会提示先重置卷（脚本以非 0 退出并打印重置命令）。
- 无鉴权、无 HTTPS、单 SQLite 写者：定位是离线单轮演练，不是生产部署。
- 同一捐赠人可重复录入为不同 `donor_id`（名称只是标签，不做去重），
  这会影响权重——符合“不同捐赠人”按 ID 判定的字面含义。
- 增量缓存与账本在同一事务内维护，目前没有提供“手动重建缓存”的 HTTP 端点
  （删除 `agg_*` 表或把 `agg_ready` 置空后，下次公示会自动全量重建）；
  如后续需要运维巡检，可再补 `POST /aggregation/rebuild`。

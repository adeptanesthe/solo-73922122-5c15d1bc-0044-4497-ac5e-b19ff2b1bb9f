# DAO 配捐财务复核演练（FastAPI + SQLite）

单轮离线演练服务：录入捐赠人、项目、正整数代币捐赠额和整数配捐预算，
按确定性规则计算项目权重、按比例分款、发放领取回执，并支持财务撤捐后的
复算（重新公示）而**不阻塞其他项目在旧公示上继续领款**。

所有金额与权重都是整数，全程没有任何浮点运算。

## 快速启动

```bash
docker compose up --build
```

- `ledger`：HTTP 服务，监听 `8000`，SQLite 落在命名卷 `ledger-data`（容器内
  `/data/matching.sqlite3`）。
- `demo`：等 `ledger` 健康检查通过后执行 `python -m app.demo_client`，
  通过真实 HTTP 走完整场景，并对每一步结果做断言，全部通过时输出
  `DEMO OK: all assertions passed.`。

查看演示输出：

```bash
docker compose logs demo
```

只跑服务、手动调用：

```bash
docker compose up -d ledger
curl -s localhost:8000/health
```

重置账本（会删除持久化卷，属破坏性操作，请确认后再执行）：

```bash
docker compose down -v
```

本地不装 Docker 时可用：

```bash
pip install -r requirements.txt
MATCHING_DB=/tmp/matching.sqlite3 uvicorn app.main:app --port 8000
python -m app.demo_client
```

## 计算规则

1. **捐赠合计**：同一捐赠人捐给同一项目的多笔金额先求和。
2. **捐赠人取值**：`floor(sqrt(合计 * 10^6))`，用 `math.isqrt` 精确向下取整。
3. **项目权重**：该项目所有**不同捐赠人**取值两两相乘（无序对，不包含自乘），
   乘积求和。只有一个捐赠人的项目权重为 0。
4. **分款**：`预算 * 权重 // 总权重` 向下取整；尾差按余数从大到小逐个补 1，
   余数相同按项目号升序。总权重为 0 时不分配，预算全部留存。
5. **复算后的新公示**：只使用"生效时尚未发出的预算"（`预算 - 已发回执合计`），
   只分给"从未领过款"的项目，权重按撤捐后的有效捐赠重算，规则同 4。

金额以十进制 TEXT 存库、在 Python 中做任意精度整数运算，因此超出 SQLite
64 位整数范围的大额也不会被截断；写入时校验必须为正整数。

## 状态模型

- **公示（publication）**：每次 `POST /publications` 生成一个递增 `version`。
  同一时刻只有一个 `open` 公示，新公示会把上一个置为 `closed`。
  回执把 `version` 记死在上面——这就是领款用的"版号"。
- **撤捐（revocation）**：财务可撤掉一笔捐赠，前提是**该项目从未领过款**。
  撤捐后该项目进入 `suspended`，直到下一次公示生效；全局
  `pending_revocations` 计数 > 0 时视为"复算期间"。
- **复算期间**：只有 `suspended` 项目暂停领款；其他未领款项目仍可凭原公示
  版号正常领款。已领过款的项目本来就不再有可领额度。
- **回执**：`receipts` 表以 `(project_id, version)` 唯一。同项目带**原版号**
  重送已办妥的请求 → 返回原回执（HTTP 200，`replayed: true`）；其他版号
  已关闭 / 不存在的请求 → `409 stale_version`。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/finance` | 预算、已付、未花、当前公示、复算状态、被暂停项目 |
| GET | `/donors` | 捐赠人列表（名称仅作标识，不参与算术） |
| POST | `/donors` | `{"name": "..."}` |
| GET | `/projects` | 项目列表及各自公示金额、版号、权重、可领状态 |
| POST | `/projects` | `{"name": "..."}` |
| GET | `/projects/{id}` | 单项目：公示额、版号、权重、是否已领、`claimable` |
| POST | `/donations` | `{"donor_id", "project_id", "amount"}`，amount 正整数 |
| POST | `/donations/{id}/revoke` | 财务撤捐；触发该项目的复算暂停 |
| POST | `/budget` | `{"amount": int}`，只可设置一次 |
| POST | `/publications` | 生成下一版公示（v1 分全部预算；v2+ 需有撤捐） |
| GET | `/publications` | 所有公示（含每项目权重与金额） |
| GET | `/publications/{version}` | 单版公示 |
| POST | `/projects/{id}/claim` | `{"version": int}`；成功 201，回执重放 200 |
| GET | `/receipts/{id}` | 取回执 |

错误统一为 `{"error": "<code>", "detail": "..."}`。主要错误码：
`project_suspended`、`stale_version`、`no_positive_allocation`、
`project_already_paid`、`already_revoked`、`no_recalculation_pending`、
`budget_already_set`、`invalid_amount`（pydantic 校验失败为 422）。

## 数据模型（SQLite）

- `donors`、`projects(suspended)`、`donations(revoked_at)`：捐赠账本，撤捐不删行，
  只是打上 `revoked_at` 时间戳，便于审计复算。
- `publications(version, available, total_weight, allocated, retained, status)`：
  每版公示的预算来源与去向，`allocated + retained == available` 恒成立。
- `allocations(version, project_id, weight, amount)`：该版每个项目的权重与金额快照。
- `receipts(project_id, version, amount)`：领款回执，`UNIQUE(project_id, version)`。
- `settings`：`budget`、`pending_recalc`。

写操作在 `BEGIN IMMEDIATE` 事务里串行化，撤捐 / 公示 / 领款之间不会出现竞态。

## 测试

```bash
pip install pytest httpx
python -m pytest -q tests
```

覆盖：整数开方向下取整、单捐赠人零权重、两两乘积、先取整后按余数补差、
零权重留存预算、同余数按项目号升序、完整"领款—撤捐—暂停—其他项目继续领款—
新版公示"—回执重放与过期请求、已领款项目禁止撤捐、整数校验。

## 演示脚本（`app/demo_client.py`）

合成 4 个捐赠人、7 个项目、18 笔捐赠（含同人同项目多笔以验证求和），预算
`1,000,000`：

1. v1 分款：p1..p7 = 200954 / 61645 / 258517 / 57661 / 92463 / 145167 / 183593。
2. p1、p2、p4、p5 领款。
3. 财务撤掉 d1→p3 的那笔 20 代币捐赠，p3 暂停。
4. 复算期间：p3 领款被 `409 project_suspended` 拒绝；p6 仍按 v1 成功领款。
5. v2 只花未发出的 442110，只分给从未领款的 p3、p7，按撤捐后权重得
   170567 / 271543，留存 0。
6. p3、p7 领 v2；p1 带 v1 原版号重送 → 原回执（200, replayed）；p3 带 v1
   → 409 stale_version。
7. 最终 `paid == 1,000,000`，`unspent == 0`，复算状态结束。

## 已知边界（余项）

- **"复算期间其他项目按原公示领款"与"新公示只分给从未领过的项目"**：演示按
  字面执行。因此复算期间若其他未领款项目抢先领了 v1，它就会退出 v2 的分配
  池，v2 只覆盖剩下的项目，未发预算相应变小。这是规格的直接推论，不是缺陷；
  若业务上希望"复算窗口内冻结一切领款"，需要改成全局暂停，与原文相反。
- 预算只能设置一次；如需调整须新建账本（单轮演练的简化）。
- 无鉴权、无 HTTPS、单 SQLite 写者：定位是离线单轮演练，不是生产部署。
- 同一捐赠人可重复录入为不同 `donor_id`（名称只是标签，不做去重），
  这会影响权重——符合"不同捐赠人"按 ID 判定的字面含义。
- 本环境无 Docker，Compose 已静态审阅（健康检查、依赖顺序、卷、非 root 用户），
  但未在此沙箱实际 `docker compose up`；应用本身已用 uvicorn 实测。

# gb-6111 双副本补片验收记录

时间：2026-11-27

## 已实现的验收口径

1. 库房（`storeroom`）与馆里（`museum`）保存同版维护卷；两份副本可在不同片段损坏，只有通过封存 SHA-256 的片段会留存。
2. 片段可乱序、重复、分批或以 `copies` / `deliveries` 映射送达；按卷号、版本、归档段、片段号和摘要认准归属。
3. 别版同号片段返回 `version_mismatch`；异卷、未知片段、摘要不符、归属冲突分别给出拒绝原因。
4. 缺片时返回 `gaps` / `missing` / 中文缺口标签；`recovery_sessions.state.accepted` 持久化已验字节、摘要和来源副本。
5. 中断或重启后 `GET /recoveries/{id}`、`POST /recoveries/{id}/resume` 恢复进度；只送缺口即可，已验片段幂等且无需重送。
6. 找齐后才在 PostgreSQL 隔离临时表中按琴体 → 维修单 → 测记顺序 COPY 还原，并重新导出逐段核对 SHA-256。
7. 片段级结果含 `source_copy` 与中文「来源副本」；段级 `reconciliation_rows` 给出行数、归档摘要、回读摘要和 `片段来源`。
8. 复原成功生成普通 `runs` 批次，可在「复原证明」页复核、导出证据 JSON。

## 检查结果

### 纯领域测试

```text
$ cd gb-6111 && python3 -m pytest backend/tests -q
....                                                                     [100%]
4 passed in 0.02s
```

覆盖：双副本乱序互补、缺口、状态序列化/重启续验、别版同号拒收、既有三段摘要形态。

### PostgreSQL + FastAPI 实测

使用本地 PostgreSQL 15.20 和 `DATABASE_URL=postgresql+psycopg://...` 执行：

- `python -m scripts.seed_demo`：成功，`{"cases": 4, "users": 3}`。
- 完整双副本场景经 `scenario.run(...)`：`restored`，7/7 片段，2 张维修单，琴体 2 行、维修单 2 行、测记 3 行；三段回读摘要全部一致。
- 缺片场景：`incomplete`，6/7 已验，缺口 `readings#0`。
- 持久 API：
  - `POST /recoveries {"demo": true, "partial": true}` → `incomplete`，6 片已验；
  - 未齐时 `POST /recoveries/{id}/restore` → 409，并返回缺口；
  - `POST /recoveries/{id}/demo-deliver {"all": true}` → `complete`，第 7 片来源为馆里；
  - `POST /recoveries/{id}/restore` → 200 `restored` 并生成 `run_id`；
  - reviewer 签署该 run → 201；导出 run evidence → 200 JSON。
- worker 入口 `services.execution.service_one()` 处理 `ORG-COPIES-2411` 与 `ORG-COPIES-2411-GAP`：前者 `done/restored`，后者 `done/incomplete` 并保留缺口结果。

### 前端冒烟

使用 Playwright/Chromium 经本地静态服务器 + `/api` 代理实测：

- operator 登录无控制台错误；
- 进入「双副本补片」；
- 生成缺片/乱序演练，页面显示 6/7 与「尚缺 1 片」；
- 送达演示缺口后显示 7/7；
- 执行「找齐后一并复原三类表」；
- 页面出现库房、馆里来源、片段来源、回读 SHA-256 与「查看复原证明」；
- 浏览器 `pageerror` / console error 列表为空。

截图：`recovery-smoke.png`。

### 语法

```text
python3 -m compileall -q backend
find frontend/src -name '*.js' -exec node --check {} \;
```

均通过。

# 轮对装车台账、机车累计公里与轮缘磨耗服务

检修组拿到轮对号，可查该轮对历次装车区间、每段走行公里（只取装卸两刻机车累计公里
读数之差）以及待核项（缺读数、读数倒退）；还可按卸车时刻补录/更正轮缘厚度与镟修
记录，并按 UTC 月查相邻测量配对的轮缘磨耗速度（每万公里厚度损失）。服务用
FastAPI + SQLite（WAL）实现。

## 1. 领域约定

- **机车累计公里读数**：按 `(locomotive, read_at)` 唯一。同一机车同一 UTC 时刻
  再次提交即**更正**，不存在则**补录**；只更新 `readings` 一行，不触碰任何装车单，
  无需重扫该机车全部装车单。
- **装车单**：单号 `order_no` 唯一，记机车、轮位、轮对、装车时刻、卸车时刻
  （未卸车可省略 `unloaded_at`，按开口区间处理）。
- **整批替换**：`PUT /orders/batch` 在一个写事务内清空旧台账并写入新批次，
  随后做**全量**重叠校验；任一冲突即回滚，改单失败时原台账继续供数。
- **重叠规则**：同一轮对、或同一机车同一轮位的任意两单，半开区间
  `[loaded_at, unloaded_at)` 不得相交；**首尾相接允许**（一单卸车时刻等于另一单
  装车时刻不算重叠）。未卸车单以开口区间参与校验。
- **走行公里**：`卸车读数 - 装车读数`，只认同一机车、时刻精确匹配的读数。
  - 缺装车端读数 → 待核 `missing_loaded_reading`；
  - 缺卸车端读数 → 待核 `missing_unloaded_reading`（**缺哪端列哪端**）；
  - 两读数都在但差值为负（表值倒退）→ 待核 `km_regression`，**公里照常计入**；
  - 未卸车单没有卸车端属正常状态，不列为待核、也不计公里。
- **快照一致性**：查询在单个只读事务（WAL 快照、`PRAGMA query_only`）内完成，
  一次响应里的累计公里、待核项、台账版本号必然来自同一已提交状态；更正读数期间
  查询不被阻塞，读到的是最近一次已提交状态。
- 所有时刻必须带时区（如 `Z`、`+08:00`），服务端统一换算为规范 UTC 字符串存储，
  字典序即时间序，SQL 可直接做区间比较。

### 1.1 检修记录与轮缘磨耗配对

- **检修记录**：按 `(wheelset_id, unloaded_at)` 唯一。同一轮对同一卸车 UTC 时刻
  再次提交即**更正**，否则**补录**；字段为装车单号 `order_no`、轮缘厚度
  `flange_mm`（毫米，**可空**，镟修前测；空表示缺测）与卸车后是否镟修
  `reprofiled`。写时不与装车台账做一致性校验——改单/更正台账可能晚于检修记录，
  是否对得上统一在磨耗查询时判定。
- **测量与配对**：厚度非空的检修记录才构成一次**测量**，按卸车时刻排序后相邻
  两两配成一组 `(1,2)(3,4)…`；因此**补测落入两次测量之间会自动拆开原配对**，
  奇数末尾落单的测量以 `unpaired` 样本保留在配对顺序里，磨耗速度留空。
- **归月**：配对**以后测的卸车 UTC 时刻归月**，允许跨月配对（前测在上月、
  后测在本月则样本出现在本月）；落单测量归其自身所在月。查询基于该轮对全量
  测量配对，再按归月过滤。
- **计程口径**：只核算**两次卸车之间**的装车里程——纳入装车时刻严格晚于前测
  卸车时刻、卸车时刻不晚于后测卸车时刻的已卸车单，每段仍按
  `卸车读数 - 装车读数` 现算。
- **磨耗速度**：`(前测厚度 - 后测厚度) / 区间总里程 × 10000`，单位毫米/万km；
  厚度损失始终列出。出现下列任一阻断原因时，样本照常列出、原因逐条给出，
  `wear_per_10k_km` 留空：
  - `reprofiled_between_measurements`：前测卸车后（含前测自身那笔）到后测
    卸车前（不含后测）存在镟修记录；
  - `maintenance_order_not_in_ledger` / `maintenance_wheelset_mismatch` /
    `maintenance_unloaded_at_mismatch`：样本范围内（含两端）检修记录引用的
    单号在现台账缺失、轮对不一致，或测量时刻已不在该单半开区间
    `[loaded_at, unloaded_at)` 内（卸车即测、测量时刻等于单号卸车时刻合法）；
  - `missing_loaded_reading` / `missing_unloaded_reading`：计程段缺读数；
  - `km_regression`：计程段表值倒退；
  - `zero_total_km`：计程段都可算但总里程为零（含区间内无装车单）。
- 磨耗查询同样在单个只读快照事务内完成，补测、改单、更正读数交错时，一次
  响应里的配对、计程单号与速度必然来自同一份已提交数据。

## 2. API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT | `/readings` | 补录/更正一笔读数，请求体见 `examples/reading-upsert.json` |
| GET | `/locomotives/{locomotive}/readings` | 某机车全部读数（按时刻排序） |
| PUT | `/orders/batch` | 装车单整批替换；重叠返回 409 并附 `violations`，原台账不动 |
| GET | `/wheelsets/{wheelset_id}/history` | 轮对历次装车、走行公里合计与待核项（同一快照） |
| PUT | `/maintenance-records` | 按 (轮对, 卸车 UTC 时刻) 补录/更正检修记录，见 `examples/maintenance-upsert.json` |
| GET | `/wheelsets/{wheelset_id}/maintenance-records` | 某轮对全部检修记录（按卸车时刻排序） |
| GET | `/wheelsets/{wheelset_id}/wear?month=YYYY-MM` | 指定 UTC 月的相邻测量配对磨耗样本（同一快照） |
| GET | `/health` | 健康检查、台账版本号与表行数 |

交互文档：服务启动后访问 `http://localhost:8000/docs`。

### 试跑请求（curl）

```bash
# 补读数（同一 (机车, 时刻) 再发一次即为更正）
curl -sS -X PUT localhost:8000/readings \
  -H 'Content-Type: application/json' \
  -d @examples/reading-upsert.json

# 装车单整批替换
curl -sS -X PUT localhost:8000/orders/batch \
  -H 'Content-Type: application/json' \
  -d @examples/orders-batch.json

# 故意制造区间重叠（返回 409，violations 说明冲突的单号与区间）
curl -sS -X PUT localhost:8000/orders/batch \
  -H 'Content-Type: application/json' \
  -d @examples/orders-overlap.json

# 查轮对台账（累计公里 + 待核项来自同一快照）
curl -sS localhost:8000/wheelsets/WS-777/history

# 补录检修记录（轮缘厚度毫米、可空；reprofiled 为卸车后是否镟修）
curl -sS -X PUT localhost:8000/maintenance-records \
  -H 'Content-Type: application/json' \
  -d @examples/maintenance-upsert.json

# 厚度缺测也允许（只记镟修，不构成测量、不参与配对）
curl -sS -X PUT localhost:8000/maintenance-records \
  -H 'Content-Type: application/json' \
  -d '{"wheelset_id":"WS-777","unloaded_at":"2026-01-09T08:00:00Z",
       "order_no":"MO-3002","flange_mm":null,"reprofiled":true}'

# 查某轮对检修记录
curl -sS localhost:8000/wheelsets/WS-777/maintenance-records

# 查 2026 年 2 月（UTC）的磨耗配对样本（跨月配对以后测归月）
curl -sS 'localhost:8000/wheelsets/WS-777/wear?month=2026-02'
```

完整端到端演示脚本：`BASE=http://localhost:8000 bash scripts/demo.sh`
（覆盖补读数、首尾相接、更正、缺端待核、倒退待核、重叠回滚、原台账继续供数，
以及检修记录补录/更正、跨月配对、补测拆对、失配保留、镟修阻断与月份校验）。

## 3. Docker Compose 启动

```bash
docker compose up --build -d
docker compose ps
docker compose logs -f wheelset-api      # Ctrl-C 退出日志
BASE=http://localhost:8000 bash scripts/demo.sh
docker compose down                      # 保留数据卷 wheelset-data
docker compose down -v                   # 连数据卷一并清除
```

- 镜像：`python:3.11-slim` + `uvicorn`（单 worker，容器内 8000 端口）。
- 数据库：容器内 `/data/wheelset.db`，由命名卷 `wheelset-data` 持久化，
  可用环境变量 `WHEELSET_DB_PATH` 覆盖路径。

## 4. 本地开发与自测（无需 Docker）

```bash
python3 -m pytest -q                      # 42 个用例
uvicorn app.main:app --reload --port 8000
```

## 5. 关键实现说明

- `app/db.py`：WAL、`busy_timeout`、每请求独立连接；`read_tx` 用
  `PRAGMA query_only=ON` 保证快照事务不会升级为写事务；`write_tx` 用
  `BEGIN IMMEDIATE`，异常即回滚。
- `app/service.py`：
  - `upsert_reading` 为单行 upsert，复杂度 O(1)；
  - `_overlap_violations` 用一条自连接 SQL 做全量区间重叠检查
    （严格不等号，首尾相接放行；`unloaded_at` 为空用远期哨兵值）；
  - `wheelset_history` 在同一快照内逐单现算公里与待核，未缓存任何派生物，
    读数更正即时反映、无需回填；
  - `upsert_maintenance` 按 `(轮对, 卸车时刻)` 单行 upsert，不触碰装车台账；
  - `wheelset_wear` 在同一快照内：取该轮对全量测量按序相邻配对 → 镟修窗口
    `[前测卸车, 后测卸车)` 查镟修 → 样本范围 `[前测卸车, 后测卸车]` 逐笔核对
    检修记录与现台账 → 计程窗口（装车严格晚于前测卸车、卸车不晚于后测卸车）
    逐段现算里程；任一阻断原因都只让速度留空，样本、两次测量与计程单号照列。
- `app/main.py`：进程内写锁串行化写事务，避免同进程多线程写竞争；
  读请求不加锁，WAL 下与写并发。
- 台账版本号 `ledger_version` 仅在装车单成功替换后递增，随每次查询返回，
  便于调用方核对所见状态。

## 6. 边界与未完成项

- 只保留最新已提交状态，`GET .../history?at_version=` 历史版本查询返回 501，
  未做版本快照表。
- 读数按时刻精确匹配，不做时刻容差或区间插值。
- 未提供装车单/读数/检修记录的单条删除接口（需求只要求整批替换与按键 upsert）。
- 检修记录写时不校验装车台账，全部一致性问题在查询时判定；不物化配对结果，
  补测/改单/更正读数后下一次查询自动反映新配对。
- 磨耗样本只归一个 UTC 月（后测归月），不做季度/年度聚合；轮缘厚度增大
  （厚度损失为负）不单独列原因，速度照常给出，由调用方结合现场判断。
- Compose 默认单 worker；水平扩容为多容器时需改用共享存储或把写操作收敛到单实例。

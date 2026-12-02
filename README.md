# 社区电台周播节目单服务（FastAPI + SQLite）

管理社区电台栏目周播节目单的 HTTP 服务。栏目保存 **IANA 时区、首周周一、播出周数**；
每期按周次（1 起）编号，常规时段保存为**当地星期 + 时分**，并显式处理夏令时：

- 春令时跳变中**不存在的当地时刻 → 该期停播**（`skipped`）；
- 秋令时回拨中**重复的当地时刻 → 取较早一刻**（`fold=0`）；
- 编辑可从指定周起修改常规时段；也可按期号把单期改到指定 **UTC 时刻**或停播，
  **单期安排优先，期号不变**；
- 同一 UTC 时刻撞期时**整笔事务退回，旧表照用**；相差一微秒的两期可以并存；
- 按 UTC 半开区间 `[start, end)` 查询实际播出时刻，**微秒精度**，先走索引按整秒
  前缀定位，再按解析后的 UTC 时刻精确筛选和排序，**不从首周逐周展开**。

## 目录结构

```
radio/
  scheduling.py   # 纯逻辑：周次日期、DST gap/fold 解析、单期落位
  db.py           # SQLite schema、WAL、事务内物化重建与撞期检测
  schemas.py      # Pydantic 请求/响应模型
  seed.py         # /docs 演示数据（含美/欧 2026 两次 DST 切换）
  main.py         # FastAPI 路由
tests/            # pytest + TestClient，含小数秒查询、撞期回退、WAL 快照用例
Dockerfile, docker-compose.yml
```

## 数据模型与关键设计

| 表 | 作用 |
| --- | --- |
| `shows` | 栏目：名称、IANA 时区、首周周一（任意日期自动归一到当周周一）、周数 |
| `slot_rules` | 常规时段规则，`valid_from_week` 起生效；同栏目可多条，按周次取最新一条 |
| `episode_overrides` | 单期安排：`reschedule`（固定 UTC 时刻）/ `cancel`（停播）/ `clear`（清除） |
| `episodes` | **物化表**：每次编辑在同一事务内按该栏目重建，存最终状态与实际 UTC 时刻 |

`episodes` 上的部分唯一索引保证同一时刻不可能有两期同时播出：

```sql
CREATE UNIQUE INDEX ux_episodes_air_utc
    ON episodes(air_utc) WHERE air_utc IS NOT NULL;
```

- **查询不展开、微秒精度**：`GET /schedule` 分两阶段。物化表里的 `air_utc` 是 ISO
  文本（整秒以 `Z` 结尾，小数秒在 `Z` 前带 `.ffffff`），同一秒内文本字典序与真实时间
  顺序不一致（`'...:00Z'` 与 `'...:00.500000Z'` 直接比较会漏行/错序）。因此 SQL 只按
  **整秒文本前缀**做一次带索引的区间扫描（`EXPLAIN QUERY PLAN` 可见
  `SEARCH episodes USING INDEX ... (air_utc>? AND air_utc<?)`），取回候选超集；随后把
  文本解析回 UTC `datetime`，在 Python 侧施加精确的半开谓词 `start <= air_utc < end`
  并按实际时刻、栏目、期号排序。微秒精度完整保留，含起点、不含终点。
  停播/跳过的期号 `air_utc IS NULL`，天然不进结果。
- **校验期间仍可查旧表**：SQLite 开 **WAL**，写事务（`BEGIN IMMEDIATE`）不阻塞读连接；
  撞期时事务回滚，物化表与规则表都恢复原样，旧节目单继续可用。
  应用层另有显式撞期预检查，返回带冲突明细的 `409`；唯一索引是并发下的硬兜底。
- **单期优先、期号不变**：重建时先查 `episode_overrides`，命中即按 override 落位，
  常规时段再怎么改，被改期的那一期仍固定在约定 UTC 时刻，编号始终保留。

## 接口

| 方法/路径 | 说明 |
| --- | --- |
| `POST /shows` | 建栏目，带首条常规时段 |
| `GET /shows`、`GET /shows/{id}` | 栏目信息 |
| `PUT /shows/{id}/slot` | 从 `valid_from_week` 起改常规时段（撞期 409，整笔回退） |
| `GET /shows/{id}/slot-rules` | 查看常规时段规则 |
| `PUT /shows/{id}/episodes/{n}` | 单期改到 UTC 时刻 / 停播 / 清除安排 |
| `GET /shows/{id}/episodes` | 该栏目全部期号与落位（含 skipped/cancelled） |
| `GET /schedule?start=…Z&end=…Z` | UTC 半开区间节目单（微秒精度，含起点不含终点），索引定位 + 解析后精确筛选排序 |
| `GET /health`、`GET /docs` | 健康检查、Swagger 演示页 |

时间参数必须带时区（如 `2026-03-15T23:00:00Z`），无时区返回 422。

## Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs （根路径 / 会自动跳转）
```

容器首次启动且数据库为空时会写入演示数据（`RADIO_SEED=1`），数据保存在命名卷
`radio-data` 中；之后重启不会重复播种。

## 本地开发（无 Docker 时）

```bash
python3 -m venv --without-pip .venv        # 本环境用 get-pip.py 引导了 pip
.venv/bin/pip install -r requirements.txt pytest httpx
RADIO_DB_PATH=/tmp/radio.db RADIO_SEED=1 \
  .venv/bin/uvicorn radio.main:app --reload --port 8000

# 测试
RADIO_DB_PATH=/tmp/test.db .venv/bin/python -m pytest tests/ -v
```

## 演示数据（2026 年，首周周一 2026-01-05，共 52 周）

- **Midnight Wave**（America/New_York，周日 02:30）
  - 第 9 期（2026-03-08）落在春令时缺口 → `skipped`；
  - 第 43 期（2026-11-01）回拨日重复时刻 → 取较早一刻（EST，UTC-5）`07:30Z`；
  - 第 45 期起常规时段改为周六 21:00；第 5 期单期改到 `2026-02-10T23:00:00.500000Z`；
    第 30 期停播。
- **World Music Hour**（Europe/Berlin，周日 02:30）
  - 第 12 期（2026-03-29）缺口 → `skipped`；第 42 期（2026-10-25）取较早一刻（CEST，UTC+2）`00:30Z`；
  - 第 1 期单期改到 `2026-02-10T23:00:00Z`，与 Midnight Wave 第 5 期落在**同一秒**
    （整秒 vs 0.5 秒），`/docs` 里可直接验证小数秒查询、排序和撞期回退。

### `/docs` 演示步骤

1. `GET /schedule`：`start=2026-02-10T23:00:00Z`、`end=2026-02-10T23:00:01Z`
   → 同一秒两期都返回，整秒在前、小数秒在后；
2. 终点改成 `2026-02-10T23:00:00.500000Z` → 只剩整秒那期（终点不含）；
3. `PUT /shows/1/episodes/6`，`air_utc=2026-02-10T23:00:00.500000Z`
   → 返回 **409 collision**，整笔退回，第 6 期仍在常规时段；
   把时刻改成 `.500001Z`（相差一微秒）→ 200，两期并存。

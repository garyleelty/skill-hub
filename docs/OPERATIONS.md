# SkillHub 运维手册 (Operations Runbook)

> 面向值班 / SRE / 运维人员。所有命令都假设在项目根目录执行，且已经激活虚拟环境
> （`source .venv/bin/activate`）或使用容器内的 `python`。
> 容器环境中的等价写法：`docker compose exec skillhub-api python ...`。

---

## 目录

1. [日常巡检](#1-日常巡检)
2. [Prometheus 指标](#2-prometheus-指标)
3. [告警规则建议](#3-告警规则建议)
4. [死信队列 (Dead-Letter Queue)](#4-死信队列-dead-letter-queue)
5. [Embedding 熔断器](#5-embedding-熔断器)
6. [缓存失效与手动清理](#6-缓存失效与手动清理)
7. [数据库迁移 (Alembic)](#7-数据库迁移-alembic)
8. [备份与恢复](#8-备份与恢复)
9. [扩容](#9-扩容)
10. [排障手册](#10-排障手册)

---

## 1. 日常巡检

```bash
# 存活与就绪
curl -s http://127.0.0.1:8000/health
curl -s http://127.0.0.1:8000/ready | python -m json.tool
# 期望：{"status": "ready", "checks": {"postgres": true, "redis": true, "qdrant": true}}

# 容器状态
docker compose ps
docker compose logs --tail=200 skillhub-api
```

| 检查项 | 方法 | 期望 |
| --- | --- | --- |
| API 存活 | `GET /health` | `{"status":"healthy"}` |
| 依赖就绪 | `GET /ready` | `status == "ready"` |
| 死信积压 | `GET /api/v1/skills/{id}/audits` 或 SQL 查询 | 没有 `dead_letter` |
| 向量同步滞后 | SQL 查询 `pending` / `partial` 数量 | 接近 0（最多滞后一个补偿周期 30s） |
| 熔断器状态 | `skillhub_circuit_breaker_state{service="embedding"}` | `0`（关闭） |
| 缓存命中率 | `skillhub_cache_hit_rate` | 稳定在 1（命中）/ 0（未命中）之间抖动 |

查看待同步的向量任务：

```sql
-- 待同步 / 部分同步的审计记录
SELECT id, skill_id, operation_type, vector_sync_status, retry_count, created_at
FROM skill_update_audits
WHERE vector_sync_status IN ('pending', 'partial')
ORDER BY created_at;

-- 死信
SELECT id, skill_id, operation_type, retry_count, created_at
FROM skill_update_audits
WHERE vector_sync_status = 'dead_letter'
ORDER BY created_at;
```

---

## 2. Prometheus 指标

指标由 `prometheus_client` 暴露在 `GET /metrics`（不参与限流）。

| 指标 | 类型 | 标签 | 说明 |
| --- | --- | --- | --- |
| `skillhub_retrieve_qps` | Counter | — | 检索请求累计数 |
| `skillhub_retrieve_latency_seconds` | Histogram | — | 检索端到端耗时，桶：0.05 / 0.1 / 0.25 / 0.5 / 1 / 2.5 / 5 |
| `skillhub_embedding_latency_seconds` | Histogram | — | Embedding 调用耗时，桶：0.05 / 0.1 / 0.25 / 0.5 / 1 / 2.5 |
| `skillhub_update_total` | Counter | `status` | 写操作计数：`success` / `skipped` |
| `skillhub_cache_hit_rate` | Gauge | `level` | 缓存命中标记（当前只有 `l1_l2`） |
| `skillhub_circuit_breaker_state` | Gauge | `service` | 熔断器状态：`0` 关闭 / `0.5` 半开 / `1` 打开 |
| `skillhub_dead_letter_total` | Counter | `skill_id` | 每个技能进入死信的次数 |
| `skillhub_dead_letter_alert_threshold` | Gauge | — | 死信告警阈值（已声明，业务暂未写入该值） |

**抓取配置示例**（`prometheus.yml`）：

```yaml
scrape_configs:
  - job_name: skillhub
    metrics_path: /metrics
    static_configs:
      - targets: ["skillhub-api:8000"]
    scrape_interval: 15s
```

Nginx 已放行 `/metrics`（见 `deploy/nginx.conf`），但生产环境建议**只允许内网访问**，
不要把 `/metrics` 暴露到公网。

常用查询：

```promql
# P99 检索延迟
histogram_quantile(0.99, sum(rate(skillhub_retrieve_latency_seconds_bucket[5m])) by (le))

# 检索 QPS
sum(rate(skillhub_retrieve_qps[1m]))

# 熔断器是否打开
skillhub_circuit_breaker_state{service="embedding"} == 1

# 近 1 小时死信增量
sum(increase(skillhub_dead_letter_total[1h]))
```

---

## 3. 告警规则建议

```yaml
groups:
  - name: skillhub
    rules:
      - alert: SkillHubDeadLetter
        expr: increase(skillhub_dead_letter_total[15m]) > 0
        for: 5m
        labels: { severity: critical }
        annotations:
          summary: "SkillHub 出现死信队列条目，技能 {{ $labels.skill_id }} 的向量未同步"

      - alert: SkillHubCircuitBreakerOpen
        expr: skillhub_circuit_breaker_state{service="embedding"} == 1
        for: 2m
        labels: { severity: warning }
        annotations:
          summary: "SkillHub Embedding 熔断器已打开，检索降级为关键词兜底"

      - alert: SkillHubHighRetrieveLatency
        expr: histogram_quantile(0.95, sum(rate(skillhub_retrieve_latency_seconds_bucket[5m])) by (le)) > 2
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "SkillHub 检索 P95 延迟过高"

      - alert: SkillHubDown
        expr: up{job="skillhub"} == 0
        for: 1m
        labels: { severity: critical }
        annotations:
          summary: "SkillHub 实例不可用"
```

> 死信告警目前只输出 ERROR 日志（`send_dead_letter_alert` 中的外部告警集成仍是 TODO），
> 因此 Prometheus 侧的 `skillhub_dead_letter_total` 是最可靠的信号来源。

---

## 4. 死信队列 (Dead-Letter Queue)

### 4.1 什么是死信

写操作提交后，向量同步是异步的。审计行 `skill_update_audits.vector_sync_status`
记录同步状态：

```
pending  ──同步成功──▶ synced
   │
   └──同步失败──▶ partial ──同步成功──▶ synced
                    │
                    └──重试达到上限──▶ dead_letter ⚠️
```

达到 `SKILLHUB_COMPENSATION_MAX_RETRIES`（默认 3）次后，审计行被标记为 `dead_letter`，
并触发 `send_dead_letter_alert()`：递增 `skillhub_dead_letter_total{skill_id}` 并打印 ERROR 日志。

**影响**：该技能的向量停留在旧版本，检索会命中过期内容（其它技能不受影响）。

### 4.2 排查步骤

```bash
# 1. 找到死信记录
docker compose exec postgres psql -U skillhub -d skillhub -c \
  "SELECT id, skill_id, operation_type, to_version, retry_count, created_at
     FROM skill_update_audits WHERE vector_sync_status = 'dead_letter';"

# 2. 在应用日志里找具体错误
docker compose logs skillhub-api | grep -A 5 "moved to dead letter"
```

日志形如：

```
ERROR ... Failed to sync audit <audit-id>: <异常文本>
ERROR ... Audit <audit-id> moved to dead letter queue
```

常见根因：

| 日志关键字 | 根因 | 处理 |
| --- | --- | --- |
| `AuthenticationError` / `401` | `SKILLHUB_OPENAI_API_KEY` 无效或过期 | 修正 Key 后重放 |
| `RateLimitError` / `429` | OpenAI 限流 | 降低并发 / 等待后重放 |
| `Connection refused` / `Timeout` | Qdrant 不可达 | 恢复 Qdrant 后重放 |
| `dimension mismatch` | Qdrant collection 维度与配置不一致 | 见 [4.4](#44-向量维度不一致) |
| `circuit breaker is OPEN` | 熔断器打开，Embedding 被拒绝 | 见 [第 5 节](#5-embedding-熔断器) |

### 4.3 重放（人工修复后）

死信不是独立队列表，而是审计行的一个状态。修复根因后把它重置为 `pending`，
下一轮补偿循环（默认 30s 后）会自动重新同步：

```sql
UPDATE skill_update_audits
SET vector_sync_status = 'pending', retry_count = 0
WHERE id = '<audit-id>';
```

批量重放所有死信：

```sql
UPDATE skill_update_audits
SET vector_sync_status = 'pending', retry_count = 0
WHERE vector_sync_status = 'dead_letter';
```

重放是**幂等**的：Qdrant 使用确定性 point id（`uuid5(NAMESPACE_URL, "skillhub:{skill_id}")`），
重复 upsert 只会覆盖同一条记录。

> 紧急情况下也可以直接重建向量：删除该技能后重新 `PUT` 一次，
> 会产生一条新的 `create` 审计行并重新同步。

### 4.4 向量维度不一致

启动时若 Qdrant 中已存在同名 collection 但维度与 `SKILLHUB_QDRANT_VECTOR_DIMENSION` 不一致，
日志会打印 ERROR，但**不会自动重建**（避免丢数据）：

```
ERROR ... Qdrant collection 'skills' already exists with vector size N, but the
configured dimension is M. Upserts with the configured embedding model will fail
until the collection is recreated.
```

处理步骤：

```bash
# 1. 确认当前维度
curl http://qdrant:6333/collections/skills | python -m json.tool | grep size

# 2a. 如果 collection 是空的 → 直接删除，让服务重建
curl -X DELETE http://qdrant:6333/collections/skills

# 2b. 如果 collection 里有数据 → 先备份，再删除重建，然后全量重新注册技能
```

删除 collection 后，把所有技能重新 `PUT` 一遍即可重建向量。

### 4.5 清理历史死信

死信行会一直保留。确认问题已解决后可以归档：

```sql
DELETE FROM skill_update_audits
WHERE vector_sync_status = 'dead_letter' AND created_at < now() - interval '30 days';
```

---

## 5. Embedding 熔断器

熔断器定义在 `src/skillhub/embedding.py`，保护 OpenAI Embedding 调用。

### 5.1 状态机

```
        连续失败 < threshold                连续失败 ≥ threshold
   ┌────────────┐ ───────────────────▶ ┌────────┐
   │   closed   │                      │  open  │  拒绝所有请求
   │ （正常）    │ ◀─────────────────── └────────┘
   └────────────┘      一次成功            │ timeout
         ▲                                   ▼
         │                            ┌────────────┐
         └────────────────────────────│ half_open  │ 放行一个探针请求
                                      └────────────┘
```

| 参数 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| 失败阈值 | `SKILLHUB_CIRCUIT_BREAKER_THRESHOLD` | `5` | 连续失败达到该次数后打开熔断器 |
| 打开超时 | `SKILLHUB_CIRCUIT_BREAKER_TIMEOUT` | `30` | 打开后多少秒进入半开状态（秒） |

### 5.2 重要特性

- **进程内状态**：`circuit_breaker` 是模块级单例，状态保存在内存里。
  多个副本各自独立计数；**重启进程会重置状态**。
  （`get_state` / `set_state` 提供了 Redis 持久化的接口，但目前**没有接入**调用链。）
- **失败开放的是检索，不是写入**：熔断打开后 Embedding 立即抛错，检索降级为
  PostgreSQL 关键词兜底（`similarity_score = 0.0`），接口依然返回 200。
- **重试**：`get_embedding` 上有 tenacity 装饰器，最多重试 3 次，指数退避 1~10s。
  也就是说单次调用最坏可能阻塞约 20s（受 `SKILLHUB_EMBEDDING_TIMEOUT_SECONDS` 约束）。

### 5.3 观测

```promql
skillhub_circuit_breaker_state{service="embedding"}
# 0 = closed, 0.5 = half_open, 1 = open
```

```bash
# 查看熔断相关日志
docker compose logs skillhub-api | grep -i "circuit breaker"
```

### 5.4 处置

| 现象 | 处置 |
| --- | --- |
| 熔断打开，根因是 OpenAI 限流 | 调低并发或提高配额；`SKILLHUB_CIRCUIT_BREAKER_TIMEOUT` 调大以减少探测频率 |
| 熔断打开，根因是 Key 失效 | 修正 `SKILLHUB_OPENAI_API_KEY` 并重启副本（重启会重置熔断器状态） |
| 想临时关闭熔断 | 把 `SKILLHUB_CIRCUIT_BREAKER_THRESHOLD` 调大（如 999）并滚动重启 |
| 熔断频繁开关（抖动） | 调大 `SKILLHUB_CIRCUIT_BREAKER_TIMEOUT`（如 60~120），给依赖更多恢复时间 |

---

## 6. 缓存失效与手动清理

### 6.1 自动失效路径

| 触发 | 动作 | 范围 |
| --- | --- | --- |
| 写接口成功（注册/更新/回滚/下线） | `invalidate_skill_cache(skill_id)` | 仅该技能相关的 key |
| 补偿循环同步成功 | `invalidate_skill_cache(skill_id)` | 同上 |
| PostgreSQL `pg_notify`（跨副本） | `on_skill_changed_async()` | 按 `skill_id` 精确失效；拿不到 `skill_id` 时清理所有已登记的检索缓存 |

> 早期实现会 `flushdb()` + `clear()`，现已在 `cache.py` 中修正为**精确删除**。
> **永远不要**在生产环境手动 `FLUSHALL` / `FLUSHDB`：Redis 里还住着限流计数器和分布式锁。

### 6.2 缓存 key 一览

| Key 模式 | 内容 | TTL |
| --- | --- | --- |
| `retrieve:*` | 检索结果 | `SKILLHUB_CACHE_TTL_SECONDS`（默认 60s） |
| `embedding:*` | 查询向量 | 固定 3600s |
| `skill_manifest:*` | 单技能 manifest | 默认 60s |
| `rate_limit:*` | 限流计数（ZSET） | 60s |
| `lock:*` | 分布式锁 | `SKILLHUB_DISTRIBUTED_LOCK_TIMEOUT`（默认 10s） |

### 6.3 手动清理

```bash
# 查看当前缓存条目
docker compose exec redis redis-cli --scan --pattern 'retrieve:*' | head -20
docker compose exec redis redis-cli --scan --pattern 'skill_manifest:*'

# 清理所有检索结果缓存（安全，不会影响限流与锁）
docker compose exec redis redis-cli --scan --pattern 'retrieve:*' \
  | xargs -r docker compose exec -T redis redis-cli DEL

# 清理所有 manifest 缓存
docker compose exec redis redis-cli --scan --pattern 'skill_manifest:*' \
  | xargs -r docker compose exec -T redis redis-cli DEL

# 清理 Embedding 缓存（Embedding 恢复后可加速重新填充）
docker compose exec redis redis-cli --scan --pattern 'embedding:*' \
  | xargs -r docker compose exec -T redis redis-cli DEL
```

> L1（进程内 LRU）无法从外部清理，只能随进程重启消失；因为它是纯加速层，
> 重启即可，无需其它操作。

### 6.4 常见缓存问题

| 现象 | 原因 | 处置 |
| --- | --- | --- |
| 检索结果不更新 | L2 缓存未失效（Redis 不可达时失效失败） | 检查 Redis 连通性；手动删除 `retrieve:*` |
| 写接口返回 409 | 分布式锁未释放或被其它请求持有 | 锁有 10s TTL，稍后重试；频繁出现时检查 `lock:*` 数量 |
| 限流计数异常增长 | 客户端 IP 识别错误（未透传 `X-Forwarded-For`） | 检查 Nginx 是否透传该头 |
| Redis 内存告警 | Embedding 缓存占用大（1536 维 × 每个查询） | 缩短 TTL 或对 `embedding:*` 做定期清理 |

---

## 7. 数据库迁移 (Alembic)

迁移脚本在 `src/skillhub/alembic/`，配置在 `alembic.ini`
（`script_location = src/skillhub/alembic`，**必须从项目根目录执行**）。
数据库连接串取自 `SKILLHUB_DATABASE_URL`（不是 `alembic.ini` 里的 `sqlalchemy.url`）。

### 7.1 常用命令

```bash
# 当前版本
alembic current

# 历史版本
alembic history --verbose

# 应用到最新
alembic upgrade head

# 回退一版
alembic downgrade -1

# 看将要执行的 SQL（不连库）
alembic upgrade head --sql

# 新建迁移
alembic revision -m "add xxx table"
# 或
make revision m="add xxx table"
```

Makefile 封装：

```bash
make migrate                 # 等价于 alembic upgrade head
make revision m="add xxx"
```

### 7.2 现有迁移

| 版本 | 内容 |
| --- | --- |
| `001_initial` | `skills` / `skill_versions` / `skill_update_audits` 三张表 + 索引 + `pg_notify` 触发器 `trg_skills_changes` |
| `002_skill_feedback` | `skill_feedback` 表 + 三个索引 |

### 7.3 发布流程

1. 在**发布窗口之外**生成迁移脚本并提交到代码库；
2. 备份数据库（见 [第 8 节](#8-备份与恢复)）；
3. 先执行一次性 `migrate` 服务，再滚动重启 API：

   ```bash
   docker compose run --rm migrate      # 或 docker compose up migrate
   docker compose up -d --scale skillhub-api=3
   ```

4. 检查 `alembic current` 与 `SELECT version_num FROM alembic_version;`；
5. 观察 `/ready` 与错误率。

> `docker-compose.yml` 中 `skillhub-api` 的 entrypoint 被显式覆盖为不执行迁移，
> 以避免多个副本同时争抢 DDL 锁。**独立运行的镜像**（`docker run`）默认会执行迁移。

### 7.4 注意事项

- 迁移是阻塞式的（DDL 锁），大表加列 / 改类型要注意锁表时间；
- 新增列务必带默认值或可空，否则会长时间持锁；
- 回滚脚本（`downgrade`）要一并写好；
- `pg_notify` 触发器由 `001_initial` 创建，**不要**在迁移里删掉它——跨副本缓存失效依赖它。

---

## 8. 备份与恢复

### 8.1 PostgreSQL（必须备份）

```bash
# 逻辑备份（自定义格式，支持并行恢复）
docker compose exec -T postgres pg_dump -U skillhub -d skillhub -Fc > skillhub-$(date +%F).dump

# 纯 SQL 备份（可读，便于审阅）
docker compose exec -T postgres pg_dump -U skillhub -d skillhub > skillhub-$(date +%F).sql

# 恢复
docker compose exec -T postgres pg_restore -U skillhub -d skillhub --clean --if-exists < skillhub-2026-05-27.dump

# 恢复后校验
docker compose exec -T postgres psql -U skillhub -d skillhub -c "SELECT count(*) FROM skills;"
```

**建议**：

- 每日一次全量备份 + WAL 归档（`archive_mode = on`）实现 PITR；
- 备份文件异地保存并定期演练恢复；
- 备份不包含向量（向量在 Qdrant），恢复后需要重建向量（见 [8.3](#83-qdrant向量库)）。

### 8.2 Redis（可选）

Redis 里只有缓存、限流计数和锁，**丢失不影响正确性**（会短暂增加数据库与 Embedding 负载）。
需要保留限流行为时再备份：

```bash
docker compose exec -T redis redis-cli --rdb skillhub-redis-$(date +%F).rdb
```

### 8.3 Qdrant（向量库）

两种方式：

```bash
# 方式一：创建快照（写到 Qdrant 的 ./snapshots 目录）
curl -X POST http://qdrant:6333/collections/skills/snapshots

# 方式二：复制数据卷
docker run --rm -v skillhub_qdrant_data:/data -v "$PWD":/backup alpine \
  tar czf /backup/qdrant-$(date +%F).tar.gz -C /data .
```

恢复：

```bash
# 方式一：从快照恢复
curl -X POST http://qdrant:6333/collections/skills/snapshots/recover \
  -H 'Content-Type: application/json' -d '{"location": "file:///qdrant/snapshots/<snapshot-name>.snapshot"}'

# 方式二：还原数据卷后重启 qdrant
```

> Qdrant 快照 API 需要 `snapshots_path` 配置；compose 默认把数据卷挂到 `/qdrant/storage`，
> 快照会落在 `/qdrant/storage/snapshots`。

**向量丢失的兜底**：删除 collection 后重新注册所有技能即可重建向量
（`PUT /api/v1/skills/{id}` 会产生新的审计行并触发同步）。

### 8.4 恢复演练清单

- [ ] 恢复 PostgreSQL 到独立实例，`alembic current` 显示 `002_skill_feedback`
- [ ] `SELECT count(*) FROM skills / skill_versions / skill_update_audits / skill_feedback` 与备份一致
- [ ] 恢复 Qdrant（或重建向量），`POST /api/v1/skills/retrieve` 能返回结果
- [ ] 启动 API，`/ready` 返回 `ready`
- [ ] `GET /api/v1/skills/` 与恢复前一致

---

## 9. 扩容

### 9.1 API 副本

API 无状态，直接加副本：

```bash
# compose 内扩容
docker compose up -d --scale skillhub-api=6

# 查看
docker compose ps
```

Nginx 通过 Docker 内置 DNS（`resolver 127.0.0.11`）动态解析 `skillhub-api`，
扩缩容后无需重启即可感知新实例。

**连接池预算**：每个副本的 PostgreSQL 连接上限是 `pool_size=20` + `max_overflow=10` = 30。
总连接数 ≈ 副本数 × 30，务必小于 PostgreSQL 的 `max_connections`：

```
副本数 ≤ (max_connections - 预留 20) / 30
```

例：`max_connections = 200` → 最多约 6 个副本。

### 9.2 uvicorn worker 数

镜像默认 `--workers 1`。**注意**：每个 worker 都会启动一套补偿循环与 `pg_notify` 监听，
多 worker 会重复处理补偿任务（幂等，但浪费 Embedding 调用）。
如果需要更多并发，建议**加副本而不是加 worker**：

```bash
docker compose up -d --scale skillhub-api=6
```

### 9.3 补偿循环收敛

生产环境建议把补偿循环从 API 副本里剥离到单独的 worker，
避免重复处理待同步审计。可通过降低副本数或调大
`SKILLHUB_COMPENSATION_INTERVAL_SECONDS` 来缓解。

### 9.4 限流的横向扩展

应用内限流基于 Redis，是**全局共享**的；Nginx 的检索接口限流是**每个 Nginx 实例独立**的。
多台 Nginx 时请：

- 把限流统一交给 API（`SKILLHUB_RATE_LIMIT_PER_MINUTE` / `_BURST`），或
- 在 L7 负载均衡器上做集中限流。

### 9.5 数据库扩容

- 只读统计（`/api/v1/skills/stats`）在数据量大时会变慢，考虑加只读副本或结果缓存；
- `skills.tags` 是 JSONB，`tag` 过滤走 GIN 索引（如需要可自行添加）；
- 审计表只增不减，量大时按时间分区或定期归档。

---

## 10. 排障手册

### 10.1 通用排查顺序

```bash
docker compose ps                        # 容器状态与健康检查
docker compose logs --tail=100 skillhub-api
curl -s http://127.0.0.1:8000/ready | python -m json.tool
curl -s http://127.0.0.1:8000/metrics | grep skillhub
```

### 10.2 症状对照表

| 症状 | 可能原因 | 排查 | 处置 |
| --- | --- | --- | --- |
| `PUT` 返回 500 | 数据库错误 | 日志里的 `Skill register/update failed:` | 检查 `SKILLHUB_DATABASE_URL`、执行 `alembic current` |
| `PUT` 返回 409 | 分布式锁冲突 | `redis-cli --scan --pattern 'lock:*'` | 稍后重试；频繁出现时降低并发或调大 `SKILLHUB_DISTRIBUTED_LOCK_TIMEOUT` |
| `PUT` 返回 500 且提示 `KeyError: 'manifest'` | 请求体缺 `manifest` | 检查请求体 | 按 [API.md](API.md#21-注册或更新技能) 补齐字段 |
| 检索返回 200 但 `matches` 为空 | 向量未同步 / Embedding 失败 / 关键词无匹配 | 查 `pending` 审计、查熔断器指标 | 修根因后重放死信；必要时用 `PUT` 重新注册 |
| 检索结果明显不相关 | 走了关键词兜底 | 看 `skillhub_circuit_breaker_state`、日志 `falling back to keyword search` | 恢复 OpenAI / Qdrant |
| 检索返回 500 | 未兜底的异常 | 日志 `Retrieve failed:` | 检查 Qdrant / Embedding 配置 |
| 返回 429 | 触发限流 | 响应头 `X-RateLimit-*` | 降低调用频率；调大 `SKILLHUB_RATE_LIMIT_PER_MINUTE` |
| 写接口返回 401 | 配置了 `SKILLHUB_ADMIN_API_KEY` 但请求头缺失或不匹配 | 检查请求是否带 `X-API-Key` | 补上正确的 Key；或把 `SKILLHUB_ADMIN_API_KEY` 置空（关闭鉴权） |
| 限流不准（该限没限 / 不该限却限了） | 客户端 IP 识别错误 | 检查 `X-Forwarded-For` 是否透传 | 修 Nginx / 网关配置 |
| `/ready` 返回 `degraded` | 某个依赖不可达 | 看 `checks` 里哪个是 `false`，对照日志里的 `health check failed` | 恢复对应依赖 |
| `/ready` 报 postgres 失败但服务正常 | 连接池耗尽 | `SELECT count(*) FROM pg_stat_activity;` | 降低副本数或调小 `pool_size` |
| 更新后检索还是旧内容 | 缓存未失效 | 检查 Redis 连通性；手动删 `retrieve:*` | 修复 Redis 后清理缓存 |
| 向量同步一直 `pending` | 补偿循环没跑 / 崩溃 | 日志 `SkillLoader compensation loop started` | 重启副本；检查后台任务是否被取消 |
| 死信持续增长 | 根因未修复 | 见 [4.2](#42-排查步骤) | 修根因后批量重放 |
| Qdrant 写入报维度错误 | collection 维度不匹配 | 见 [4.4](#44-向量维度不一致) | 删除并重建 collection |
| `/metrics` 404 | 未挂载 | 检查 `main.py` 的 `app.mount("/metrics", metrics_app)` | 重启服务 |
| 容器启动即退出 | 迁移失败 | `docker compose logs migrate` | 修正数据库连接或迁移脚本 |
| 容器报 `alembic upgrade head` 找不到脚本 | 工作目录不对 | 镜像中 `alembic.ini` 与 `src/skillhub/alembic` 必须同在 `/app` | 重新构建镜像 |
| 多副本结果不一致 | 缓存失效链路断了 | 检查 `pg_notify` 日志 `Received pg_notify on 'skills_changes'` | 确认触发器存在：`\d trg_skills_changes` |

### 10.3 常用 SQL 速查

```sql
-- 技能清单与状态
SELECT skill_id, name, current_version, status, updated_at
FROM skills ORDER BY updated_at DESC;

-- 待同步向量
SELECT count(*) FROM skill_update_audits
WHERE vector_sync_status IN ('pending', 'partial');

-- 死信
SELECT * FROM skill_update_audits WHERE vector_sync_status = 'dead_letter';

-- 反馈聚合
SELECT skill_id, count(*) AS total,
       sum(CASE WHEN execution_success THEN 1 ELSE 0 END) AS success
FROM skill_feedback GROUP BY skill_id ORDER BY total DESC;

-- 反馈最好的技能（最容易被检索命中）
SELECT skill_id, count(*) AS total,
       round(sum(CASE WHEN execution_success THEN 1 ELSE 0 END)::numeric
             / count(*), 3) AS success_rate
FROM skill_feedback
GROUP BY skill_id
HAVING count(*) >= 5
ORDER BY success_rate DESC;
```

### 10.4 紧急降级预案

| 场景 | 应急动作 |
| --- | --- |
| OpenAI 完全不可用 | 无需操作，检索自动走关键词兜底；确认 `skillhub_circuit_breaker_state == 1` 即可 |
| Qdrant 完全不可用 | 同上，检索走关键词兜底；`DELETE` 接口的向量清理会失败但只记日志 |
| PostgreSQL 不可用 | 服务不可写、检索兜底也不可用；恢复数据库后自动恢复 |
| Redis 完全不可用 | 缓存全失效（流量打到 PG）、限流失败开放、并发写会 409；恢复 Redis 后自愈 |
| 磁盘写满（PostgreSQL） | 清理旧审计/反馈数据、调整 WAL 保留策略 |
| 怀疑数据被误改 | 用 `skill_versions` 的 manifest 快照回滚（`POST /rollback`），审计记录可追溯 |

---

## 11. 相关文档

- [ARCHITECTURE.md](ARCHITECTURE.md) —— 架构与一致性模型
- [API.md](API.md) —— 接口参考
- [DEVELOPMENT.md](DEVELOPMENT.md) —— 开发指南

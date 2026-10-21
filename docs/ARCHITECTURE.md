# SkillHub 架构设计 (Architecture)

> 本文描述 SkillHub 的组件划分、请求流转、数据模型、一致性模型、缓存策略、故障模式与扩容模型。
> 全部结论均来自 `src/skillhub/` 下的实际实现。

---

## 1. 设计目标

| 目标 | 落地方式 |
| --- | --- |
| **高可用** | 检索链路每一环都有降级路径；写路径与向量解耦，向量同步失败不影响写入成功 |
| **可审计** | 每次写入都留下版本快照与审计记录，支持回滚到任意历史版本 |
| **低延迟** | 两级缓存（L1 进程内 / L2 Redis）+ Embedding 缓存，命中时不产生任何外部调用 |
| **水平扩展** | API 无状态，副本之间通过 Redis 与 PostgreSQL `pg_notify` 保持缓存一致 |
| **可观测** | Prometheus 指标、存活/就绪探针、结构化日志、死信告警 |

## 2. 组件划分 (Components)

```
                          ┌───────────────────────────────────────┐
                          │             SkillHub API              │
   HTTP ──▶ Nginx ──▶     │                                       │
                          │  ┌────────────┐   ┌──────────────┐   │
                          │  │ 中间件层    │──▶│  路由层       │   │
                          │  │ CORS       │   │  routes.py   │   │
                          │  │ 限流        │   └──────┬───────┘   │
                          │  └────────────┘          │           │
                          │                         ▼           │
                          │                  ┌──────────────┐    │
                          │                  │  服务层       │    │
                          │                  │  service.py  │    │
                          │                  └──────┬───────┘    │
                          │                         │           │
                          │      ┌──────────────────┼────────┐  │
                          │      ▼                  ▼        ▼  │
                          │  ┌────────┐      ┌──────────┐ ┌────┐ │
                          │  │ cache  │      │  worker  │ │ DB │ │
                          │  │ L1/L2  │      │ 补偿循环  │ │Pg  │ │
                          │  └────────┘      └──────────┘ └────┘ │
                          └───────────────────────────────────────┘
```

| 模块 | 文件 | 职责 |
| --- | --- | --- |
| 应用装配 | `main.py` | 创建 FastAPI 实例、注册中间件与路由、挂载 `/metrics`、管理 lifespan（启动补偿循环与 `pg_notify` 监听、关闭时释放连接池） |
| 路由层 | `routes.py` | 11 个业务 HTTP 接口；分布式锁、参数校验、错误码映射、发布变更通知、失效缓存 |
| 模型层 | `schemas.py` | Pydantic v2 请求/响应契约（`SkillManifest`、`SkillMatch`、`SkillStats` 等） |
| 服务层 | `service.py` | 领域逻辑：注册/更新（版本递增、描述哈希去重）、回滚、查询、统计、反馈记录与聚合 |
| 持久层 | `models.py` / `database.py` | SQLAlchemy 2.0 声明式模型；异步引擎（`pool_size=20`、`max_overflow=10`、`pool_pre_ping=True`）与会话工厂 |
| 缓存层 | `cache.py` | L1（`cachetools.LRUCache`）+ L2（Redis）两级缓存；缓存 key ↔ skill 映射登记与精确失效 |
| 锁 | `redis.py` | Redis 客户端；带重试与指数退避的分布式锁（`SET NX EX` + 唯一 token，`finally` 中释放） |
| 向量库 | `qdrant.py` | collection 管理、点写入/删除、相似度检索；业务 `skill_id` 通过 UUID5 确定性映射为合法 point id |
| Embedding | `embedding.py` | OpenAI Embedding 客户端（tenacity 重试 3 次，指数退避 1~10s）+ 熔断器 |
| 后台任务 | `worker.py` | 补偿循环（同步向量）、检索服务（缓存 → Embedding → 向量检索 → 反馈加权 → 关键词兜底） |
| 变更通知 | `notify.py` | PostgreSQL `LISTEN skills_changes`，把通知分发给注册的回调 |
| 限流 | `middleware.py` | Redis ZSET 滑动窗口限流（60s 窗口），返回 `X-RateLimit-*` 头，失败开放 |
| 指标 | `metrics.py` | Prometheus Counter / Gauge / Histogram 定义；死信告警入口 |
| 鉴权 | `auth.py` | `X-API-Key` 校验（`verify_api_key` / `require_admin_key`）；已挂载到 4 个写接口，配置了 `SKILLHUB_ADMIN_API_KEY` 时生效 |
| 迁移 | `alembic/` | `001_initial_schema`（3 张表 + `pg_notify` 触发器）、`002_skill_feedback`（反馈表） |

## 3. 请求流转 (Request Flow)

### 3.1 写路径：注册 / 更新 Skill

```
PUT /api/v1/skills/{skill_id}
  │
  ├─▶ RateLimitMiddleware：Redis 滑动窗口计数（失败开放）
  │
  ├─▶ _skill_lock(skill_id)：Redis 分布式锁
  │      · key = lock:skill_update_lock:{skill_id}
  │      · SET NX EX {distributed_lock_timeout}
  │      · 重试 distributed_lock_retry_times 次，间隔按指数退避
  │      · 拿不到锁 → HTTP 409
  │
  ├─▶ SkillService.register_or_update()（同一事务）
  │      · 技能不存在 → 新建 skills 行 + skill_versions(1.0.0) + 审计行(create, pending)
  │      · 技能已存在且描述哈希未变且未 force_update → 返回 skipped_no_change，不写库
  │      · 否则 → 更新 skills 行、版本号 patch 递增、写 skill_versions + 审计行(update, pending)
  │      · UPDATE_TOTAL{status="success"|"skipped"} 计数
  │
  ├─▶ db.commit()  ← PostgreSQL 事务在此提交
  │
  ├─▶ 发布变更通知
  │      · Redis PUBLISH skills_changes {"skill_id","operation":"update"}
  │      · PostgreSQL 触发器 trg_skills_changes → NOTIFY skills_changes（跨实例）
  │
  └─▶ invalidate_skill_cache(skill_id)：精确失效 L1/L2 中与该技能相关的条目
```

**幂等与去重**：服务层用 `sha256(name:description:sorted(tags))` 作为 `description_hash`。
哈希不变且未设置 `force_update` 时返回 `status="skipped_no_change"`，不会产生新版本。

### 3.2 写路径：回滚

```
POST /api/v1/skills/{skill_id}/rollback  {"target_version": "1.2.0"}
  ├─▶ 同一把分布式锁
  ├─▶ 读 skill_versions 中该版本的 manifest 快照，覆盖 skills 行的当前字段
  │      · 技能或版本不存在 → HTTP 404
  ├─▶ 写审计行(operation_type="rollback", from=当前版本, to=目标版本, pending)
  ├─▶ commit → 发布通知 → 失效缓存
  └─▶ 回滚同样会触发向量重新同步（补偿循环处理 rollback 类型审计）
```

### 3.3 写路径：下线 Skill

```
DELETE /api/v1/skills/{skill_id}
  ├─▶ skills.status = "deprecated"（软删除，历史版本/审计/反馈仍可查）
  ├─▶ 尝试删除 Qdrant 中的向量（失败只记日志，不影响下线结果）
  ├─▶ 发布通知 + 失效缓存
  └─▶ 返回 {"status": "deprecated", "skill_id": ...}
```

### 3.4 读路径：语义检索

```
POST /api/v1/skills/retrieve  {"query", "top_k", "filters", "request_id"}
  │
  ├─▶ top_k = min(request.top_k, retrieve_max_top_k)
  │
  ├─▶ L1（进程内 LRU）→ L2（Redis）检索结果缓存
  │      · key = retrieve:sha256({query, top_k, filters})
  │      · 命中 → 记录 CACHE_HIT_RATE{level="l1_l2"}=1 → 直接返回
  │
  ├─▶ Embedding 缓存（Redis，key = embedding:sha256(query)，TTL 3600s）
  │      · 未命中 → 调 OpenAI（熔断器 + tenacity 重试）
  │      · 失败 → 关键词兜底（PostgreSQL ILIKE，similarity_score = 0.0）
  │
  ├─▶ Qdrant 向量检索（cosine，limit=top_k，可选 tags 过滤）
  │      · 失败 → 关键词兜底
  │
  ├─▶ 反馈加权：similarity_score += feedback_boost × 正向反馈成功率
  │      · 失败开放：任何异常都直接返回未加权结果
  │      · 加权后按分数降序重新排序
  │
  └─▶ 写入 L1 + L2 缓存，并登记 key ↔ skill 映射
```

> **注意**：反馈加权发生在**结果写入缓存之前**，因此缓存里保存的是已加权的结果，
> 后续反馈变化不会立即反映到已缓存的查询上（TTL 到期或技能更新后才会刷新）。

### 3.5 反馈闭环

```
POST /api/v1/skills/feedback
  ├─▶ chosen_skill_id 为空 → HTTP 400
  ├─▶ 写入 skill_feedback 行（skill_id, request_id, chosen_skill_id, execution_success, comment）
  └─▶ 201 + 反馈记录
```

反馈数据有两个消费方：

1. `GET /api/v1/skills/{skill_id}/feedback` → 聚合出总数 / 成功数 / 成功率；
2. 检索时的加权排序（见 3.4）。

### 3.6 跨副本缓存失效

```
PostgreSQL 触发器 trg_skills_changes (AFTER INSERT/UPDATE/DELETE ON skills)
   └─▶ pg_notify('skills_changes', {"skill_id", "operation"})
          └─▶ notify.py 的 asyncpg LISTEN 回调
                 └─▶ on_skill_changed_async(data)
                        ├─▶ 有 skill_id → invalidate_skill_cache(skill_id)
                        └─▶ 无 skill_id → invalidate_all_tracked_caches()
```

路由层另外还会 `PUBLISH` 到 Redis 的同名频道，覆盖"同一 Redis 实例内的其它订阅者"这一快速路径。

## 4. 数据模型 (Data Model)

四张表，全部由 Alembic 迁移创建（`src/skillhub/alembic/versions/`）。

### 4.1 `skills` —— 技能当前状态

| 列 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | `UUID` | PK, `uuid_generate_v4()` | 内部主键 |
| `skill_id` | `VARCHAR(255)` | UNIQUE, NOT NULL, INDEX | 业务主键（如 `weather-query`） |
| `name` | `VARCHAR(255)` | NOT NULL | 展示名 |
| `description` | `TEXT` | NOT NULL | 描述，参与向量化 |
| `trigger_phrases` | `JSONB` | 默认 `[]` | 触发短语，参与向量化 |
| `tags` | `JSONB` | 默认 `[]` | 标签，支持检索过滤 |
| `invocation_config` | `JSONB` | NOT NULL | 调用契约（`type`/`url`/`method`/`headers`） |
| `input_schema` | `JSONB` | NOT NULL | 入参 JSON Schema |
| `current_version` | `VARCHAR(50)` | NOT NULL, 默认 `1.0.0` | 当前版本号（semver） |
| `description_hash` | `VARCHAR(64)` | NULL | 描述哈希，用于变更检测 |
| `status` | `VARCHAR(50)` | NOT NULL, 默认 `active` | `active` / `deprecated` |
| `created_at` / `updated_at` | `TIMESTAMP` | NOT NULL | 时间戳 |

索引：`ix_skills_status (status)`、`uq` 约束 `skill_id`。

### 4.2 `skill_versions` —— 版本快照

| 列 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | `UUID` | PK | |
| `skill_id` | `VARCHAR(255)` | NOT NULL, INDEX | 业务主键 |
| `version` | `VARCHAR(50)` | NOT NULL | 版本号 |
| `manifest` | `JSONB` | NOT NULL | 完整 manifest 快照（回滚的数据来源） |
| `status` | `VARCHAR(50)` | NOT NULL, 默认 `staging` | 版本状态 |
| `created_at` | `TIMESTAMP` | NOT NULL | |

索引：`ix_skill_versions_skill_version (skill_id, version)` UNIQUE。

### 4.3 `skill_update_audits` —— 审计与向量同步状态

| 列 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | `UUID` | PK | |
| `skill_id` | `VARCHAR(255)` | NOT NULL, INDEX | 业务主键 |
| `operation_type` | `VARCHAR(50)` | NOT NULL | `create` / `update` / `rollback` |
| `from_version` | `VARCHAR(50)` | NULL | 变更前版本 |
| `to_version` | `VARCHAR(50)` | NOT NULL | 变更后版本 |
| `operator` | `VARCHAR(255)` | NULL | 操作人 |
| `change_reason` | `TEXT` | NULL | 变更原因 |
| `vector_sync_status` | `VARCHAR(50)` | 默认 `pending` | `pending` / `partial` / `synced` / `dead_letter` / `skipped` |
| `retry_count` | `INTEGER` | 默认 `0` | 已重试次数 |
| `created_at` | `TIMESTAMP` | NOT NULL | |

索引：`ix_audits_vector_sync (vector_sync_status)` —— 补偿循环按它扫描待处理审计。

### 4.4 `skill_feedback` —— 执行反馈

| 列 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | `UUID` | PK | |
| `skill_id` | `VARCHAR(255)` | NOT NULL, INDEX | 被反馈的技能 |
| `request_id` | `VARCHAR(255)` | NULL, INDEX | 关联的检索请求 |
| `chosen_skill_id` | `VARCHAR(255)` | NULL | Agent 实际选择的技能 |
| `execution_success` | `BOOLEAN` | NOT NULL, 默认 `true` | 执行是否成功 |
| `comment` | `TEXT` | NULL | 备注 |
| `created_at` | `TIMESTAMP` | NOT NULL | |

索引：`ix_skill_feedback_skill_id`、`ix_skill_feedback_request_id`、
`ix_skill_feedback_skill_created (skill_id, created_at)`。

### 4.5 实体关系

```
skills (1) ──< skill_versions (N)        一个技能的多个版本快照
        │
        ├──< skill_update_audits (N)     每次写入一条审计（含向量同步状态）
        │
        └──< skill_feedback (N)          每次执行一条反馈
```

## 5. 一致性模型 (Consistency Model)

### 5.1 为什么不是强一致

Skill 的**元数据**（名称、描述、调用契约）与它的**向量**必须同时更新，但：

- Embedding 是一次外部网络调用（通常 200~800ms），把它放进数据库事务会显著拉长写事务；
- Embedding / Qdrant 都不是事务性资源，无法与 PostgreSQL 参与同一个事务。

因此 SkillHub 选择：**PostgreSQL 强一致 + 向量最终一致**，并用审计行 + 补偿循环把"最终"变成"可收敛的最终"。

### 5.2 四阶段状态机

```
          写入事务提交
               │
               ▼
        ┌─────────────┐   补偿循环成功    ┌──────────┐
        │   pending   │ ────────────────▶ │  synced  │  ✅ 终态
        └──────┬──────┘                   └──────────┘
               │ 同步失败（retry_count += 1）
               │ retry_count < max_retries
               ▼
        ┌─────────────┐   补偿循环成功    ┌──────────┐
        │   partial   │ ────────────────▶ │  synced  │
        └──────┬──────┘                   └──────────┘
               │ retry_count ≥ max_retries
               ▼
        ┌─────────────┐
        │ dead_letter │  ⚠️ 告警 + 指标，人工介入
        └─────────────┘

        技能已被删除 → skipped（无需同步向量）
```

### 5.3 补偿循环 (Compensation Loop)

每个 API 副本都会启动一个后台任务（`SkillLoader.run_compensation_loop`），
默认每 `compensation_interval_seconds`（30s）执行一次：

```sql
SELECT * FROM skill_update_audits
WHERE vector_sync_status IN ('pending', 'partial')
  AND retry_count < :compensation_max_retries
ORDER BY created_at;
```

对每条审计：

1. 用**独立的 session** 读取技能当前状态（避免长事务与 session 过期）；
2. 若 `operation_type ∈ {create, update, rollback}`：
   - 拼装向量化文本：`"{name}: {description}" + trigger_phrases`；
   - 调 Embedding → `upsert_skill_vector()` 写入 Qdrant（point id 由 `uuid5(NAMESPACE_URL, "skillhub:{skill_id}")` 确定性生成）；
   - 成功后失效该技能的缓存；
3. 成功 → `vector_sync_status = "synced"`；
4. 失败 → `retry_count += 1`；达到上限则置 `dead_letter` 并调用 `send_dead_letter_alert()`（递增 `skillhub_dead_letter_total{skill_id}` 并打 ERROR 日志），否则置 `partial` 等下一轮。

> 补偿循环是**幂等**的：Qdrant 使用确定性 point id，重复 upsert 只会覆盖同一条记录。

### 5.4 死信队列 (Dead-Letter Queue)

死信不是独立的队列表，而是 `skill_update_audits` 中 `vector_sync_status = 'dead_letter'` 的行。
它的特点是：

- **有界**：最多 `compensation_max_retries`（默认 3）次重试，不会无限重试；
- **可观测**：`skillhub_dead_letter_total{skill_id}` 计数器 + ERROR 日志；
- **可恢复**：人工修复根因（恢复 Qdrant / 补齐 API Key）后，把 `vector_sync_status` 改回 `pending`
  并把 `retry_count` 归零，下一轮补偿循环会重新处理。

处理流程见 [OPERATIONS.md](OPERATIONS.md#4-死信队列-dead-letter-queue)。

### 5.5 缓存一致性

| 一致性要求 | 保证方式 |
| --- | --- |
| 单实例内读己写 | 写操作返回前同步失效 L1/L2 缓存 |
| 跨实例读己写 | PostgreSQL 触发器 → `pg_notify` → 各副本失效对应缓存（毫秒级） |
| 缓存内容不陈旧超过 TTL | L2 默认 60s TTL；Embedding 缓存 3600s TTL |
| 缓存不误删 | 只删除登记过的 key，**从不 `flushdb()`**（会误删限流计数器等数据） |

## 6. 两级缓存 (Two-Tier Cache)

### 6.1 分层

| 层级 | 介质 | 容量 | 延迟 | 内容 |
| --- | --- | --- | --- | --- |
| **L1** | 进程内 `cachetools.LRUCache` | `lru_cache_max_size`（默认 1024）条 | 纳秒级，无网络 | 检索结果、manifest |
| **L2** | Redis | 取决于 Redis 内存 | 亚毫秒级，跨副本共享 | 检索结果、manifest、Embedding 向量 |
| **PG** | PostgreSQL | — | 毫秒~秒级 | 真源数据 |

### 6.2 Key 设计

| Key | 内容 | TTL |
| --- | --- | --- |
| `retrieve:{sha256(query+top_k+filters)}` | 检索结果列表 | L2 默认 60s |
| `embedding:{sha256(query)}` | 查询向量 | L2 固定 3600s |
| `skill_manifest:{skill_id}` | 单个技能的 manifest | L2 默认 60s |
| `rate_limit:{md5(client_ip)}` | 限流计数（ZSET） | 60s |
| `lock:skill_update_lock:{skill_id}` | 分布式锁 | `distributed_lock_timeout`（默认 10s） |

### 6.3 精确失效

`cache.py` 维护两张进程内映射表：

```
_key_to_skill_ids : 检索缓存 key  -> 命中该缓存的 skill_id 集合
_skill_to_cache_keys : skill_id -> 包含该技能的检索缓存 key 集合
```

`cache_retrieve_result()` 写入缓存时登记映射；`invalidate_skill_cache(skill_id)` 反查映射，
**只**删除与该技能相关的 key。因此更新一个热门技能不会清空整个缓存（早期实现会 `flushdb` + `clear()`，
现已修正为精确删除）。

### 6.4 缓存失效的三个触发点

1. **写接口成功**：`routes.py` 中 `invalidate_skill_cache(skill_id)`；
2. **补偿循环同步成功后**：`worker.py` 中同样调用；
3. **跨副本变更通知**：`pg_notify` → `on_skill_changed_async()`。

## 7. 故障模式 (Failure Modes)

| 故障 | 检测方式 | 行为 | 影响 |
| --- | --- | --- | --- |
| **OpenAI 不可用** | 调用异常 | 熔断器计数 +1；连续 5 次失败后 `open`，30s 后转 `half_open`；检索降级为 PostgreSQL 关键词兜底（`similarity_score = 0.0`） | 检索质量下降，但接口可用 |
| **Qdrant 不可用** | `hybrid_search` 抛错 | 降级为 PostgreSQL 关键词兜底 | 检索质量下降 |
| **PostgreSQL 不可用** | 查询异常 | 写接口返回 500；`/ready` 报 `degraded` | 服务不可写 |
| **Redis 不可用** | 客户端异常 | 缓存读写异常被吞掉（记 WARNING）；限流**失败开放**；分布式锁拿不到时写接口返回 409 | 缓存击穿到 PG；并发写被拒 |
| **向量同步失败** | 补偿循环捕获异常 | `retry_count += 1`；达上限进死信队列 | 该技能检索结果陈旧，其它技能不受影响 |
| **Qdrant collection 维度不符** | 启动时对比已有集合维度 | 记 ERROR 日志，不自动重建（避免数据丢失） | 向量写入失败 → 进补偿循环 |
| **限流计数写入失败** | 异常捕获 | 失败开放，放行请求 | 限流形同虚设（但不会误伤正常流量） |
| **死信堆积** | `skillhub_dead_letter_total` 增长 | 需要人工介入 | 相关技能检索不到新版本 |

### 降级优先级

```
向量检索（Qdrant）  ──失败──▶  关键词检索（PostgreSQL ILIKE）
     ▲                              ▲
     │ 失败                          │ 失败
     ▼                              ▼
Embedding（OpenAI）──失败──▶  similarity_score = 0.0 的纯关键词结果
```

## 8. 扩容模型 (Scaling Model)

### 8.1 横向扩容

API 层**完全无状态**：

- 会话由 SQLAlchemy 异步引擎管理（连接池 20 + 溢出 10，单副本上限 30 条连接）；
- L1 缓存在进程内（不共享，但只是加速层，丢失不影响正确性）；
- L2 缓存在 Redis（跨副本共享）；
- 分布式锁在 Redis（跨副本互斥）；
- 缓存失效走 PostgreSQL `pg_notify`（跨副本广播）。

因此加副本是安全的：

```bash
docker compose up -d --scale skillhub-api=6
```

Nginx 通过 Docker 内置 DNS 动态解析 `skillhub-api`（`resolver 127.0.0.11`），
扩缩容后无需重启即可感知新实例。

> **注意**：Nginx 的检索接口限流是**每个 Nginx 实例**独立的。要在多台 Nginx 之间共享配额，
> 需要改用 Redis 限流或把 Nginx 放到 L7 负载均衡器之后。

### 8.2 单副本的瓶颈

| 资源 | 瓶颈点 | 缓解方式 |
| --- | --- | --- |
| PostgreSQL | 写事务、统计聚合查询 | 给 `skills.status`、`skill_feedback.skill_id` 建索引；统计接口加缓存 |
| Redis | 限流计数写放大 | 提高 `rate_limit_per_minute`，或把限流下沉到 API 网关 |
| Qdrant | 大集合的搜索延迟 | 调大 `retrieve_max_top_k` 需谨慎；必要时用 HNSW 参数调优 |
| OpenAI | Embedding QPS 限额 | 提高缓存 TTL；批量 Embedding（`get_embeddings_batch`） |

### 8.3 补偿循环的横向影响

每个副本都会跑补偿循环，理论上会重复处理同一条待同步审计。
由于向量写入使用**确定性 point id 的 upsert**（幂等），重复处理不会造成数据错误，
但会浪费 Embedding 调用。生产环境建议：

- 把补偿循环收敛到单独的 worker 进程（不放在 API 副本里）；或
- 保持副本数较少，并适当调大 `compensation_interval_seconds`。

## 9. 关键设计决策 (Design Decisions)

| 决策 | 理由 | 代价 |
| --- | --- | --- |
| 审计行作为"待办队列"而不是独立队列表 | 事务内写入，天然与业务数据一致，无需额外消息中间件 | 补偿循环需要扫描表（已有 `ix_audits_vector_sync` 索引） |
| 死信用状态字段而非物理删除 | 保留现场，便于排查与重放 | 需要人工清理 |
| Embedding 失败降级为关键词检索 | 宁可返回弱相关结果，也不要让 Agent 拿不到任何能力 | 结果的 `similarity_score` 为 0，调用方需自行判断 |
| 反馈加权在缓存写入前完成 | 保证缓存里保存的是最终排序结果 | 反馈变化不会立刻反映到已缓存的查询（TTL 到期后生效） |
| 缓存只做精确删除，绝不 `flushdb()` | Redis 里还住着限流计数器和锁 | 需要维护 key ↔ skill 的映射表 |
| 业务 `skill_id` → UUID5 point id | Qdrant 只接受 UUID / 无符号整数；UUID5 保证同一业务 ID 恒定映射到同一点 | 排障时需要通过 payload 里的 `skill_id` 反查原始 ID |
| 版本号使用语义化 patch 递增 | 便于人工理解与回滚定位 | 不支持 minor/major 的自动推断（`increment_version` 支持，但当前调用固定用 patch） |

## 10. 相关文档

- [API.md](API.md) —— 接口参考
- [OPERATIONS.md](OPERATIONS.md) —— 运维手册
- [DEVELOPMENT.md](DEVELOPMENT.md) —— 开发指南

# SkillHub API 参考 (API Reference)

> 基础地址（本地）：`http://127.0.0.1:8000`
> 交互式文档：`/docs`（Swagger UI）、`/redoc`（ReDoc）、`/openapi.json`（OpenAPI 3.1 schema）
> 所有请求与响应均为 `application/json`（`/metrics` 除外）。

---

## 1. 通用约定 (Conventions)

### 1.1 限流

`RateLimitMiddleware` 对**除 `/health`、`/ready`、`/metrics` 之外**的所有路径生效：

- 基于 Redis ZSET 的 60 秒滑动窗口，按客户端 IP 计数；
- 额度 = `SKILLHUB_RATE_LIMIT_PER_MINUTE` + `SKILLHUB_RATE_LIMIT_BURST`（默认 100 + 20 = 120）；
- **失败开放**：Redis 异常时放行请求，只记录 WARNING 日志；
- 客户端 IP 取自 `X-Forwarded-For` 的第一个地址，没有则用 TCP 对端地址。

每个响应都会带上：

| 响应头 | 含义 |
| --- | --- |
| `X-RateLimit-Limit` | 窗口内允许的最大请求数 |
| `X-RateLimit-Remaining` | 窗口内剩余额度 |
| `X-RateLimit-Reset` | 距离窗口释放一个名额还有多少秒 |

超限返回 **429**：

```json
{ "error": "Rate limit exceeded" }
```

### 1.2 错误码

| 状态码 | 场景 |
| --- | --- |
| `400` | 请求参数非法（分页越界、缺少 `chosen_skill_id`） |
| `401` | 写接口缺少或携带了错误的 `X-API-Key`（仅当配置了 `SKILLHUB_ADMIN_API_KEY`） |
| `404` | 技能 / 版本不存在 |
| `409` | 同一技能的并发写冲突（分布式锁获取失败） |
| `422` | Pydantic 请求体校验失败（FastAPI 默认格式） |
| `429` | 触发限流 |
| `500` | 服务端异常（`detail` 为异常文本） |

### 1.3 写入鉴权

设置 `SKILLHUB_ADMIN_API_KEY` 后，**写接口**必须携带 `X-API-Key` 头，
且其值与配置一致，否则返回 `401`：

| 受保护的接口 | 方法 |
| --- | --- |
| `/api/v1/skills/{skill_id}` | `PUT` |
| `/api/v1/skills/feedback` | `POST` |
| `/api/v1/skills/{skill_id}/rollback` | `POST` |
| `/api/v1/skills/{skill_id}` | `DELETE` |

读接口（所有 `GET` 接口以及 `POST /api/v1/skills/retrieve`）**不受**鉴权保护。

鉴权逻辑在 `src/skillhub/auth.py`（`verify_api_key` / `require_admin_key`），
使用 `hmac.compare_digest` 做定长比较。配置为空时一律放行（本地开发默认行为）。

```bash
curl -X PUT http://127.0.0.1:8000/api/v1/skills/weather-query \
  -H 'X-API-Key: your-admin-key' \
  -H 'Content-Type: application/json' \
  -d @skill.json
```

失败响应：

```json
{ "detail": "Invalid or missing API key" }
```

同时会带上 `WWW-Authenticate: X-API-Key` 响应头。

---

## 2. 技能管理 (Skills)

### 2.1 注册或更新技能

```
PUT /api/v1/skills/{skill_id}
```

`skill_id` 是业务主键，路径中自行指定（如 `weather-query`）。

**请求体**

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `manifest` | object | 是 | 技能清单，见下表 |
| `change_reason` | string \| null | 否 | 变更原因，会写入审计记录 |
| `force_update` | bool | 否 | 默认 `false`；为 `true` 时即使内容未变也强制产生新版本 |

`manifest`（`SkillManifest`）：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `name` | string | 是 | 技能名称 |
| `description` | string | 是 | 技能描述（参与向量化） |
| `trigger_phrases` | string[] | 否 | 触发短语（参与向量化），默认 `[]` |
| `tags` | string[] | 否 | 标签，检索时可作为过滤条件，默认 `[]` |
| `invocation` | object | 是 | 调用契约：`type`(默认 `http`)、`url`、`method`(默认 `POST`)、`headers`(默认 `{}`) |
| `input_schema` | object | 否 | 入参 JSON Schema，默认 `{}` |

**请求示例**

```bash
curl -X PUT http://127.0.0.1:8000/api/v1/skills/weather-query \
  -H 'Content-Type: application/json' \
  -d '{
    "manifest": {
      "name": "天气查询",
      "description": "查询指定城市在指定日期的天气状况，包括温度、湿度与降水概率。",
      "trigger_phrases": ["今天天气怎么样", "明天会下雨吗", "北京天气"],
      "tags": ["weather", "daily-life"],
      "invocation": {
        "type": "http",
        "url": "https://api.example.com/weather",
        "method": "POST",
        "headers": {"Content-Type": "application/json"}
      },
      "input_schema": {
        "type": "object",
        "properties": {
          "city": {"type": "string", "description": "城市名称"},
          "date": {"type": "string", "description": "日期 (YYYY-MM-DD)"}
        },
        "required": ["city"]
      }
    },
    "change_reason": "增加湿度字段",
    "force_update": false
  }'
```

**响应 `200`**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `skill_id` | string | 技能 ID |
| `from_version` | string \| null | 变更前版本；首次创建为 `null` |
| `to_version` | string | 变更后版本 |
| `status` | string | `success`（已写入）/ `skipped_no_change`（内容未变且未强制更新） |

```json
{
  "skill_id": "weather-query",
  "from_version": "1.0.0",
  "to_version": "1.0.1",
  "status": "success"
}
```

**行为说明**

- 首次注册时版本为 `1.0.0`，并写入 `create` 类型的审计记录；
- 再次更新时版本按 patch 递增（`1.0.0` → `1.0.1`）；
- 服务端用 `sha256(name:description:sorted(tags))` 判断内容是否变化，未变化且未 `force_update` 时
  返回 `status="skipped_no_change"`，**不会**产生新版本与审计记录；
- 写入成功后会发布变更通知并失效相关缓存，向量同步在后台异步完成。

**错误**：`401`（鉴权失败，仅当配置了 `SKILLHUB_ADMIN_API_KEY`）、`409`（并发写，技能被其它请求锁定）、`500`（数据库异常）。

---

### 2.2 查询单个技能

```
GET /api/v1/skills/{skill_id}
```

**响应 `200`**

```json
{
  "skill_id": "weather-query",
  "name": "天气查询",
  "description": "查询指定城市在指定日期的天气状况，包括温度、湿度与降水概率。",
  "trigger_phrases": ["今天天气怎么样", "明天会下雨吗", "北京天气"],
  "tags": ["weather", "daily-life"],
  "invocation_config": {
    "type": "http",
    "url": "https://api.example.com/weather",
    "method": "POST",
    "headers": {"Content-Type": "application/json"}
  },
  "input_schema": {
    "type": "object",
    "properties": {"city": {"type": "string"}, "date": {"type": "string"}},
    "required": ["city"]
  },
  "current_version": "1.0.1",
  "status": "active",
  "updated_at": "2026-05-27T08:12:33.512000"
}
```

> 已废弃（`status = "deprecated"`）的技能仍然可以按 ID 查询，只是不会再被检索命中。

**错误**：`404`（技能不存在）。

---

### 2.3 列出技能

```
GET /api/v1/skills/
```

**查询参数**

| 参数 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `status` | string | — | 按状态过滤（`active` / `deprecated`） |
| `tag` | string | — | 按标签过滤（JSONB 包含匹配） |
| `offset` | int | `0` | 偏移量，必须 ≥ 0 |
| `limit` | int | `50` | 每页数量，取值范围 1~200 |

**请求示例**

```bash
curl "http://127.0.0.1:8000/api/v1/skills/?status=active&tag=weather&offset=0&limit=20"
```

**响应 `200`**

```json
{
  "data": [
    {
      "skill_id": "weather-query",
      "name": "天气查询",
      "description": "查询指定城市在指定日期的天气状况，包括温度、湿度与降水概率。",
      "tags": ["weather", "daily-life"],
      "current_version": "1.0.1",
      "status": "active"
    }
  ],
  "total": 1,
  "offset": 0,
  "limit": 20
}
```

**错误**：`400`（`offset` 为负，或 `limit` 不在 1~200 之间）。

---

### 2.4 下线技能

```
DELETE /api/v1/skills/{skill_id}
```

软删除：把 `status` 置为 `deprecated`，并尝试删除 Qdrant 中对应的向量（删除失败只记日志）。
历史版本、审计与反馈仍然保留可查。

**请求示例**

```bash
curl -X DELETE http://127.0.0.1:8000/api/v1/skills/weather-query
```

**响应 `200`**

```json
{ "status": "deprecated", "skill_id": "weather-query" }
```

**错误**：`401`（鉴权失败，仅当配置了 `SKILLHUB_ADMIN_API_KEY`）、`404`（技能不存在）。

---

## 3. 语义检索 (Retrieval)

### 3.1 检索技能

```
POST /api/v1/skills/retrieve
```

**请求体**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `query` | string | 是 | — | 自然语言查询 |
| `top_k` | int | 否 | `3` | 召回数量；实际取值被截断到 `SKILLHUB_RETRIEVE_MAX_TOP_K`（默认 20） |
| `filters` | object \| null | 否 | `null` | 过滤条件，目前支持 `{"tags": ["weather"]}` |
| `request_id` | string \| null | 否 | `null` | 调用方请求 ID，原样回显，便于串联反馈 |

**请求示例**

```bash
curl -X POST http://127.0.0.1:8000/api/v1/skills/retrieve \
  -H 'Content-Type: application/json' \
  -d '{
    "query": "帮我看看这个 pdf 里写了什么",
    "top_k": 3,
    "filters": {"tags": ["document"]},
    "request_id": "req-20260527-001"
  }'
```

**响应 `200`**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `request_id` | string \| null | 回显请求中的 `request_id` |
| `data.matches` | array | 匹配结果（按相似度降序） |

每个 match：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `skill_id` | string | 技能 ID |
| `name` | string | 技能名称 |
| `description` | string | 技能描述 |
| `similarity_score` | float | 相似度分数（已包含反馈加权）；关键词兜底时为 `0.0` |
| `invocation` | object | 调用契约：`type` / `url` / `method` / `headers` |
| `input_schema` | object | 入参 JSON Schema |

```json
{
  "request_id": "req-20260527-001",
  "data": {
    "matches": [
      {
        "skill_id": "pdf-extract",
        "name": "PDF 文本抽取",
        "description": "从 PDF 文档中抽取纯文本，保留段落结构与页码信息。",
        "similarity_score": 0.9123,
        "invocation": {
          "type": "http",
          "url": "https://api.example.com/pdf/extract",
          "method": "POST",
          "headers": {"Content-Type": "application/json"}
        },
        "input_schema": {
          "type": "object",
          "properties": {"url": {"type": "string"}},
          "required": ["url"]
        }
      }
    ]
  }
}
```

**降级行为**

| 情况 | 行为 |
| --- | --- |
| OpenAI 不可用 | 熔断器介入，跳过向量化，改用 PostgreSQL 关键词检索（按名称/描述模糊匹配，长度 ≥ 2 的词），`similarity_score` 为 `0.0` |
| Qdrant 不可用 | 同上，关键词兜底 |
| 熔断器 `open` | 立即抛错并降级，不发起 Embedding 请求 |

**错误**：`500`（检索过程出现未兜底的异常）。

---

## 4. 反馈闭环 (Feedback)

### 4.1 提交执行反馈

```
POST /api/v1/skills/feedback
```

**请求体**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `request_id` | string | 是 | — | 对应检索请求的 ID |
| `chosen_skill_id` | string \| null | **是** | `null` | Agent 实际选择的技能；为空会返回 `400` |
| `execution_success` | bool | 否 | `true` | 执行是否成功 |
| `comment` | string \| null | 否 | `null` | 备注 |

**请求示例**

```bash
curl -X POST http://127.0.0.1:8000/api/v1/skills/feedback \
  -H 'Content-Type: application/json' \
  -d '{
    "request_id": "req-20260527-001",
    "chosen_skill_id": "pdf-extract",
    "execution_success": true,
    "comment": "表格结构保留完好"
  }'
```

**响应 `201`**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | string | 反馈记录 ID（UUID） |
| `skill_id` | string | 被反馈的技能 |
| `request_id` | string \| null | 检索请求 ID |
| `chosen_skill_id` | string \| null | 实际选择的技能 |
| `execution_success` | bool | 执行是否成功 |
| `comment` | string \| null | 备注 |
| `created_at` | string \| null | 创建时间（ISO 8601） |

```json
{
  "id": "0f4a1b6c-2d3e-4f5a-9b7c-1d2e3f4a5b6c",
  "skill_id": "pdf-extract",
  "request_id": "req-20260527-001",
  "chosen_skill_id": "pdf-extract",
  "execution_success": true,
  "comment": "表格结构保留完好",
  "created_at": "2026-05-27T08:20:11.123456"
}
```

**错误**：`400`（缺少 `chosen_skill_id`）、`401`（鉴权失败，仅当配置了 `SKILLHUB_ADMIN_API_KEY`）、`500`。

### 4.2 查询技能的反馈聚合

```
GET /api/v1/skills/{skill_id}/feedback
```

**响应 `200`**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `skill_id` | string | 技能 ID |
| `total` | int | 反馈总数 |
| `success_count` | int | 成功次数 |
| `success_rate` | float | 成功率（0~1） |

```json
{
  "skill_id": "pdf-extract",
  "total": 42,
  "success_count": 39,
  "success_rate": 0.9285714285714286
}
```

**错误**：`404`（技能不存在）。

---

## 5. 版本与审计 (Versions & Audits)

### 5.1 回滚到历史版本

```
POST /api/v1/skills/{skill_id}/rollback
```

**请求体**

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `target_version` | string | 是 | 目标版本号（如 `1.0.0`） |

**请求示例**

```bash
curl -X POST http://127.0.0.1:8000/api/v1/skills/weather-query/rollback \
  -H 'Content-Type: application/json' \
  -d '{"target_version": "1.0.0"}'
```

**响应 `200`**

```json
{
  "skill_id": "weather-query",
  "from_version": "1.0.1",
  "to_version": "1.0.0",
  "status": "success"
}
```

**行为说明**

- 用目标版本的 `manifest` 快照覆盖技能当前字段（名称、描述、触发短语、标签、调用契约、入参 Schema）；
- 写入一条 `rollback` 类型的审计记录，并同样触发向量重新同步；
- 回滚**不会**创建新的 `skill_versions` 行。

**错误**：`401`（鉴权失败，仅当配置了 `SKILLHUB_ADMIN_API_KEY`）、`404`（技能或目标版本不存在）、`409`（并发写冲突）、`500`。

### 5.2 查询版本历史

```
GET /api/v1/skills/{skill_id}/versions?limit=50
```

**查询参数**：`limit`（int，默认 50，范围 1~200），按创建时间倒序返回。

**响应 `200`**（数组）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `skill_id` | string | 技能 ID |
| `version` | string | 版本号 |
| `status` | string \| null | 版本状态（新建时为 `active`） |
| `manifest` | object \| null | 该版本的完整 manifest 快照 |
| `created_at` | string \| null | 创建时间（ISO 8601） |

```json
[
  {
    "skill_id": "weather-query",
    "version": "1.0.1",
    "status": "active",
    "manifest": {
      "name": "天气查询",
      "description": "查询指定城市在指定日期的天气状况，包括温度、湿度与降水概率。",
      "trigger_phrases": ["今天天气怎么样", "明天会下雨吗", "北京天气"],
      "tags": ["weather", "daily-life"],
      "invocation": {
        "type": "http",
        "url": "https://api.example.com/weather",
        "method": "POST",
        "headers": {"Content-Type": "application/json"}
      },
      "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}}
    },
    "created_at": "2026-05-27T08:12:33.512000"
  }
]
```

**错误**：`400`（`limit` 越界）、`404`（技能不存在）。

### 5.3 查询审计记录

```
GET /api/v1/skills/{skill_id}/audits?limit=50
```

**查询参数**：`limit`（int，默认 50，范围 1~200），按创建时间倒序返回。

**响应 `200`**（数组）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | string \| null | 审计记录 ID |
| `skill_id` | string | 技能 ID |
| `operation_type` | string | `create` / `update` / `rollback` |
| `from_version` | string \| null | 变更前版本 |
| `to_version` | string \| null | 变更后版本 |
| `operator` | string \| null | 操作人 |
| `change_reason` | string \| null | 变更原因 |
| `vector_sync_status` | string \| null | `pending` / `partial` / `synced` / `dead_letter` / `skipped` |
| `retry_count` | int | 向量同步失败的重试次数 |
| `created_at` | string \| null | 创建时间（ISO 8601） |

```json
[
  {
    "id": "9b7c1d2e-3f4a-5b6c-7d8e-9f0a1b2c3d4e",
    "skill_id": "weather-query",
    "operation_type": "update",
    "from_version": "1.0.0",
    "to_version": "1.0.1",
    "operator": null,
    "change_reason": "增加湿度字段",
    "vector_sync_status": "synced",
    "retry_count": 0,
    "created_at": "2026-05-27T08:12:33.512000"
  }
]
```

> `vector_sync_status != "synced"` 说明向量还没同步完成，检索到的可能仍是旧版本。

**错误**：`400`（`limit` 越界）、`404`（技能不存在）。

---

## 6. 统计 (Stats)

```
GET /api/v1/skills/stats
```

**响应 `200`**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `total_skills` | int | 技能总数 |
| `active_skills` | int | `active` 状态的技能数 |
| `deprecated_skills` | int | `deprecated` 状态的技能数 |
| `total_versions` | int | 版本记录总数 |
| `total_audits` | int | 审计记录总数 |
| `total_feedback` | int | 反馈记录总数 |
| `feedback_success_rate` | float | 全局反馈成功率（0~1） |

```json
{
  "total_skills": 12,
  "active_skills": 10,
  "deprecated_skills": 2,
  "total_versions": 37,
  "total_audits": 29,
  "total_feedback": 156,
  "feedback_success_rate": 0.9358974358974358
}
```

---

## 7. 运维接口 (Operations)

### 7.1 存活探针

```
GET /health
```

**响应 `200`**

```json
{ "status": "healthy", "service": "skillhub" }
```

只表示进程存活，不检查外部依赖；**不参与限流**。

### 7.2 就绪探针

```
GET /ready
```

依次检查 PostgreSQL、Redis、Qdrant。

**响应 `200`**

```json
{
  "status": "ready",
  "checks": { "postgres": true, "redis": true, "qdrant": true }
}
```

任一依赖不可用时 `status` 变为 `degraded`，对应的 check 为 `false`。
**不参与限流**。

### 7.3 Prometheus 指标

```
GET /metrics
```

返回 Prometheus 文本格式（`text/plain; version=0.0.4`）。**不参与限流**。

| 指标 | 类型 | 标签 | 说明 |
| --- | --- | --- | --- |
| `skillhub_retrieve_qps` | Counter | — | 检索请求总数 |
| `skillhub_retrieve_latency_seconds` | Histogram | — | 检索耗时（桶：0.05~5.0s） |
| `skillhub_embedding_latency_seconds` | Histogram | — | Embedding 耗时（桶：0.05~2.5s） |
| `skillhub_update_total` | Counter | `status` | 写操作计数（`success` / `skipped`） |
| `skillhub_cache_hit_rate` | Gauge | `level` | 缓存命中标记（`l1_l2`） |
| `skillhub_circuit_breaker_state` | Gauge | `service` | 熔断器状态（`0` 关闭 / `0.5` 半开 / `1` 打开） |
| `skillhub_dead_letter_total` | Counter | `skill_id` | 死信队列累计条目数 |
| `skillhub_dead_letter_alert_threshold` | Gauge | — | 死信告警阈值（已声明，暂未由业务写入） |

---

## 8. 接口速查表 (Quick Reference)

| 方法 | 路径 | 请求体 | 查询参数 | 成功码 | 写鉴权 |
| --- | --- | --- | --- | --- | --- |
| `PUT` | `/api/v1/skills/{skill_id}` | `SkillRegisterRequest` | — | 200 | ✅ |
| `GET` | `/api/v1/skills/{skill_id}` | — | — | 200 | — |
| `GET` | `/api/v1/skills/` | — | `status` `tag` `offset` `limit` | 200 | — |
| `DELETE` | `/api/v1/skills/{skill_id}` | — | — | 200 | ✅ |
| `POST` | `/api/v1/skills/retrieve` | `RetrieveRequest` | — | 200 | — |
| `POST` | `/api/v1/skills/feedback` | `FeedbackRequest` | — | 201 | ✅ |
| `POST` | `/api/v1/skills/{skill_id}/rollback` | `RollbackRequest` | — | 200 | ✅ |
| `GET` | `/api/v1/skills/stats` | — | — | 200 | — |
| `GET` | `/api/v1/skills/{skill_id}/versions` | — | `limit` | 200 | — |
| `GET` | `/api/v1/skills/{skill_id}/audits` | — | `limit` | 200 | — |
| `GET` | `/api/v1/skills/{skill_id}/feedback` | — | — | 200 | — |
| `GET` | `/health` | — | — | 200 | — |
| `GET` | `/ready` | — | — | 200 | — |
| `GET` | `/metrics` | — | — | 200 | — |

> 「写鉴权」列标 ✅ 的接口在配置了 `SKILLHUB_ADMIN_API_KEY` 时需要携带 `X-API-Key` 头。

---

## 9. 相关文档

- [ARCHITECTURE.md](ARCHITECTURE.md) —— 架构与一致性模型
- [OPERATIONS.md](OPERATIONS.md) —— 指标、告警与排障
- [DEVELOPMENT.md](DEVELOPMENT.md) —— 本地开发与调试技巧

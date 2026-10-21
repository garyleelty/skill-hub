# Changelog

本文件记录 SkillHub 的版本变更。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [1.1.0] - 2026-10-21

v1.1.0 是一次「把 v1.0 真正跑通」的完成性发布：修复了若干在真实依赖版本下会直接崩溃或失效的
运行时缺陷，补齐了反馈闭环与查询接口，并把工程化（测试、CI、文档、部署）补全。

### 修复（运行时缺陷）

- **Qdrant 检索彻底不可用**：`qdrant-client` 1.18 已移除 `AsyncQdrantClient.search()`，原实现会直接
  抛 `AttributeError`。改为 `query_points()`，并保留对旧版客户端 `search()` 的兼容回退。
- **Qdrant point id 非法**：Qdrant 只接受 UUID / 无符号整数，原实现直接把业务 `skill_id`
  （如 `weather-query`）当作 point id 写入。改为 `uuid5` 确定性映射（`point_id_for_skill()`），
  原始 `skill_id` 仍保留在 payload 中。
- **标签过滤路径整条失效**：`MatchValue(any=[...])` 在 1.18 会抛 `ValidationError`（`MatchValue` 只有
  `value` 字段），改为 `MatchAny(any=[...])`。
- **分布式锁从不释放**：写操作使用 `SET NX EX` 加锁后没有释放，同一技能会被锁住整个 TTL，
  后续并发更新全部失败。改为 `client.lock()` + `finally` 中 `release()`，并保留重试与指数退避。
- **缓存失效会清空整个 Redis**：`invalidate_l2()` 无 pattern 时调用 `flushdb()`，会连同限流计数器
  等其它业务数据一起删除。改为「无 pattern 不做任何事、有 pattern 只删匹配 key」。
- **缓存失效范围过大**：`invalidate_skill_cache()` 之前会清空整个 L1 缓存；改为按 skill 精确失效
  （新增 cache key ↔ skill 映射）。
- **缓存失效从未生效**：`routes.py` 与 `worker.py` 中 4 处 `invalidate_skill_cache(...)` 漏了 `await`，
  协程从未被执行。已修复。
- **限流几乎不生效**：滑动窗口用 `str(current_time)` 作为 ZSET member，同一秒内的请求会被合并成
  一个 member，计数严重偏低。改为每请求唯一 member，并补上 `X-RateLimit-*` 响应头。
- **Python 3.12 废弃告警**：`datetime.utcnow()` 全部替换为语义等价的 `utcnow()`（naive UTC）。

### 新增

- **反馈闭环**：`skill_feedback` 表与 `002_skill_feedback` 迁移；`POST /api/v1/skills/feedback` 真正落库
  并返回 201；`GET /api/v1/skills/{skill_id}/feedback` 返回反馈聚合。
- **反馈加权排序**：检索结果按 `similarity_score += feedback_boost × success_rate` 加权并重排，
  任何异常均 fail-open（返回未加权结果）。
- **查询接口**：`GET /api/v1/skills/stats`、`GET /api/v1/skills/{skill_id}/versions`、
  `GET /api/v1/skills/{skill_id}/audits`；列表接口返回 `{data, total, offset, limit}` 信封。
- **写入鉴权**：新增 `src/skillhub/auth.py`，`SKILLHUB_ADMIN_API_KEY` 非空时写接口要求 `X-API-Key`
  请求头（未配置时保持开放，便于本地开发）。
- **跨副本缓存失效**：`pg_notify` 回调改为异步版本 `on_skill_changed_async()`，同时失效 L1 与 L2。
- **配置项**：`SKILLHUB_CORS_ORIGINS`、`SKILLHUB_CORS_ALLOW_CREDENTIALS`、`SKILLHUB_ADMIN_API_KEY`、
  `SKILLHUB_QDRANT_API_KEY`、`SKILLHUB_QDRANT_TIMEOUT_SECONDS`、`SKILLHUB_EMBEDDING_TIMEOUT_SECONDS`、
  `SKILLHUB_DISTRIBUTED_LOCK_RETRY_TIMES`、`SKILLHUB_DISTRIBUTED_LOCK_RETRY_DELAY`、
  `SKILLHUB_FEEDBACK_BOOST`、`SKILLHUB_COMPENSATION_INTERVAL_SECONDS`、
  `SKILLHUB_COMPENSATION_MAX_RETRIES`、`SKILLHUB_AUTO_CREATE_COLLECTION`。
- **演示数据脚本**：`scripts/seed_demo_skills.py` 注册 3 个演示 Skill 并做一次检索验证。

### 工程化

- **测试**：从 45 个提升到 169 个单元 / 集成测试，全部基于内存替身（`tests/fakes.py`），
  不依赖外部服务即可运行；新增 `tests/test_api_e2e.py`（HTTP 全链路）与 `tests/test_openapi.py`
  （OpenAPI 契约防漂移）。
- **CI**：`.github/workflows/ci.yml`（ruff → mypy → pytest → docker build）。
- **打包**：`pyproject.toml` 增加 `pythonpath = ["src"]`（无需 pip install 即可跑测试）、
  wheel 显式包含 alembic 模板；新增 `Makefile`（install/dev/test/lint/typecheck/migrate/docker-*）。
- **部署**：Dockerfile 改为多阶段构建 + 非 root 运行 + HEALTHCHECK + 启动前执行 `alembic upgrade head`；
  `docker-compose.yml` 增加 `migrate` 一次性服务与 Qdrant 健康检查；`deploy/nginx.conf` 补齐
  `/ready`、`/metrics`、代理超时与 gzip。
- **文档**：新增 `README.md`（中英双语）、`docs/ARCHITECTURE.md`、`docs/API.md`、
  `docs/OPERATIONS.md`、`docs/DEVELOPMENT.md`，以及 MIT `LICENSE`。

### 兼容性

- 破坏性变更：`qdrant-client` 需要 ≥ 1.12（使用 `query_points`）；旧的 `search()` 路径仍保留兼容回退。
- 破坏性变更：Qdrant 中已有点位的 id 由业务 `skill_id` 改为 uuid5 映射，升级后需要重新同步向量
  （执行一次全量 `PUT` 或重建 collection）。

## [1.0.0] - 2026-05-26

- SkillHub 语义路由引擎 v1.0：技能注册 / 更新 / 回滚 / 废弃、语义检索、两级缓存、
  分布式锁、pg_notify 跨副本失效、向量同步补偿循环与死信队列、Prometheus 指标、Redis 滑动窗口限流。

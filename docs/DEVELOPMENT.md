# SkillHub 开发指南 (Development Guide)

> 面向参与 SkillHub 开发的工程师。涵盖本地环境、代码结构、测试指南、编码约定与发布流程。

---

## 目录

1. [环境准备](#1-环境准备)
2. [日常开发循环](#2-日常开发循环)
3. [代码结构](#3-代码结构)
4. [测试指南](#4-测试指南)
5. [编码约定](#5-编码约定)
6. [调试技巧](#6-调试技巧)
7. [数据库迁移开发](#7-数据库迁移开发)
8. [发布流程](#8-发布流程)
9. [相关文档](#9-相关文档)

---

## 1. 环境准备

### 1.1 前置条件

| 依赖 | 版本 | 用途 |
| --- | --- | --- |
| Python | ≥ 3.11 | 运行服务与测试（项目使用 `X \| None` 语法与 `asyncio.Task` 等新特性） |
| Docker + Compose v2 | 任意近期版本 | 启动 PostgreSQL / Redis / Qdrant，以及完整部署 |
| make | 任意 | 任务入口（也可直接用等价命令） |

### 1.2 安装

```bash
git clone https://github.com/garyleelty/skill-hub.git
cd skill-hub

python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

pip install -e ".[dev]"            # 运行时依赖 + pytest / ruff / mypy
```

> 项目采用 `src` 布局，`src/skillhub/` 是真正的包目录。`pyproject.toml` 里配置了
> `pythonpath = ["src"]`，因此 **pytest 无需安装项目即可运行**；
> `make` 的所有 Python 命令也通过 `PYTHONPATH=src` 解析包。

### 1.3 依赖服务

```bash
# 只起中间件（本地跑服务时用）
docker compose up -d postgres redis qdrant

# 或者起全套（含 API 与 Nginx）
docker compose up -d
```

| 服务 | 端口 | 说明 |
| --- | --- | --- |
| PostgreSQL 15 | 5432 | `skillhub` / `skillhub` / `skillhub` |
| Redis 7 | 6379 | db 0 |
| Qdrant | 6333（HTTP）/ 6334（gRPC） | collection `skills` |

### 1.4 环境变量

```bash
cp .env.example .env
```

至少需要设置：

```dotenv
SKILLHUB_OPENAI_API_KEY=sk-...
```

没有有效的 API Key 时，检索会降级为 PostgreSQL 关键词兜底（仍能返回结果，
但 `similarity_score` 为 `0.0`）。

`.env` 会被两处读取：pydantic-settings（本地运行）与 docker compose（容器运行）。
`.env` 不在版本控制内（见 `.gitignore`）。

---

## 2. 日常开发循环

```bash
make dev        # 热重载启动，http://127.0.0.1:8000
```

热重载基于 uvicorn 的 `--reload`，改代码即生效；`src/skillhub/` 下的任何文件变化都会触发重启。

| 任务 | 命令 | 等价命令 |
| --- | --- | --- |
| 启动开发服务器 | `make dev` | `uvicorn skillhub.main:app --reload --host 0.0.0.0 --port 8000` |
| 生产模式启动 | `make run` | `uvicorn skillhub.main:app --host 0.0.0.0 --port 8000 --workers 1` |
| 跑测试 | `make test` | `PYTHONPATH=src python -m pytest -q` |
| 跑测试 + 覆盖率 | `make test-cov` | `pytest --cov=src/skillhub --cov-report=term-missing --cov-report=html` |
| 静态检查 | `make lint` | `ruff check src tests` |
| 类型检查 | `make typecheck` | `mypy src` |
| 格式化 | `make format` | `ruff format src tests && ruff check --fix src tests` |
| 应用迁移 | `make migrate` | `alembic upgrade head` |
| 新建迁移 | `make revision m="..."` | `alembic revision -m "..."` |
| 注册演示数据 | `make seed` | `python scripts/seed_demo_skills.py --base-url http://127.0.0.1:8000` |
| 查看全部命令 | `make help` | — |

> `make format` 会**改写文件**。提交前请先 `git diff` 确认改动范围。
> 注意：仓库当前并未完全遵循 `ruff format` 的排版风格，因此 CI 只跑 `ruff check`，
> 不跑 `ruff format --check`。

### 2.1 演示数据

服务启动后，用仓库自带的脚本注册一组演示 Skill 并做一次检索验证：

```bash
python scripts/seed_demo_skills.py --base-url http://127.0.0.1:8000
```

脚本会依次 `PUT` 三个演示技能（`weather-query`、`pdf-extract`、`sql-explain`），
然后调用 `POST /api/v1/skills/retrieve` 验证链路。

> 新注册的技能需要等补偿循环（默认 30s 一轮）完成向量同步后才能被语义检索命中；
> 脚本第一次运行可能提示"无匹配结果"，稍后重试即可。

---

## 3. 代码结构

### 3.1 目录树

```
src/skillhub/
├── main.py          # FastAPI 装配、lifespan、/health、/ready、/metrics
├── routes.py        # HTTP 路由层
├── schemas.py       # Pydantic 请求 / 响应模型
├── service.py       # 领域服务
├── models.py        # SQLAlchemy ORM 模型
├── database.py      # 异步引擎与会话工厂
├── cache.py         # L1 / L2 缓存
├── redis.py         # Redis 客户端与分布式锁
├── qdrant.py        # 向量库
├── embedding.py     # OpenAI Embedding 与熔断器
├── worker.py        # 补偿循环与检索服务
├── notify.py        # pg_notify 监听
├── middleware.py    # 限流中间件
├── metrics.py       # 指标定义
├── auth.py          # 写入鉴权
└── alembic/         # 迁移
```

### 3.2 分层与依赖方向

```
        HTTP 请求
            │
            ▼
  ┌───────────────────┐
  │ middleware.py      │  限流（Redis 滑动窗口）
  │ routes.py          │  参数校验、锁、错误码、通知
  └─────────┬─────────┘
            ▼
  ┌───────────────────┐
  │ service.py         │  领域规则（版本、审计、状态机）
  │ worker.py          │  后台任务、检索编排
  └─────────┬─────────┘
            ▼
  ┌───────────────────┐
  │ cache.py           │  两级缓存
  │ redis.py / qdrant.py / embedding.py / database.py   │  基础设施
  └───────────────────┘
```

**依赖只能向下**：`routes` → `service` → 基础设施。基础设施层不得反向 import 路由层。

### 3.3 关键约定

| 约定 | 说明 |
| --- | --- |
| **单例客户端** | Redis / Qdrant 客户端都是模块级单例 + 惰性创建（`get_redis()` / `get_qdrant()`），关闭在 lifespan 收尾时统一执行 |
| **会话管理** | Web 请求用 `Depends(get_db)`；后台任务用 `get_session_factory()` **自己开 session**，避免长事务与 session 过期 |
| **配置读取** | 一律通过 `get_settings()`（带 `lru_cache`），不要在模块顶层读配置 |
| **导入位置** | 存在循环导入风险的模块（如 `worker.py` 引用 `cache.py`）使用**函数内延迟导入** |
| **异常处理** | 基础设施层捕获异常并降级/记日志；只有路由层把异常翻译成 HTTP 状态码 |

### 3.4 新增一个接口的步骤

1. 在 `schemas.py` 定义请求 / 响应模型；
2. 在 `service.py` 实现领域逻辑（需要事务就用 `db` 依赖 + `commit`）；
3. 在 `routes.py` 加路由（写操作要加分布式锁，成功后发布通知 + 失效缓存）；
4. 在 `tests/test_api_e2e.py` 补端到端用例；
5. 更新 [docs/API.md](API.md)；
6. 跑 `make lint typecheck test`。

---

## 4. 测试指南

### 4.1 运行

```bash
make test                                     # 全部
make test-cov                                 # 带覆盖率
PYTHONPATH=src python -m pytest -q tests/test_api_e2e.py      # 单个文件
PYTHONPATH=src python -m pytest -q -k "retrieve"              # 按名字过滤
PYTHONPATH=src python -m pytest -q -x --lf                    # 失败即停 + 只跑上次失败的
```

### 4.2 测试布局

| 文件 | 覆盖内容 |
| --- | --- |
| `tests/conftest.py` | 公共夹具：配置隔离、内存替身注入、FastAPI 测试客户端 |
| `tests/fakes.py` | `FakeSession` / `FakeRedis` / `FakeQdrant` 及数据构造函数 |
| `tests/test_api_e2e.py` | 端到端 HTTP 链路（路由 → 服务 → 缓存 → 检索 → 响应） |
| `tests/test_api_rate_limit.py`、`tests/test_rate_limit.py` | 限流中间件与响应头 |
| `tests/test_auth.py` | `X-API-Key` 校验 |
| `tests/test_cache.py`、`tests/test_cache_threadsafety.py`、`tests/test_cache_invalidation.py` | 两级缓存、并发安全、精确失效 |
| `tests/test_circuit_breaker_redis.py` | 熔断器状态机 |
| `tests/test_database_cleanup.py` | 连接池释放 |
| `tests/test_dead_letter_alert.py` | 死信告警与指标 |
| `tests/test_embedding.py` | Embedding 调用与熔断 |
| `tests/test_lock_retry.py` | 分布式锁重试与释放 |
| `tests/test_notify.py` | `pg_notify` 回调分发 |
| `tests/test_openapi.py` | OpenAPI schema 契约 |
| `tests/test_qdrant_config.py`、`tests/test_qdrant_points.py` | Qdrant 客户端配置与 point id 映射 |
| `tests/test_schemas.py` | Pydantic 模型校验 |
| `tests/test_service.py` | 领域服务（注册/更新/回滚） |
| `tests/test_version_increment.py` | 语义化版本递增 |
| `tests/test_worker_session.py` | 后台任务的事话管理 |

### 4.3 核心思想：测试不依赖外部服务

**所有测试都在纯进程内运行**，不连接真实的 PostgreSQL / Redis / Qdrant / OpenAI。
`tests/fakes.py` 提供内存替身：

| 替身 | 模拟对象 | 关键能力 |
| --- | --- | --- |
| `FakeSession` | SQLAlchemy `AsyncSession` | 按顺序返回预置结果 |
| `FakeRedis` | `redis.asyncio.Redis` | `get/set/setex/delete/scan_iter/publish`、pipeline、`lock()` |
| `FakeQdrant` | `AsyncQdrantClient` | `get_collections` / `create_collection` / `upsert` / `query_points` / `search` |

`conftest.py` 的 `patched_clients` 夹具会把这些替身注入到**所有**引用了
`get_redis` / `get_qdrant` 的模块（`redis` / `cache` / `middleware` / `routes` / `qdrant`）——
因为 `from x import y` 会在导入时绑定名字，只 patch 一处是不够的。

`client` 夹具通过 `app.dependency_overrides[get_db]` 替换数据库依赖，
并且**刻意不使用** `with TestClient(app)`，以免触发 lifespan 去连真实的 PostgreSQL / Qdrant。

### 4.4 写测试的约定

- 夹具 `settings` 提供测试配置；`_isolate_settings` 是 autouse 的，会清掉所有
  `SKILLHUB_*` 环境变量并清空 `get_settings` 缓存，**避免本机 `.env` 干扰测试**；
- 需要改配置时用 `monkeypatch.setenv("SKILLHUB_XXX", "...")` + `get_settings.cache_clear()`；
- 断言行为，不要断言实现细节；
- 新增接口务必在 `tests/test_api_e2e.py` 补一条端到端用例。

### 4.5 CI

`.github/workflows/ci.yml` 有四个 job：

| Job | 命令 |
| --- | --- |
| `lint` | `ruff check src tests` |
| `typecheck` | `mypy src` |
| `test` | `pytest`（`PYTHONPATH=src`，带覆盖率） |
| `docker` | `docker build` |

推送到 `main` / `master` 或发起 PR 时触发；`concurrency` 配置会让同一分支的新推送
自动取消仍在运行的旧任务。

---

## 5. 编码约定

### 5.1 通用

- Python ≥ 3.11，使用 `from __future__ import annotations` + PEP 604 联合类型（`str | None`）；
- 全部公共函数、类、模块都要有 docstring，**中文优先**（与现有代码保持一致）；
- 行宽 100（ruff `line-length = 100`）；
- 导入顺序由 ruff 的 `I` 规则自动整理（标准库 → 第三方 → 本地）。

### 5.2 命名

| 对象 | 约定 | 示例 |
| --- | --- | --- |
| 模块 / 函数 / 变量 | `snake_case` | `invalidate_skill_cache` |
| 类 | `PascalCase` | `SkillService`、`RateLimitMiddleware` |
| 常量 | `UPPER_SNAKE` | `MAX_PAGE_SIZE`、`RATE_LIMIT_WINDOW_SECONDS` |
| Pydantic 模型 | `PascalCase`，请求以 `Request` 结尾、响应以 `Response` / `Info` / `Summary` 结尾 | `SkillRegisterRequest`、`FeedbackSummary` |
| 环境变量 | `SKILLHUB_` + 字段名大写 | `SKILLHUB_CACHE_TTL_SECONDS` |

### 5.3 异步与并发

- 一律使用 `async` / `await`，不要在事件循环里调用阻塞函数；
- 涉及外部资源的长耗时操作（Embedding、Qdrant）必须设置超时；
- 共享的可变状态（LRU 缓存、映射表）必须用 `asyncio.Lock` 保护；
- 后台循环用 `asyncio.create_task()` 启动，并在 lifespan 退出时 `cancel()`。

### 5.4 错误处理

| 层级 | 策略 |
| --- | --- |
| 基础设施（Redis / Qdrant / OpenAI） | 捕获异常 → 记 WARNING → 降级或返回 `None`，**不要让异常冒泡** |
| 服务层 | 让异常冒泡，由路由层翻译成 HTTP 状态码 |
| 路由层 | 捕获异常 → `HTTPException`；写操作失败必须 `db.rollback()` |
| 写操作 | 事务边界清晰：要么 `commit()`，要么 `rollback()` |

> 已知的例外：限流中间件在 Redis 异常时**失败开放**（放行请求），这是刻意的可用性取舍。

### 5.5 类型标注

- 现有代码尚未全面补齐类型标注，因此 `mypy` 采用**放宽后的**配置
  （关闭 `disallow_untyped_defs` 等 strict 开关），但仍然报告真实的类型错误；
- 新增代码建议补齐标注；涉及第三方类型存根的问题（`qdrant-client`、`pydantic-settings`）
  在 `pyproject.toml` 的 `[[tool.mypy.overrides]]` 中按模块豁免，并写明原因；
- 提交前必须让 `make typecheck` 通过。

### 5.6 注释

- 注释解释**为什么**，不解释**做了什么**；
- 中文注释与英文 docstring 混用时保持一致：现有代码以中文为主；
- 不要提交注释掉的死代码。

---

## 6. 调试技巧

### 6.1 常用命令

```bash
# 跟踪某个技能的全部日志
docker compose logs -f skillhub-api | grep weather-query

# 查看检索降级
docker compose logs skillhub-api | grep -i "falling back"

# 查看向量同步
docker compose logs skillhub-api | grep -i "sync\|audit"

# 查看熔断器
docker compose logs skillhub-api | grep -i "circuit breaker"

# 实时看指标
watch -n 1 'curl -s http://127.0.0.1:8000/metrics | grep -E "skillhub_(retrieve_qps|cache_hit_rate|circuit_breaker_state)"'
```

### 6.2 打开 SQL echo

```bash
SKILLHUB_DEBUG=true PYTHONPATH=src python -m uvicorn skillhub.main:app --reload
```

`SKILLHUB_DEBUG=true` 会打开 SQLAlchemy 的 `echo` 与 DEBUG 级日志。

### 6.3 在 Python 里直接调用

```python
import asyncio
from skillhub.service import SkillService
from skillhub.database import get_session_factory
from skillhub.schemas import SkillManifest, InvocationConfig

async def main():
    factory = get_session_factory()
    async with factory() as session:
        service = SkillService(session)
        manifest = SkillManifest(
            name="调试用技能",
            description="用于本地调试",
            invocation=InvocationConfig(url="https://example.com"),
        )
        print(await service.register_or_update("debug-skill", manifest))
        await session.commit()

asyncio.run(main())
```

### 6.4 交互式文档

服务启动后访问 `http://127.0.0.1:8000/docs`（Swagger UI）或 `/redoc`。

---

## 7. 数据库迁移开发

### 7.1 目录

```
src/skillhub/alembic/
├── env.py                     # 迁移环境（从 get_settings() 读数据库连接串）
├── script.py.mako             # 迁移脚本模板
└── versions/
    ├── 001_initial_schema.py
    └── 002_skill_feedback.py
```

`alembic.ini` 的 `script_location = src/skillhub/alembic` 是**相对于工作目录**的路径，
所以所有 alembic 命令都必须在项目根目录执行。

### 7.2 新建迁移

```bash
make revision m="add skill_tags table"
# 或
alembic revision -m "add skill_tags table"
```

生成的文件在 `src/skillhub/alembic/versions/`，需要：

1. 写 `upgrade()`：使用 `op.create_table` / `op.add_column` 等；
2. 写 `downgrade()`：**必须写**，用于回滚；
3. 大表变更考虑锁表时间（加列务必带默认值或可空）；
4. 更新 `alembic.ini` 不需要——版本链由 `revision` / `down_revision` 字段维护。

### 7.3 注意事项

- 迁移脚本会被 `mypy` 排除（`pyproject.toml` 的 `exclude`），不会参与类型检查；
- 迁移文件会随 wheel 一起分发（`[tool.hatch.build] artifacts` 声明了 `script.py.mako`）；
- **不要**在迁移里删除 `trg_skills_changes` 触发器——跨副本缓存失效依赖它；
- 生产环境的迁移由 `docker-compose.yml` 的 `migrate` 一次性服务执行，
  API 容器不会自己跑迁移（避免多副本争抢 DDL 锁）。

---

## 8. 发布流程

### 8.1 版本号

版本号在 `pyproject.toml` 的 `version` 字段（当前 `1.1.0`）。
发布时同步更新：

- `pyproject.toml` → `version`
- `CHANGELOG.md` → 新增版本条目
- `src/skillhub/main.py` → FastAPI 的 `version`（OpenAPI 文档里展示的版本）

### 8.2 步骤

```bash
# 1. 确认工作区干净、测试通过
make lint typecheck test
git status

# 2. 更新版本号与 CHANGELOG
#    pyproject.toml: version = "x.y.z"

# 3. 打标签
git tag -a v1.2.0 -m "Release v1.2.0"
git push origin main --tags
```

### 8.3 部署

```bash
# 1. 构建镜像
make docker-build                      # skillhub:latest
#    或带版本号
docker build -t registry.example.com/skillhub:v1.2.0 .

# 2. 备份数据库（见 OPERATIONS.md）
docker compose exec -T postgres pg_dump -U skillhub -d skillhub -Fc > backup.dump

# 3. 执行迁移（一次性服务）
docker compose run --rm migrate

# 4. 滚动更新 API
docker compose up -d --scale skillhub-api=3

# 5. 验证
curl -s http://127.0.0.1/ready | python -m json.tool
curl -s http://127.0.0.1/metrics | grep skillhub
```

### 8.4 回滚

```bash
# 1. 回退到上一个镜像
docker compose up -d --no-deps --scale skillhub-api=3 skillhub-api   # 使用上一个 tag

# 2. 如果迁移不可逆，需要回退数据库
docker compose exec -T postgres pg_restore -U skillhub -d skillhub --clean < backup.dump
```

### 8.5 发布检查清单

- [ ] `make lint typecheck test` 全绿
- [ ] CI 四个 job 全绿
- [ ] `alembic current` 与预期一致
- [ ] `CHANGELOG.md` 与 `pyproject.toml` 版本号一致
- [ ] 镜像能构建（CI 的 `docker` job 会验证）
- [ ] 数据库已备份
- [ ] 迁移的 `downgrade()` 可用
- [ ] 新增 / 变更的配置项已同步到 `.env.example` 与 [docs/API.md](API.md)
- [ ] 新增 / 变更的接口已同步到 [docs/API.md](API.md)

---

## 9. 相关文档

- [ARCHITECTURE.md](ARCHITECTURE.md) —— 架构、数据模型、一致性模型
- [API.md](API.md) —— 接口参考
- [OPERATIONS.md](OPERATIONS.md) —— 运维手册与排障
- [README.md](../README.md) —— 项目总览

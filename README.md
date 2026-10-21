# SkillHub

> **语义路由引擎 —— 让 LLM Agent 按"意思"找到并调用正确的 Skill。**
> Semantic routing engine that lets LLM agents find and invoke the right skill *by meaning*.

[中文](#中文) · [English](#english)

---

# 中文

## 1. 这是什么

SkillHub 是一个高可用的 **LLM Agent Skill 路由网关**。它把"一个 Agent 该调用哪个能力"这件事
从字符串匹配升级成语义匹配：

- Agent 用自然语言描述需求（"帮我把这个 PDF 里的表格抽出来"）；
- SkillHub 把这句话向量化，在 Qdrant 中做余弦相似度检索；
- 返回最匹配的若干 Skill 及其调用契约（`invocation` + `input_schema`），Agent 拿到即可执行。

SkillHub 负责**技能的注册、版本、审计、回滚与检索**，但**不执行**技能本身——
技能的真正执行发生在 Skill manifest 里声明的下游服务（HTTP 调用）。

**技术栈**：FastAPI · PostgreSQL · Redis · Qdrant · OpenAI Embeddings · SQLAlchemy 2.x (async) · Prometheus

## 2. 核心特性

| 特性 | 说明 |
| --- | --- |
| **语义检索** | 文本 → Embedding → Qdrant 余弦相似度检索，支持 `tags` 过滤；Embedding 或 Qdrant 故障时自动降级为 PostgreSQL 关键词兜底 |
| **两级缓存** | L1 进程内 LRU（零网络开销）+ L2 Redis（跨副本共享）；缓存 key 与 Skill 的映射关系被显式登记，技能更新时**只**失效相关条目 |
| **版本与审计** | 每次写入都产生 `skill_versions`（完整 manifest 快照）与 `skill_update_audits`（操作人、前后版本、原因） |
| **一键回滚** | `POST /api/v1/skills/{id}/rollback` 把技能恢复到任一历史版本，同样留下审计记录 |
| **最终一致的向量同步** | 写操作先落 PostgreSQL 事务，审计行标记 `pending`；向量在后台异步同步，失败进入补偿循环，超过重试上限进入**死信队列**并告警 |
| **跨副本缓存失效** | PostgreSQL 触发器 + `pg_notify` + Redis Pub/Sub，多副本部署时任一实例的写入都会让其它实例失效缓存 |
| **反馈闭环** | 技能执行结果回流到 `skill_feedback`，正向反馈成功率会给检索结果加权（`similarity_score += feedback_boost × success_rate`）并重新排序 |
| **可观测性** | 内置 Prometheus 指标、存活/就绪探针、结构化日志 |
| **多层限流** | 应用内 Redis 滑动窗口限流（返回 `X-RateLimit-*` 头）+ Nginx 侧检索接口限流 |

## 3. 架构

```
                              ┌──────────────────────────┐
   LLM Agent / 客户端  ──────▶│  Nginx                   │
   (HTTP / JSON)              │  · 检索接口限流          │
                              │  · gzip 压缩             │
                              │  · 代理超时              │
                              └────────────┬─────────────┘
                                           │
                              ┌────────────▼─────────────┐
                              │      SkillHub API        │
                              │      (FastAPI, N 副本)    │
                              │ ┌───────────────────────┐ │
                              │ │ 路由层 routes.py      │ │
                              │ │  限流 / CORS 中间件   │ │
                              │ ├───────────────────────┤ │
                              │ │ 服务层 service.py     │ │
                              │ │  注册/版本/审计/回滚  │ │
                              │ │  统计/反馈聚合        │ │
                              │ ├───────────────────────┤ │
                              │ │ 缓存层 cache.py      │ │
                              │ │  L1 LRU → L2 Redis   │ │
                              │ ├───────────────────────┤ │
                              │ │ 后台任务 worker.py   │ │
                              │ │  补偿循环 / 向量同步  │ │
                              │ └───────────────────────┘ │
                              └──┬────────┬────────┬──────┘
                                 │        │        │
              ┌──────────────────┘        │        └───────────────┐
              ▼                           ▼                        ▼
   ┌────────────────────┐      ┌────────────────┐      ┌────────────────────┐
   │    PostgreSQL      │      │     Redis      │      │       Qdrant      │
   │    ★ 系统真源       │      │  L2 缓存        │      │    向量库          │
   │  skills            │      │  分布式锁       │      │  collection=skills │
   │  skill_versions    │      │  变更通知       │      │  1536 维余弦相似度 │
   │  skill_update_audits│     │  限流计数器     │      │                    │
   │  skill_feedback    │      └────────────────┘      └────────────────────┘
   └────────────────────┘                 ▲                        ▲
              │                           │                        │
              │  写入事务                  │                        │ Embedding
              ▼  (审计行 = pending)        │ pg_notify / Pub/Sub    ▼
   ┌────────────────────┐                 │  跨副本缓存失效   ┌────────────────────┐
   │  补偿循环 (30s)     │◀───────────────┴────────────────────│  OpenAI           │
   │  pending → synced   │            失败重试 → 死信队列      │  Embedding API   │
   └────────────────────┘                                      └────────────────────┘
```

**写入路径（最终一致）**

```
PUT /api/v1/skills/{id}
   └─▶ 分布式锁 (Redis, skill_update_lock:{id})
        └─▶ PostgreSQL 事务：skills + skill_versions + skill_update_audits(vector_sync_status=pending)
             └─▶ 提交事务 ──▶ 发布变更通知 ──▶ 失效相关缓存
                  └─▶ [异步] 向量同步：Embedding → Qdrant upsert
                       ├─ 成功 → audit.vector_sync_status = synced
                       └─ 失败 → 补偿循环重试 (每 30s)
                                    ├─ 重试 < 3 次 → partial
                                    └─ 重试 ≥ 3 次 → dead_letter（告警 + 指标）
```

**检索路径**

```
POST /api/v1/skills/retrieve
   └─▶ L1 LRU 命中？ ──是──▶ 返回
         │否
         ▼
       L2 Redis 命中？ ──是──▶ 回填 L1 ──▶ 返回
         │否
         ▼
       Embedding 缓存命中？ ──否──▶ 调 OpenAI Embedding（熔断器保护）
         │                                        │失败
         ▼                                        ▼
       Qdrant 向量检索 ──────────────▶ 失败：PostgreSQL 关键词兜底
         │
         ▼
       反馈加权（feedback_boost × 成功率）→ 重新排序 → 写入 L1/L2
```

## 4. 快速开始

### 4.1 Docker Compose（推荐）

前置条件：Docker + Docker Compose v2。

```bash
# 1. 准备环境变量
cp .env.example .env
#    至少要填写 SKILLHUB_OPENAI_API_KEY

# 2. 启动全套依赖（PostgreSQL / Redis / Qdrant / migrate / API / Nginx）
docker compose up -d

# 3. 观察启动日志（migrate 完成后 API 才会启动）
docker compose logs -f migrate skillhub-api

# 4. 验证
curl http://127.0.0.1/health
curl http://127.0.0.1/ready
```

> `docker-compose.yml` 中的 `migrate` 是一次性服务：它负责执行 `alembic upgrade head`，
> 成功之后 `skillhub-api` 才会被拉起。API 容器本身的 entrypoint 也会执行迁移，
> 但在 compose 中被显式跳过，避免多副本同时争抢 DDL 锁。

注册演示数据并做一次检索验证：

```bash
python scripts/seed_demo_skills.py --base-url http://127.0.0.1:8000
```

### 4.2 本地开发

前置条件：Python 3.11+。

```bash
# 1. 虚拟环境
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# 2. 依赖服务（只起中间件，不起 API）
docker compose up -d postgres redis qdrant

# 3. 环境变量
cp .env.example .env      # 填入 SKILLHUB_OPENAI_API_KEY

# 4. 建表
make migrate              # 等价于 alembic upgrade head

# 5. 启动（热重载）
make dev                  # http://127.0.0.1:8000
```

其它常用命令：

```bash
make test                 # 单元测试
make lint                 # ruff 静态检查
make typecheck            # mypy 类型检查
make seed                 # 注册演示 Skill
make help                 # 查看所有目标
```

## 5. API 一览

所有业务接口都在 `/api/v1/skills` 前缀下。完整说明见 [docs/API.md](docs/API.md)。

| 方法 | 路径 | 说明 | 状态码 |
| --- | --- | --- | --- |
| `PUT` | `/api/v1/skills/{skill_id}` | 注册或更新 Skill（幂等，带版本递增） | 200 |
| `GET` | `/api/v1/skills/{skill_id}` | 查询单个 Skill（含已废弃） | 200 / 404 |
| `GET` | `/api/v1/skills/` | 分页列出 Skill，支持 `status` / `tag` 过滤 | 200 |
| `DELETE` | `/api/v1/skills/{skill_id}` | 下线 Skill（软删除 + 清理向量） | 200 / 404 |
| `POST` | `/api/v1/skills/retrieve` | 语义检索，返回 Top-K 匹配 | 200 |
| `POST` | `/api/v1/skills/feedback` | 提交一次技能执行反馈 | 201 |
| `POST` | `/api/v1/skills/{skill_id}/rollback` | 回滚到指定历史版本 | 200 / 404 |
| `GET` | `/api/v1/skills/stats` | 全局统计（技能/版本/审计/反馈） | 200 |
| `GET` | `/api/v1/skills/{skill_id}/versions` | 版本历史 | 200 / 404 |
| `GET` | `/api/v1/skills/{skill_id}/audits` | 更新审计记录 | 200 / 404 |
| `GET` | `/api/v1/skills/{skill_id}/feedback` | 反馈聚合（总数/成功数/成功率） | 200 / 404 |
| `GET` | `/health` | 存活探针 | 200 |
| `GET` | `/ready` | 就绪探针（检查 PG / Redis / Qdrant） | 200 |
| `GET` | `/metrics` | Prometheus 指标 | 200 |

> 配置了 `SKILLHUB_ADMIN_API_KEY` 后，**写接口**（`PUT` 注册/更新、`POST` 反馈、`POST` 回滚、
> `DELETE` 下线）必须携带 `X-API-Key` 头，否则返回 `401`；读接口不受影响。

最小示例：

```bash
# 注册
curl -X PUT http://127.0.0.1:8000/api/v1/skills/weather-query \
  -H 'Content-Type: application/json' \
  -d '{
    "manifest": {
      "name": "天气查询",
      "description": "查询指定城市在指定日期的天气状况。",
      "trigger_phrases": ["今天天气怎么样", "北京天气"],
      "tags": ["weather"],
      "invocation": {
        "type": "http",
        "url": "https://api.example.com/weather",
        "method": "POST",
        "headers": {"Content-Type": "application/json"}
      },
      "input_schema": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"]
      }
    },
    "change_reason": "初始化",
    "force_update": false
  }'

# 检索
curl -X POST http://127.0.0.1:8000/api/v1/skills/retrieve \
  -H 'Content-Type: application/json' \
  -d '{"query": "北京今天天气怎么样", "top_k": 3, "request_id": "req-1"}'
```

## 6. 配置项

所有配置项都是环境变量，统一使用 `SKILLHUB_` 前缀（定义见 `src/skillhub/config.py`），
也可以写进项目根目录的 `.env` 文件。完整模板见 [.env.example](.env.example)。

### 应用

| 环境变量 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `SKILLHUB_APP_NAME` | str | `SkillHub` | 服务名，显示在 OpenAPI 标题中 |
| `SKILLHUB_DEBUG` | bool | `false` | 调试模式：打开 SQL echo 与 DEBUG 日志，生产环境务必关闭 |
| `SKILLHUB_ENVIRONMENT` | str | `development` | 运行环境标识 |

### 存储

| 环境变量 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `SKILLHUB_DATABASE_URL` | str | `postgresql+asyncpg://skillhub:skillhub@localhost:5432/skillhub` | PostgreSQL 连接串（系统真源） |
| `SKILLHUB_REDIS_URL` | str | `redis://localhost:6379/0` | Redis 连接串（缓存 / 锁 / 通知） |
| `SKILLHUB_QDRANT_URL` | str | `http://localhost:6333` | Qdrant 服务地址 |
| `SKILLHUB_QDRANT_COLLECTION` | str | `skills` | 存放 Skill 向量的 collection 名 |
| `SKILLHUB_QDRANT_VECTOR_DIMENSION` | int | `1536` | 向量维度，必须与 Embedding 模型一致 |
| `SKILLHUB_QDRANT_API_KEY` | str | `""` | Qdrant API Key（Cloud 托管版需要） |
| `SKILLHUB_QDRANT_TIMEOUT_SECONDS` | float | `10.0` | Qdrant 请求超时（秒） |

### Embedding

| 环境变量 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `SKILLHUB_OPENAI_API_KEY` | str | `""` | OpenAI API Key，缺省时检索降级为关键词兜底 |
| `SKILLHUB_OPENAI_EMBEDDING_MODEL` | str | `text-embedding-ada-002` | Embedding 模型，切换时需同步调整向量维度 |
| `SKILLHUB_OPENAI_BASE_URL` | str \| None | `None` | 自定义 API 基址（兼容 Azure / 网关） |
| `SKILLHUB_EMBEDDING_TIMEOUT_SECONDS` | float | `30.0` | Embedding 请求超时（秒） |

### 缓存与分布式锁

| 环境变量 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `SKILLHUB_CACHE_TTL_SECONDS` | int | `60` | L2（Redis）缓存过期时间（秒） |
| `SKILLHUB_LRU_CACHE_MAX_SIZE` | int | `1024` | L1（进程内 LRU）条目上限 |
| `SKILLHUB_DISTRIBUTED_LOCK_TIMEOUT` | int | `10` | 分布式锁持有超时（秒），超时自动释放 |
| `SKILLHUB_DISTRIBUTED_LOCK_RETRY_TIMES` | int | `3` | 获取锁的重试次数 |
| `SKILLHUB_DISTRIBUTED_LOCK_RETRY_DELAY` | float | `0.1` | 重试间隔基数（秒），实际按指数退避递增 |

### 检索

| 环境变量 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `SKILLHUB_RETRIEVE_DEFAULT_TOP_K` | int | `3` | 未指定 `top_k` 时的默认召回数量 |
| `SKILLHUB_RETRIEVE_MAX_TOP_K` | int | `20` | `top_k` 上限，超出会被截断 |

### 熔断器

| 环境变量 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `SKILLHUB_CIRCUIT_BREAKER_THRESHOLD` | int | `5` | 连续失败多少次后打开熔断器 |
| `SKILLHUB_CIRCUIT_BREAKER_TIMEOUT` | int | `30` | 打开后多少秒进入半开状态（秒） |

### 限流

| 环境变量 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `SKILLHUB_RATE_LIMIT_PER_MINUTE` | int | `100` | 每个 IP 每分钟允许的请求数 |
| `SKILLHUB_RATE_LIMIT_BURST` | int | `20` | 突发额度，允许短时超出上面的配额 |

### 跨域与鉴权

| 环境变量 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `SKILLHUB_CORS_ORIGINS` | list[str] | `["*"]` | 允许的来源（JSON 数组格式），生产环境请收敛 |
| `SKILLHUB_CORS_ALLOW_CREDENTIALS` | bool | `false` | 是否允许携带凭证；开启时 `CORS_ORIGINS` 不能是 `["*"]` |
| `SKILLHUB_ADMIN_API_KEY` | str | `""` | 写入鉴权 Key；留空表示不开启 |

> 写入鉴权的生效方式：设置 `SKILLHUB_ADMIN_API_KEY` 后，
> **写接口**（`PUT /api/v1/skills/{id}`、`POST /api/v1/skills/{id}/rollback`、
> `DELETE /api/v1/skills/{id}`、`POST /api/v1/skills/feedback`）
> 必须携带 `X-API-Key` 头且与配置值一致，否则返回 `401`
> （body 为 `{"detail": "Invalid or missing API key"}`，并带 `WWW-Authenticate: X-API-Key` 头）；
> 读接口（所有 `GET` 接口以及 `POST /api/v1/skills/retrieve`）不受鉴权保护。
> 留空则完全不鉴权，方便本地开发。

### 反馈闭环与补偿

| 环境变量 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `SKILLHUB_FEEDBACK_BOOST` | float | `0.05` | 正向反馈对相似度分数的最大加成 |
| `SKILLHUB_COMPENSATION_INTERVAL_SECONDS` | int | `30` | 补偿循环执行间隔（秒） |
| `SKILLHUB_COMPENSATION_MAX_RETRIES` | int | `3` | 向量同步失败的最大重试次数，超过后进入死信队列 |
| `SKILLHUB_AUTO_CREATE_COLLECTION` | bool | `true` | 启动时若 collection 不存在是否自动创建 |

## 7. Makefile 命令

`make help` 是默认目标，会列出全部可用命令。

| 目标 | 说明 |
| --- | --- |
| `make help` | 显示所有目标（默认） |
| `make install` | 安装运行时依赖 |
| `make install-dev` | 以可编辑模式安装项目与开发依赖 |
| `make dev` | 启动开发服务器（热重载） |
| `make run` | 以生产模式启动服务（单 worker） |
| `make test` | 运行单元测试 |
| `make test-cov` | 运行单元测试并生成覆盖率报告（终端 + HTML） |
| `make lint` | 静态检查（ruff） |
| `make format` | 自动格式化并修复可自动修复的问题（**会改写文件**） |
| `make typecheck` | 类型检查（mypy） |
| `make migrate` | 应用数据库迁移到最新版本 |
| `make revision m="..."` | 创建新的数据库迁移 |
| `make seed` | 向运行中的服务注册演示 Skill |
| `make docker-build` | 构建 Docker 镜像 |
| `make docker-up` | 启动 docker compose 服务 |
| `make docker-down` | 停止并移除 docker compose 服务 |
| `make clean` | 清理构建产物与缓存 |

所有 Python 命令都通过 `PYTHONPATH=src` 解析 `src/skillhub`，**无需先把项目安装进虚拟环境**。

## 8. 测试与质量

```bash
make test        # pytest
make test-cov    # pytest + 覆盖率
make lint        # ruff check src tests
make typecheck   # mypy src
```

CI（`.github/workflows/ci.yml`）包含四个 job：

| Job | 内容 |
| --- | --- |
| `lint` | `ruff check src tests` |
| `typecheck` | `mypy src` |
| `test` | `pytest`（带 `PYTHONPATH=src` 与覆盖率） |
| `docker` | `docker build` 镜像构建验证 |

测试不依赖真实的 PostgreSQL / Redis / Qdrant / OpenAI：`tests/fakes.py` 提供了
内存版替身，端到端接口测试 `tests/test_api_e2e.py` 走通了完整的 HTTP 链路。

## 9. 部署

### 容器镜像

`Dockerfile` 是多阶段构建：

- **builder** 阶段把项目打成 wheel（含 `skillhub/alembic` 迁移脚本）；
- **runtime** 阶段只安装 wheel，以非 root 用户 `skillhub` 运行；
- `HEALTHCHECK` 每 30s 请求一次 `/health`；
- entrypoint 先执行 `alembic upgrade head`，再拉起 uvicorn。

```bash
make docker-build                 # 或 docker build -t skillhub:latest .
docker run --rm -p 8000:8000 --env-file .env skillhub:latest
```

用 `docker run <image> <cmd>` 可以覆盖默认命令（此时**不会**执行迁移）：

```bash
docker run --rm -p 8000:8000 --env-file .env skillhub:latest \
  uvicorn skillhub.main:app --host 0.0.0.0 --port 8000
```

### 编排

`docker-compose.yml` 提供：PostgreSQL、Redis、Qdrant、一次性 `migrate` 服务、
3 副本 `skillhub-api`、Nginx 反向代理。

```bash
docker compose up -d      # 启动
docker compose ps         # 查看状态
docker compose logs -f    # 查看日志
docker compose down       # 停止（保留数据卷）
docker compose down -v    # 停止并删除数据卷（会丢数据）
```

### 生产注意事项

- `SKILLHUB_DEBUG=false`，`SKILLHUB_CORS_ORIGINS` 收敛为具体域名；
- 配置 `SKILLHUB_ADMIN_API_KEY`（或在网关层加鉴权）；
- Prometheus 抓取 `/metrics`，Nginx 的 `/ready` 用于就绪探针；
- 数据库备份见 [docs/OPERATIONS.md](docs/OPERATIONS.md#8-备份与恢复)；
- 扩容：API 无状态，直接加副本即可（缓存通过 Redis 与 `pg_notify` 保持一致）。

## 10. 项目结构

```
skill-hub/
├── src/
│   ├── skillhub/
│   │   ├── main.py          # FastAPI 装配、lifespan、/health、/ready、/metrics
│   │   ├── routes.py        # HTTP 路由层（11 个业务接口）
│   │   ├── schemas.py       # Pydantic 请求 / 响应模型
│   │   ├── service.py       # 领域服务：注册、版本、审计、回滚、统计、反馈
│   │   ├── models.py        # SQLAlchemy ORM 模型（4 张表）
│   │   ├── database.py      # 异步引擎与会话工厂
│   │   ├── cache.py         # L1 LRU + L2 Redis 两级缓存与失效
│   │   ├── redis.py         # Redis 客户端、带重试的分布式锁
│   │   ├── qdrant.py        # 向量库读写与检索
│   │   ├── embedding.py     # OpenAI Embedding + 熔断器
│   │   ├── worker.py        # 补偿循环、检索服务、反馈加权
│   │   ├── notify.py        # pg_notify 监听与回调分发
│   │   ├── middleware.py    # Redis 滑动窗口限流中间件
│   │   ├── metrics.py       # Prometheus 指标定义与死信告警
│   │   ├── auth.py          # 写入鉴权（X-API-Key）
│   │   └── alembic/         # 数据库迁移（versions/ + script.py.mako）
│   └── __init__.py
├── tests/                   # pytest 测试（含内存替身 fakes.py）
├── scripts/
│   └── seed_demo_skills.py  # 演示数据注册脚本
├── deploy/
│   └── nginx.conf           # 反向代理：限流、gzip、超时
├── docs/
│   ├── ARCHITECTURE.md      # 架构、数据模型、一致性模型
│   ├── API.md               # 接口参考与 curl 示例
│   ├── OPERATIONS.md        # 运维手册（指标、死信、熔断、备份、排障）
│   └── DEVELOPMENT.md       # 开发指南（环境、约定、发布流程）
├── .github/workflows/ci.yml # CI：lint / typecheck / test / docker build
├── Dockerfile               # 多阶段构建
├── docker-compose.yml       # 本地与单机编排
├── alembic.ini              # 迁移配置
├── pyproject.toml           # 依赖、ruff / mypy / pytest 配置
├── Makefile                 # 常用任务入口
└── .env.example             # 全量环境变量模板
```

## 11. 文档

| 文档 | 内容 |
| --- | --- |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 组件划分、请求流转、数据模型、一致性模型、两级缓存、故障模式、扩容模型 |
| [docs/API.md](docs/API.md) | 全部接口的请求/响应契约与 curl 示例 |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | 指标、死信队列、熔断器、缓存失效、迁移、备份恢复、扩容、排障手册 |
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | 本地环境、代码结构、测试指南、编码约定、发布流程 |

## 12. 项目状态

当前是 **v1.1 完整版**：语义路由引擎 + 反馈闭环 + 运维体系已齐备，
包含完整的 API、迁移、两级缓存、补偿机制、指标暴露与 CI 流水线。
后续规划方向：更细粒度的权限模型、多租户隔离、检索质量评估基准。

## 13. 许可证

[MIT](LICENSE) © 2026 garyleelty

---

# English

## 1. What is SkillHub

SkillHub is a highly available **semantic routing gateway for LLM agent skills**.
It turns "which capability should this agent call?" from a string-matching problem
into a semantic one:

- The agent describes what it needs in natural language ("extract the table from this PDF");
- SkillHub embeds the query and runs a cosine-similarity search in Qdrant;
- It returns the best-matching skills together with their invocation contract
  (`invocation` + `input_schema`), ready to be executed.

SkillHub owns the **registry**: registration, versioning, auditing, rollback and retrieval.
It does **not** execute skills — execution happens in the downstream service declared
by the skill's manifest (an HTTP call).

**Stack**: FastAPI · PostgreSQL · Redis · Qdrant · OpenAI Embeddings · SQLAlchemy 2.x (async) · Prometheus

## 2. Feature highlights

| Feature | Description |
| --- | --- |
| **Semantic retrieval** | Text → embedding → Qdrant cosine search with optional `tags` filter; automatically degrades to a PostgreSQL keyword fallback when embeddings or Qdrant are unavailable |
| **Two-tier cache** | In-process L1 LRU (zero network cost) + shared L2 Redis; the cache-key ↔ skill mapping is tracked explicitly so a skill update only invalidates the entries that matter |
| **Versioning & audit trail** | Every write produces a `skill_versions` row (full manifest snapshot) and a `skill_update_audits` row (operator, previous/next version, reason) |
| **One-step rollback** | `POST /api/v1/skills/{id}/rollback` restores any historical version, leaving an audit record behind |
| **Eventually consistent vector sync** | Writes commit in PostgreSQL first, with the audit row marked `pending`; vectors are synced in the background, failures enter a compensation loop and, past the retry limit, a **dead-letter queue** with an alert |
| **Cross-replica cache invalidation** | A PostgreSQL trigger + `pg_notify` + Redis Pub/Sub — a write on any replica invalidates the caches of all the others |
| **Feedback loop** | Execution results flow back into `skill_feedback`; a positive success rate boosts and re-ranks retrieval results (`similarity_score += feedback_boost × success_rate`) |
| **Observability** | Built-in Prometheus metrics, liveness/readiness probes, structured logs |
| **Layered rate limiting** | In-app Redis sliding window (returns `X-RateLimit-*` headers) plus Nginx-side limiting on the retrieve endpoint |

## 3. Architecture

```
                              ┌──────────────────────────┐
   LLM Agent / client  ──────▶│  Nginx                   │
   (HTTP / JSON)              │  · retrieve rate limit   │
                              │  · gzip                  │
                              │  · proxy timeouts        │
                              └────────────┬─────────────┘
                                           │
                              ┌────────────▼─────────────┐
                              │      SkillHub API        │
                              │      (FastAPI, N pods)    │
                              │ ┌───────────────────────┐ │
                              │ │ routes.py             │ │
                              │ │  rate limit / CORS    │ │
                              │ ├───────────────────────┤ │
                              │ │ service.py            │ │
                              │ │  register/version/    │ │
                              │ │  audit/rollback/stats │ │
                              │ ├───────────────────────┤ │
                              │ │ cache.py              │ │
                              │ │  L1 LRU → L2 Redis    │ │
                              │ ├───────────────────────┤ │
                              │ │ worker.py             │ │
                              │ │  compensation / sync  │ │
                              │ └───────────────────────┘ │
                              └──┬────────┬────────┬──────┘
                                 │        │        │
              ┌──────────────────┘        │        └───────────────┐
              ▼                           ▼                        ▼
   ┌────────────────────┐      ┌────────────────┐      ┌────────────────────┐
   │    PostgreSQL      │      │     Redis      │      │       Qdrant      │
   │   ★ source of truth│      │  L2 cache       │      │    vector store    │
   │  skills            │      │  locks          │      │  collection=skills │
   │  skill_versions    │      │  notifications  │      │  1536-d cosine     │
   │  skill_update_audits│     │  rate counters  │      │                    │
   │  skill_feedback    │      └────────────────┘      └────────────────────┘
   └────────────────────┘                 ▲                        ▲
              │                           │                        │
              │  write transaction         │ pg_notify / Pub/Sub   │ embeddings
              ▼  (audit row = pending)      │  cross-replica cache  ▼
   ┌────────────────────┐                 │  invalidation  ┌────────────────────┐
   │  compensation loop  │◀────────────────┴────────────────│  OpenAI           │
   │  (every 30s)       │         retry → dead-letter      │  Embedding API   │
   │  pending → synced  │                                  └────────────────────┘
   └────────────────────┘
```

**Write path (eventually consistent)**

```
PUT /api/v1/skills/{id}
   └─▶ distributed lock (Redis, skill_update_lock:{id})
        └─▶ PostgreSQL transaction: skills + skill_versions
             + skill_update_audits(vector_sync_status=pending)
             └─▶ commit ──▶ publish change event ──▶ invalidate related caches
                  └─▶ [async] vector sync: embedding → Qdrant upsert
                       ├─ success → audit.vector_sync_status = synced
                       └─ failure → compensation loop (every 30s)
                                    ├─ retries < 3 → partial
                                    └─ retries ≥ 3 → dead_letter (alert + metric)
```

**Retrieve path**

```
POST /api/v1/skills/retrieve
   └─▶ L1 LRU hit? ──yes──▶ return
         │no
         ▼
       L2 Redis hit? ──yes──▶ backfill L1 ──▶ return
         │no
         ▼
       embedding cached? ──no──▶ call OpenAI embeddings (circuit breaker)
         │                                    │on failure
         ▼                                    ▼
       Qdrant vector search ─────────▶ failure: PostgreSQL keyword fallback
         │
         ▼
       feedback boost (feedback_boost × success rate) → re-rank → store in L1/L2
```

## 4. Quick start

### 4.1 Docker Compose (recommended)

Prerequisites: Docker + Docker Compose v2.

```bash
# 1. Prepare the environment
cp .env.example .env
#    at minimum set SKILLHUB_OPENAI_API_KEY

# 2. Start everything (PostgreSQL / Redis / Qdrant / migrate / API / Nginx)
docker compose up -d

# 3. Watch the startup (the API starts only after migrate succeeds)
docker compose logs -f migrate skillhub-api

# 4. Verify
curl http://127.0.0.1/health
curl http://127.0.0.1/ready
```

> The `migrate` service in `docker-compose.yml` is a one-shot job: it runs
> `alembic upgrade head`, and `skillhub-api` only starts once it succeeds.
> The image entrypoint also runs migrations, but compose explicitly skips that
> step so that multiple replicas never race on the DDL lock.

Seed demo data and run a retrieval round-trip:

```bash
python scripts/seed_demo_skills.py --base-url http://127.0.0.1:8000
```

### 4.2 Local development

Prerequisites: Python 3.11+.

```bash
# 1. Virtual environment
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# 2. Backing services (middlewares only, no API)
docker compose up -d postgres redis qdrant

# 3. Environment
cp .env.example .env      # set SKILLHUB_OPENAI_API_KEY

# 4. Schema
make migrate              # same as: alembic upgrade head

# 5. Run with hot reload
make dev                  # http://127.0.0.1:8000
```

Other common commands:

```bash
make test                 # unit tests
make lint                 # ruff
make typecheck            # mypy
make seed                 # register demo skills
make help                 # list every target
```

## 5. API overview

All business endpoints live under `/api/v1/skills`. See [docs/API.md](docs/API.md) for the full reference.

| Method | Path | Description | Status |
| --- | --- | --- | --- |
| `PUT` | `/api/v1/skills/{skill_id}` | Register or update a skill (idempotent, bumps the version) | 200 |
| `GET` | `/api/v1/skills/{skill_id}` | Fetch a single skill (including deprecated ones) | 200 / 404 |
| `GET` | `/api/v1/skills/` | Paginated skill list, filterable by `status` / `tag` | 200 |
| `DELETE` | `/api/v1/skills/{skill_id}` | Deprecate a skill (soft delete + vector cleanup) | 200 / 404 |
| `POST` | `/api/v1/skills/retrieve` | Semantic retrieval, returns the top-K matches | 200 |
| `POST` | `/api/v1/skills/feedback` | Submit the outcome of a skill execution | 201 |
| `POST` | `/api/v1/skills/{skill_id}/rollback` | Roll back to a previous version | 200 / 404 |
| `GET` | `/api/v1/skills/stats` | Global statistics (skills / versions / audits / feedback) | 200 |
| `GET` | `/api/v1/skills/{skill_id}/versions` | Version history | 200 / 404 |
| `GET` | `/api/v1/skills/{skill_id}/audits` | Update audit trail | 200 / 404 |
| `GET` | `/api/v1/skills/{skill_id}/feedback` | Feedback aggregate (total / successes / rate) | 200 / 404 |
| `GET` | `/health` | Liveness probe | 200 |
| `GET` | `/ready` | Readiness probe (PostgreSQL / Redis / Qdrant) | 200 |
| `GET` | `/metrics` | Prometheus metrics | 200 |

> Once `SKILLHUB_ADMIN_API_KEY` is set, the **write endpoints** (`PUT` register/update,
> `POST` feedback, `POST` rollback, `DELETE` deprecate) require an `X-API-Key` header
> and answer `401` without it; read endpoints are unaffected.

Minimal example:

```bash
# Register
curl -X PUT http://127.0.0.1:8000/api/v1/skills/weather-query \
  -H 'Content-Type: application/json' \
  -d '{
    "manifest": {
      "name": "Weather query",
      "description": "Look up the weather for a city on a given date.",
      "trigger_phrases": ["how is the weather today", "weather in Beijing"],
      "tags": ["weather"],
      "invocation": {
        "type": "http",
        "url": "https://api.example.com/weather",
        "method": "POST",
        "headers": {"Content-Type": "application/json"}
      },
      "input_schema": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"]
      }
    },
    "change_reason": "bootstrap",
    "force_update": false
  }'

# Retrieve
curl -X POST http://127.0.0.1:8000/api/v1/skills/retrieve \
  -H 'Content-Type: application/json' \
  -d '{"query": "what is the weather in Beijing today", "top_k": 3, "request_id": "req-1"}'
```

## 6. Configuration

Every setting is an environment variable with the `SKILLHUB_` prefix (defined in
`src/skillhub/config.py`) and can also be placed in a `.env` file at the repository
root. See [.env.example](.env.example) for the annotated template.

### Application

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `SKILLHUB_APP_NAME` | str | `SkillHub` | Service name shown as the OpenAPI title |
| `SKILLHUB_DEBUG` | bool | `false` | Debug mode: SQL echo + DEBUG logs. Keep off in production |
| `SKILLHUB_ENVIRONMENT` | str | `development` | Environment label |

### Storage

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `SKILLHUB_DATABASE_URL` | str | `postgresql+asyncpg://skillhub:skillhub@localhost:5432/skillhub` | PostgreSQL DSN (system of record) |
| `SKILLHUB_REDIS_URL` | str | `redis://localhost:6379/0` | Redis DSN (cache / locks / notifications) |
| `SKILLHUB_QDRANT_URL` | str | `http://localhost:6333` | Qdrant endpoint |
| `SKILLHUB_QDRANT_COLLECTION` | str | `skills` | Collection holding the skill vectors |
| `SKILLHUB_QDRANT_VECTOR_DIMENSION` | int | `1536` | Vector size, must match the embedding model |
| `SKILLHUB_QDRANT_API_KEY` | str | `""` | Qdrant API key (required for Qdrant Cloud) |
| `SKILLHUB_QDRANT_TIMEOUT_SECONDS` | float | `10.0` | Qdrant request timeout in seconds |

### Embedding

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `SKILLHUB_OPENAI_API_KEY` | str | `""` | OpenAI API key; without it retrieval degrades to keyword search |
| `SKILLHUB_OPENAI_EMBEDDING_MODEL` | str | `text-embedding-ada-002` | Embedding model; update the vector size when switching |
| `SKILLHUB_OPENAI_BASE_URL` | str \| None | `None` | Custom API base URL (Azure / gateway compatible) |
| `SKILLHUB_EMBEDDING_TIMEOUT_SECONDS` | float | `30.0` | Embedding request timeout in seconds |

### Cache & distributed locks

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `SKILLHUB_CACHE_TTL_SECONDS` | int | `60` | L2 (Redis) cache TTL in seconds |
| `SKILLHUB_LRU_CACHE_MAX_SIZE` | int | `1024` | L1 (in-process LRU) entry limit |
| `SKILLHUB_DISTRIBUTED_LOCK_TIMEOUT` | int | `10` | Lock lease in seconds; released automatically on expiry |
| `SKILLHUB_DISTRIBUTED_LOCK_RETRY_TIMES` | int | `3` | How many times to retry acquiring a lock |
| `SKILLHUB_DISTRIBUTED_LOCK_RETRY_DELAY` | float | `0.1` | Base retry delay in seconds (exponential backoff) |

### Retrieval

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `SKILLHUB_RETRIEVE_DEFAULT_TOP_K` | int | `3` | Default number of matches when `top_k` is omitted |
| `SKILLHUB_RETRIEVE_MAX_TOP_K` | int | `20` | Upper bound for `top_k`; larger requests are truncated |

### Circuit breaker

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `SKILLHUB_CIRCUIT_BREAKER_THRESHOLD` | int | `5` | Consecutive failures before the breaker opens |
| `SKILLHUB_CIRCUIT_BREAKER_TIMEOUT` | int | `30` | Seconds before an open breaker becomes half-open |

### Rate limiting

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `SKILLHUB_RATE_LIMIT_PER_MINUTE` | int | `100` | Requests allowed per IP per minute |
| `SKILLHUB_RATE_LIMIT_BURST` | int | `20` | Burst allowance on top of the per-minute quota |

### CORS & authentication

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `SKILLHUB_CORS_ORIGINS` | list[str] | `["*"]` | Allowed origins (JSON array); narrow it down in production |
| `SKILLHUB_CORS_ALLOW_CREDENTIALS` | bool | `false` | Allow credentials; `CORS_ORIGINS` cannot be `["*"]` when enabled |
| `SKILLHUB_ADMIN_API_KEY` | str | `""` | Write-path API key; empty means authentication is disabled |

> How the write-path authentication works: once `SKILLHUB_ADMIN_API_KEY` is set,
> the **write endpoints** (`PUT /api/v1/skills/{id}`, `POST /api/v1/skills/{id}/rollback`,
> `DELETE /api/v1/skills/{id}`, `POST /api/v1/skills/feedback`) require an
> `X-API-Key` header whose value matches the configuration, otherwise they return
> `401` with the body `{"detail": "Invalid or missing API key"}` and a
> `WWW-Authenticate: X-API-Key` response header. Read endpoints (every `GET`
> endpoint plus `POST /api/v1/skills/retrieve`) are not protected.
> Leaving the key empty disables authentication entirely, which is convenient
> for local development.

### Feedback loop & compensation

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `SKILLHUB_FEEDBACK_BOOST` | float | `0.05` | Maximum score boost granted by positive feedback |
| `SKILLHUB_COMPENSATION_INTERVAL_SECONDS` | int | `30` | Compensation loop interval in seconds |
| `SKILLHUB_COMPENSATION_MAX_RETRIES` | int | `3` | Retries before a vector sync lands in the dead-letter queue |
| `SKILLHUB_AUTO_CREATE_COLLECTION` | bool | `true` | Create the Qdrant collection at startup if missing |

## 7. Makefile reference

`make help` is the default target and lists every available command.

| Target | Description |
| --- | --- |
| `make help` | Show all targets (default) |
| `make install` | Install runtime dependencies |
| `make install-dev` | Install the project and dev dependencies in editable mode |
| `make dev` | Run the dev server with hot reload |
| `make run` | Run the service in production mode (single worker) |
| `make test` | Run the unit tests |
| `make test-cov` | Run the unit tests with coverage (terminal + HTML) |
| `make lint` | Static analysis (ruff) |
| `make format` | Auto-format and auto-fix (**rewrites files**) |
| `make typecheck` | Type checking (mypy) |
| `make migrate` | Apply database migrations up to head |
| `make revision m="..."` | Create a new migration |
| `make seed` | Register the demo skills against a running instance |
| `make docker-build` | Build the Docker image |
| `make docker-up` | Start the docker compose stack |
| `make docker-down` | Stop the docker compose stack |
| `make clean` | Remove build artefacts and caches |

Every Python command resolves `src/skillhub` through `PYTHONPATH=src`, so the
project **does not need to be installed** into the virtualenv.

## 8. Testing & quality

```bash
make test        # pytest
make test-cov    # pytest + coverage
make lint        # ruff check src tests
make typecheck   # mypy src
```

CI (`.github/workflows/ci.yml`) has four jobs:

| Job | What it does |
| --- | --- |
| `lint` | `ruff check src tests` |
| `typecheck` | `mypy src` |
| `test` | `pytest` (with `PYTHONPATH=src` and coverage) |
| `docker` | `docker build` to verify the image still builds |

The tests never talk to a real PostgreSQL / Redis / Qdrant / OpenAI: `tests/fakes.py`
provides in-memory doubles, and the end-to-end suite `tests/test_api_e2e.py` exercises
the full HTTP path.

## 9. Deployment

### Container image

The `Dockerfile` is a multi-stage build:

- the **builder** stage produces a wheel (including the `skillhub/alembic` migrations);
- the **runtime** stage installs only that wheel and runs as the non-root user `skillhub`;
- a `HEALTHCHECK` hits `/health` every 30s;
- the entrypoint runs `alembic upgrade head` before starting uvicorn.

```bash
make docker-build                 # or: docker build -t skillhub:latest .
docker run --rm -p 8000:8000 --env-file .env skillhub:latest
```

Override the default command with `docker run <image> <cmd>` (this **skips** migrations):

```bash
docker run --rm -p 8000:8000 --env-file .env skillhub:latest \
  uvicorn skillhub.main:app --host 0.0.0.0 --port 8000
```

### Orchestration

`docker-compose.yml` provides PostgreSQL, Redis, Qdrant, a one-shot `migrate` service,
3 replicas of `skillhub-api`, and an Nginx reverse proxy.

```bash
docker compose up -d      # start
docker compose ps         # status
docker compose logs -f    # logs
docker compose down       # stop (keeps the volumes)
docker compose down -v    # stop and delete the volumes (data loss)
```

### Production checklist

- `SKILLHUB_DEBUG=false`; narrow `SKILLHUB_CORS_ORIGINS` to real domains;
- set `SKILLHUB_ADMIN_API_KEY` (or protect the write path at the gateway);
- let Prometheus scrape `/metrics` and use `/ready` as the readiness probe;
- database backups: see [docs/OPERATIONS.md](docs/OPERATIONS.md#8-备份与恢复);
- scaling: the API is stateless, add replicas freely (Redis + `pg_notify` keep the caches consistent).

## 10. Project layout

```
skill-hub/
├── src/
│   ├── skillhub/
│   │   ├── main.py          # FastAPI assembly, lifespan, /health, /ready, /metrics
│   │   ├── routes.py        # HTTP routes (14 endpoints)
│   │   ├── schemas.py       # Pydantic request / response models
│   │   ├── service.py       # Domain service: register, version, audit, rollback, stats, feedback
│   │   ├── models.py        # SQLAlchemy ORM models (4 tables)
│   │   ├── database.py      # Async engine and session factory
│   │   ├── cache.py         # L1 LRU + L2 Redis two-tier cache and invalidation
│   │   ├── redis.py         # Redis client and retrying distributed lock
│   │   ├── qdrant.py        # Vector store reads/writes and search
│   │   ├── embedding.py     # OpenAI embeddings + circuit breaker
│   │   ├── worker.py        # Compensation loop, retrieval service, feedback boost
│   │   ├── notify.py        # pg_notify listener and callback dispatch
│   │   ├── middleware.py    # Redis sliding-window rate-limit middleware
│   │   ├── metrics.py       # Prometheus metric definitions and dead-letter alerts
│   │   ├── auth.py          # Write-path authentication (X-API-Key)
│   │   └── alembic/         # Database migrations (versions/ + script.py.mako)
│   └── __init__.py
├── tests/                   # pytest suite (including the fakes.py doubles)
├── scripts/
│   └── seed_demo_skills.py  # Demo data seeding script
├── deploy/
│   └── nginx.conf           # Reverse proxy: rate limiting, gzip, timeouts
├── docs/
│   ├── ARCHITECTURE.md      # Components, data model, consistency model
│   ├── API.md               # Endpoint reference with curl examples
│   ├── OPERATIONS.md        # Runbook: metrics, dead letters, breaker, backups, troubleshooting
│   └── DEVELOPMENT.md       # Dev guide: environment, conventions, release process
├── .github/workflows/ci.yml # CI: lint / typecheck / test / docker build
├── Dockerfile               # Multi-stage build
├── docker-compose.yml       # Local and single-host orchestration
├── alembic.ini              # Migration configuration
├── pyproject.toml           # Dependencies, ruff / mypy / pytest configuration
├── Makefile                 # Task entry points
└── .env.example             # Annotated template for every setting
```

## 11. Documentation

| Document | Contents |
| --- | --- |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Components, request flow, data model, consistency model, two-tier cache, failure modes, scaling model |
| [docs/API.md](docs/API.md) | Request/response contracts and curl examples for every endpoint |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Runbook: metrics, dead-letter queue, circuit breaker, cache invalidation, migrations, backup/restore, scaling, troubleshooting |
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | Local environment, code layout, testing guide, conventions, release process |

## 12. Project status

The current release is the **complete v1.1**: the semantic routing engine, the feedback
loop and the operational tooling are all in place — full API, migrations, two-tier cache,
compensation loop, metrics exposure and a CI pipeline.
Planned next: a finer-grained permission model, multi-tenancy, and a retrieval quality benchmark.

## 13. License

[MIT](LICENSE) © 2026 garyleelty

# syntax=docker/dockerfile:1
#
# SkillHub —— 多阶段构建
#
#   builder 阶段：把项目打包成 wheel（含 src/skillhub/alembic 迁移脚本）
#   runtime 阶段：只安装 wheel 产物，以非 root 用户运行 uvicorn
#
# 启动时会先执行 `alembic upgrade head`，再拉起 uvicorn：
#   docker run skillhub:latest                      # 默认命令（迁移 + uvicorn）
#   docker run skillhub:latest uvicorn skillhub.main:app --port 9000   # 覆盖默认命令（跳过迁移）

# --------------------------------------------------------------------------
# 构建阶段
# --------------------------------------------------------------------------
FROM python:3.11-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# 部分依赖在安装期需要编译工具链
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md LICENSE ./
COPY src/ src/

RUN python -m pip wheel --wheel-dir /wheels .

# --------------------------------------------------------------------------
# 运行阶段
# --------------------------------------------------------------------------
FROM python:3.11-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# curl 供 HEALTHCHECK 使用；同时创建非 root 用户
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system skillhub \
    && useradd --system --gid skillhub --home-dir /app --shell /usr/sbin/nologin skillhub

COPY --from=builder /wheels /wheels
# 从本地 wheel 目录离线安装，依赖全部由 builder 阶段准备好
RUN python -m pip install --no-cache-dir --no-index --find-links=/wheels skillhub \
    && rm -rf /wheels

# alembic.ini 中的 script_location 指向 src/skillhub/alembic（相对于工作目录），
# 因此迁移脚本需要随源码树一起拷贝到镜像里，`alembic upgrade head` 才能找到它们。
COPY alembic.ini /app/alembic.ini
COPY --from=builder /app/src/skillhub/alembic /app/src/skillhub/alembic

RUN chown -R skillhub:skillhub /app

USER skillhub

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

# 先跑数据库迁移，再启动服务；$@ 来自 CMD，可用 `docker run <image> <cmd>` 覆盖。
ENTRYPOINT ["/bin/sh", "-c", "alembic upgrade head && exec \"$@\"", "--"]
CMD ["uvicorn", "skillhub.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]

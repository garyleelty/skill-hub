from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import text

from skillhub.cache import on_skill_changed_async
from skillhub.config import get_settings
from skillhub.database import close_db
from skillhub.middleware import RateLimitMiddleware
from skillhub.notify import register_listener, start_pg_notify_listener, stop_pg_notify_listener
from skillhub.qdrant import close_qdrant, ensure_collection
from skillhub.redis import close_redis
from skillhub.routes import router
from skillhub.worker import SkillLoader

logger = logging.getLogger(__name__)

#: 应用版本号，与 pyproject.toml / CHANGELOG.md 保持一致
APP_VERSION = "1.1.0"

_loader_task: asyncio.Task | None = None
_notify_task: asyncio.Task | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _loader_task, _notify_task

    settings = get_settings()
    logging.basicConfig(
        level=logging.DEBUG if settings.debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    logger.info("SkillHub starting up (env=%s)", settings.environment)

    try:
        if settings.auto_create_collection:
            await ensure_collection()
            logger.info("Qdrant collection ensured")
        else:
            logger.info(
                "Skipping Qdrant collection creation (auto_create_collection=false)",
            )
    except Exception as e:
        logger.warning("Qdrant collection init failed (will retry on demand): %s", e)

    register_listener(on_skill_changed_async)

    _notify_task = asyncio.create_task(start_pg_notify_listener())
    logger.info("pg_notify listener task created")

    loader = SkillLoader()
    _loader_task = asyncio.create_task(
        loader.run_compensation_loop(interval=settings.compensation_interval_seconds)
    )
    logger.info("SkillLoader compensation loop started")

    yield

    logger.info("SkillHub shutting down")

    if _loader_task:
        _loader_task.cancel()
    if _notify_task:
        _notify_task.cancel()

    await close_db()
    await close_redis()
    await close_qdrant()
    await stop_pg_notify_listener()

    logger.info("SkillHub shutdown complete")


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title=settings.app_name,
        version=APP_VERSION,
        description="SkillHub 语义路由引擎 - 高可用的 LLM Agent Skill 路由网关",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=settings.cors_allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 添加限流中间件
    app.add_middleware(RateLimitMiddleware)

    app.include_router(router)

    # Prometheus 指标端点。
    # 这里刻意不用 app.mount("/metrics", make_asgi_app())：Starlette 的 mount 会把
    # "/metrics" 307 重定向到 "/metrics/"，导致每次抓取都多一次跳转（不跟随重定向的
    # 采集器会直接失败）。直接暴露一个路由返回 exposition 文本更稳。
    @app.get("/metrics", include_in_schema=False)
    async def metrics():
        return Response(
            content=generate_latest(),
            media_type=CONTENT_TYPE_LATEST,
        )

    @app.get("/health")
    async def health_check():
        return {"status": "healthy", "service": "skillhub"}

    @app.get("/ready")
    async def readiness_check():
        checks = {"postgres": False, "redis": False, "qdrant": False}
        try:
            from skillhub.database import get_session_factory
            factory = get_session_factory()
            async with factory() as session:
                await session.execute(text("SELECT 1"))
            checks["postgres"] = True
        except Exception as e:
            logger.warning("PostgreSQL health check failed: %s", e)

        try:
            from skillhub.redis import get_redis
            r = await get_redis()
            await r.ping()
            checks["redis"] = True
        except Exception as e:
            logger.warning("Redis health check failed: %s", e)

        try:
            from skillhub.qdrant import get_qdrant
            client = await get_qdrant()
            await client.get_collections()
            checks["qdrant"] = True
        except Exception as e:
            logger.warning("Qdrant health check failed: %s", e)

        all_healthy = all(checks.values())
        return {
            "status": "ready" if all_healthy else "degraded",
            "checks": checks,
        }

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "skillhub.main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
    )

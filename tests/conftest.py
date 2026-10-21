"""pytest 公共夹具。

所有夹具都不依赖外部服务：PostgreSQL / Redis / Qdrant 均由
:mod:`tests.fakes` 中的替身提供。
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

# 保证 `src` 布局下的包可被直接导入（无需先安装）
SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from skillhub.config import Settings, get_settings  # noqa: E402
from tests.fakes import FakeQdrant, FakeRedis, FakeSession  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """每个测试用例都使用干净的配置，避免本机 .env 干扰。"""
    for key in list(os.environ):
        if key.startswith("SKILLHUB_"):
            monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def settings() -> Settings:
    """测试用配置。"""
    return Settings(
        environment="test",
        debug=True,
        database_url="postgresql+asyncpg://skillhub:skillhub@localhost:5432/skillhub_test",
        redis_url="redis://localhost:6379/15",
        openai_api_key="test-key",
        rate_limit_per_minute=1000,
        rate_limit_burst=100,
    )


@pytest.fixture
def fake_session() -> FakeSession:
    return FakeSession()


@pytest.fixture
def fake_redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def fake_qdrant() -> FakeQdrant:
    return FakeQdrant()


@pytest.fixture
def patched_clients(
    monkeypatch: pytest.MonkeyPatch,
    fake_redis: FakeRedis,
    fake_qdrant: FakeQdrant,
) -> tuple[FakeRedis, FakeQdrant]:
    """把 Redis / Qdrant 客户端替换为内存替身。

    需要覆盖所有 ``from skillhub.redis import get_redis`` 的导入方，
    因为 ``from x import y`` 会在导入时绑定名字。
    """
    from skillhub import cache as cache_module
    from skillhub import middleware as middleware_module
    from skillhub import qdrant as qdrant_module
    from skillhub import redis as redis_module
    from skillhub import routes as routes_module

    async def _fake_get_redis():
        return fake_redis

    async def _fake_get_qdrant():
        return fake_qdrant

    for module in (redis_module, cache_module, middleware_module, routes_module):
        if hasattr(module, "get_redis"):
            monkeypatch.setattr(module, "get_redis", _fake_get_redis)
    if hasattr(qdrant_module, "get_qdrant"):
        monkeypatch.setattr(qdrant_module, "get_qdrant", _fake_get_qdrant)

    return fake_redis, fake_qdrant


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch,
    patched_clients: tuple[FakeRedis, FakeQdrant],
    fake_session: FakeSession,
):
    """FastAPI 测试客户端：替换掉数据库 / Redis / Qdrant 依赖。

    注意：这里刻意不使用 ``with TestClient(app)``，避免触发 lifespan
    （lifespan 会尝试连接真实 PostgreSQL / Qdrant）。
    """
    from fastapi.testclient import TestClient

    from skillhub.database import get_db
    from skillhub.main import create_app

    app = create_app()

    async def _override_get_db():
        yield fake_session

    app.dependency_overrides[get_db] = _override_get_db

    test_client = TestClient(app)
    try:
        yield test_client
    finally:
        app.dependency_overrides.clear()

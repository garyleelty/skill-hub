"""限流中间件回归测试。

覆盖以下真实缺陷：

- 滑动窗口的 member 之前是 ``str(current_time)``，同一秒内的所有请求会合并成
  一个 member，导致限流被严重低估（几乎等于不限流）。
- 响应缺少标准的 ``X-RateLimit-*`` 头。
- Redis 故障时必须 fail-open，不能影响业务请求。
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from skillhub import middleware as middleware_module
from skillhub.middleware import RateLimitMiddleware
from tests.fakes import FakeRedis

FIXED_TIME = 1_700_000_000.0


class FakeClock:
    """可冻结的时钟，保证多个请求落在同一秒内。"""

    def __init__(self, value: float = FIXED_TIME):
        self.value = value

    def time(self) -> float:
        return self.value


@pytest.fixture
def fake_redis_client(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    fake = FakeRedis()

    async def _get_redis():
        return fake

    monkeypatch.setattr(middleware_module, "get_redis", _get_redis)
    return fake


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    clock = FakeClock()
    monkeypatch.setattr(middleware_module, "time", clock)
    return clock


def _build_app(rate_limit: int, burst: int = 1) -> FastAPI:
    """构造带限流中间件的应用。

    生效的窗口上限 = ``rate_limit + burst``（中间件把 burst 作为额外额度）。
    """
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, rate_limit=rate_limit, burst=burst)

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    @app.get("/health")
    async def health():
        return {"status": "healthy"}

    @app.get("/ready")
    async def ready():
        return {"status": "ready"}

    @app.get("/metrics")
    async def metrics():
        return {"metrics": []}

    return app


def _only_zset(fake: FakeRedis) -> dict:
    """返回 fake redis 中唯一的滑动窗口集合。"""
    assert len(fake.zsets) == 1, f"expected exactly one zset, got {fake.zsets}"
    return next(iter(fake.zsets.values()))


class TestSlidingWindowCounting:
    """滑动窗口必须按请求计数，而不是按秒计数。"""

    def test_same_second_requests_use_distinct_members(
        self, fake_redis_client, frozen_clock,
    ):
        """同一秒内的多个请求必须写入不同的 member。"""
        with TestClient(_build_app(rate_limit=10)) as client:
            for _ in range(3):
                resp = client.get("/ping")
                assert resp.status_code == 200

        bucket = _only_zset(fake_redis_client)
        assert len(bucket) == 3, "每个请求都必须占用一个独立的 member"

    def test_same_second_requests_are_counted_against_the_limit(
        self, fake_redis_client, frozen_clock,
    ):
        """限流必须真正生效：窗口上限为 2 时第 3 个请求应被拒绝。"""
        with TestClient(_build_app(rate_limit=1, burst=1)) as client:
            assert client.get("/ping").status_code == 200
            assert client.get("/ping").status_code == 200
            third = client.get("/ping")

        assert third.status_code == 429
        assert third.json()["error"] == "Rate limit exceeded"

    def test_different_seconds_also_count_separately(
        self, fake_redis_client, frozen_clock,
    ):
        """跨秒请求同样各自计数。"""
        with TestClient(_build_app(rate_limit=10)) as client:
            client.get("/ping")
            frozen_clock.value = FIXED_TIME + 1
            client.get("/ping")
            frozen_clock.value = FIXED_TIME + 2
            client.get("/ping")

        bucket = _only_zset(fake_redis_client)
        assert len(bucket) == 3

    def test_window_expiry_removes_old_entries(
        self, fake_redis_client, frozen_clock,
    ):
        """超过窗口时间的请求会被清理，不会无限累积。"""
        with TestClient(_build_app(rate_limit=100)) as client:
            client.get("/ping")
            frozen_clock.value = FIXED_TIME + 120
            client.get("/ping")

        bucket = _only_zset(fake_redis_client)
        assert len(bucket) == 1


class TestRateLimitHeaders:
    """响应必须带上标准的限流头。"""

    def test_headers_present_on_success(self, fake_redis_client, frozen_clock):
        with TestClient(_build_app(rate_limit=10, burst=5)) as client:
            resp = client.get("/ping")

        assert resp.status_code == 200
        assert resp.headers["X-RateLimit-Limit"] == "15"
        assert resp.headers["X-RateLimit-Remaining"] == "14"
        assert int(resp.headers["X-RateLimit-Reset"]) >= 0

    def test_headers_present_on_rejection(self, fake_redis_client, frozen_clock):
        with TestClient(_build_app(rate_limit=1, burst=1)) as client:
            client.get("/ping")
            client.get("/ping")
            resp = client.get("/ping")

        assert resp.status_code == 429
        assert resp.headers["X-RateLimit-Limit"] == "2"
        assert resp.headers["X-RateLimit-Remaining"] == "0"
        assert int(resp.headers["X-RateLimit-Reset"]) >= 0

    def test_remaining_decreases_with_each_request(self, fake_redis_client, frozen_clock):
        with TestClient(_build_app(rate_limit=2, burst=1)) as client:
            first = client.get("/ping")
            second = client.get("/ping")

        assert int(first.headers["X-RateLimit-Remaining"]) == 2
        assert int(second.headers["X-RateLimit-Remaining"]) == 1


class TestFailOpen:
    """Redis 故障时不能阻断业务请求。"""

    def test_request_succeeds_when_redis_is_down(self, monkeypatch):
        async def _boom():
            raise RuntimeError("redis down")

        monkeypatch.setattr(middleware_module, "get_redis", _boom)

        with TestClient(_build_app(rate_limit=1, burst=1)) as client:
            resp = client.get("/ping")

        assert resp.status_code == 200
        assert resp.headers["X-RateLimit-Limit"] == "2"


class TestSkippedPaths:
    """健康检查类端点不参与限流。"""

    @pytest.mark.parametrize("path", ["/health", "/ready", "/metrics"])
    def test_health_endpoints_are_not_rate_limited(
        self, fake_redis_client, frozen_clock, path,
    ):
        with TestClient(_build_app(rate_limit=1)) as client:
            resp = client.get(path)

        assert resp.status_code == 200
        assert fake_redis_client.zsets == {}, "健康检查端点不应写入限流计数"

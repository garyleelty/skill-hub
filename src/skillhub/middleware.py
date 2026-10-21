from __future__ import annotations

import hashlib
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from skillhub.config import get_settings
from skillhub.redis import get_redis

logger = logging.getLogger(__name__)

#: 滑动窗口长度（秒）
RATE_LIMIT_WINDOW_SECONDS = 60

#: 这些端点不参与限流
RATE_LIMIT_SKIP_PATHS = ("/health", "/ready", "/metrics")


class RateLimitMiddleware(BaseHTTPMiddleware):
    """基于 Redis 的滑动窗口限流中间件"""

    def __init__(self, app, rate_limit: int | None = None, burst: int | None = None):
        super().__init__(app)
        settings = get_settings()
        self.rate_limit = rate_limit or settings.rate_limit_per_minute
        self.burst = burst or settings.rate_limit_burst

    @property
    def limit(self) -> int:
        """单个窗口内允许的最大请求数（基础额度 + 突发额度）"""
        return self.rate_limit + self.burst

    async def dispatch(
        self, request: Request, call_next: Callable,
    ) -> Response:
        # 跳过健康检查端点
        if request.url.path in RATE_LIMIT_SKIP_PATHS:
            return await call_next(request)

        client_ip = self._get_client_ip(request)
        key = f"rate_limit:{hashlib.md5(client_ip.encode()).hexdigest()}"
        limit = self.limit

        try:
            allowed, remaining, reset_after = await self._consume_rate_limit(key, limit)
        except Exception as e:
            # 限流出错时记录日志但不阻止请求（fail-open）
            logger.warning("Rate limit check failed: %s", e)
            allowed, remaining, reset_after = True, limit, RATE_LIMIT_WINDOW_SECONDS

        if not allowed:
            logger.warning("Rate limit exceeded for %s", client_ip)
            response = Response(
                content='{"error": "Rate limit exceeded"}',
                status_code=429,
                media_type="application/json",
            )
            self._set_rate_limit_headers(response, limit, 0, reset_after)
            return response

        response = await call_next(request)
        self._set_rate_limit_headers(response, limit, remaining, reset_after)
        return response

    async def _consume_rate_limit(self, key: str, limit: int) -> tuple[bool, int, int]:
        """滑动窗口计数。

        Returns:
            ``(是否放行, 剩余额度, 窗口重置倒计时秒数)``
        """
        client = await get_redis()
        now = time.time()
        current_time = int(now)
        window = RATE_LIMIT_WINDOW_SECONDS

        # 每次请求必须使用唯一的 member：如果 member 是 str(current_time)，
        # 同一秒内的所有请求会合并成一个 member，窗口计数被严重低估。
        member = f"{current_time}-{uuid.uuid4().hex}"

        # 使用 Redis 事务保证原子性
        pipe = client.pipeline()
        pipe.zremrangebyscore(key, 0, current_time - window)
        pipe.zcard(key)
        pipe.zadd(key, {member: now})
        pipe.expire(key, window)
        results = await pipe.execute()

        # zcard 在 zadd 之前执行，因此不含当前请求
        request_count = int(results[1]) if len(results) > 1 else 0

        # burst 允许短期超过限制
        allowed = request_count < limit
        remaining = max(0, limit - request_count - 1) if allowed else 0
        reset_after = await self._reset_after(client, key, now, window)
        return allowed, remaining, reset_after

    async def _reset_after(self, client: Any, key: str, now: float, window: int) -> int:
        """距离窗口释放一个名额还有多少秒。"""
        zrange = getattr(client, "zrange", None)
        if zrange is not None:
            try:
                entries = await zrange(key, 0, 0, withscores=True)
                if entries:
                    oldest = entries[0][1]
                    return max(0, int(round(oldest + window - now)))
            except Exception as e:
                logger.debug("Failed to read oldest rate limit entry: %s", e)
        # 退化方案：按分钟边界估算
        return max(1, int(window - (now % window)))

    async def _check_rate_limit(self, key: str) -> bool:
        """检查并更新限流计数器（兼容旧调用方式，只返回是否放行）"""
        allowed, _, _ = await self._consume_rate_limit(key, self.limit)
        return allowed

    @staticmethod
    def _set_rate_limit_headers(
        response: Response, limit: int, remaining: int, reset_after: int,
    ) -> None:
        """附加标准限流响应头。

        - ``X-RateLimit-Limit``：窗口内允许的最大请求数
        - ``X-RateLimit-Remaining``：窗口内剩余的请求数
        - ``X-RateLimit-Reset``：距离窗口释放一个名额的秒数
        """
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        response.headers["X-RateLimit-Reset"] = str(reset_after)

    def _get_client_ip(self, request: Request) -> str:
        """获取客户端 IP"""
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

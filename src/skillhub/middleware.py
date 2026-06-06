from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from skillhub.config import get_settings
from skillhub.redis import get_redis

logger = logging.getLogger(__name__)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """基于 Redis 的滑动窗口限流中间件"""

    def __init__(self, app, rate_limit: int | None = None, burst: int | None = None):
        super().__init__(app)
        settings = get_settings()
        self.rate_limit = rate_limit or settings.rate_limit_per_minute
        self.burst = burst or settings.rate_limit_burst

    async def dispatch(
        self, request: Request, call_next: Callable,
    ) -> Response:
        # 跳过健康检查端点
        if request.url.path in ("/health", "/ready", "/metrics"):
            return await call_next(request)

        client_ip = self._get_client_ip(request)
        key = f"rate_limit:{hashlib.md5(client_ip.encode()).hexdigest()}"

        try:
            if not await self._check_rate_limit(key):
                logger.warning("Rate limit exceeded for %s", client_ip)
                return Response(
                    content='{"error": "Rate limit exceeded"}',
                    status_code=429,
                    media_type="application/json",
                )
        except Exception as e:
            # 限流出错时记录日志但不阻止请求
            logger.warning("Rate limit check failed: %s", e)

        return await call_next(request)

    async def _check_rate_limit(self, key: str) -> bool:
        """检查并更新限流计数器"""
        redis = await get_redis()
        current_time = int(time.time())
        window = 60  # 60 秒滑动窗口

        # 使用 Redis 事务保证原子性
        pipe = redis.pipeline()
        pipe.zremrangebyscore(key, 0, current_time - window)
        pipe.zcard(key)
        pipe.zadd(key, {str(current_time): current_time})
        pipe.expire(key, window)
        results = await pipe.execute()

        request_count = results[1]

        # burst 允许短期超过限制
        max_allowed = self.rate_limit + self.burst
        return request_count < max_allowed

    def _get_client_ip(self, request: Request) -> str:
        """获取客户端 IP"""
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

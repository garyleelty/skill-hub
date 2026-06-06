from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import redis.asyncio as redis

from skillhub.config import get_settings

logger = logging.getLogger(__name__)

_redis: redis.Redis | None = None


async def get_redis() -> redis.Redis:
    global _redis
    if _redis is None:
        settings = get_settings()
        _redis = redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
        )
    return _redis


async def close_redis():
    global _redis
    if _redis is not None:
        await _redis.close()
        _redis = None


class LockAcquisitionError(Exception):
    """获取锁失败异常"""
    pass


async def get_retry_lock(
    key: str,
    timeout: int | None = None,
    retry_times: int = 3,
    retry_delay: float = 0.1,
) -> AsyncIterator[redis.client.PubSub]:
    """获取带重试机制的分布式锁

    Args:
        key: 锁的 key
        timeout: 锁的超时时间（秒）
        retry_times: 重试次数
        retry_delay: 重试延迟（秒），支持指数退避

    Yields:
        锁对象

    Raises:
        LockAcquisitionError: 获取锁失败
    """
    settings = get_settings()
    effective_timeout = timeout or settings.distributed_lock_timeout
    client = await get_redis()

    lock_key = f"lock:{key}"
    attempt = 0

    while attempt < retry_times:
        try:
            acquired = await client.set(
                lock_key,
                "locked",
                nx=True,
                ex=effective_timeout,
            )
            if acquired:
                logger.debug("Lock acquired on attempt %d: %s", attempt + 1, key)
                yield client
                return
        except Exception as e:
            logger.warning(
                "Lock acquisition attempt %d failed: %s",
                attempt + 1, e,
            )

        attempt += 1
        if attempt < retry_times:
            # 指数退避
            delay = retry_delay * (2 ** (attempt - 1))
            logger.debug(
                "Retrying lock in %.2f seconds (attempt %d/%d)",
                delay, attempt + 1, retry_times,
            )
            await asyncio.sleep(delay)

    raise LockAcquisitionError(
        f"Failed to acquire lock '{key}' after {retry_times} attempts"
    )


@asynccontextmanager
async def distributed_lock(
    key: str,
    timeout: int | None = None,
    retry_times: int = 3,
    retry_delay: float = 0.1,
):
    """分布式锁上下文管理器

    使用示例:
        async with distributed_lock("skill_update_lock:skill-123"):
            # 临界区代码
            pass

    Args:
        key: 锁的 key（不需要加 "lock:" 前缀，函数会自动添加）
        timeout: 锁的超时时间（秒）
        retry_times: 重试次数
        retry_delay: 重试延迟（秒）

    Raises:
        LockAcquisitionError: 获取锁失败
    """
    async for _ in get_retry_lock(
        key,
        timeout=timeout,
        retry_times=retry_times,
        retry_delay=retry_delay,
    ):
        yield

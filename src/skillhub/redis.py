from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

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
    """关闭 Redis 连接。

    redis-py >= 5.0.1 推荐使用 :meth:`aclose`，旧版本只有 :meth:`close`。
    """
    global _redis
    if _redis is not None:
        aclose = getattr(_redis, "aclose", None)
        if aclose is not None:
            await aclose()
        else:
            await _redis.close()
        _redis = None


class LockAcquisitionError(Exception):
    """获取锁失败异常"""


async def _release_lock(lock: Any) -> None:
    """释放锁，失败时只记录日志（锁本身有 TTL，最终一定会过期）。"""
    try:
        await lock.release()
    except Exception as e:
        logger.warning("Failed to release lock '%s': %s", getattr(lock, "name", "?"), e)


@asynccontextmanager
async def _acquire_lock(
    key: str,
    timeout: int | None = None,
    retry_times: int = 3,
    retry_delay: float = 0.1,
):
    """真正负责加锁 / 释放锁的上下文管理器。

    使用 redis-py 的 ``Lock`` 对象（``SET NX EX`` + 唯一 token），并保证在
    ``finally`` 中释放锁。之前的实现只 ``SET NX EX`` 而从不释放，导致一次
    技能更新会把该技能锁住整整一个 TTL 时间（默认 10 秒），后续并发更新全部失败。

    Raises:
        LockAcquisitionError: 重试耗尽后仍无法获取锁
    """
    settings = get_settings()
    effective_timeout = timeout or settings.distributed_lock_timeout
    client = await get_redis()

    lock_key = f"lock:{key}"
    # 单次尝试最多阻塞 retry_delay 秒，避免无限等待
    blocking_timeout = max(retry_delay, 0.01)
    attempt = 0

    while attempt < retry_times:
        lock = client.lock(
            lock_key,
            timeout=effective_timeout,
            blocking_timeout=blocking_timeout,
        )
        try:
            acquired = await lock.acquire(
                blocking=True,
                blocking_timeout=blocking_timeout,
            )
        except Exception as e:
            logger.warning(
                "Lock acquisition attempt %d failed: %s",
                attempt + 1, e,
            )
            acquired = False

        if acquired:
            logger.debug("Lock acquired on attempt %d: %s", attempt + 1, key)
            try:
                yield client
            finally:
                # 无论如何都要释放锁，否则该 key 会被锁住整个 TTL
                await _release_lock(lock)
            return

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


async def get_retry_lock(
    key: str,
    timeout: int | None = None,
    retry_times: int = 3,
    retry_delay: float = 0.1,
) -> AsyncIterator[redis.client.PubSub]:
    """获取带重试机制的分布式锁

    使用 redis-py 的 ``Lock`` 对象（``SET NX EX`` + 唯一 token），并保证在
    ``finally`` 中释放锁。之前的实现只 ``SET NX EX`` 而从不释放，导致一次
    技能更新会把该技能锁住整整一个 TTL 时间（默认 10 秒），后续并发更新全部失败。

    Args:
        key: 锁的 key
        timeout: 锁的超时时间（秒）
        retry_times: 重试次数
        retry_delay: 重试延迟（秒），支持指数退避

    Yields:
        Redis 客户端

    Raises:
        LockAcquisitionError: 获取锁失败
    """
    async with _acquire_lock(
        key,
        timeout=timeout,
        retry_times=retry_times,
        retry_delay=retry_delay,
    ) as client:
        yield client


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

    退出上下文时锁一定会被释放（``finally``），不会把技能锁住整个 TTL。

    Args:
        key: 锁的 key（不需要加 "lock:" 前缀，函数会自动添加）
        timeout: 锁的超时时间（秒）
        retry_times: 重试次数
        retry_delay: 重试延迟（秒）

    Raises:
        LockAcquisitionError: 获取锁失败
    """
    async with _acquire_lock(
        key,
        timeout=timeout,
        retry_times=retry_times,
        retry_delay=retry_delay,
    ) as client:
        yield client

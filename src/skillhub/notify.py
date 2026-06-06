from __future__ import annotations

import asyncio
import inspect
import json
import logging

import asyncpg

from skillhub.config import get_settings

logger = logging.getLogger(__name__)

_listeners: list = []
_pool: asyncpg.Pool | None = None


async def get_notify_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        settings = get_settings()
        dsn = settings.database_url.replace("+asyncpg", "")
        _pool = await asyncpg.create_pool(dsn, min_size=2, max_size=5)
    return _pool


def register_listener(callback):
    _listeners.append(callback)


def unregister_listener(callback):
    """注销指定的监听器"""
    if callback in _listeners:
        _listeners.remove(callback)


async def start_pg_notify_listener():
    pool = await get_notify_pool()
    async with pool.acquire() as conn:
        await conn.add_listener("skills_changes", _on_notify)
        logger.info("pg_notify listener started on channel 'skills_changes'")
        try:
            while True:
                await asyncio.sleep(3600)
        except asyncio.CancelledError:
            logger.info("pg_notify listener stopped")


def _on_notify(connection, pid, channel, payload):
    """pg_notify 回调处理函数

    该函数在 asyncpg 连接的事件循环中被调用。
    它正确处理同步和异步两种类型的回调。
    """
    logger.info("Received pg_notify on '%s': %s", channel, payload)

    try:
        data = json.loads(payload) if payload else {}
    except json.JSONDecodeError:
        data = {"raw": payload}

    for callback in _listeners:
        try:
            if inspect.iscoroutinefunction(callback):
                # 异步回调：在当前事件循环中调度执行
                loop = asyncio.get_running_loop()
                loop.create_task(_safe_call_async(callback, data))
            else:
                # 同步回调：直接调用
                callback(data)
        except Exception:
            logger.exception("Error in pg_notify listener callback")


async def _safe_call_async(callback, data):
    """安全地执行异步回调，捕获异常"""
    try:
        await callback(data)
    except Exception:
        logger.exception("Error in async pg_notify listener callback")


async def stop_pg_notify_listener():
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None

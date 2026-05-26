from __future__ import annotations

import asyncio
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
    logger.info("Received pg_notify on '%s': %s", channel, payload)
    try:
        data = json.loads(payload) if payload else {}
    except json.JSONDecodeError:
        data = {"raw": payload}
    for callback in _listeners:
        try:
            callback(data)
        except Exception:
            logger.exception("Error in pg_notify listener callback")


async def stop_pg_notify_listener():
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None

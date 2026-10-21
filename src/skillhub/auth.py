"""写入鉴权。

SkillHub 的写入接口（注册 / 更新 / 回滚 / 下线）会改变线上路由结果，
因此提供一个可选的 API Key 鉴权：

- ``SKILLHUB_ADMIN_API_KEY`` 为空（默认）→ 不开启鉴权，方便本地开发；
- 非空 → 写操作必须携带 ``X-API-Key`` 头且与配置值一致。

读取接口（检索 / 查询）默认保持开放，可通过路由上的依赖显式开启鉴权。
"""

from __future__ import annotations

import hmac
import logging

from fastapi import Header, HTTPException, status

from skillhub.config import get_settings

logger = logging.getLogger(__name__)

API_KEY_HEADER = "X-API-Key"


def _is_auth_enabled() -> bool:
    return bool(get_settings().admin_api_key)


def verify_api_key(api_key: str | None) -> bool:
    """校验 API Key；未开启鉴权时一律放行。"""
    expected = get_settings().admin_api_key
    if not expected:
        return True
    if not api_key:
        return False
    return hmac.compare_digest(api_key, expected)


async def require_admin_key(
    x_api_key: str | None = Header(default=None, alias=API_KEY_HEADER),
) -> str | None:
    """FastAPI 依赖：写操作鉴权。"""
    if not _is_auth_enabled():
        return x_api_key

    if not verify_api_key(x_api_key):
        logger.warning("Rejected write request with invalid or missing API key")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": API_KEY_HEADER},
        )
    return x_api_key

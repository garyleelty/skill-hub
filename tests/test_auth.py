"""写入鉴权（API Key）测试。"""

from __future__ import annotations

import pytest

from skillhub.auth import API_KEY_HEADER, require_admin_key, verify_api_key


def test_auth_disabled_allows_everything(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SKILLHUB_ADMIN_API_KEY", "")
    from skillhub.config import get_settings

    get_settings.cache_clear()
    assert verify_api_key(None) is True
    assert verify_api_key("anything") is True


def test_auth_enabled_requires_matching_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SKILLHUB_ADMIN_API_KEY", "s3cret")
    from skillhub.config import get_settings

    get_settings.cache_clear()
    assert verify_api_key("s3cret") is True
    assert verify_api_key("wrong") is False
    assert verify_api_key(None) is False


@pytest.mark.asyncio
async def test_require_admin_key_raises_when_missing(monkeypatch: pytest.MonkeyPatch):
    from fastapi import HTTPException

    monkeypatch.setenv("SKILLHUB_ADMIN_API_KEY", "s3cret")
    from skillhub.config import get_settings

    get_settings.cache_clear()

    with pytest.raises(HTTPException) as exc_info:
        await require_admin_key(x_api_key=None)
    assert exc_info.value.status_code == 401
    assert exc_info.value.headers["WWW-Authenticate"] == API_KEY_HEADER

    assert await require_admin_key(x_api_key="s3cret") == "s3cret"


@pytest.mark.asyncio
async def test_require_admin_key_passthrough_when_disabled(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SKILLHUB_ADMIN_API_KEY", "")
    from skillhub.config import get_settings

    get_settings.cache_clear()
    assert await require_admin_key(x_api_key=None) is None

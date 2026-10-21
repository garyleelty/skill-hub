"""Qdrant 相关回归测试。

覆盖以下真实缺陷：

- ``client.search()`` 在 qdrant-client 1.18 中已被移除，必须使用
  ``client.query_points()``（同时保留对旧客户端的兼容分支）。
- Qdrant 的 point id 只能是 UUID / 无符号整数，原始 ``skill_id`` 字符串会直接
  报错，必须映射为确定性 UUID5。
- ``ensure_collection()`` 需要尊重 ``auto_create_collection`` 配置，并在集合已存在
  且向量维度不一致时给出明确的错误日志。
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace

import pytest

from skillhub import qdrant as qdrant_module
from skillhub.config import get_settings
from skillhub.qdrant import (
    ensure_collection,
    hybrid_search,
    point_id_for_skill,
    upsert_skill_vector,
)
from tests.fakes import FakePoint, FakeQdrant


# --------------------------------------------------------------------------- #
# 本模块内的辅助替身
# --------------------------------------------------------------------------- #
class SizedQdrant(FakeQdrant):
    """带集合向量维度的 Qdrant 替身。"""

    def __init__(self, size: int, points: list[FakePoint] | None = None):
        super().__init__(points)
        self._size = size

    async def get_collection(self, collection_name: str):
        return SimpleNamespace(
            config=SimpleNamespace(
                params=SimpleNamespace(
                    vectors=SimpleNamespace(size=self._size),
                ),
            ),
        )


class LegacyQdrant:
    """只实现了旧版 ``search()`` 的 Qdrant 替身（没有 query_points）。"""

    def __init__(self, points: list[FakePoint] | None = None):
        self.points = list(points or [])
        self.calls: list[dict] = []

    async def search(self, **kwargs):
        self.calls.append(kwargs)
        return self.points


@pytest.fixture(autouse=True)
def _reset_qdrant_client():
    """避免测试之间共享全局客户端。"""
    qdrant_module._qdrant_client = None
    yield
    qdrant_module._qdrant_client = None


def _point(skill_id: str, score: float = 0.87) -> FakePoint:
    return FakePoint(
        point_id=point_id_for_skill(skill_id),
        score=score,
        payload={
            "skill_id": skill_id,
            "name": "Weather Query",
            "description": "查询天气信息",
            "tags": ["weather"],
            "invocation": {"type": "http", "url": "https://api.example.com/weather"},
            "input_schema": {"type": "object", "properties": {}},
        },
    )


# --------------------------------------------------------------------------- #
# point id
# --------------------------------------------------------------------------- #
class TestPointIdForSkill:
    """Qdrant point id 必须是合法 UUID。"""

    def test_point_id_is_deterministic(self):
        """同一个 skill_id 永远映射到同一个 point id。"""
        assert point_id_for_skill("weather-query") == point_id_for_skill("weather-query")

    def test_point_id_is_a_valid_uuid(self):
        """point id 必须是合法 UUID，否则 Qdrant 服务端会拒绝写入。"""
        parsed = uuid.UUID(point_id_for_skill("weather-query"))
        assert str(parsed) == point_id_for_skill("weather-query")

    def test_point_id_differs_per_skill(self):
        """不同 skill 映射到不同 point id。"""
        assert point_id_for_skill("skill-a") != point_id_for_skill("skill-b")

    def test_raw_skill_id_is_not_accepted_by_qdrant(self):
        """原始 skill_id 不是合法 UUID —— 这正是需要映射的原因。"""
        with pytest.raises(ValueError):
            uuid.UUID("weather-query")


# --------------------------------------------------------------------------- #
# upsert / delete
# --------------------------------------------------------------------------- #
class TestUpsertAndDelete:
    """写入与删除必须使用同一个确定性 point id。"""

    @pytest.mark.asyncio
    async def test_upsert_uses_uuid_point_id(self, monkeypatch):
        fake = FakeQdrant()
        monkeypatch.setattr(qdrant_module, "get_qdrant", _returning(fake))

        await upsert_skill_vector("weather-query", [0.1, 0.2], {"name": "Weather"})

        assert len(fake.upserts) == 1
        collection, points = fake.upserts[0]
        assert collection == get_settings().qdrant_collection
        assert len(points) == 1
        assert points[0].id == point_id_for_skill("weather-query")
        uuid.UUID(points[0].id)  # 必须是合法 UUID

    @pytest.mark.asyncio
    async def test_upsert_keeps_skill_id_and_tags_in_payload(self, monkeypatch):
        """payload 里必须保留原始 skill_id 与 tags（标签过滤依赖 tags）。"""
        fake = FakeQdrant()
        monkeypatch.setattr(qdrant_module, "get_qdrant", _returning(fake))

        await upsert_skill_vector(
            "weather-query",
            [0.1, 0.2],
            {"name": "Weather", "tags": ["weather", "forecast"]},
        )

        _, points = fake.upserts[0]
        payload = points[0].payload
        assert payload["skill_id"] == "weather-query"
        assert payload["tags"] == ["weather", "forecast"]

    @pytest.mark.asyncio
    async def test_delete_uses_same_uuid_point_id(self, monkeypatch):
        fake = FakeQdrant()
        monkeypatch.setattr(qdrant_module, "get_qdrant", _returning(fake))

        await qdrant_module.delete_skill_vector("weather-query")

        assert len(fake.deletes) == 1
        _, selector = fake.deletes[0]
        assert list(selector.points) == [point_id_for_skill("weather-query")]

    @pytest.mark.asyncio
    async def test_upsert_then_delete_removes_the_point(self, monkeypatch):
        """upsert 写入的 point 必须能被 delete 命中。"""
        fake = FakeQdrant()
        monkeypatch.setattr(qdrant_module, "get_qdrant", _returning(fake))

        await upsert_skill_vector("weather-query", [0.1], {"name": "Weather"})
        await qdrant_module.delete_skill_vector("weather-query")

        assert fake.points == []


# --------------------------------------------------------------------------- #
# 检索
# --------------------------------------------------------------------------- #
class TestHybridSearch:
    """检索必须走 query_points（旧客户端回落到 search）。"""

    @pytest.mark.asyncio
    async def test_uses_query_points_api(self, monkeypatch):
        fake = FakeQdrant(points=[_point("weather-query")])
        monkeypatch.setattr(qdrant_module, "get_qdrant", _returning(fake))

        await hybrid_search([0.1, 0.2], top_k=5)

        assert len(fake.searches) == 1
        call = fake.searches[0]
        assert call["query"] == [0.1, 0.2]
        assert call["limit"] == 5
        assert call["with_payload"] is True
        assert "query_vector" not in call

    @pytest.mark.asyncio
    async def test_returns_similarity_score_from_point(self, monkeypatch):
        fake = FakeQdrant(points=[_point("weather-query", score=0.42)])
        monkeypatch.setattr(qdrant_module, "get_qdrant", _returning(fake))

        matches = await hybrid_search([0.1, 0.2])

        assert len(matches) == 1
        assert matches[0].similarity_score == pytest.approx(0.42)
        assert matches[0].skill_id == "weather-query"

    @pytest.mark.asyncio
    async def test_tag_filter_is_applied(self, monkeypatch):
        fake = FakeQdrant(points=[_point("weather-query")])
        monkeypatch.setattr(qdrant_module, "get_qdrant", _returning(fake))

        await hybrid_search([0.1], top_k=3, tag_filters=["weather"])

        call = fake.searches[0]
        assert call["query_filter"] is not None
        conditions = call["query_filter"].must
        assert conditions[0].key == "tags"

    @pytest.mark.asyncio
    async def test_legacy_client_falls_back_to_search(self, monkeypatch):
        """老版本 qdrant-client 只有 search()，兼容分支必须可用。"""
        legacy = LegacyQdrant(points=[_point("weather-query", score=0.33)])
        monkeypatch.setattr(qdrant_module, "get_qdrant", _returning(legacy))

        matches = await hybrid_search([0.1, 0.2], top_k=2)

        assert len(legacy.calls) == 1
        call = legacy.calls[0]
        assert call["query_vector"] == [0.1, 0.2]
        assert call["limit"] == 2
        assert "query" not in call
        assert len(matches) == 1
        assert matches[0].similarity_score == pytest.approx(0.33)

    @pytest.mark.asyncio
    async def test_search_failure_is_propagated(self, monkeypatch):
        class Boom(FakeQdrant):
            async def query_points(self, **kwargs):
                raise RuntimeError("qdrant down")

        monkeypatch.setattr(qdrant_module, "get_qdrant", _returning(Boom()))

        with pytest.raises(RuntimeError):
            await hybrid_search([0.1])


# --------------------------------------------------------------------------- #
# 集合管理
# --------------------------------------------------------------------------- #
class TestEnsureCollection:
    """ensure_collection 的配置与维度校验。"""

    @pytest.mark.asyncio
    async def test_creates_collection_when_missing(self, monkeypatch):
        fake = FakeQdrant()
        monkeypatch.setattr(qdrant_module, "get_qdrant", _returning(fake))

        await ensure_collection()

        assert [c.name for c in fake.collections] == [get_settings().qdrant_collection]

    @pytest.mark.asyncio
    async def test_skips_creation_when_auto_create_disabled(self, monkeypatch):
        """auto_create_collection=False 时不得创建集合。"""
        monkeypatch.setenv("SKILLHUB_AUTO_CREATE_COLLECTION", "false")
        get_settings.cache_clear()

        fake = FakeQdrant()
        monkeypatch.setattr(qdrant_module, "get_qdrant", _returning(fake))

        await ensure_collection()

        assert fake.collections == []

    @pytest.mark.asyncio
    async def test_logs_error_on_dimension_mismatch(self, monkeypatch, caplog):
        """集合已存在且维度不一致时，必须输出明确的错误日志。"""
        settings = get_settings()
        fake = SizedQdrant(size=settings.qdrant_vector_dimension + 1)
        fake.collections.append(SimpleNamespace(name=settings.qdrant_collection))
        monkeypatch.setattr(qdrant_module, "get_qdrant", _returning(fake))

        with caplog.at_level(logging.ERROR, logger="skillhub.qdrant"):
            await ensure_collection()

        messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert any(settings.qdrant_collection in m for m in messages)
        assert any(str(settings.qdrant_vector_dimension) in m for m in messages)

    @pytest.mark.asyncio
    async def test_no_error_log_when_dimension_matches(self, monkeypatch, caplog):
        settings = get_settings()
        fake = SizedQdrant(size=settings.qdrant_vector_dimension)
        fake.collections.append(SimpleNamespace(name=settings.qdrant_collection))
        monkeypatch.setattr(qdrant_module, "get_qdrant", _returning(fake))

        with caplog.at_level(logging.ERROR, logger="skillhub.qdrant"):
            await ensure_collection()

        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


# --------------------------------------------------------------------------- #
# 客户端构造
# --------------------------------------------------------------------------- #
class TestQdrantClientConstruction:
    """客户端必须带上 api_key 与 timeout。"""

    @pytest.mark.asyncio
    async def test_passes_api_key_and_timeout(self, monkeypatch):
        captured: dict = {}

        class _FakeClient:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        monkeypatch.setattr(qdrant_module, "AsyncQdrantClient", _FakeClient)
        monkeypatch.setenv("SKILLHUB_QDRANT_API_KEY", "secret-key")
        get_settings.cache_clear()
        qdrant_module._qdrant_client = None

        await qdrant_module.get_qdrant()

        settings = get_settings()
        assert captured["url"] == settings.qdrant_url
        assert captured["api_key"] == "secret-key"
        assert captured["timeout"] == settings.qdrant_timeout_seconds

    @pytest.mark.asyncio
    async def test_omits_api_key_when_not_configured(self, monkeypatch):
        captured: dict = {}

        class _FakeClient:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        monkeypatch.setattr(qdrant_module, "AsyncQdrantClient", _FakeClient)
        monkeypatch.setenv("SKILLHUB_QDRANT_API_KEY", "")
        get_settings.cache_clear()
        qdrant_module._qdrant_client = None

        await qdrant_module.get_qdrant()

        assert "api_key" not in captured
        assert "timeout" in captured


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #
def _returning(client):
    """构造一个返回固定客户端的协程。"""

    async def _get():
        return client

    return _get

"""HTTP 层的回归测试。

覆盖本次补齐的接口：反馈落库、版本/审计/反馈子资源、全局统计、
列表分页信封、删除时清理向量与缓存，以及错误码（400 / 404）。
"""

from __future__ import annotations

import inspect

import pytest

from skillhub import cache as cache_module
from skillhub import routes as routes_module
from skillhub.models import SkillFeedback
from tests.fakes import FakeQdrant, FakeRedis, FakeSession, make_audit, make_skill, make_version

API = "/api/v1/skills"


def _manifest_payload() -> dict:
    return {
        "manifest": {
            "name": "Weather Query",
            "description": "查询天气信息",
            "trigger_phrases": ["今天天气"],
            "tags": ["weather"],
            "invocation": {"type": "http", "url": "https://api.example.com/weather"},
            "input_schema": {"type": "object", "properties": {}},
        }
    }


# --------------------------------------------------------------------------- #
# 反馈
# --------------------------------------------------------------------------- #
class TestFeedbackEndpoint:
    """``POST /feedback`` 必须真正落库。"""

    def test_persists_feedback(self, client, fake_session: FakeSession):
        resp = client.post(
            f"{API}/feedback",
            json={
                "request_id": "req-1",
                "chosen_skill_id": "weather-query",
                "execution_success": True,
                "comment": "很好用",
            },
        )

        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["skill_id"] == "weather-query"
        assert body["request_id"] == "req-1"
        assert body["chosen_skill_id"] == "weather-query"
        assert body["execution_success"] is True
        assert body["comment"] == "很好用"
        assert body["id"]

        assert len(fake_session.added) == 1
        stored = fake_session.added[0]
        assert isinstance(stored, SkillFeedback)
        assert stored.skill_id == "weather-query"
        assert stored.comment == "很好用"
        assert fake_session.committed == 1

    def test_records_negative_feedback(self, client, fake_session: FakeSession):
        resp = client.post(
            f"{API}/feedback",
            json={
                "request_id": "req-2",
                "chosen_skill_id": "weather-query",
                "execution_success": False,
            },
        )

        assert resp.status_code == 201, resp.text
        assert resp.json()["execution_success"] is False
        assert fake_session.added[0].execution_success is False

    def test_without_chosen_skill_is_rejected(self, client, fake_session: FakeSession):
        resp = client.post(
            f"{API}/feedback",
            json={"request_id": "req-3", "execution_success": True},
        )

        assert resp.status_code == 400
        assert fake_session.added == []

    def test_feedback_summary_endpoint(self, client, fake_session: FakeSession):
        skill = make_skill(skill_id="weather-query")
        fake_session.results = [[skill], [(3, 2)]]

        resp = client.get(f"{API}/weather-query/feedback")

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["skill_id"] == "weather-query"
        assert body["total"] == 3
        assert body["success_count"] == 2
        assert body["success_rate"] == pytest.approx(2 / 3)

    def test_feedback_summary_of_unknown_skill_is_404(self, client, fake_session: FakeSession):
        fake_session.results = [[]]

        resp = client.get(f"{API}/nope/feedback")

        assert resp.status_code == 404


# --------------------------------------------------------------------------- #
# 版本 / 审计
# --------------------------------------------------------------------------- #
class TestVersionsAndAudits:
    """版本历史与审计历史。"""

    def test_list_versions(self, client, fake_session: FakeSession):
        skill = make_skill(skill_id="weather-query")
        version = make_version(skill_id="weather-query", version="1.0.1")
        fake_session.results = [[skill], [version]]

        resp = client.get(f"{API}/weather-query/versions")

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body) == 1
        assert body[0]["version"] == "1.0.1"
        assert body[0]["skill_id"] == "weather-query"

    def test_list_versions_of_unknown_skill_is_404(self, client, fake_session: FakeSession):
        fake_session.results = [[]]

        resp = client.get(f"{API}/nope/versions")

        assert resp.status_code == 404

    def test_list_audits(self, client, fake_session: FakeSession):
        skill = make_skill(skill_id="weather-query")
        audit = make_audit(skill_id="weather-query", operation_type="update")
        fake_session.results = [[skill], [audit]]

        resp = client.get(f"{API}/weather-query/audits")

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body) == 1
        assert body[0]["operation_type"] == "update"
        assert body[0]["skill_id"] == "weather-query"

    def test_list_audits_of_unknown_skill_is_404(self, client, fake_session: FakeSession):
        fake_session.results = [[]]

        resp = client.get(f"{API}/nope/audits")

        assert resp.status_code == 404

    def test_invalid_limit_is_rejected(self, client, fake_session: FakeSession):
        fake_session.results = [[]]

        resp = client.get(f"{API}/weather-query/versions?limit=0")

        assert resp.status_code == 400


# --------------------------------------------------------------------------- #
# 统计
# --------------------------------------------------------------------------- #
class TestStatsEndpoint:
    """``GET /stats`` 不能被 ``GET /{skill_id}`` 遮蔽。"""

    def test_returns_stats(self, client, fake_session: FakeSession):
        fake_session.results = [
            [("active", 2), ("deprecated", 1)],
            [3],
            [1],
            [4],
            [(True, 3), (False, 1)],
        ]

        resp = client.get(f"{API}/stats")

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["total_skills"] == 3
        assert body["active_skills"] == 2
        assert body["deprecated_skills"] == 1
        assert body["total_versions"] == 3
        assert body["total_feedback"] == 4
        assert body["feedback_success_rate"] == pytest.approx(0.75)

    def test_is_not_treated_as_a_skill_id(self, client, fake_session: FakeSession):
        fake_session.results = [[], [], [], [], []]

        resp = client.get(f"{API}/stats")

        assert resp.status_code == 200
        assert resp.json()["total_skills"] == 0


# --------------------------------------------------------------------------- #
# 列表
# --------------------------------------------------------------------------- #
class TestListEndpoint:
    """列表接口返回统一信封。"""

    def test_returns_envelope(self, client, fake_session: FakeSession):
        skill = make_skill(skill_id="weather-query")
        fake_session.results = [[skill], [1]]

        resp = client.get(f"{API}/?offset=0&limit=10")

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert set(body) == {"data", "total", "offset", "limit"}
        assert body["total"] == 1
        assert body["offset"] == 0
        assert body["limit"] == 10
        assert body["data"][0]["skill_id"] == "weather-query"

    def test_rejects_negative_offset(self, client, fake_session: FakeSession):
        resp = client.get(f"{API}/?offset=-1")

        assert resp.status_code == 400

    def test_rejects_too_large_limit(self, client, fake_session: FakeSession):
        resp = client.get(f"{API}/?limit=100000")

        assert resp.status_code == 400


# --------------------------------------------------------------------------- #
# 删除 / 缓存
# --------------------------------------------------------------------------- #
class TestDeleteEndpoint:
    """删除技能时必须同时清理向量与缓存。"""

    def test_deletes_vector_and_invalidates_cache(
        self,
        client,
        fake_session: FakeSession,
        fake_redis: FakeRedis,
        fake_qdrant: FakeQdrant,
    ):
        skill = make_skill(skill_id="weather-query")
        fake_session.results = [[skill]]

        manifest_key = cache_module._skill_cache_key("weather-query")
        fake_redis.data[manifest_key] = '{"name": "Weather Query"}'
        cache_module.set_to_l1_sync(manifest_key, {"name": "Weather Query"})

        resp = client.delete(f"{API}/weather-query")

        assert resp.status_code == 200, resp.text
        assert resp.json() == {"status": "deprecated", "skill_id": "weather-query"}
        assert skill.status == "deprecated"

        # 向量被删除
        assert fake_qdrant.deletes, "Qdrant vector should be deleted"

        # 缓存被失效
        assert manifest_key not in fake_redis.data
        assert cache_module.get_from_l1_sync(manifest_key) is None

    def test_unknown_skill_is_404(self, client, fake_session: FakeSession):
        fake_session.results = [[]]

        resp = client.delete(f"{API}/nope")

        assert resp.status_code == 404


class TestCacheInvalidationOnUpdate:
    """更新技能后必须真正失效缓存（历史缺陷：漏了 await）。"""

    def test_update_invalidates_cached_manifest(
        self,
        client,
        fake_session: FakeSession,
        fake_redis: FakeRedis,
    ):
        skill = make_skill(skill_id="weather-query")
        fake_session.results = [[skill]]

        manifest_key = cache_module._skill_cache_key("weather-query")
        fake_redis.data[manifest_key] = '{"name": "Weather Query"}'
        cache_module.set_to_l1_sync(manifest_key, {"name": "Weather Query"})

        resp = client.put(f"{API}/weather-query", json=_manifest_payload())

        assert resp.status_code == 200, resp.text
        assert manifest_key not in fake_redis.data
        assert cache_module.get_from_l1_sync(manifest_key) is None


# --------------------------------------------------------------------------- #
# 分布式锁
# --------------------------------------------------------------------------- #
class TestDistributedLockUsage:
    """写接口必须使用带重试语义的 ``distributed_lock``。"""

    def test_routes_use_distributed_lock(self):
        source = inspect.getsource(routes_module)

        assert "distributed_lock" in source
        assert "redis.lock(" not in source

    def test_write_endpoint_uses_the_lock(
        self,
        client,
        fake_session: FakeSession,
        monkeypatch: pytest.MonkeyPatch,
    ):
        from contextlib import asynccontextmanager

        skill = make_skill(skill_id="weather-query")
        fake_session.results = [[skill]]

        used_keys: list[str] = []
        original_lock = routes_module.distributed_lock

        @asynccontextmanager
        async def _spy_lock(key: str, **kwargs):
            used_keys.append(key)
            async with original_lock(key, **kwargs):
                yield

        monkeypatch.setattr(routes_module, "distributed_lock", _spy_lock)

        resp = client.put(f"{API}/weather-query", json=_manifest_payload())

        assert resp.status_code == 200, resp.text
        # 锁以 "skill_update_lock:<skill_id>" 为键
        assert used_keys == ["skill_update_lock:weather-query"]

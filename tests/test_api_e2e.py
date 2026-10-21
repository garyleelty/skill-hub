"""端到端 API 冒烟测试。

在不依赖 PostgreSQL / Redis / Qdrant / OpenAI 的前提下，走通完整的 HTTP 链路：
路由 → 服务层 → 缓存 → 向量检索 → 响应序列化，并校验状态码与响应体契约。
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from tests.fakes import FakeQdrant, FakeRedis, FakeSession, make_skill

API = "/api/v1/skills"


class FakeSkillService:
    """内存版 ``SkillService``，行为与真实实现保持一致。"""

    def __init__(self, session: FakeSession):
        self.session = session
        self.skills: dict[str, Any] = {}
        self.versions: dict[str, list[dict]] = {}
        self.audits: dict[str, list[dict]] = {}
        self.feedbacks: list[dict] = []

    # -- 写操作 ----------------------------------------------------------- #
    async def register_or_update(
        self,
        skill_id: str,
        manifest: Any,
        change_reason: str | None = None,
        force_update: bool = False,
        operator: str | None = None,
    ):
        from skillhub.schemas import SkillRegisterResponse

        existing = self.skills.get(skill_id)
        if existing is None:
            version = "1.0.0"
            from_version = None
        else:
            from_version = existing.current_version
            major, minor, patch = (int(x) for x in from_version.split("."))
            version = f"{major}.{minor}.{patch + 1}"

        self.skills[skill_id] = make_skill(
            skill_id=skill_id,
            name=manifest.name,
            description=manifest.description,
            current_version=version,
            tags=list(manifest.tags),
            trigger_phrases=list(manifest.trigger_phrases),
        )
        self.versions.setdefault(skill_id, []).append(
            {"version": version, "manifest": manifest.model_dump()}
        )
        self.audits.setdefault(skill_id, []).append(
            {
                "operation_type": "create" if from_version is None else "update",
                "from_version": from_version,
                "to_version": version,
                "change_reason": change_reason,
            }
        )
        return SkillRegisterResponse(
            skill_id=skill_id,
            from_version=from_version,
            to_version=version,
            status="success",
        )

    async def rollback(self, skill_id: str, target_version: str, operator: str | None = None):
        from skillhub.schemas import RollbackResponse

        skill = self.skills.get(skill_id)
        if skill is None:
            raise ValueError(f"Skill '{skill_id}' not found")
        from_version = skill.current_version
        skill.current_version = target_version
        return RollbackResponse(
            skill_id=skill_id,
            from_version=from_version,
            to_version=target_version,
            status="success",
        )

    async def deprecate_skill(self, skill_id: str) -> bool:
        skill = self.skills.get(skill_id)
        if skill is None:
            return False
        skill.status = "deprecated"
        return True

    # -- 读操作 ----------------------------------------------------------- #
    async def get_skill(self, skill_id: str, include_deprecated: bool = True):
        skill = self.skills.get(skill_id)
        if skill is None:
            return None
        if not include_deprecated and skill.status != "active":
            return None
        return skill

    async def list_skills(
        self,
        status: str | None = None,
        tag: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> list[Any]:
        items = list(self.skills.values())
        if status:
            items = [s for s in items if s.status == status]
        if tag:
            items = [s for s in items if tag in (s.tags or [])]
        return items[offset : offset + limit]

    async def list_versions(self, skill_id: str, limit: int = 50) -> list[dict]:
        return list(reversed(self.versions.get(skill_id, [])))[:limit]

    async def list_audits(self, skill_id: str, limit: int = 50) -> list[dict]:
        return list(reversed(self.audits.get(skill_id, [])))[:limit]

    async def record_feedback(
        self,
        skill_id: str,
        request_id: str,
        chosen_skill_id: str | None = None,
        execution_success: bool = True,
        comment: str | None = None,
    ):
        record = {
            "id": uuid.uuid4(),
            "skill_id": skill_id,
            "request_id": request_id,
            "chosen_skill_id": chosen_skill_id,
            "execution_success": execution_success,
            "comment": comment,
        }
        self.feedbacks.append(record)
        return record

    async def get_feedback_summary(self, skill_id: str) -> dict:
        rows = [f for f in self.feedbacks if f["skill_id"] == skill_id]
        success = sum(1 for f in rows if f["execution_success"])
        return {
            "skill_id": skill_id,
            "total": len(rows),
            "success_count": success,
            "success_rate": (success / len(rows)) if rows else 0.0,
        }

    async def get_stats(self) -> dict:
        total = len(self.skills)
        active = sum(1 for s in self.skills.values() if s.status == "active")
        return {
            "total_skills": total,
            "active_skills": active,
            "deprecated_skills": total - active,
            "total_versions": sum(len(v) for v in self.versions.values()),
            "total_feedback": len(self.feedbacks),
        }


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch, fake_session: FakeSession) -> FakeSkillService:
    """把路由层使用的 SkillService 替换为内存实现。"""
    from skillhub import routes as routes_module

    fake = FakeSkillService(fake_session)
    monkeypatch.setattr(routes_module, "SkillService", lambda db: fake)
    return fake


@pytest.fixture
def retrievable(monkeypatch: pytest.MonkeyPatch, fake_qdrant: FakeQdrant):
    """让检索链路可用：伪造 embedding + 向量库命中。"""
    from skillhub import embedding as embedding_module
    from skillhub import worker as worker_module

    async def _fake_get_embedding(text: str) -> list[float]:
        return [0.01] * 1536

    async def _fake_session_factory():
        return FakeSession()

    monkeypatch.setattr(embedding_module, "get_embedding", _fake_get_embedding)
    monkeypatch.setattr(worker_module, "get_session_factory", _fake_session_factory)

    from tests.fakes import FakePoint

    fake_qdrant.points.append(
        FakePoint(
            point_id="point-1",
            score=0.87,
            payload={
                "skill_id": "weather-query",
                "name": "Weather Query",
                "description": "查询天气信息",
                "tags": ["weather"],
                "invocation": {"type": "http", "url": "https://api.example.com/weather"},
                "input_schema": {"type": "object", "properties": {}},
            },
        )
    )
    return fake_qdrant


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #
def test_health_and_readiness(client):
    assert client.get("/health").json()["status"] == "healthy"
    ready = client.get("/ready")
    assert ready.status_code == 200
    assert "checks" in ready.json()


def test_register_skill_roundtrip(client, service):
    payload = {
        "manifest": {
            "name": "Weather Query",
            "description": "查询天气信息",
            "trigger_phrases": ["今天天气"],
            "tags": ["weather"],
            "invocation": {"type": "http", "url": "https://api.example.com/weather"},
            "input_schema": {"type": "object", "properties": {}},
        },
        "change_reason": "初始化",
    }
    resp = client.put(f"{API}/weather-query", json=payload)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["skill_id"] == "weather-query"
    assert body["to_version"] == "1.0.0"
    assert body["status"] == "success"

    detail = client.get(f"{API}/weather-query")
    assert detail.status_code == 200
    assert detail.json()["name"] == "Weather Query"

    listing = client.get(f"{API}/")
    assert listing.status_code == 200
    data = listing.json()
    rows = data["data"] if isinstance(data, dict) else data
    assert any(row["skill_id"] == "weather-query" for row in rows)


def test_update_bumps_version(client, service):
    payload = {
        "manifest": {
            "name": "Weather Query",
            "description": "查询天气信息",
            "trigger_phrases": ["今天天气"],
            "tags": ["weather"],
            "invocation": {"type": "http", "url": "https://api.example.com/weather"},
            "input_schema": {"type": "object", "properties": {}},
        }
    }
    client.put(f"{API}/weather-query", json=payload)
    second = client.put(f"{API}/weather-query", json=payload)
    assert second.status_code == 200
    assert second.json()["to_version"] == "1.0.1"


def test_rollback_endpoint(client, service):
    payload = {
        "manifest": {
            "name": "Weather Query",
            "description": "查询天气信息",
            "invocation": {"type": "http", "url": "https://api.example.com/weather"},
        }
    }
    client.put(f"{API}/weather-query", json=payload)
    resp = client.post(f"{API}/weather-query/rollback", json={"target_version": "1.0.0"})
    assert resp.status_code == 200
    assert resp.json()["to_version"] == "1.0.0"


def test_missing_skill_returns_404(client, service):
    resp = client.get(f"{API}/does-not-exist")
    assert resp.status_code == 404


def test_deprecate_skill(client, service):
    payload = {
        "manifest": {
            "name": "Weather Query",
            "description": "查询天气信息",
            "invocation": {"type": "http", "url": "https://api.example.com/weather"},
        }
    }
    client.put(f"{API}/weather-query", json=payload)
    resp = client.delete(f"{API}/weather-query")
    assert resp.status_code == 200
    assert resp.json()["status"] == "deprecated"


def test_retrieve_returns_matches(client, service, retrievable):
    resp = client.post(f"{API}/retrieve", json={"query": "今天天气怎么样", "top_k": 3})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    matches = body["data"]["matches"]
    assert matches
    assert matches[0]["skill_id"] == "weather-query"
    assert matches[0]["similarity_score"] > 0


def test_feedback_is_accepted(client, service):
    resp = client.post(
        f"{API}/feedback",
        json={
            "request_id": "req-1",
            "chosen_skill_id": "weather-query",
            "execution_success": True,
        },
    )
    assert resp.status_code in (200, 201), resp.text
    assert service.feedbacks, "feedback should be persisted"


def test_rate_limit_headers_present(client, service):
    resp = client.get(f"{API}/")
    assert resp.status_code == 200
    assert "x-ratelimit-limit" in {k.lower() for k in resp.headers}


def test_metrics_endpoint_exposed(client):
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "skillhub" in resp.text


def test_metrics_endpoint_does_not_redirect(client):
    """/metrics 必须直接返回 200，而不是 307 重定向到 /metrics/。"""
    resp = client.get("/metrics", follow_redirects=False)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")


def test_redis_change_event_published_on_update(client, service, fake_redis: FakeRedis):
    payload = {
        "manifest": {
            "name": "Weather Query",
            "description": "查询天气信息",
            "invocation": {"type": "http", "url": "https://api.example.com/weather"},
        }
    }
    client.put(f"{API}/weather-query", json=payload)
    assert any(channel == "skills_changes" for channel, _ in fake_redis.published)


def test_write_endpoints_require_api_key_when_configured(
    client, service, monkeypatch: pytest.MonkeyPatch
):
    """配置了 SKILLHUB_ADMIN_API_KEY 后，写接口必须携带 X-API-Key。"""
    from skillhub.config import get_settings

    monkeypatch.setenv("SKILLHUB_ADMIN_API_KEY", "s3cret")
    get_settings.cache_clear()

    payload = {
        "manifest": {
            "name": "Weather Query",
            "description": "查询天气信息",
            "invocation": {"type": "http", "url": "https://api.example.com/weather"},
        }
    }

    denied = client.put(f"{API}/weather-query", json=payload)
    assert denied.status_code == 401
    assert denied.json()["detail"] == "Invalid or missing API key"

    wrong = client.put(f"{API}/weather-query", json=payload, headers={"X-API-Key": "nope"})
    assert wrong.status_code == 401

    allowed = client.put(
        f"{API}/weather-query", json=payload, headers={"X-API-Key": "s3cret"}
    )
    assert allowed.status_code == 200


def test_read_endpoints_stay_open_when_api_key_configured(
    client, service, retrievable, monkeypatch: pytest.MonkeyPatch
):
    from skillhub.config import get_settings

    monkeypatch.setenv("SKILLHUB_ADMIN_API_KEY", "s3cret")
    get_settings.cache_clear()

    assert client.get(f"{API}/").status_code == 200
    assert client.post(f"{API}/retrieve", json={"query": "天气"}).status_code == 200

"""服务层新增接口的单元测试。

覆盖：``get_skill`` 的废弃技能可见性、版本/审计列表、反馈写入与聚合、
技能统计以及分页总数。
"""

from __future__ import annotations

import pytest

from skillhub.service import SkillService
from tests.fakes import FakeSession, make_audit, make_skill, make_version


class TestGetSkill:
    """按 ID 获取技能：废弃技能默认仍然可查。"""

    async def test_returns_skill(self):
        skill = make_skill(skill_id="weather-query")
        service = SkillService(FakeSession(results=[[skill]]))

        result = await service.get_skill("weather-query")

        assert result is skill

    async def test_deprecated_skill_is_fetchable_by_default(self):
        skill = make_skill(skill_id="old-skill", status="deprecated")
        service = SkillService(FakeSession(results=[[skill]]))

        result = await service.get_skill("old-skill")

        assert result is not None
        assert result.status == "deprecated"

    async def test_deprecated_skill_excluded_on_demand(self):
        service = SkillService(FakeSession(results=[[]]))

        result = await service.get_skill("old-skill", include_deprecated=False)

        assert result is None

    async def test_unknown_skill_returns_none(self):
        service = SkillService(FakeSession(results=[[]]))

        assert await service.get_skill("nope") is None


class TestListSkills:
    """技能列表与总数。"""

    async def test_list_skills_returns_rows(self):
        skill = make_skill(skill_id="weather-query")
        service = SkillService(FakeSession(results=[[skill]]))

        skills = await service.list_skills(status="active", tag="weather")

        assert [s.skill_id for s in skills] == ["weather-query"]

    async def test_count_skills(self):
        service = SkillService(FakeSession(results=[[7]]))

        assert await service.count_skills(status="active") == 7

    async def test_count_skills_without_rows(self):
        service = SkillService(FakeSession(results=[[]]))

        assert await service.count_skills() == 0


class TestListVersions:
    """版本历史。"""

    async def test_returns_versions(self):
        v1 = make_version(skill_id="weather-query", version="1.0.0")
        v2 = make_version(skill_id="weather-query", version="1.0.1")
        service = SkillService(FakeSession(results=[[v1, v2]]))

        versions = await service.list_versions("weather-query", limit=10)

        assert [v.version for v in versions] == ["1.0.0", "1.0.1"]

    async def test_empty_history(self):
        service = SkillService(FakeSession(results=[[]]))

        assert await service.list_versions("weather-query") == []


class TestListAudits:
    """审计历史。"""

    async def test_returns_audits(self):
        audit = make_audit(skill_id="weather-query", operation_type="update")
        service = SkillService(FakeSession(results=[[audit]]))

        audits = await service.list_audits("weather-query", limit=5)

        assert len(audits) == 1
        assert audits[0].operation_type == "update"

    async def test_empty_history(self):
        service = SkillService(FakeSession(results=[[]]))

        assert await service.list_audits("weather-query") == []


class TestGetStats:
    """全局统计。"""

    async def test_aggregates(self):
        session = FakeSession(
            results=[
                [("active", 2), ("deprecated", 1)],
                [3],
                [1],
                [4],
                [(True, 3), (False, 1)],
            ],
        )
        service = SkillService(session)

        stats = await service.get_stats()

        assert stats.total_skills == 3
        assert stats.active_skills == 2
        assert stats.deprecated_skills == 1
        assert stats.total_versions == 3
        assert stats.total_audits == 1
        assert stats.total_feedback == 4
        assert stats.feedback_success_rate == pytest.approx(0.75)

    async def test_empty_database(self):
        session = FakeSession(results=[[], [], [], [], []])
        service = SkillService(session)

        stats = await service.get_stats()

        assert stats.total_skills == 0
        assert stats.active_skills == 0
        assert stats.deprecated_skills == 0
        assert stats.total_feedback == 0
        assert stats.feedback_success_rate == 0.0


class TestPendingAudits:
    """补偿任务的重试上限来自配置。"""

    async def test_uses_configured_max_retries(self, monkeypatch: pytest.MonkeyPatch):
        from skillhub.config import get_settings

        monkeypatch.setenv("SKILLHUB_COMPENSATION_MAX_RETRIES", "7")
        get_settings.cache_clear()

        session = FakeSession(results=[[]])
        service = SkillService(session)

        await service.get_pending_audits()

        statement = session.executed[0]
        assert "retry_count" in str(statement)
        assert 7 in statement.compile().params.values()


class TestUtcnow:
    """时间戳必须是 naive UTC（列是 DateTime 无时区）。"""

    def test_returns_naive_utc(self):
        from datetime import UTC, datetime

        from skillhub.models import utcnow

        value = utcnow()

        assert value.tzinfo is None
        delta = abs(
            (datetime.now(UTC).replace(tzinfo=None) - value).total_seconds()
        )
        assert delta < 5

    def test_column_defaults_produce_naive_utc(self):
        from skillhub.models import Skill, SkillFeedback, SkillUpdateAudit, SkillVersion

        for model in (Skill, SkillVersion, SkillUpdateAudit, SkillFeedback):
            default = model.__table__.c.created_at.default
            assert default is not None, f"{model.__name__}.created_at 缺少默认值"
            produced = default.arg(None)
            assert produced.tzinfo is None, f"{model.__name__}.created_at 必须是无时区时间"


class TestSkillLoader:
    """补偿任务（向量同步重试）。"""

    async def test_skips_audits_of_deleted_skills(self, monkeypatch: pytest.MonkeyPatch):
        from skillhub import worker as worker_module

        audit = make_audit(
            skill_id="gone-skill",
            operation_type="create",
            vector_sync_status="pending",
        )
        # 第一次查询返回待补偿的审计，第二次查询（技能是否存在）返回空
        session = FakeSession(results=[[audit], []])
        monkeypatch.setattr(worker_module, "get_session_factory", lambda: lambda: session)

        async def _never(*args, **kwargs):
            raise AssertionError("不应再尝试同步向量")

        monkeypatch.setattr(worker_module, "get_embedding", _never)
        monkeypatch.setattr(worker_module, "upsert_skill_vector", _never)

        loader = worker_module.SkillLoader()
        await loader._process_pending_audits()

        assert audit.vector_sync_status == "skipped"
        assert audit.retry_count == 0

    async def test_dead_letter_after_configured_retries(self, monkeypatch: pytest.MonkeyPatch):
        from skillhub import worker as worker_module
        from skillhub.config import get_settings

        monkeypatch.setenv("SKILLHUB_COMPENSATION_MAX_RETRIES", "1")
        get_settings.cache_clear()

        audit = make_audit(
            skill_id="weather-query",
            operation_type="update",
            vector_sync_status="pending",
        )
        skill = make_skill(skill_id="weather-query")
        session = FakeSession(results=[[audit], [skill]])
        monkeypatch.setattr(worker_module, "get_session_factory", lambda: lambda: session)

        async def _fake_embedding(text: str) -> list[float]:
            return [0.0] * 4

        async def _failing_upsert(*args, **kwargs):
            raise RuntimeError("qdrant is down")

        async def _fake_invalidate(skill_id: str):
            return None

        monkeypatch.setattr(worker_module, "get_embedding", _fake_embedding)
        monkeypatch.setattr(worker_module, "upsert_skill_vector", _failing_upsert)
        monkeypatch.setattr(worker_module, "invalidate_skill_cache", _fake_invalidate)

        loader = worker_module.SkillLoader()
        await loader._process_pending_audits()

        assert audit.retry_count == 1
        assert audit.vector_sync_status == "dead_letter"

    async def test_compensation_loop_uses_configured_interval(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        import asyncio

        from skillhub import worker as worker_module
        from skillhub.config import get_settings

        monkeypatch.setenv("SKILLHUB_COMPENSATION_INTERVAL_SECONDS", "17")
        get_settings.cache_clear()

        slept: list[float] = []

        class _FakeAsyncio:
            @staticmethod
            async def sleep(seconds):
                slept.append(seconds)
                raise asyncio.CancelledError

        monkeypatch.setattr(worker_module, "asyncio", _FakeAsyncio)
        monkeypatch.setattr(
            worker_module,
            "get_session_factory",
            lambda: lambda: FakeSession(results=[[]]),
        )

        loader = worker_module.SkillLoader()
        with pytest.raises(asyncio.CancelledError):
            await loader.run_compensation_loop()

        assert slept == [17]

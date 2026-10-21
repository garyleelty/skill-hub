"""反馈闭环（feedback loop）相关测试。

覆盖：

- ``SkillFeedback`` 模型定义（表名 / 字段 / 索引）
- Alembic 迁移链（002 挂在 001 之后）
- ``SkillService.record_feedback`` / ``get_feedback_summary``
- ``RetrieveService.apply_feedback_boost``：加权、重新排序、失败开放
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from skillhub.models import SkillFeedback
from skillhub.schemas import InvocationConfig, SkillMatch
from skillhub.service import SkillService
from skillhub.worker import RetrieveService
from tests.fakes import FakeSession

MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent
    / "src/skillhub/alembic/versions/002_skill_feedback.py"
)


def _load_migration():
    spec = importlib.util.spec_from_file_location("migration_002", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _match(skill_id: str, score: float) -> SkillMatch:
    return SkillMatch(
        skill_id=skill_id,
        name=f"Skill {skill_id}",
        description="测试用技能",
        similarity_score=score,
        invocation=InvocationConfig(type="http", url="https://api.example.com/x"),
        input_schema={},
    )


# --------------------------------------------------------------------------- #
# 模型
# --------------------------------------------------------------------------- #
class TestSkillFeedbackModel:
    """``SkillFeedback`` 的表结构。"""

    def test_table_name(self):
        assert SkillFeedback.__tablename__ == "skill_feedback"

    def test_columns(self):
        columns = {c.name: c for c in SkillFeedback.__table__.columns}
        assert set(columns) == {
            "id",
            "skill_id",
            "request_id",
            "chosen_skill_id",
            "execution_success",
            "comment",
            "created_at",
        }
        assert columns["skill_id"].nullable is False
        assert columns["request_id"].nullable is True
        assert columns["chosen_skill_id"].nullable is True
        assert columns["comment"].nullable is True
        assert columns["execution_success"].nullable is False

    def test_indexes(self):
        indexes = {
            index.name: tuple(col.name for col in index.columns)
            for index in SkillFeedback.__table__.indexes
        }
        # (skill_id, created_at) 组合索引
        assert indexes["ix_skill_feedback_skill_created"] == ("skill_id", "created_at")
        # 单列索引
        assert indexes["ix_skill_feedback_skill_id"] == ("skill_id",)
        assert indexes["ix_skill_feedback_request_id"] == ("request_id",)

    def test_id_is_uuid_primary_key(self):
        id_column = SkillFeedback.__table__.columns["id"]
        assert id_column.primary_key is True
        assert "UUID" in str(id_column.type)


# --------------------------------------------------------------------------- #
# 迁移
# --------------------------------------------------------------------------- #
class TestMigration:
    """002 迁移必须接在 001 之后。"""

    def test_revision_chain(self):
        module = _load_migration()
        assert module.revision == "002_skill_feedback"
        assert module.down_revision == "001_initial"

    def test_migration_creates_table_and_indexes(self):
        module = _load_migration()
        source = MIGRATION_PATH.read_text(encoding="utf-8")
        assert "skill_feedback" in source
        assert callable(module.upgrade)
        assert callable(module.downgrade)


# --------------------------------------------------------------------------- #
# 服务层
# --------------------------------------------------------------------------- #
class TestRecordFeedback:
    """``record_feedback`` 落库。"""

    async def test_adds_feedback_row(self):
        session = FakeSession()
        service = SkillService(session)

        feedback = await service.record_feedback(
            skill_id="weather-query",
            request_id="req-1",
            chosen_skill_id="weather-query",
            execution_success=True,
            comment="很好用",
        )

        assert isinstance(feedback, SkillFeedback)
        assert feedback.skill_id == "weather-query"
        assert feedback.request_id == "req-1"
        assert feedback.chosen_skill_id == "weather-query"
        assert feedback.execution_success is True
        assert feedback.comment == "很好用"
        assert feedback.id is not None

        assert session.added == [feedback]
        assert session.flushed == 1

    async def test_defaults_to_success(self):
        session = FakeSession()
        service = SkillService(session)

        feedback = await service.record_feedback(
            skill_id="weather-query",
            request_id="req-2",
        )

        assert feedback.execution_success is True
        assert feedback.chosen_skill_id is None
        assert feedback.comment is None

    async def test_records_failure(self):
        session = FakeSession()
        service = SkillService(session)

        feedback = await service.record_feedback(
            skill_id="weather-query",
            request_id="req-3",
            chosen_skill_id="weather-query",
            execution_success=False,
            comment="超时了",
        )

        assert feedback.execution_success is False
        assert feedback.comment == "超时了"


class TestFeedbackSummary:
    """``get_feedback_summary`` 聚合。"""

    async def test_success_rate(self):
        session = FakeSession(results=[[(3, 2)]])
        service = SkillService(session)

        summary = await service.get_feedback_summary("weather-query")

        assert summary.skill_id == "weather-query"
        assert summary.total == 3
        assert summary.success_count == 2
        assert summary.success_rate == pytest.approx(2 / 3)

    async def test_no_feedback(self):
        session = FakeSession(results=[[]])
        service = SkillService(session)

        summary = await service.get_feedback_summary("weather-query")

        assert summary.total == 0
        assert summary.success_count == 0
        assert summary.success_rate == 0.0


# --------------------------------------------------------------------------- #
# 检索加权
# --------------------------------------------------------------------------- #
class TestFeedbackBoost:
    """正向反馈对检索结果的加权。"""

    async def test_boosts_and_resorts(self, monkeypatch: pytest.MonkeyPatch):
        from skillhub import worker as worker_module

        session = FakeSession(results=[[("weather-query", 4, 3)]])
        monkeypatch.setattr(worker_module, "get_session_factory", lambda: lambda: session)

        service = RetrieveService()
        matches = [
            _match("weather-query", 0.80),
            _match("other-skill", 0.82),
        ]

        boosted = await service.apply_feedback_boost(matches)

        # weather-query 的成功率是 3/4 -> 加成 0.05 * 0.75
        assert boosted[0].skill_id == "weather-query"
        assert boosted[0].similarity_score == pytest.approx(0.80 + 0.05 * 0.75)
        # 没有反馈的技能分数不变
        assert boosted[1].similarity_score == pytest.approx(0.82)
        # 重新排序：加权后 weather-query 反超
        assert [m.skill_id for m in boosted] == ["weather-query", "other-skill"]

    async def test_no_feedback_keeps_order(self, monkeypatch: pytest.MonkeyPatch):
        from skillhub import worker as worker_module

        session = FakeSession(results=[[]])
        monkeypatch.setattr(worker_module, "get_session_factory", lambda: lambda: session)

        service = RetrieveService()
        matches = [_match("a", 0.9), _match("b", 0.5)]

        boosted = await service.apply_feedback_boost(matches)

        assert [m.skill_id for m in boosted] == ["a", "b"]
        assert boosted[0].similarity_score == pytest.approx(0.9)

    async def test_fails_open_on_database_error(self, monkeypatch: pytest.MonkeyPatch):
        from skillhub import worker as worker_module

        def _boom():
            raise RuntimeError("database is down")

        monkeypatch.setattr(worker_module, "get_session_factory", _boom)

        service = RetrieveService()
        matches = [_match("a", 0.9), _match("b", 0.5)]

        boosted = await service.apply_feedback_boost(matches)

        # 失败开放：返回未加权的原始结果
        assert boosted == matches
        assert [m.similarity_score for m in boosted] == [0.9, 0.5]

    async def test_disabled_boost_is_a_noop(self, monkeypatch: pytest.MonkeyPatch):
        from skillhub import worker as worker_module

        monkeypatch.setenv("SKILLHUB_FEEDBACK_BOOST", "0")
        from skillhub.config import get_settings

        get_settings.cache_clear()

        def _boom():
            raise AssertionError("不应访问数据库")

        monkeypatch.setattr(worker_module, "get_session_factory", _boom)

        service = RetrieveService()
        matches = [_match("a", 0.9)]

        boosted = await service.apply_feedback_boost(matches)

        assert boosted[0].similarity_score == pytest.approx(0.9)

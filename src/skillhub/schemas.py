from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class InvocationConfig(BaseModel):
    type: str = "http"
    url: str
    method: str = "POST"
    headers: dict[str, str] = Field(default_factory=dict)


class SkillManifest(BaseModel):
    name: str
    description: str
    trigger_phrases: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    invocation: InvocationConfig
    input_schema: dict = Field(default_factory=dict, alias="input_schema")


class SkillRegisterRequest(BaseModel):
    manifest: SkillManifest
    change_reason: str | None = None
    force_update: bool = False


class SkillRegisterResponse(BaseModel):
    skill_id: str
    from_version: str | None
    to_version: str
    status: str


class RetrieveRequest(BaseModel):
    query: str
    top_k: int = 3
    filters: dict | None = None
    request_id: str | None = None


class SkillMatch(BaseModel):
    skill_id: str
    name: str
    description: str
    similarity_score: float
    invocation: InvocationConfig
    input_schema: dict


class RetrieveResponse(BaseModel):
    request_id: str | None
    data: RetrieveData


class RetrieveData(BaseModel):
    matches: list[SkillMatch]


class FeedbackRequest(BaseModel):
    request_id: str
    chosen_skill_id: str | None = None
    execution_success: bool = True
    comment: str | None = None


class FeedbackResponse(BaseModel):
    """已落库的反馈记录。"""

    id: str | uuid.UUID
    skill_id: str
    request_id: str | None = None
    chosen_skill_id: str | None = None
    execution_success: bool = True
    comment: str | None = None
    created_at: datetime | None = None


class SkillVersionInfo(BaseModel):
    """技能的某个历史版本。"""

    skill_id: str = ""
    version: str = ""
    status: str | None = None
    manifest: dict | None = None
    created_at: datetime | None = None


class AuditInfo(BaseModel):
    """技能的更新审计记录。"""

    id: str | uuid.UUID | None = None
    skill_id: str = ""
    operation_type: str = ""
    from_version: str | None = None
    to_version: str | None = None
    operator: str | None = None
    change_reason: str | None = None
    vector_sync_status: str | None = None
    retry_count: int = 0
    created_at: datetime | None = None


class FeedbackSummary(BaseModel):
    """某个技能的反馈聚合结果。"""

    skill_id: str
    total: int = 0
    success_count: int = 0
    success_rate: float = 0.0


class SkillStats(BaseModel):
    """全局技能统计。"""

    total_skills: int = 0
    active_skills: int = 0
    deprecated_skills: int = 0
    total_versions: int = 0
    total_audits: int = 0
    total_feedback: int = 0
    feedback_success_rate: float = 0.0


class RollbackRequest(BaseModel):
    target_version: str


class RollbackResponse(BaseModel):
    skill_id: str
    from_version: str
    to_version: str
    status: str

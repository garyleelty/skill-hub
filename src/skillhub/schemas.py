from __future__ import annotations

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


class RollbackRequest(BaseModel):
    target_version: str


class RollbackResponse(BaseModel):
    skill_id: str
    from_version: str
    to_version: str
    status: str

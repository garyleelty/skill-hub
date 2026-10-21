"""OpenAPI 契约测试：防止 API 表面发生意外漂移。"""

from __future__ import annotations

from skillhub.main import create_app

EXPECTED_PATHS = {
    ("/api/v1/skills/{skill_id}", "put"),
    ("/api/v1/skills/{skill_id}", "get"),
    ("/api/v1/skills/{skill_id}", "delete"),
    ("/api/v1/skills/{skill_id}/rollback", "post"),
    ("/api/v1/skills/{skill_id}/versions", "get"),
    ("/api/v1/skills/{skill_id}/audits", "get"),
    ("/api/v1/skills/{skill_id}/feedback", "get"),
    ("/api/v1/skills/retrieve", "post"),
    ("/api/v1/skills/feedback", "post"),
    ("/api/v1/skills/stats", "get"),
    ("/health", "get"),
    ("/ready", "get"),
}


def test_openapi_exposes_expected_endpoints():
    app = create_app()
    paths = app.openapi()["paths"]

    missing = {
        (path, method)
        for path, method in EXPECTED_PATHS
        if method not in paths.get(path, {})
    }
    assert not missing, f"missing endpoints: {sorted(missing)}"


def test_openapi_declares_core_schemas():
    app = create_app()
    schemas = app.openapi()["components"]["schemas"]
    for name in (
        "SkillManifest",
        "InvocationConfig",
        "RetrieveRequest",
        "RetrieveResponse",
        "SkillMatch",
        "SkillRegisterRequest",
        "SkillRegisterResponse",
        "FeedbackRequest",
    ):
        assert name in schemas, f"missing schema: {name}"


def test_health_endpoint_is_public():
    app = create_app()
    paths = app.openapi()["paths"]
    assert "/health" in paths
    assert "get" in paths["/health"]

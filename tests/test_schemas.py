from __future__ import annotations

from skillhub.schemas import InvocationConfig, RetrieveRequest, SkillManifest


def test_invocation_config_defaults():
    inv = InvocationConfig(url="https://api.example.com/weather", method="POST")
    assert inv.type == "http"
    assert inv.headers == {}


def test_skill_manifest():
    manifest = SkillManifest(
        name="Weather_Query",
        description="查询指定城市的天气信息",
        trigger_phrases=["查天气", "明天下雨吗"],
        tags=["weather", "life"],
        invocation=InvocationConfig(
            type="http",
            url="https://api.example.com/v2/weather",
            method="POST",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "city": {"type": "string", "description": "城市名称"},
                "date": {"type": "string", "description": "日期"},
            },
            "required": ["city"],
        },
    )
    assert manifest.name == "Weather_Query"
    assert len(manifest.trigger_phrases) == 2
    assert manifest.invocation.url == "https://api.example.com/v2/weather"


def test_retrieve_request_defaults():
    req = RetrieveRequest(query="北京明天冷吗？")
    assert req.top_k == 3
    assert req.filters is None
    assert req.request_id is None


def test_retrieve_request_custom():
    req = RetrieveRequest(
        query="北京明天冷吗？",
        top_k=5,
        filters={"tags": ["weather"]},
        request_id="req-123",
    )
    assert req.top_k == 5
    assert req.filters == {"tags": ["weather"]}

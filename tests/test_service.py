from __future__ import annotations

from skillhub.schemas import InvocationConfig, SkillManifest
from skillhub.service import _compute_description_hash, _increment_version


def test_compute_description_hash():
    manifest = SkillManifest(
        name="Weather_Query",
        description="查询天气",
        tags=["weather"],
        invocation=InvocationConfig(url="https://api.example.com/weather"),
        input_schema={},
    )
    h1 = _compute_description_hash(manifest)
    assert isinstance(h1, str)
    assert len(h1) == 64

    manifest2 = SkillManifest(
        name="Weather_Query",
        description="查询天气",
        tags=["weather"],
        invocation=InvocationConfig(url="https://api.example.com/weather"),
        input_schema={},
    )
    h2 = _compute_description_hash(manifest2)
    assert h1 == h2

    manifest3 = SkillManifest(
        name="Weather_Query",
        description="查询天气信息",
        tags=["weather"],
        invocation=InvocationConfig(url="https://api.example.com/weather"),
        input_schema={},
    )
    h3 = _compute_description_hash(manifest3)
    assert h1 != h3


def test_increment_version():
    assert _increment_version("1.0.0") == "1.0.1"
    assert _increment_version("2.3.9") == "2.3.10"
    assert _increment_version("invalid") == "1.0.1"

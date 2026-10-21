#!/usr/bin/env python3
"""向运行中的 SkillHub 注册一组演示 Skill。

用法：
    python scripts/seed_demo_skills.py --base-url http://127.0.0.1:8000

脚本会：
1. 通过 PUT /api/v1/skills/{skill_id} 注册（或更新）若干演示 Skill；
2. 调用 POST /api/v1/skills/retrieve 做一次语义检索，验证链路可用；
3. 打印注册结果与检索结果。
"""

from __future__ import annotations

import argparse
import json
import sys

import httpx

DEMO_SKILLS: list[dict] = [
    {
        "skill_id": "weather-query",
        "manifest": {
            "name": "天气查询",
            "description": "查询指定城市在指定日期的天气状况，包括温度、湿度与降水概率。",
            "trigger_phrases": ["今天天气怎么样", "明天会下雨吗", "北京天气"],
            "tags": ["weather", "daily-life"],
            "invocation": {
                "type": "http",
                "url": "https://api.example.com/weather",
                "method": "POST",
                "headers": {"Content-Type": "application/json"},
            },
            "input_schema": {
                "type": "object",
                "properties": {
                    "city": {"type": "string", "description": "城市名称"},
                    "date": {"type": "string", "description": "日期 (YYYY-MM-DD)"},
                },
                "required": ["city"],
            },
        },
        "change_reason": "初始化演示数据",
    },
    {
        "skill_id": "pdf-extract",
        "manifest": {
            "name": "PDF 文本抽取",
            "description": "从 PDF 文档中抽取纯文本，保留段落结构与页码信息。",
            "trigger_phrases": ["抽取这个 pdf", "把 pdf 变成文字", "读取 PDF 内容"],
            "tags": ["document", "extraction"],
            "invocation": {
                "type": "http",
                "url": "https://api.example.com/pdf/extract",
                "method": "POST",
                "headers": {"Content-Type": "application/json"},
            },
            "input_schema": {
                "type": "object",
                "properties": {"url": {"type": "string", "description": "PDF 文件地址"}},
                "required": ["url"],
            },
        },
        "change_reason": "初始化演示数据",
    },
    {
        "skill_id": "sql-explain",
        "manifest": {
            "name": "SQL 执行计划解读",
            "description": "分析 SQL 的执行计划，定位全表扫描、索引缺失等性能问题并给出优化建议。",
            "trigger_phrases": ["这条 sql 为什么慢", "优化这个查询", "看看执行计划"],
            "tags": ["database", "performance"],
            "invocation": {
                "type": "http",
                "url": "https://api.example.com/sql/explain",
                "method": "POST",
                "headers": {"Content-Type": "application/json"},
            },
            "input_schema": {
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "待分析的 SQL"},
                    "dialect": {"type": "string", "description": "数据库方言", "default": "postgresql"},
                },
                "required": ["sql"],
            },
        },
        "change_reason": "初始化演示数据",
    },
]


def seed(base_url: str, timeout: float, verbose: bool) -> int:
    api = f"{base_url.rstrip('/')}/api/v1/skills"
    failures = 0

    with httpx.Client(timeout=timeout) as client:
        for item in DEMO_SKILLS:
            skill_id = item["skill_id"]
            payload = {
                "manifest": item["manifest"],
                "change_reason": item["change_reason"],
            }
            try:
                resp = client.put(f"{api}/{skill_id}", json=payload)
                resp.raise_for_status()
                body = resp.json()
                print(f"  ✓ {skill_id}: {body.get('from_version')} -> {body.get('to_version')} "
                      f"({body.get('status')})")
            except Exception as exc:  # noqa: BLE001 - 演示脚本需要汇总所有失败
                failures += 1
                print(f"  ✗ {skill_id}: {exc}", file=sys.stderr)

        try:
            resp = client.post(
                f"{api}/retrieve",
                json={"query": "帮我看看这个 pdf 里写了什么", "top_k": 3},
            )
            resp.raise_for_status()
            matches = resp.json().get("data", {}).get("matches", [])
            print("\n检索验证 (query='帮我看看这个 pdf 里写了什么'):")
            if not matches:
                print("  (无匹配结果——向量同步可能仍在进行，稍后重试)")
            for match in matches:
                score = match.get("similarity_score")
                score_text = f"{score:.4f}" if isinstance(score, (int, float)) else "n/a"
                print(f"  - {match.get('skill_id')}: {match.get('name')} (score={score_text})")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"  ✗ 检索验证失败: {exc}", file=sys.stderr)

    if verbose and failures:
        print(f"\n共 {failures} 项失败", file=sys.stderr)
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="注册 SkillHub 演示数据")
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8000",
        help="SkillHub 服务地址 (默认: http://127.0.0.1:8000)",
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="HTTP 超时时间（秒）")
    parser.add_argument("--verbose", action="store_true", help="输出失败汇总")
    args = parser.parse_args()

    print(f"向 {args.base_url} 注册 {len(DEMO_SKILLS)} 个演示 Skill ...")
    return seed(args.base_url, args.timeout, args.verbose)


if __name__ == "__main__":
    raise SystemExit(main())

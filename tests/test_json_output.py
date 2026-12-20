"""模型 JSON 输出解析的统一回归。

之前 analysis 在非 JSON 时把原文截成 summary 伪装成功；breakdown/vision/rollup
也各有一份围栏容错逻辑。现在统一到 app.modules.json_output，失败语义由调用方决定。
"""

import asyncio
import json

import pytest


def test_parse_json_object_tolerates_fence_and_surrounding_text():
    from app.modules.json_output import parse_json_object

    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_object("好的：\n{\"a\": 2}\n仅供参考") == {"a": 2}


@pytest.mark.parametrize("raw", ["完全不是 JSON", "", "[]", '"text"', None, 123])
def test_parse_json_object_returns_none_for_non_object(raw):
    from app.modules.json_output import parse_json_object

    assert parse_json_object(raw) is None


def test_analysis_parser_rejects_non_json_instead_of_faking_summary():
    from app.modules.analysis import _parse_analysis

    with pytest.raises(json.JSONDecodeError):
        _parse_analysis("模型拒绝输出，只给了一段解释文字")


def test_analysis_parser_accepts_fenced_json_and_cleans_tags():
    from app.modules.analysis import _parse_analysis

    parsed = _parse_analysis(
        '```json\n{"summary": "摘要", "tags": ["科技", " ", 3, null]}\n```'
    )
    assert parsed["summary"] == "摘要"
    assert parsed["tags"] == ["科技", "3"]


def test_analysis_gateway_sees_parse_failure():
    """非 JSON 必须抛给网关（走备用模型/失败），不能落成成功摘要。"""
    from app.modules import analysis

    async def fake_gateway(*, request, parse_result, **kwargs):
        return parse_result("这不是 JSON")

    with pytest.raises(json.JSONDecodeError):
        asyncio.run(analysis.analyze("标题", "正文", call_model=fake_gateway))


def test_rollup_keeps_tolerant_empty_fallback():
    from app.modules.understand_rollup import parse_rollup

    assert parse_rollup("不是 JSON") == {}
    assert parse_rollup('{"summary":"s","dimensions":null}')["summary"] == "s"

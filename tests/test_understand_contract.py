"""视频理解输出契约：内部链路与外部回传必须过同一道校验。"""

import pytest

from app.core import understand_contract as C


def test_three_renderings_describe_the_same_fields():
    """字段表是唯一真相：三种渲染不能各说一套。"""
    keys = set(C.output_field_keys())
    assert keys == set(C.FIELD_TYPES)
    described = C.schema_description()
    assert {f["key"] for f in described["fields"]} == keys
    assert set(described["example"]) == keys
    # 对外文本里每个字段都要出现，否则外部照文档写必然漏字段。
    rendered = C.render_agent_schema()
    for key in keys:
        assert key in rendered


def test_normalize_rejects_non_object():
    with pytest.raises(ValueError):
        C.normalize_result(["not", "an", "object"])


def test_normalize_keeps_usable_timeline_and_reports_rejects():
    rejected: list[str] = []
    out = C.normalize_result(
        {
            "summary": "  讲了怎么拍   ",
            "timeline": [
                {"t": 1.23456, "event": "开场"},
                {"t": 2},  # 缺 event
                {"t": -1, "event": "负数时间"},  # t 非法：丢掉，不能改成 0
                {"t": "abc", "event": "非数字"},
                "不是对象",
            ],
        },
        rejected=rejected,
    )
    assert out["summary"] == "讲了怎么拍"
    assert out["timeline"] == [{"t": 1.235, "event": "开场"}]
    assert any("缺少 event" in msg for msg in rejected)
    assert any("t 非法" in msg for msg in rejected)


def test_negative_timestamp_is_dropped_not_clamped():
    """改成 0 会把一句无关的话钉在开场，比丢掉更误导。"""
    out = C.normalize_result({"timeline": [{"t": -5, "event": "x"}]})
    assert out["timeline"] == []


def test_normalize_dimensions_drops_unstringifiable_values():
    rejected: list[str] = []
    out = C.normalize_result(
        {
            "dimensions": {
                "镜头语言": "手持跟拍",
                "时长": 42,
                "嵌套": {"a": 1},  # 强转会写出 Python repr，前端只能显示乱码
                "": "空键",
            }
        },
        rejected=rejected,
    )
    assert out["dimensions"] == {"镜头语言": "手持跟拍", "时长": "42"}
    assert any("嵌套" in msg for msg in rejected)
    assert any("键非法" in msg for msg in rejected)


def test_timeline_is_capped():
    out = C.normalize_result(
        {"timeline": [{"t": i, "event": f"e{i}"} for i in range(C.MAX_TIMELINE_ITEMS + 50)]}
    )
    assert len(out["timeline"]) == C.MAX_TIMELINE_ITEMS


def test_truncate_transcript_reports_original_length():
    text, meta = C.truncate_transcript("a" * 100, 10)
    assert meta["truncated"] is True
    assert meta["original_chars"] == 100
    assert meta["provided_chars"] == 10
    assert text.startswith("a" * 10)
    assert "截断" in text


def test_truncate_with_zero_limit_means_no_truncation():
    text, meta = C.truncate_transcript("abc", 0)
    assert text == "abc" and meta["truncated"] is False

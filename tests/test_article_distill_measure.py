"""文章轨确定性测量单测（纯函数，空输入/残缺 HTML 不抛异常）。"""

from app.modules.article_distill_measure import measure_article

_SAMPLE_HTML = (
    "<h1>标题一</h1>"
    "<p>第一段<strong>加粗</strong>文字，还有<a href='https://example.com'>链接</a>。</p>"
    "<p>第二段内容。</p>"
    '<img src="a.png" alt="配图A">'
    "<h2>小标题</h2>"
    "<ul><li>要点1</li><li>要点2</li></ul>"
    "<blockquote>引用内容</blockquote>"
    "<table><tr><td>表格</td></tr></table>"
    "<pre><code>print(1)</code></pre>"
)

_SAMPLE_TEXT = (
    "第一段加粗文字，还有链接。\n\n"
    "第二段内容。你问我答？真的吗！\n\n"
    "我我觉得不错。"
)


def test_measure_article_extracts_html_structure():
    out = measure_article(_SAMPLE_HTML, _SAMPLE_TEXT, "3个写作技巧：你一定要看！", "2026-01-02")
    assert out["heading_outline"] == [
        {"level": 1, "text": "标题一"},
        {"level": 2, "text": "小标题"},
    ]
    assert out["paragraph_count"] == 2
    assert out["list_count"] == 1
    assert out["list_items"] == 2
    assert out["blockquote_count"] == 1
    assert out["table_count"] == 1
    assert out["bold_count"] == 1
    assert out["link_count"] == 1
    assert out["image_count"] == 1
    assert out["image_alts"] == ["配图A"]
    # 配图在文档顺序上位于第 2 个 <p> 之后
    assert out["image_positions"][0]["after_paragraph"] == 2
    assert out["code_block_count"] == 1


def test_measure_article_text_and_title_stats():
    out = measure_article("", _SAMPLE_TEXT, "3个写作技巧：你一定要看！", "2026-01-02")
    assert out["chars"] == len(_SAMPLE_TEXT.strip())
    assert out["paragraph_count_text"] == 3
    assert out["question_count"] == 1
    assert out["exclamation_count"] == 1
    assert out["sentence_count"] >= 3
    assert out["question_ratio"] > 0
    assert out["first_person_count"] >= 2
    assert out["second_person_count"] >= 1
    assert out["sentence_length"]["buckets"]
    assert out["reading_time_min"] is not None
    assert out["published_at"] == "2026-01-02"
    assert out["title_chars"] == len("3个写作技巧：你一定要看！")
    assert out["has_number"] is True
    assert "问号" not in out["punctuation_tags"]  # 冒号/感叹号有，问号没有
    assert "冒号" in out["punctuation_tags"] and "感叹号" in out["punctuation_tags"]


def test_measure_article_handles_empty_and_broken_inputs():
    out = measure_article(None, None, None)
    assert out["chars"] == 0
    assert out["heading_outline"] == []
    assert out["image_count"] == 0
    assert any("正文为空" in n for n in out["notes"])
    assert any("未提供 HTML" in n for n in out["notes"])

    broken = measure_article("<div><p>没闭合<img src=x alt=图案<p>又一段", "正文一段。", "标题")
    assert broken["paragraph_count"] >= 1
    assert broken["image_count"] == 1
    assert "notes" in broken

    # 无 HTML 但正文有换行 → 段落数按正文换行估算并提示
    out = measure_article("", "第一段\n第二段", "无标点标题")
    assert out["paragraph_count_text"] == 2
    assert any("HTML 无 <p> 段落" in n for n in out["notes"])
    assert out["has_number"] is False
    assert out["punctuation_tags"] == []

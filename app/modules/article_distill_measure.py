"""文章轨确定性测量：HTML 结构 + 文本风格统计 + 标题特征（纯函数，无 DB/IO）。

为什么文章轨不靠模型数数字：字数、段长、句长、问句比例、标题层级、配图数量这些
都是后端一行代码就能算准的事实；让模型「数」只会得到忽高忽低的幻觉数字，还会
污染下游统计章节。所以这里先算好确定性测量，卡片/方法论阶段模型只允许引用测量
与统计（统计 id 由服务层给），禁止新造数字。

红线：纯函数；空正文、残缺 HTML、非字符串输入都不抛异常，只在 ``notes`` 里说明
降级情况。
"""

from __future__ import annotations

import re
import statistics
from typing import Any

EMOJI_RE = re.compile(
    "[\U0001f000-\U0001faff\U00002600-\U000027bf\U0001f1e6-\U0001f1ff\U00002190-\U000021ff\U00002b00-\U00002bff]"
)
SENTENCE_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")
NUMBER_RE = re.compile(r"[0-9０-９]|[一二三四五六七八九十百千万两]+")
PUNCT_TAGS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("问号", re.compile(r"[?？]")),
    ("感叹号", re.compile(r"[!！]")),
    ("冒号", re.compile(r"[:：]")),
    ("引号", re.compile(r"[“”\"「」『』]")),
    ("书名号", re.compile(r"[《》]")),
    ("括号", re.compile(r"[()（）]")),
)

READING_SPEED_CHARS_PER_MINUTE = 400
SENTENCE_BUCKETS: tuple[tuple[str, int, int | None], ...] = (
    ("le_10", 0, 10),
    ("11_20", 11, 20),
    ("21_40", 21, 40),
    ("41_80", 41, 80),
    ("gt_80", 81, None),
)


def _round(value: float | None, ndigits: int = 2) -> float | None:
    return round(value, ndigits) if value is not None else None


def _paragraphs(text: str) -> list[str]:
    parts = re.split(r"\n\s*\n|\r\n\s*\r\n", text)
    if len(parts) <= 1:
        parts = [line for line in text.splitlines()]
    out = [p.strip() for p in parts if p and p.strip()]
    return out


def _text_stats(text: str) -> dict:
    stripped = text.strip()
    chars = len(stripped)
    paragraphs = _paragraphs(stripped)
    para_lengths = [len(p) for p in paragraphs] if paragraphs else ([chars] if chars else [])
    sentence_segments = [seg.strip() for seg in SENTENCE_SPLIT_RE.split(stripped) if seg.strip()]
    sentence_lengths = [len(seg) for seg in sentence_segments]
    buckets = {key: 0 for key, _lo, _hi in SENTENCE_BUCKETS}
    for length in sentence_lengths:
        for key, lo, hi in SENTENCE_BUCKETS:
            if length >= lo and (hi is None or length <= hi):
                buckets[key] += 1
                break
    sentence_count = len(sentence_lengths)
    question_count = len(re.findall(r"[?？]", stripped))
    exclamation_count = len(re.findall(r"[!！]", stripped))
    return {
        "chars": chars,
        "chars_no_space": len(re.sub(r"\s+", "", stripped)),
        "paragraph_count_text": len(paragraphs),
        "paragraph_lengths": {
            "avg": _round(statistics.fmean(para_lengths), 1) if para_lengths else None,
            "median": _round(statistics.median(para_lengths), 1) if para_lengths else None,
            "max": max(para_lengths) if para_lengths else None,
        },
        "sentence_count": sentence_count,
        "sentence_length": {
            "avg": _round(statistics.fmean(sentence_lengths), 1) if sentence_lengths else None,
            "median": _round(statistics.median(sentence_lengths), 1) if sentence_lengths else None,
            "buckets": buckets,
        },
        "question_count": question_count,
        "question_ratio": _round(question_count / sentence_count, 3) if sentence_count else 0.0,
        "exclamation_count": exclamation_count,
        "first_person_count": stripped.count("我"),
        "second_person_count": stripped.count("你"),
        "opening_text": stripped[:200],
        "closing_text": stripped[-200:] if len(stripped) > 200 else stripped,
        "reading_time_min": _round(chars / READING_SPEED_CHARS_PER_MINUTE, 1) if chars else 0.0,
    }


def _title_features(title: str) -> dict:
    text = (title or "").strip()
    tags = [name for name, pattern in PUNCT_TAGS if pattern.search(text)]
    return {
        "title_chars": len(text),
        "has_number": bool(NUMBER_RE.search(text)),
        "punctuation_tags": tags,
    }


def _empty_html_stats(note: str) -> dict:
    return {
        "heading_outline": [],
        "paragraph_count": 0,
        "list_count": 0,
        "list_items": 0,
        "blockquote_count": 0,
        "table_count": 0,
        "bold_count": 0,
        "italic_count": 0,
        "link_count": 0,
        "image_count": 0,
        "image_positions": [],
        "image_alts": [],
        "code_block_count": 0,
        "emoji_count": 0,
        "_note": note,
    }


def _html_stats(html: str) -> dict:
    if not isinstance(html, str) or not html.strip():
        return _empty_html_stats("未提供 HTML，仅按正文统计文本")
    try:
        from bs4 import BeautifulSoup
    except Exception as exc:  # noqa: BLE001 依赖缺失时降级
        return _empty_html_stats(f"BeautifulSoup 不可用，跳过 HTML 结构统计: {exc}"[:160])
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception as exc:  # noqa: BLE001 残缺 HTML 不应抛异常
        return _empty_html_stats(f"HTML 解析失败，跳过结构统计: {exc}"[:160])

    heading_outline = []
    for tag in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
        heading_text = tag.get_text(" ", strip=True)
        if heading_text:
            heading_outline.append(
                {"level": int(tag.name[1]), "text": heading_text[:200]}
            )

    paragraphs = soup.find_all("p")
    list_tags = soup.find_all(["ul", "ol"])
    blockquotes = soup.find_all("blockquote")
    tables = soup.find_all("table")
    bold_count = len(soup.find_all(["strong", "b"]))
    italic_count = len(soup.find_all(["i", "em"]))
    link_count = len([a for a in soup.find_all("a") if a.get("href")])
    images = soup.find_all("img")
    code_blocks = soup.find_all("pre")

    # 图片所在段落位置：按文档顺序数前面出现过多少个 <p>
    image_positions: list[dict] = []
    image_alts: list[str] = []
    p_seen = 0
    p_ids = {id(p) for p in paragraphs}
    for element in soup.find_all(True):
        if id(element) in p_ids:
            p_seen += 1
            continue
        if element.name == "img":
            alt = str(element.get("alt") or "").strip()
            image_alts.append(alt[:120])
            image_positions.append({"order": len(image_positions), "after_paragraph": p_seen, "alt": alt[:120]})

    return {
        "heading_outline": heading_outline,
        "paragraph_count": len(paragraphs),
        "list_count": len(list_tags),
        "list_items": len(soup.find_all("li")),
        "blockquote_count": len(blockquotes),
        "table_count": len(tables),
        "bold_count": bold_count,
        "italic_count": italic_count,
        "link_count": link_count,
        "image_count": len(images),
        "image_positions": image_positions,
        "image_alts": image_alts,
        "code_block_count": len(code_blocks),
        "_note": "",
    }


def measure_article(
    html: Any,
    text: Any,
    title: Any,
    published_at: Any = None,
) -> dict:
    """测量一篇已导入文章的结构与文本风格，返回可直接落库的测量字典。

    字段：HTML 结构（``heading_outline ... emoji_count``）+ 文本统计
    （``chars ... reading_time_min``）+ 标题特征（``title_chars, has_number,
    punctuation_tags``）+ ``notes``。任何输入都不抛异常。
    """
    notes: list[str] = []
    html_text = html if isinstance(html, str) else ""
    body = text if isinstance(text, str) else ""
    title_text = title if isinstance(title, str) else ""

    try:
        html_part = _html_stats(html_text)
        html_note = html_part.pop("_note", "")
        if html_note:
            notes.append(html_note)
    except Exception as exc:  # noqa: BLE001 双保险：测量绝不拖垮主链路
        html_part = _empty_html_stats("")
        html_part.pop("_note", None)
        notes.append(f"HTML 结构统计异常，已降级为空: {exc}"[:160])

    if not body.strip():
        notes.append("正文为空")
    text_part = _text_stats(body)
    text_part["emoji_count"] = len(EMOJI_RE.findall(body))
    if html_part["paragraph_count"] == 0 and text_part["paragraph_count_text"] > 0:
        notes.append("HTML 无 <p> 段落，段落数按正文换行估算")
    title_part = _title_features(title_text)

    return {
        **html_part,
        **text_part,
        **title_part,
        "published_at": published_at if isinstance(published_at, str) else None,
        "notes": notes,
    }

"""文章轨确定性统计：给文章方法论提示词的 ``stats[]``（模型只能引用这些 id）。

文章轨（公众号导入内容）通常没有播放/点赞快照：这种情况必须输出
``available: false`` 的条目并说明「无互动数据」，绝不拿 0 或估算数字冒充实测。
字数/段长/句长/问句比/配图均值/标题特征/发布节奏全部从测量与语料确定性聚合。
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ContentItem
from app.services.creator_report_service import build_creator_report

_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _stat(
    stat_id: str,
    label: str,
    value: Any,
    unit: str = "",
    *,
    note: str = "",
    available: bool | None = None,
) -> dict:
    if available is None:
        available = value is not None
    out = {
        "id": stat_id,
        "label": label,
        "value": value,
        "unit": unit,
        "available": bool(available),
    }
    if note:
        out["note"] = note
    return out


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    vals = sorted(values)
    n = len(vals)
    mid = n // 2
    if n % 2:
        return round(float(vals[mid]), 2)
    return round((float(vals[mid - 1]) + float(vals[mid])) / 2.0, 2)


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _resolve_report(db: Session, work_refs: list[dict]) -> dict | None:
    content_ids = [ref.get("content_id") for ref in work_refs if ref.get("content_id") is not None]
    rows = (
        list(db.scalars(select(ContentItem).where(ContentItem.id.in_(content_ids))).all())
        if content_ids
        else []
    )
    author_id = next((r.author_id for r in rows if r.author_id), "")
    if not author_id:
        author_id = next((str(ref.get("author_id")) for ref in work_refs if ref.get("author_id")), "")
    if not author_id:
        return None
    platform = Counter(r.platform for r in rows).most_common(1)[0][0] if rows else work_refs[0].get("platform")
    try:
        return build_creator_report(db, author_id, platform=platform)
    except LookupError:
        return None


def collect_article_stats(
    db: Session,
    work_refs: list[dict],
    cards: list[dict],
    measurements: list[dict] | dict[int, dict] | None = None,
) -> list[dict]:
    """汇总文章轨统计清单。

    Args:
        work_refs: 语料作品引用（``content_id/title/published_at``）。
        cards: 每作品卡片列表（元素含 ``work_id/content_id``、``card``、可选 ``measurements``）。
        measurements: 测量字典列表或 ``work_id → measurements`` 映射；缺省时从 ``cards`` 内取。
    """
    stats: list[dict] = []
    stats.append(_stat("article.work_count", "纳入统计的文章数", len(work_refs), "篇"))

    # 归并测量：优先显式参数，其次 cards 内嵌
    meas_list: list[dict] = []
    if isinstance(measurements, dict):
        meas_list = [m for m in measurements.values() if isinstance(m, dict)]
    elif isinstance(measurements, list):
        meas_list = [m for m in measurements if isinstance(m, dict)]
    if not meas_list:
        meas_list = [
            item["measurements"]
            for item in cards or []
            if isinstance(item, dict) and isinstance(item.get("measurements"), dict)
        ]

    cards_list = [
        item.get("card") if isinstance(item.get("card"), dict) else item
        for item in cards or []
        if isinstance(item, dict)
    ]

    def _collect_meas(getter):
        values: list[float] = []
        for m in meas_list:
            val = getter(m)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                values.append(float(val))
        return values

    chars = _collect_meas(lambda m: m.get("chars"))
    para_avg = _collect_meas(lambda m: (m.get("paragraph_lengths") or {}).get("avg"))
    para_median = _collect_meas(lambda m: (m.get("paragraph_lengths") or {}).get("median"))
    sent_avg = _collect_meas(lambda m: (m.get("sentence_length") or {}).get("avg"))
    sent_median = _collect_meas(lambda m: (m.get("sentence_length") or {}).get("median"))
    question_ratio = _collect_meas(lambda m: m.get("question_ratio"))
    exclamation = _collect_meas(lambda m: m.get("exclamation_count"))
    first_person = _collect_meas(lambda m: m.get("first_person_count"))
    second_person = _collect_meas(lambda m: m.get("second_person_count"))
    image_count = _collect_meas(lambda m: m.get("image_count"))
    heading_count = _collect_meas(lambda m: len(m.get("heading_outline") or []))
    list_count = _collect_meas(lambda m: m.get("list_count"))
    reading_time = _collect_meas(lambda m: m.get("reading_time_min"))
    title_number_flags = [bool(m.get("has_number")) for m in meas_list if "has_number" in m]

    stats.append(_stat("article.chars_avg", "平均字数", _mean(chars), "字"))
    stats.append(_stat("article.chars_median", "字数中位数", _median(chars), "字"))
    stats.append(_stat("article.paragraph_chars_avg", "平均段长", _mean(para_avg), "字"))
    stats.append(_stat("article.paragraph_chars_median", "段长中位数", _median(para_median), "字"))
    stats.append(_stat("article.sentence_chars_avg", "平均句长", _mean(sent_avg), "字"))
    stats.append(_stat("article.sentence_chars_median", "句长中位数", _median(sent_median), "字"))
    stats.append(_stat("article.question_ratio_avg", "平均问句比例", _mean(question_ratio), "比例"))
    stats.append(_stat("article.exclamation_count_avg", "平均感叹号数", _mean(exclamation), "个"))
    stats.append(_stat("article.first_person_count_avg", "平均第一人称（我）出现次数", _mean(first_person), "次"))
    stats.append(_stat("article.second_person_count_avg", "平均第二人称（你）出现次数", _mean(second_person), "次"))
    stats.append(_stat("article.image_count_avg", "平均配图数", _mean(image_count), "张"))
    stats.append(_stat("article.heading_count_avg", "平均小标题数", _mean(heading_count), "个"))
    stats.append(_stat("article.list_count_avg", "平均列表数", _mean(list_count), "个"))
    stats.append(_stat("article.reading_time_min_avg", "平均阅读时长估算", _mean(reading_time), "分钟"))
    stats.append(
        _stat(
            "article.title_has_number_ratio",
            "标题含数字的占比",
            round(sum(title_number_flags) / len(title_number_flags), 3) if title_number_flags else None,
            "比例",
        )
    )
    stats.append(
        _stat(
            "article.with_headings_ratio",
            "有小标题的文章占比",
            round(sum(1 for v in heading_count if v > 0) / len(heading_count), 3) if heading_count else None,
            "比例",
        )
    )

    # ---- 发布节奏 ----
    times = [dt for dt in (_parse_dt(ref.get("published_at")) for ref in work_refs) if dt is not None]
    if times:
        weekday = [0] * 7
        hour = [0] * 24
        for t in times:
            weekday[t.weekday()] += 1
            hour[t.hour] += 1
        peak_idx = max(range(7), key=lambda i: weekday[i])
        stats.append(
            _stat(
                "article.posting_by_weekday",
                "发布星期分布",
                {_WEEKDAYS[i]: weekday[i] for i in range(7) if weekday[i]},
                "篇",
            )
        )
        stats.append(
            _stat(
                "article.posting_best_hours",
                "高频发布时段（小时）",
                sorted([h for h in range(24) if hour[h]], key=lambda h: -hour[h])[:3],
                "点",
            )
        )
        stats.append(
            _stat(
                "article.posting_peak_weekday",
                "高频发布星期",
                _WEEKDAYS[peak_idx] if weekday[peak_idx] else None,
                "",
                note=f"{weekday[peak_idx]} 篇" if weekday[peak_idx] else "",
            )
        )
    else:
        stats.append(_stat("article.posting_by_weekday", "发布星期分布", None, "篇", note="缺发布时间", available=False))

    # ---- 互动数据（公众号导入内容通常没有）----
    report = _resolve_report(db, work_refs)
    overview = (report or {}).get("overview") or {}
    snapshot_count = int(overview.get("snapshot_count") or 0)
    interaction_entries = (
        ("article.snapshot_count", "有互动快照的文章数", "篇"),
        ("article.avg_play", "平均阅读/播放", "次"),
        ("article.median_play", "阅读/播放中位数", "次"),
        ("article.avg_like", "平均点赞", "次"),
        ("article.avg_engagement_rate", "平均互动率", "比例"),
    )
    if report and snapshot_count > 0:
        stats.append(_stat("article.snapshot_count", "有互动快照的文章数", snapshot_count, "篇"))
        stats.append(_stat("article.avg_play", "平均阅读/播放", round(float(overview.get("avg_play") or 0), 1), "次"))
        stats.append(
            _stat("article.median_play", "阅读/播放中位数", round(float(overview.get("median_play") or 0), 1), "次")
        )
        stats.append(_stat("article.avg_like", "平均点赞", round(float(overview.get("avg_like") or 0), 1), "次"))
        stats.append(
            _stat(
                "article.avg_engagement_rate",
                "平均互动率",
                round(float(overview.get("avg_engagement_rate") or 0), 4),
                "比例",
            )
        )
    else:
        note = "无互动快照数据，禁止在报告中编造阅读/点赞数字"
        for sid, label, unit in interaction_entries:
            stats.append(_stat(sid, label, None, unit, note=note, available=False))

    # 卡片侧补充（如卡片里有可复用的定性信号时，不参与数字题）
    if cards_list:
        stats.append(_stat("article.card_count", "已产出卡片数", len(cards_list), "篇"))
    return stats

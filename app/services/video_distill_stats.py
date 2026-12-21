"""视频轨确定性统计：给方法论提示词的 ``stats[]``（模型只能引用这里算好的数字）。

为什么单独一层：方法论章节不能自己「估」数字（平均镜长、切点密度、BGM 覆盖率、
卡点比……）。这里全部由后端从互动快照、视觉信号和工艺拆解里确定性算出，给每个
统计一个稳定 ``id``；提示词与校验只允许模型在 ``stat_refs`` 里引用这些 id。

红线：
- 只读聚合，不写库、不调模型；
- 拿不到的数据输出 ``available: false``（value 为 None + note 说明），绝不编数字。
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


def _cadence_from_refs(work_refs: list[dict]) -> dict | None:
    times = [dt for dt in (_parse_dt(ref.get("published_at")) for ref in work_refs) if dt is not None]
    if not times:
        return None
    weekday = [0] * 7
    hour = [0] * 24
    for t in times:
        weekday[t.weekday()] += 1
        hour[t.hour] += 1
    best_hours = sorted([h for h in range(24) if hour[h]], key=lambda h: -hour[h])[:3]
    peak_idx = max(range(7), key=lambda i: weekday[i])
    return {
        "by_weekday": [{"weekday": _WEEKDAYS[i], "count": weekday[i]} for i in range(7)],
        "by_hour": [{"hour": h, "count": hour[h]} for h in range(24)],
        "best_hours": best_hours,
        "peak_weekday": _WEEKDAYS[peak_idx] if weekday[peak_idx] else None,
        "weekday_peak_count": weekday[peak_idx],
    }


def _resolve_report(db: Session, work_refs: list[dict]) -> dict | None:
    """尝试用作者维度报告补齐互动数字（找不到/无作者信息时返回 None，不抛错）。"""
    content_ids = [ref.get("content_id") for ref in work_refs if ref.get("content_id") is not None]
    rows = (
        list(
            db.scalars(
                select(ContentItem).where(ContentItem.id.in_(content_ids))
            ).all()
        )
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


def collect_video_stats(
    db: Session,
    work_refs: list[dict],
    cards: list[dict],
) -> list[dict]:
    """汇总视频轨统计清单。

    Args:
        work_refs: 语料作品引用（``content_id/asset_id/title/published_at/duration_sec``）。
        cards: 每作品蒸馏产物列表，元素可含 ``work_id/content_id``、``craft``（工艺拆解
            JSON）与 ``measurements``（确定性测量 JSON）；缺哪个就跳过对应统计。
    """
    stats: list[dict] = []
    stats.append(_stat("video.work_count", "纳入统计的作品数", len(work_refs), "条"))

    report = _resolve_report(db, work_refs)
    if report:
        overview = report.get("overview") or {}
        snapshot_count = int(overview.get("snapshot_count") or 0)
        if snapshot_count > 0:
            stats.append(_stat("video.snapshot_count", "有互动快照的作品数", snapshot_count, "条"))
            stats.append(_stat("video.avg_play", "平均播放", round(float(overview.get("avg_play") or 0), 1), "次"))
            stats.append(_stat("video.median_play", "播放中位数", round(float(overview.get("median_play") or 0), 1), "次"))
            stats.append(_stat("video.avg_like", "平均点赞", round(float(overview.get("avg_like") or 0), 1), "次"))
            stats.append(_stat("video.avg_comment", "平均评论", round(float(overview.get("avg_comment") or 0), 1), "条"))
            stats.append(
                _stat(
                    "video.avg_engagement_rate",
                    "平均互动率",
                    round(float(overview.get("avg_engagement_rate") or 0), 4),
                    "比例",
                )
            )
            viral_rules = report.get("viral_rules") or {}
            stats.append(
                _stat(
                    "video.viral_count",
                    "爆款条数（按账号中位数口径）",
                    int(viral_rules.get("count") or 0),
                    "条",
                    note=f"阈值 = 中位数 × {viral_rules.get('threshold_multiple')}",
                )
            )
        else:
            note = "无互动快照数据"
            for sid, label, unit in (
                ("video.snapshot_count", "有互动快照的作品数", "条"),
                ("video.avg_play", "平均播放", "次"),
                ("video.median_play", "播放中位数", "次"),
                ("video.avg_like", "平均点赞", "次"),
                ("video.avg_comment", "平均评论", "条"),
                ("video.avg_engagement_rate", "平均互动率", "比例"),
                ("video.viral_count", "爆款条数（按账号中位数口径）", "条"),
            ):
                stats.append(_stat(sid, label, None, unit, note=note, available=False))
    else:
        for sid, label, unit in (
            ("video.avg_play", "平均播放", "次"),
            ("video.median_play", "播放中位数", "次"),
            ("video.avg_like", "平均点赞", "次"),
            ("video.avg_engagement_rate", "平均互动率", "比例"),
        ):
            stats.append(_stat(sid, label, None, unit, note="缺少作者互动数据", available=False))

    cadence = (report or {}).get("cadence") or _cadence_from_refs(work_refs)
    if cadence:
        stats.append(
            _stat(
                "video.posting_best_hours",
                "高频发布时段（小时）",
                cadence.get("best_hours") or [],
                "点",
            )
        )
        weekday_counts = {d["weekday"]: d["count"] for d in cadence.get("by_weekday") or []}
        peak_weekday = max(weekday_counts, key=lambda k: weekday_counts[k]) if weekday_counts else None
        stats.append(
            _stat(
                "video.posting_peak_weekday",
                "高频发布星期",
                peak_weekday,
                "",
                note=f"{peak_weekday} {weekday_counts.get(peak_weekday, 0)} 条" if peak_weekday else "",
            )
        )

    # ---- craft / measurements 聚合 ----
    craft_items: list[dict] = []
    measurement_items: list[dict] = []
    for item in cards or []:
        if not isinstance(item, dict):
            continue
        craft = item.get("craft")
        if isinstance(craft, dict) and craft:
            craft_items.append(craft)
        meas = item.get("measurements")
        if isinstance(meas, dict) and meas:
            measurement_items.append(meas)

    stats.append(_stat("video.craft_work_count", "完成工艺拆解的作品数", len(craft_items), "条"))

    shot_counts: list[float] = []
    asls: list[float] = []
    cpm: list[float] = []
    opening3: list[float] = []
    transition_counter: Counter[str] = Counter()
    technique_counter: Counter[str] = Counter()
    bgm_flags: list[bool] = []
    subtitle_flags: list[bool] = []
    hears_audio_flags: list[bool] = []
    shot_source_counter: Counter[str] = Counter()

    for craft in craft_items:
        shots = craft.get("shots") if isinstance(craft.get("shots"), list) else []
        if shots:
            shot_counts.append(float(len(shots)))
            durations: list[float] = []
            for shot in shots:
                if not isinstance(shot, dict):
                    continue
                try:
                    start, end = float(shot.get("start")), float(shot.get("end"))
                except (TypeError, ValueError):
                    continue
                if end > start:
                    durations.append(end - start)
            if durations:
                asls.append(sum(durations) / len(durations))
            opening3.append(float(sum(1 for s in shots if isinstance(s, dict) and float(s.get("start") or 0) < 3.0)))
        for tr in craft.get("transitions") or []:
            if isinstance(tr, dict) and tr.get("type"):
                transition_counter[str(tr.get("type"))] += 1
        editing = craft.get("editing") if isinstance(craft.get("editing"), dict) else {}
        for tech in editing.get("techniques") or []:
            if isinstance(tech, dict) and tech.get("type"):
                technique_counter[str(tech.get("type"))] += 1
        sound = craft.get("sound") if isinstance(craft.get("sound"), dict) else {}
        music = sound.get("music") if isinstance(sound.get("music"), dict) else {}
        bgm_flags.append(bool(music.get("present")))
        if isinstance(sound.get("model_hears_audio"), bool):
            hears_audio_flags.append(bool(sound.get("model_hears_audio")))
        subtitles = craft.get("subtitles") if isinstance(craft.get("subtitles"), dict) else {}
        subtitle_flags.append(bool(subtitles.get("present")))

    for meas in measurement_items:
        shot_source = meas.get("shot_source")
        if shot_source:
            shot_source_counter[str(shot_source)] += 1
        shot_stats = meas.get("shot_stats") if isinstance(meas.get("shot_stats"), dict) else {}
        if not shot_counts and shot_stats.get("shot_count") is not None:
            shot_counts.append(float(shot_stats["shot_count"]))
        if shot_stats.get("avg_shot_length_sec") is not None:
            asls.append(float(shot_stats["avg_shot_length_sec"]))
        if shot_stats.get("cuts_per_minute") is not None:
            cpm.append(float(shot_stats["cuts_per_minute"]))
        if shot_stats.get("opening_3s_shot_count") is not None:
            opening3.append(float(shot_stats["opening_3s_shot_count"]))

    stats.append(_stat("video.shot_count_avg", "平均镜头数", _mean(shot_counts), "个"))
    stats.append(_stat("video.avg_shot_length_sec", "平均镜长（ASL）", _mean(asls), "秒"))
    stats.append(_stat("video.cuts_per_minute_avg", "平均每分钟切点数", _mean(cpm), "次/分"))
    stats.append(_stat("video.opening_3s_shot_count_avg", "开场 3 秒内平均镜头数", _mean(opening3), "个"))
    stats.append(
        _stat(
            "video.transition_type_distribution",
            "转场类型分布",
            dict(transition_counter.most_common()) if transition_counter else None,
            "次",
        )
    )
    stats.append(
        _stat(
            "video.editing_technique_counts",
            "剪辑技法频次",
            dict(technique_counter.most_common()) if technique_counter else None,
            "次",
        )
    )
    stats.append(
        _stat(
            "video.bgm_coverage",
            "BGM 覆盖率（有音乐的拆解占比）",
            round(sum(bgm_flags) / len(bgm_flags), 3) if bgm_flags else None,
            "比例",
        )
    )
    stats.append(
        _stat(
            "video.subtitle_coverage",
            "字幕覆盖率（有字幕的拆解占比）",
            round(sum(subtitle_flags) / len(subtitle_flags), 3) if subtitle_flags else None,
            "比例",
        )
    )
    if hears_audio_flags:
        stats.append(
            _stat(
                "video.model_hears_audio_ratio",
                "模型确认听到声音的占比",
                round(sum(hears_audio_flags) / len(hears_audio_flags), 3),
                "比例",
                note="False 表示该次拆解模型自报未听到音频，声音结论需谨慎",
            )
        )
    else:
        stats.append(
            _stat(
                "video.model_hears_audio_ratio",
                "模型确认听到声音的占比",
                None,
                "比例",
                note="工艺拆解未报告模型听音状态",
                available=False,
            )
        )

    beat_ratios: list[float] = []
    for meas in measurement_items:
        beat = meas.get("beat") if isinstance(meas.get("beat"), dict) else {}
        if beat.get("available") and beat.get("cut_on_beat_ratio") is not None:
            beat_ratios.append(float(beat["cut_on_beat_ratio"]))
    stats.append(
        _stat(
            "video.cut_on_beat_ratio_median",
            "卡点比中位数（切点落在节拍上的比例）",
            _median(beat_ratios),
            "比例",
            note=""
            if beat_ratios
            else "节拍分析不可用（librosa 未安装、无音轨或未检测到稳定节拍）",
        )
    )

    if shot_source_counter:
        stats.append(
            _stat(
                "video.shot_source_distribution",
                "镜头切分来源分布",
                dict(shot_source_counter),
                "条",
                note="scdet_fallback 表示 Scenedetect 不可用，用 scdet 切点合成",
            )
        )
    return stats

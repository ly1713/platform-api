"""博主蒸馏报告 Markdown 渲染：按 ``run.track`` 分发到视频/文章章节。

导出接口 ``GET /api/creator-distill/runs/{id}/export`` 直接调用
``render_report_markdown(run)``。报告顶部固定放「覆盖审计」「校验状态」「数据统计」，
让读者先知道哪些作品被纳入/排除、哪些结论证据不足，再看方法论章节。

证据统一渲染成可回查的形式：
- 视频轨：``作品《标题》 · 镜头 s1,s2 · 时间点 0:03-0:08 · 引语「…」``
- 文章轨：``作品《标题》 · 字符 [120, 168] · 引语「…」``
"""

from __future__ import annotations

from typing import Any

from app.core.article_distill_contract import (
    ARTICLE_GLOBAL_SECTION_SPEC,
    ARTICLE_PILLAR_SECTION_SPEC,
)
from app.core.video_distill_contract import (
    VIDEO_GLOBAL_SECTION_SPEC,
    VIDEO_PILLAR_SECTION_SPEC,
)

_ARTICLE_GLOBAL_LABELS = {key: label for key, label, _c in ARTICLE_GLOBAL_SECTION_SPEC}
_ARTICLE_PILLAR_LABELS = {key: label for key, label, _c in ARTICLE_PILLAR_SECTION_SPEC}
_VIDEO_GLOBAL_LABELS = {key: label for key, label, _c in VIDEO_GLOBAL_SECTION_SPEC}
_VIDEO_PILLAR_LABELS = {key: label for key, label, _c in VIDEO_PILLAR_SECTION_SPEC}

_VIDEO_GLOBAL_ORDER = tuple(key for key, _label, _c in VIDEO_GLOBAL_SECTION_SPEC)
_ARTICLE_GLOBAL_ORDER = tuple(key for key, _label, _c in ARTICLE_GLOBAL_SECTION_SPEC)

_OVERVIEW_LABELS = {
    "positioning": "账号定位",
    "audience": "目标受众",
    "promise": "价值承诺",
    "platform_fit": "平台适配",
    "reader_persona": "读者画像",
}


# ------------------------------------------------------------------ 小工具


def _s(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _fmt_mmss(seconds: Any) -> str:
    try:
        total = max(0.0, float(seconds))
    except (TypeError, ValueError):
        return str(seconds)
    m = int(total // 60)
    s = total - m * 60
    return f"{m}:{s:04.1f}" if abs(s - round(s)) > 1e-6 else f"{m}:{int(round(s)):02d}"


def _work_titles(run) -> dict[int, str]:
    titles: dict[int, str] = {}
    works = (run.corpus or {}).get("works") or []
    for work in works:
        if isinstance(work, dict) and work.get("content_id") is not None:
            try:
                key = int(work["content_id"])
            except (TypeError, ValueError):
                continue
            titles[key] = _s(work.get("title")) or f"作品#{work['content_id']}"
    return titles


def _title_for(wid: Any, titles: dict[int, str]) -> str:
    if wid is None:
        return "作品"
    try:
        return titles.get(int(wid), f"作品#{wid}")
    except (TypeError, ValueError):
        return f"作品#{wid}"


def _render_evidence_item(ev: Any, titles: dict[int, str], track: str) -> str:
    if not isinstance(ev, dict):
        return ""
    wid = ev.get("work_id")
    title = _title_for(wid, titles)
    parts = [f"作品《{title}》"]
    if track == "video":
        shot_ids = [str(s) for s in (ev.get("shot_ids") or []) if str(s)]
        if shot_ids:
            parts.append(f"镜头 {', '.join(shot_ids)}")
        times = ev.get("times") or []
        if times:
            parts.append("时间点 " + ", ".join(_fmt_mmss(t) for t in times))
    else:
        if ev.get("char_start") is not None and ev.get("char_end") is not None:
            parts.append(f"字符 [{ev.get('char_start')}, {ev.get('char_end')}]")
    quote = _s(ev.get("quote"))
    if quote:
        parts.append(f"引语「{quote}」")
    return "- " + " · ".join(parts)


def _render_evidence_block(evidence: Any, titles: dict[int, str], track: str, indent: str = "") -> list[str]:
    lines: list[str] = []
    for ev in evidence or []:
        line = _render_evidence_item(ev, titles, track)
        if line:
            lines.append(indent + line)
    return lines


def _render_section(title: str, section: Any, titles: dict[int, str], track: str, *, level: int = 2) -> list[str]:
    if not isinstance(section, dict):
        return []
    lines = [f"{'#' * level} {title}", ""]
    summary = _s(section.get("summary"))
    if summary:
        lines.extend([summary, ""])
    if section.get("insufficient_evidence"):
        lines.extend(["> ⚠️ 证据不足：本节结论依据有限，使用时请留意。", ""])
    items = section.get("items") or []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_title = _s(item.get("title"))
        detail = _s(item.get("detail"))
        when_to_use = _s(item.get("when_to_use"))
        if item_title:
            lines.append(f"- **{item_title}**")
        if detail:
            lines.append(f"  - {detail}")
        if when_to_use:
            lines.append(f"  - 何时用：{when_to_use}")
        stat_refs = item.get("stat_refs") or []
        if stat_refs:
            lines.append(f"  - 引用统计：{', '.join(str(s) for s in stat_refs)}")
        if item.get("insufficient_evidence"):
            lines.append("  - ⚠️ 证据不足")
        for line in _render_evidence_block(item.get("evidence"), titles, track, indent="  "):
            lines.append(line)
    if not summary and not items:
        lines.append("（无内容）")
    ev_lines = _render_evidence_block(section.get("evidence"), titles, track)
    if ev_lines:
        lines.extend(["", "证据：", *ev_lines])
    lines.append("")
    return lines


def _render_overview(overview: Any, titles: dict[int, str], track: str) -> list[str]:
    if not isinstance(overview, dict):
        return []
    lines = ["## 账号定位与人设", ""]
    field_order = (
        ("positioning", "audience", "promise", "platform_fit")
        if track == "video"
        else ("positioning", "reader_persona", "promise")
    )
    for key in field_order:
        value = _s(overview.get(key))
        if value:
            lines.append(f"- **{_OVERVIEW_LABELS.get(key, key)}**：{value}")
    if overview.get("insufficient_evidence"):
        lines.append("- ⚠️ 证据不足：账号定位依据有限。")
    ev_lines = _render_evidence_block(overview.get("evidence"), titles, track, indent="  ")
    if ev_lines:
        lines.extend(["", "证据：", *ev_lines])
    lines.append("")
    return lines


def _render_pillar(pillar: Any, titles: dict[int, str], track: str, index: int) -> list[str]:
    if not isinstance(pillar, dict):
        return []
    name = _s(pillar.get("name")) or _s(pillar.get("pillar_id")) or f"栏目 {index}"
    lines = [f"### 栏目 {index}：{name}", ""]
    if pillar.get("insufficient_evidence"):
        lines.extend(["> ⚠️ 该栏目证据不足。", ""])
    summary = _s(pillar.get("summary"))
    if summary:
        lines.extend([summary, ""])
    when_to_use = pillar.get("when_to_use") or []
    if when_to_use:
        lines.append("**何时用**：")
        lines.extend(f"- {item}" for item in when_to_use)
        lines.append("")
    spec = VIDEO_PILLAR_SECTION_SPEC if track == "video" else ARTICLE_PILLAR_SECTION_SPEC
    labels = _VIDEO_PILLAR_LABELS if track == "video" else _ARTICLE_PILLAR_LABELS
    sections = pillar.get("sections") or {}
    if isinstance(sections, dict):
        for key, _label, _critical in spec:
            if key in sections and sections[key]:
                lines.extend(_render_section(labels.get(key, key), sections[key], titles, track, level=4))
    answers = pillar.get("answers") or []
    if answers:
        lines.extend(["#### 多视角问答", ""])
        for ans in answers:
            if not isinstance(ans, dict):
                continue
            perspective = _s(ans.get("perspective"))
            question = _s(ans.get("question"))
            answer = _s(ans.get("answer"))
            lines.append(f"- **[{perspective}] {question}**")
            if answer:
                lines.append(f"  - {answer}")
            for line in _render_evidence_block(ans.get("evidence"), titles, track, indent="  "):
                lines.append(line)
        lines.append("")
    return lines


def _render_stats(stats: Any) -> list[str]:
    if not isinstance(stats, list) or not stats:
        return []
    lines = ["## 后端确定性统计", "", "| 统计 | 值 | 说明 |", "|---|---|---|"]
    for stat in stats:
        if not isinstance(stat, dict):
            continue
        label = _s(stat.get("label")) or _s(stat.get("id"))
        value = stat.get("value")
        if not stat.get("available", value is not None):
            value_txt = "不可得"
        elif isinstance(value, (dict, list)):
            value_txt = ", ".join(f"{k}={v}" for k, v in value.items()) if isinstance(value, dict) else ", ".join(map(str, value))
        else:
            value_txt = str(value)
        unit = _s(stat.get("unit"))
        if unit and value_txt != "不可得":
            value_txt = f"{value_txt} {unit}"
        note = _s(stat.get("note"))
        lines.append(f"| {label} (`{stat.get('id', '')}`) | {value_txt} | {note} |")
    lines.append("")
    return lines


def _render_coverage(run) -> list[str]:
    corpus = run.corpus or {}
    counts = corpus.get("counts") or {}
    window = corpus.get("window") or {}
    works = corpus.get("works") or []
    lines = ["## 覆盖审计", ""]
    lines.append(f"- 语料指纹：`{run.corpus_hash or corpus.get('corpus_hash') or ''}`")
    if window.get("start") or window.get("end"):
        lines.append(f"- 语料时间窗：{window.get('start') or '—'} ~ {window.get('end') or '—'}")
    lines.append(
        "- 作品盘点：总数 {total}，去重 {deduped}，排除 {excluded}，"
        "可用 {ready}，缺转录 {need_transcribe}，缺视频 {missing_media}，"
        "抽样纳入 {selected}（未抽样 {not_sampled}）".format(
            total=counts.get("total", 0),
            deduped=counts.get("deduped", 0),
            excluded=counts.get("excluded", 0),
            ready=counts.get("ready", 0),
            need_transcribe=counts.get("need_transcribe", 0),
            missing_media=counts.get("missing_media", 0),
            selected=counts.get("selected", len(works)),
            not_sampled=counts.get("not_sampled", 0),
        )
    )
    failed = [w for w in works if isinstance(w, dict) and w.get("status") == "failed"]
    if failed:
        lines.append(f"- 失败作品（{len(failed)} 条）：")
        for work in failed:
            lines.append(f"  - 《{_s(work.get('title')) or work.get('content_id')}》：{_s(work.get('error')) or '处理失败'}")
    excluded = corpus.get("excluded_reasons") or []
    if excluded:
        lines.append(f"- 排除原因（展示前 {min(len(excluded), 20)} 条，共 {len(excluded)} 条）：")
        for item in excluded[:20]:
            if isinstance(item, dict):
                lines.append(f"  - 《{_s(item.get('title')) or item.get('content_id')}》：{_s(item.get('reason'))}")
    lines.append("")
    return lines


def _render_validation(run, validation: dict) -> list[str]:
    issues = validation.get("issues") or []
    lines = ["## 校验状态", ""]
    hard = [i for i in issues if isinstance(i, dict) and i.get("level") == "hard"]
    soft = [i for i in issues if isinstance(i, dict) and i.get("level") != "hard"]
    lines.append(f"- 严重问题（hard）：{len(hard)} 条；提示（soft）：{len(soft)} 条")
    lines.append(f"- 是否使用过修复调用：{'是' if validation.get('repair_used') else '否'}")
    for issue in hard[:30]:
        lines.append(f"  - [hard] {_s(issue.get('code'))}: {_s(issue.get('message'))}")
    for issue in soft[:30]:
        lines.append(f"  - [soft] {_s(issue.get('code'))}: {_s(issue.get('message'))}")
    diff = validation.get("diff")
    if isinstance(diff, dict) and diff:
        lines.append("")
        lines.append("### 与上次完成运行相比")
        for key in ("added_works", "removed_works", "added_pillars", "removed_pillars", "stat_changes"):
            value = diff.get(key)
            if value:
                lines.append(f"- {key}: {value}")
    lines.append("")
    return lines


def _render_evidence_index(evidence_index: Any, titles: dict[int, str], track: str) -> list[str]:
    lines = ["## 证据索引", ""]
    rendered = _render_evidence_block(evidence_index, titles, track)
    if rendered:
        lines.extend(rendered)
    else:
        lines.append("（无）")
    lines.append("")
    return lines


def _render_uncertainties(report: dict) -> list[str]:
    lines: list[str] = []
    uncertainties = report.get("uncertainties") or []
    if uncertainties:
        lines.extend(["## 不确定性与数据盲区", ""])
        lines.extend(f"- {u}" for u in uncertainties if _s(u))
        lines.append("")
    if report.get("confidence") is not None:
        lines.insert(0, f"> 总体置信度：{report.get('confidence')}\n")
    return lines


# ------------------------------------------------------------------ 分轨渲染


def _render_video(run, report: dict, titles: dict[int, str]) -> list[str]:
    lines: list[str] = []
    lines.extend(_render_overview(report.get("overview"), titles, "video"))
    pillars = report.get("pillars") or []
    if pillars:
        lines.extend(["## 栏目方法论", ""])
        for idx, pillar in enumerate(pillars, start=1):
            lines.extend(_render_pillar(pillar, titles, "video", idx))
    global_playbook = report.get("global_playbook") or {}
    if isinstance(global_playbook, dict) and global_playbook:
        lines.extend(["## 全局方法论", ""])
        for key in _VIDEO_GLOBAL_ORDER:
            section = global_playbook.get(key)
            if section:
                lines.extend(_render_section(_VIDEO_GLOBAL_LABELS.get(key, key), section, titles, "video"))
    lines.extend(_render_evidence_index(report.get("evidence_index"), titles, "video"))
    return lines


def _render_language_fingerprint(fingerprint: Any, titles: dict[int, str]) -> list[str]:
    if not isinstance(fingerprint, dict):
        return []
    lines = ["## 语言风格指纹", ""]
    for key, label in (
        ("tone", "语气"),
        ("person", "人称"),
        ("sentence_habit", "句长与节奏习惯"),
        ("rhetoric", "修辞习惯"),
    ):
        value = _s(fingerprint.get(key))
        if value:
            lines.append(f"- **{label}**：{value}")
    catchphrases = fingerprint.get("catchphrases") or []
    if catchphrases:
        lines.append("")
        lines.append("**口头禅 / 高频表达**：")
        for item in catchphrases:
            if not isinstance(item, dict):
                continue
            wid = item.get("work_id")
            title = _title_for(wid, titles)
            rng = (
                f"字符 [{item.get('char_start')}, {item.get('char_end')}]"
                if item.get("char_start") is not None
                else ""
            )
            extra = " · ".join(x for x in (f"《{title}》", rng) if x)
            lines.append(f"- 「{_s(item.get('text'))}」" + (f"（{extra}）" if extra else ""))
    if fingerprint.get("insufficient_evidence"):
        lines.append("- ⚠️ 证据不足")
    ev_lines = _render_evidence_block(fingerprint.get("evidence"), titles, "article", indent="  ")
    if ev_lines:
        lines.extend(["", "证据：", *ev_lines])
    lines.append("")
    return lines


def _render_quote_library(quotes: Any, titles: dict[int, str]) -> list[str]:
    if not isinstance(quotes, list) or not quotes:
        return []
    lines = ["## 金句库", ""]
    for item in quotes:
        if not isinstance(item, dict):
            continue
        text = _s(item.get("text")) or _s(item.get("quote"))
        if not text:
            continue
        wid = item.get("work_id")
        title = _title_for(wid, titles)
        rng = (
            f"字符 [{item.get('char_start')}, {item.get('char_end')}]"
            if item.get("char_start") is not None
            else ""
        )
        why = _s(item.get("why"))
        suffix = " · ".join(x for x in (f"《{title}》", rng, why) if x)
        lines.append(f"- 「{text}」" + (f"（{suffix}）" if suffix else ""))
    lines.append("")
    return lines


def _render_article(run, report: dict, titles: dict[int, str]) -> list[str]:
    lines: list[str] = []
    lines.extend(_render_overview(report.get("overview"), titles, "article"))
    pillars = report.get("pillars") or []
    if pillars:
        lines.extend(["## 栏目方法论", ""])
        for idx, pillar in enumerate(pillars, start=1):
            lines.extend(_render_pillar(pillar, titles, "article", idx))
    lines.extend(["## 全局方法论", ""])
    for key in _ARTICLE_GLOBAL_ORDER:
        section = report.get(key)
        if section:
            lines.extend(_render_section(_ARTICLE_GLOBAL_LABELS.get(key, key), section, titles, "article"))
    lines.extend(_render_language_fingerprint(report.get("language_fingerprint"), titles))
    lines.extend(_render_quote_library(report.get("quote_library"), titles))
    lines.extend(_render_evidence_index(report.get("evidence_index"), titles, "article"))
    return lines


def render_report_markdown(run) -> str:
    """把 run 的最终报告渲染成 Markdown（未生成报告时抛 ValueError）。"""
    report = run.report if isinstance(run.report, dict) else None
    if report is None:
        raise ValueError("报告尚未生成")
    track = run.track or ""
    titles = _work_titles(run)
    author = _s(run.author_name) or _s(run.author_id) or "未知作者"
    track_label = "视频轨" if track == "video" else "文章轨"

    lines: list[str] = [f"# 博主蒸馏报告 · {author}", ""]
    lines.append(f"- 轨道：{track_label}")
    lines.append(f"- 平台：{run.platform}")
    lines.append(f"- 运行：#{run.id}（状态 {run.status}）")
    if run.finished_at is not None:
        lines.append(f"- 完成时间：{run.finished_at.isoformat()}")
    lines.append(f"- 契约版本：{run.contract_version or report.get('contract_version') or ''}")
    if report.get("confidence") is not None:
        lines.append(f"- 总体置信度：{report.get('confidence')}")
    lines.append("")

    lines.extend(_render_coverage(run))
    lines.extend(_render_validation(run, dict(run.validation or {})))
    lines.extend(_render_uncertainties(report))
    lines.extend(_render_stats(report.get("stats")))

    if track == "video":
        lines.extend(_render_video(run, report, titles))
    else:
        lines.extend(_render_article(run, report, titles))

    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines) + "\n"

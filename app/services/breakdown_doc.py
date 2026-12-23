"""把一份爆款拆解渲染成 Markdown 文档。

为什么需要这一层
----------------
拆解报告本身是结构化 JSON（``ViralBreakdown`` 一行 + ``sections`` / ``comment_insights``
/ ``data_context`` 三块）。前端有自己的渲染（``web/src/pages/Assets.vue``），但
**「文档落入」是外部 agent 的核心诉求**：Gemini 这类客户端拿不到 Vue 组件，它要的
是一份能直接带走、能贴进笔记、能进知识库的文本。

导出端点 ``/api/assets/export`` 原本只导出「标题 + 摘要 + 标签 + 转录」，**不含
拆解结论、也不含互动数据**。于是「按这些数据做爆款拆解」这条链的最后一公里是断的：
数据拿到了、拆解做完了，导出来的文档里却没有它们。

字段口径与前端逐一对齐（``Assets.vue`` 的 ``.bd-*`` 区块），避免同一份报告在
网页上和文档里说法不同。这里刻意**不**引入模板引擎：仓库没有这个依赖，一张
Markdown 不需要它。
"""

from __future__ import annotations

from typing import Any


def _num(value: Any) -> str:
    """数字转人读文本：None 显示「未知」而不是 0（0 是真实数据，不能混为一谈）。"""
    if value is None:
        return "未知"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if isinstance(value, int):
            return f"{value:,}"
        return f"{value:.2f}".rstrip("0").rstrip(".")
    return str(value)


def _pct(value: Any, digits: int = 1) -> str:
    if value is None:
        return "未知"
    try:
        return f"{float(value) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return _num(value)


def _mult(value: Any) -> str:
    """倍数：``2.4×``。None（分母为 0）与 0 都如实显示，不粉饰。"""
    if value is None:
        return "未知"
    try:
        return f"{float(value):.1f}×"
    except (TypeError, ValueError):
        return _num(value)


def _join(value: Any, sep: str = "；") -> str:
    if not value:
        return ""
    if isinstance(value, (list, tuple)):
        return sep.join(str(v) for v in value if v not in (None, ""))
    return str(value)


def _as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list:
    if isinstance(value, list):
        return value
    if value in (None, "", {}):
        return []
    return [value]


def _raw_text(value: Any) -> str:
    if isinstance(value, dict) and set(value) == {"raw"}:
        return str(value.get("raw"))
    return str(value)


def _md_cell(value: Any) -> str:
    """Markdown 表格单元格转义：竖线转义、换行折成空格（模型输出里的 | 或换行会撕坏表格）。"""
    text = " ".join(str(value if value is not None else "").splitlines())
    return text.replace("|", "\\|")


def render_breakdown_markdown(
    *,
    title: str,
    breakdown: dict,
    metrics: dict | None = None,
    comments: list[dict] | None = None,
    comment_total: int | None = None,
    source: dict | None = None,
) -> str:
    """渲染一份「爆款拆解」Markdown。

    Args:
        title: 素材标题。
        breakdown: ``/api/assets/{id}/breakdown`` 的响应体（或等价的 dict）。
        metrics: 互动指标（``data_context`` 优先；没有就退回原素材的快照）。
        comments: 评论摘要（昵称 / 点赞 / 正文），用来证明结论的依据。
        comment_total: 评论总数（``comments`` 可能只是 Top-N）。
        source: 平台 / 作者 / 链接等出处信息。

    设计取舍：**数据在前、结论在后**。读者先看「这条到底多少人看、互动多好」，
    再看「所以为什么火」——反过来会让结论失去参照。

    历史/外部坏数据里任何一段都可能是字符串、列表或数字（MOD7）：每段先做
    类型守卫，坏数据按原文展示而不是抛 AttributeError 让导出接口 500。
    """
    source = _as_dict(source)
    breakdown = _as_dict(breakdown)
    sections_raw = breakdown.get("sections")
    sections = _as_dict(sections_raw)
    insights_raw = breakdown.get("comment_insights")
    insights = _as_dict(insights_raw)
    # ``data_context`` 是后端确定性算的（倍数/分位/互动率），比裸指标更有解释力；
    # 它缺席时才退回 ``metrics``，避免老报告导不出数字。
    data_context = breakdown.get("data_context")
    data = _as_dict(data_context) or _as_dict(metrics)

    title_text = title if isinstance(title, str) else str(title or "")
    lines: list[str] = [f"# {title_text or '（无标题）'}", ""]

    meta = [
        f"- 平台：{source.get('platform') or '未知'}",
        f"- 作者：{source.get('author') or '未知'}",
    ]
    if source.get("url"):
        meta.append(f"- 链接：{source['url']}")
    if breakdown.get("produced_by"):
        meta.append(f"- 拆解产出方：{breakdown['produced_by']}")
    if breakdown.get("contract_version"):
        meta.append(f"- 契约版本：{breakdown['contract_version']}")
    lines += meta + [""]

    # ---- 结论 ----
    verdict = breakdown.get("verdict")
    if verdict in (None, ""):
        verdict = "（无结论）"
    elif not isinstance(verdict, str):
        verdict = str(verdict)
    lines += ["## 一句话结论", "", verdict, ""]
    if breakdown.get("score") is not None:
        lines += [f"**爆款潜力评分：{_num(breakdown.get('score'))} / 100**", ""]

    # ---- 数据 ----
    if data:
        lines += ["## 数据表现", "", "| 指标 | 数值 |", "| --- | --- |"]
        rows = [
            ("播放", _num(data.get("play"))),
            ("点赞", _num(data.get("like"))),
            ("评论", _num(data.get("comment"))),
            ("收藏", _num(data.get("favorite"))),
            ("分享", _num(data.get("share"))),
            ("播放 / 该账号中位数", _mult(data.get("play_vs_median"))),
            ("点赞 / 该账号中位数", _mult(data.get("like_vs_median"))),
            ("互动率", _pct(data.get("engagement_rate"))),
            ("播放分位", _pct(data.get("percentile"), 0)),
        ]
        for label, value in rows:
            if value in ("未知", "") and label not in ("播放 / 该账号中位数", "点赞 / 该账号中位数"):
                continue
            lines.append(f"| {label} | {value} |")
        lines.append("")

    # sections 本身是坏类型时也保留原文，而不是整块静默消失。
    if sections_raw not in (None, "", {}) and not isinstance(sections_raw, dict):
        lines += ["## 结构化板块（原始内容）", "", str(sections_raw), ""]
    elif sections.get("raw") not in (None, "", {}):
        lines += ["## 结构化板块（原始内容）", "", str(sections.get("raw")), ""]

    # ---- 爆点判据 ----
    matches = _as_list(sections.get("hook_matches"))
    if matches:
        lines += ["## 爆点判据命中", ""]
        for m in matches:
            if not isinstance(m, dict):
                lines.append(f"- {_raw_text(m)}")
                continue
            criterion = m.get("criterion") or "（未标注）"
            segment = f"（{m['segment']}）" if m.get("segment") else ""
            lines.append(f"- **{criterion}**{segment}：{m.get('evidence') or '（无证据）'}")
        lines.append("")

    # ---- 钩子 ----
    hook_raw = sections.get("hook")
    if hook_raw:
        lines += ["## 开头钩子", ""]
        if isinstance(hook_raw, dict):
            if hook_raw.get("first_line"):
                lines.append(f"- 首句台词：{hook_raw['first_line']}")
            if hook_raw.get("first_frame"):
                lines.append(f"- 首帧画面：{hook_raw['first_frame']}")
            if hook_raw.get("hook_type"):
                lines.append(f"- 钩子类型：{hook_raw['hook_type']}")
            if hook_raw.get("why"):
                lines.append(f"- 为什么抓人：{hook_raw['why']}")
            if set(hook_raw) == {"raw"} or "raw" in hook_raw and not any(
                hook_raw.get(k) for k in ("first_line", "first_frame", "hook_type", "why")
            ):
                lines.append(f"- {_raw_text(hook_raw)}")
        else:
            lines.append(f"- {_raw_text(hook_raw)}")
        lines.append("")

    # ---- 结构 ----
    structure_raw = sections.get("structure")
    if structure_raw:
        lines += ["## 内容结构", "", "| 段落 | 角色 | 概要 |", "| --- | --- | --- |"]
        for seg in _as_list(structure_raw):
            if not isinstance(seg, dict):
                lines.append(f"| — | — | {_md_cell(_raw_text(seg))} |")
                continue
            if seg.get("segment") or seg.get("role") or seg.get("summary"):
                lines.append(
                    f"| {_md_cell(seg.get('segment') or '—')} | {_md_cell(seg.get('role') or '—')} | "
                    f"{_md_cell(seg.get('summary') or '—')} |"
                )
            elif "raw" in seg:
                lines.append(f"| — | — | {_md_cell(_raw_text(seg))} |")
            else:
                lines.append(f"| — | — | {_md_cell(seg)} |")
        lines.append("")

    # ---- 节奏 ----
    pacing_raw = sections.get("pacing")
    if pacing_raw:
        lines += ["## 节奏", ""]
        if isinstance(pacing_raw, dict):
            if pacing_raw.get("emotion_curve"):
                lines.append(f"- 情绪曲线：{pacing_raw['emotion_curve']}")
            if pacing_raw.get("pattern_interrupts"):
                lines.append(f"- 画面变化：{_join(pacing_raw['pattern_interrupts'])}")
            if pacing_raw.get("re_engagement_points"):
                lines.append(f"- 二次拉回：{_join(pacing_raw['re_engagement_points'], '、')} 秒")
            if "raw" in pacing_raw and not any(
                pacing_raw.get(k) for k in ("emotion_curve", "pattern_interrupts", "re_engagement_points")
            ):
                lines.append(f"- {_raw_text(pacing_raw)}")
        else:
            lines.append(f"- {_raw_text(pacing_raw)}")
        lines.append("")

    # ---- 镜头计划（模型结合确定性镜头取证给出的逐镜判断）----
    shot_plan_raw = sections.get("shot_plan")
    if shot_plan_raw:
        shot_items = _as_list(shot_plan_raw)
        if shot_items:
            lines += [
                "## 镜头计划",
                "",
                "| 镜头 | 时间 | 制作方式 | 作用 | 说明 |",
                "| --- | --- | --- | --- | --- |",
            ]
            for item in shot_items:
                if not isinstance(item, dict):
                    lines.append(f"| — | — | — | — | {_md_cell(_raw_text(item))} |")
                    continue
                start, end = item.get("start"), item.get("end")
                if isinstance(start, (int, float)) and isinstance(end, (int, float)):
                    span = f"{start}-{end}s"
                else:
                    span = "—"
                if "raw" in item and not any(
                    item.get(k) for k in ("shot_id", "production", "role", "note")
                ):
                    lines.append(f"| — | — | — | — | {_md_cell(_raw_text(item['raw']))} |")
                    continue
                lines.append(
                    f"| {_md_cell(item.get('shot_id') or '—')} | {span} | "
                    f"{_md_cell(item.get('production') or '—')} | "
                    f"{_md_cell(item.get('role') or '—')} | {_md_cell(item.get('note') or '—')} |"
                )
            lines.append("")

    # ---- 文案 ----
    script_raw = sections.get("script")
    if script_raw:
        lines += ["## 文案", ""]
        if isinstance(script_raw, dict):
            if script_raw.get("money_lines"):
                lines.append(f"- 金句：{_join(script_raw['money_lines'])}")
            if script_raw.get("reusable_phrases"):
                lines.append(f"- 可复用句式：{_join(script_raw['reusable_phrases'])}")
            if "raw" in script_raw and not any(
                script_raw.get(k) for k in ("money_lines", "reusable_phrases")
            ):
                lines.append(f"- {_raw_text(script_raw)}")
        else:
            lines.append(f"- {_raw_text(script_raw)}")
        lines.append("")

    # ---- 心理触发 ----
    triggers = sections.get("psych_triggers")
    if triggers:
        trigger_text = _join(triggers, "、") if isinstance(triggers, list) else _raw_text(triggers)
        lines += ["## 心理触发点", "", trigger_text, ""]

    # ---- CTA ----
    cta_raw = sections.get("cta")
    if cta_raw:
        lines += ["## 行动引导（CTA）", ""]
        if isinstance(cta_raw, dict):
            if cta_raw.get("type"):
                lines.append(f"- 类型：{cta_raw['type']}")
            if cta_raw.get("placement"):
                lines.append(f"- 位置：{cta_raw['placement']}")
            if "raw" in cta_raw and not any(cta_raw.get(k) for k in ("type", "placement")):
                lines.append(f"- {_raw_text(cta_raw)}")
        else:
            lines.append(f"- {_raw_text(cta_raw)}")
        lines.append("")

    # ---- 评论洞察 ----
    if insights:
        lines += ["## 评论洞察", ""]
        if insights.get("top_themes"):
            lines.append(f"- 热门话题：{_join(insights['top_themes'])}")
        if insights.get("controversies"):
            lines.append(f"- 争议点：{_join(insights['controversies'])}")
        if insights.get("questions"):
            lines.append(f"- 可回复的问题：{_join(insights['questions'])}")
        lines.append("")
    elif insights_raw not in (None, "", {}):
        lines += ["## 评论洞察", "", _raw_text(insights_raw), ""]

    # ---- 复刻 ----
    blueprint = sections.get("blueprint")
    if blueprint:
        items = blueprint if isinstance(blueprint, list) else [blueprint]
        lines += ["## 复刻步骤", ""]
        lines += [f"{i}. {_raw_text(step)}" for i, step in enumerate(items, start=1)]
        lines.append("")
    tips = sections.get("replication_tips")
    if tips:
        items = tips if isinstance(tips, list) else [tips]
        lines += ["## 复刻提醒", ""]
        lines += [f"- {_raw_text(tip)}" for tip in items]
        lines.append("")

    # ---- 评论原文（结论的依据） ----
    if comments:
        comment_list = comments if isinstance(comments, list) else []
        if comment_list:
            total_note = f"（共 {comment_total} 条，以下为热门 {len(comment_list)} 条）" if comment_total else ""
            lines += [f"## 热门评论{total_note}", ""]
            for c in comment_list:
                if not isinstance(c, dict):
                    continue
                lines.append(
                    f"- **{c.get('nickname') or '匿名'}**（{_num(c.get('like_count'))} 赞）："
                    f"{c.get('content') or ''}"
                )
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"

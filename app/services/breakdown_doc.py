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
    """
    source = source or {}
    sections = breakdown.get("sections") or {}
    insights = breakdown.get("comment_insights") or {}
    # ``data_context`` 是后端确定性算的（倍数/分位/互动率），比裸指标更有解释力；
    # 它缺席时才退回 ``metrics``，避免老报告导不出数字。
    data = breakdown.get("data_context") or metrics or {}

    lines: list[str] = [f"# {title or '（无标题）'}", ""]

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
    lines += ["## 一句话结论", "", breakdown.get("verdict") or "（无结论）", ""]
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

    # ---- 爆点判据 ----
    matches = sections.get("hook_matches") or []
    if matches:
        lines += ["## 爆点判据命中", ""]
        for m in matches:
            if not isinstance(m, dict):
                continue
            criterion = m.get("criterion") or "（未标注）"
            segment = f"（{m['segment']}）" if m.get("segment") else ""
            lines.append(f"- **{criterion}**{segment}：{m.get('evidence') or '（无证据）'}")
        lines.append("")

    # ---- 钩子 ----
    hook = sections.get("hook") or {}
    if hook:
        lines += ["## 开头钩子", ""]
        if hook.get("first_line"):
            lines.append(f"- 首句台词：{hook['first_line']}")
        if hook.get("first_frame"):
            lines.append(f"- 首帧画面：{hook['first_frame']}")
        if hook.get("hook_type"):
            lines.append(f"- 钩子类型：{hook['hook_type']}")
        if hook.get("why"):
            lines.append(f"- 为什么抓人：{hook['why']}")
        lines.append("")

    # ---- 结构 ----
    structure = sections.get("structure") or []
    if structure:
        lines += ["## 内容结构", "", "| 段落 | 角色 | 概要 |", "| --- | --- | --- |"]
        for seg in structure:
            if not isinstance(seg, dict):
                continue
            lines.append(
                f"| {seg.get('segment') or '—'} | {seg.get('role') or '—'} | {seg.get('summary') or '—'} |"
            )
        lines.append("")

    # ---- 节奏 ----
    pacing = sections.get("pacing") or {}
    if pacing:
        lines += ["## 节奏", ""]
        if pacing.get("emotion_curve"):
            lines.append(f"- 情绪曲线：{pacing['emotion_curve']}")
        if pacing.get("pattern_interrupts"):
            lines.append(f"- 画面变化：{_join(pacing['pattern_interrupts'])}")
        if pacing.get("re_engagement_points"):
            lines.append(f"- 二次拉回：{_join(pacing['re_engagement_points'], '、')} 秒")
        lines.append("")

    # ---- 文案 ----
    script = sections.get("script") or {}
    if script:
        lines += ["## 文案", ""]
        if script.get("money_lines"):
            lines.append(f"- 金句：{_join(script['money_lines'])}")
        if script.get("reusable_phrases"):
            lines.append(f"- 可复用句式：{_join(script['reusable_phrases'])}")
        lines.append("")

    # ---- 心理触发 ----
    triggers = sections.get("psych_triggers") or []
    if triggers:
        lines += ["## 心理触发点", "", _join(triggers, "、"), ""]

    # ---- CTA ----
    cta = sections.get("cta") or {}
    if cta:
        lines += ["## 行动引导（CTA）", ""]
        if cta.get("type"):
            lines.append(f"- 类型：{cta['type']}")
        if cta.get("placement"):
            lines.append(f"- 位置：{cta['placement']}")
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

    # ---- 复刻 ----
    blueprint = sections.get("blueprint") or []
    if blueprint:
        lines += ["## 复刻步骤", ""]
        lines += [f"{i}. {step}" for i, step in enumerate(blueprint, start=1)]
        lines.append("")
    tips = sections.get("replication_tips") or []
    if tips:
        lines += ["## 复刻提醒", ""]
        lines += [f"- {tip}" for tip in tips]
        lines.append("")

    # ---- 评论原文（结论的依据） ----
    if comments:
        total_note = f"（共 {comment_total} 条，以下为热门 {len(comments)} 条）" if comment_total else ""
        lines += [f"## 热门评论{total_note}", ""]
        for c in comments:
            if not isinstance(c, dict):
                continue
            lines.append(
                f"- **{c.get('nickname') or '匿名'}**（{_num(c.get('like_count'))} 赞）："
                f"{c.get('content') or ''}"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"

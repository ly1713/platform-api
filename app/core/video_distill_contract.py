"""视频轨方法论契约：单作品卡片、栏目划分、方法论章节与校验（纯函数，无 DB/IO）。

视频轨是「极度复杂」的一轨：先对每条视频做确定性测量 + 九层工艺拆解（另一份契约
``video_craft_contract``），再把单条视频压成卡片（钩子/结构/金句/工艺摘要/复刻模板），
然后 卡片 → 栏目划分 → 栏目方法论 → 全局方法论 逐层汇总。

红线与工艺拆解一致：结论必须带可校验证据（work_id + shot_ids/times/quote）；
数字只用后端算好的 ``stats[]``（模型只写 ``stat_refs``）；证据不足必须标
``insufficient_evidence: true``；只输出 JSON。
"""

from __future__ import annotations

from typing import Any

from app.core.breakdown_contract import HardRule, OutputField
from app.core.distill_playbook import (
    dumps,
    issues_for_prompt,
    normalize_confidence,
    normalize_evidence_index,
    normalize_overview,
    normalize_sections,
    normalize_work_cluster,
    render_stats_block,
    section_prompt_schema,
)
from app.core.evidence import (
    as_bool,
    as_dict,
    as_float,
    as_int,
    as_list,
    as_str,
    as_str_list,
    find_quote_span,
    hard,
    normalize_enum,
    soft,
)
from app.core.video_craft_contract import (
    CRAFT_TRANSCRIPT_LIMIT,
    measurements_prompt_block,
)

VIDEO_CARD_CONTRACT_VERSION = "video-card-v1"
VIDEO_PLAYBOOK_CONTRACT_VERSION = "video-playbook-v1"

PERSPECTIVES = ("受众", "平台分发", "创作执行", "镜头剪辑", "商业转化")

VIDEO_PILLAR_SECTION_SPEC: tuple[tuple[str, str, bool], ...] = (
    ("selection_rules", "选题规则", True),
    ("hook_templates", "钩子模板", True),
    ("structure_templates", "结构模板", True),
    ("shot_editing_templates", "镜头与剪辑模板", True),
    ("sound_packaging_templates", "声音与包装模板", True),
    ("cta_templates", "CTA 模板", True),
    ("boundaries", "边界与反例", False),
)

VIDEO_GLOBAL_SECTION_SPEC: tuple[tuple[str, str, bool], ...] = (
    ("signature_moves", "招牌动作与记忆点", True),
    ("title_cover_formula", "标题与封面公式", True),
    ("opening_hook_library", "开场钩子库", True),
    ("narrative_templates", "叙事结构模板", True),
    ("shot_language", "镜头语言", True),
    ("editing_rules", "剪辑规则", True),
    ("transition_rules", "转场规则", True),
    ("sound_rules", "声音与音乐规则", True),
    ("packaging_rules", "包装与字幕规则", True),
    ("pacing_retention", "节奏与留存（推断）", True),
    ("audience_psychology", "受众心理", True),
    ("monetization_cta", "CTA 与变现", True),
    ("replication_sop", "复刻 SOP", True),
    ("boundaries", "边界与反例", False),
    ("contradictions_or_counterexamples", "矛盾与反例", False),
    ("what_would_change", "什么会推翻结论", False),
)

# ---------- 卡片字段 ----------

CARD_OUTPUT_FIELDS: tuple[OutputField, ...] = (
    OutputField("topic", '"这条视频讲什么/做什么（一句话）"', "一句话主题"),
    OutputField("content_type", '"口播/剧情/测评/教程/清单/混剪/其他"', "口播"),
    OutputField("target_audience", '"主要给谁看"', "想学做菜的新手"),
    OutputField(
        "hook",
        '{"type": "钩子类型", "start_sec": 0, "end_sec": 3, "quote": "转录逐字引语（没有台词可空）", "why": "为什么抓人"}',
        {"type": "反常识", "start_sec": 0.0, "end_sec": 3.0, "quote": "先别划走", "why": "制造好奇"},
    ),
    OutputField(
        "structure",
        '[{"part": "段落名", "start_sec": 0, "end_sec": 10, "role": "钩子/展开/转折/高潮/CTA/其他", "summary": "这段干了什么"}]',
        [{"part": "开场", "start_sec": 0.0, "end_sec": 3.0, "role": "钩子", "summary": "抛出问题"}],
    ),
    OutputField("key_points", '["核心信息点"]', ["观点一"]),
    OutputField(
        "quotes",
        '[{"text": "转录逐字引语", "start_sec": 0, "end_sec": 2, "why": "为什么记这句"}]',
        [{"text": "先别划走", "start_sec": 0.0, "end_sec": 2.0, "why": "开场钩子"}],
    ),
    OutputField("cta", '{"present": true, "text": "行动引导", "type": "关注/点赞/评论/带货/其他"}', {"present": False, "text": "", "type": ""}),
    OutputField(
        "craft_digest",
        '{"shot_style": "镜头风格", "editing_style": "剪辑风格", "sound_style": "声音风格", '
        '"packaging_style": "包装风格", "signature_moves": ["标志性手法"], '
        '"reusable_template": "可复用的工艺套路", "boundary": "这套工艺的边界"}',
        {
            "shot_style": "",
            "editing_style": "",
            "sound_style": "",
            "packaging_style": "",
            "signature_moves": [],
            "reusable_template": "",
            "boundary": "",
        },
    ),
    OutputField(
        "reusable_template",
        '{"name": "模板名", "when_to_use": "适用场景", "beats": ["节拍1", "节拍2"], '
        '"shot_plan": "镜头安排", "sound_plan": "声音安排"}',
        {"name": "", "when_to_use": "", "beats": [], "shot_plan": "", "sound_plan": ""},
    ),
    OutputField(
        "evidence",
        '{"shot_ids": ["s1"], "times": [0, 3], "quote_refs": ["逐字引语"]}',
        {"shot_ids": ["s1"], "times": [0.0, 3.0], "quote_refs": []},
    ),
    OutputField("confidence", "0-1 小数", 0.8),
    OutputField("not_covered", '["材料里没覆盖到的点"]', []),
    OutputField("uncertainties", '["拿不准的点"]', []),
)

CARD_HARD_RULES: tuple[HardRule, ...] = (
    HardRule(
        id="R1",
        text="只依据给定的转录、工艺拆解与测量块写卡片；看不到/听不到/没覆盖的写进 not_covered 或 uncertainties，禁止编造。",
    ),
    HardRule(id="R2", text="时长、镜头数等数字只引用测量块，不重算不新造统计数字。"),
    HardRule(
        id="R3",
        text="hook.quote 与 quotes[].text 必须是转录的逐字子串；所有时间必须在 [0, duration] 内。",
    ),
    HardRule(
        id="R4",
        text="craft_digest 只写工艺拆解里明确出现的手法（如声音没听到就留空），不确定的写进 uncertainties。",
    ),
    HardRule(id="R5", text="只输出 JSON 对象，不要解释、不要 Markdown 代码块。"),
)

PLAYBOOK_HARD_RULES: tuple[HardRule, ...] = (
    HardRule(
        id="R1",
        text="结论只能来自给定卡片、证据与统计；某章节证据不足时，该章节必须标 insufficient_evidence: true 并说明缺口，禁止编造。",
    ),
    HardRule(
        id="R2",
        text="所有统计数字只用后端 stats[] 提供的 id（写在 stat_refs 里），禁止新造或重算数字；正文与摘要必须写实际数值或指标含义，禁止把 video.xxx 这类统计 id 原样写进正文。",
    ),
    HardRule(
        id="R3",
        text="每条结论/条目都要带 evidence：work_id 必须是给定作品 id；shot_ids 必须属于该作品；times 在该作品时长内；quote 必须是该作品转录的逐字子串。",
    ),
    HardRule(
        id="R4",
        text="遇到反例或矛盾不要抹平，写进 boundaries / contradictions_or_counterexamples；每阶段只保留能加深、推翻或新增的结论，不要复述。",
    ),
    HardRule(id="R5", text="只输出 JSON 对象，不要解释、不要 Markdown 代码块。"),
)


def _render_fields(fields: tuple[OutputField, ...]) -> str:
    return "{\n" + ",\n".join(f'  "{f.key}": {f.prompt_literal}' for f in fields) + "\n}"


def _render_rules(rules: tuple[HardRule, ...]) -> str:
    return "".join(f"{i}. {r.text}\n" for i, r in enumerate(rules, start=1))


CARD_SCHEMA_LITERAL = _render_fields(CARD_OUTPUT_FIELDS)
GLOBAL_SCHEMA_LITERAL = (
    "{\n"
    '  "overview": {"positioning": "账号定位", "audience": "目标受众", "promise": "给观众的承诺", '
    '"platform_fit": "平台适配", "evidence": [证据], "insufficient_evidence": false},\n'
    f'  "global_playbook": {section_prompt_schema(VIDEO_GLOBAL_SECTION_SPEC)},\n'
    '  "evidence_index": [证据],\n'
    '  "confidence": 0.8,\n'
    '  "uncertainties": ["拿不准的点"]\n'
    "}"
)
PILLAR_SCHEMA_LITERAL = (
    "{\n"
    '  "pillar_id": "p1",\n'
    '  "name": "栏目名",\n'
    '  "summary": "这个栏目的方法论一句话总结",\n'
    f'  "sections": {section_prompt_schema(VIDEO_PILLAR_SECTION_SPEC)},\n'
    '  "when_to_use": ["适用场景"],\n'
    '  "answers": [{"perspective": "受众/平台分发/创作执行/镜头剪辑/商业转化", '
    '"question": "问题", "answer": "回答", "evidence": [证据]}],\n'
    '  "insufficient_evidence": false\n'
    "}"
)
CLUSTER_SCHEMA_LITERAL = (
    "{\n"
    '  "pillars": [{"id": "p1", "name": "栏目名", "work_ids": [作品id], '
    '"share_note": "占比说明", "summary": "一句话描述"}],\n'
    '  "questions": [{"perspective": "受众/平台分发/创作执行/镜头剪辑/商业转化", "question": "要回答的问题"}]\n'
    "}"
)
EVIDENCE_FORMAT_LITERAL = (
    '{"work_id": 作品id, "shot_ids": ["s1"], "times": [12.5], "quote": "该作品转录逐字引语（可空）"}'
)


# ============================================================
# 卡片提示词与校验
# ============================================================


def craft_prompt_block(craft: dict) -> str:
    """把一条视频的工艺拆解渲染成卡片阶段的紧凑文本块。"""
    c = as_dict(craft)
    lines = ["【本片工艺拆解（后端模型产出并已校验）】"]
    shots = [s for s in as_list(c.get("shots")) if isinstance(s, dict)]
    lines.append(f"- 镜头 {len(shots)} 个：")
    for shot in shots[:40]:
        lines.append(
            f"  {as_str(shot.get('shot_id'))} {as_str(shot.get('shot_size'))}/"
            f"{as_str(shot.get('camera_angle'))}/{as_str(shot.get('camera_move'))}"
            f"｜主体：{as_str(shot.get('subject'), limit=60)}"
            f"｜场景：{as_str(shot.get('scene'), limit=40)}"
            f"｜构图：{as_str(shot.get('composition'), limit=30)}"
            f"｜光线：{as_str(shot.get('lighting'), limit=30)}"
            f"｜文字：{as_str(shot.get('on_screen_text'), limit=40)}"
            f"｜口播：{'是' if shot.get('is_talking_head') else '否'}"
        )
    transitions = [t for t in as_list(c.get("transitions")) if isinstance(t, dict)]
    if transitions:
        lines.append(
            "- 转场："
            + "；".join(
                f"{t.get('from_shot_id')}→{t.get('to_shot_id')} {as_str(t.get('type'))}"
                f"@{t.get('time')}"
                for t in transitions[:40]
            )
        )
    editing = as_dict(c.get("editing"))
    techs = [t for t in as_list(editing.get("techniques")) if isinstance(t, dict)]
    if techs:
        lines.append(
            "- 剪辑技法："
            + "；".join(
                f"{as_str(t.get('type'))}({','.join(as_str(x) for x in as_list(t.get('shot_ids')))}) "
                f"{as_str(t.get('evidence'), limit=40)}"
                for t in techs[:30]
            )
        )
    sound = as_dict(c.get("sound"))
    music = as_dict(sound.get("music"))
    voice = as_dict(sound.get("voice"))
    sfx = [s for s in as_list(sound.get("sfx")) if isinstance(s, dict)]
    lines.append(
        "- 声音：模型听音="
        + ("是" if sound.get("model_hears_audio") is True else "否" if sound.get("model_hears_audio") is False else "未说明")
        + f"；音乐 present={bool(music.get('present'))} mood={as_str(music.get('mood'))}"
        f" start={music.get('start')} end={music.get('end')} ducking={bool(music.get('ducking'))}"
        f"；人声 present={bool(voice.get('present'))} tone={as_str(voice.get('tone'))}"
        f"；音效：{'；'.join(f'{s.get('type')}@{s.get('time')}({as_str(s.get('role'), limit=20)})' for s in sfx[:20]) or '无'}"
        + (f"；说明：{as_str(sound.get('notes'), limit=120)}" if as_str(sound.get("notes")) else "")
    )
    subs = as_dict(c.get("subtitles"))
    lines.append(
        f"- 字幕：present={bool(subs.get('present'))} style={as_str(subs.get('style'))} "
        f"position={as_str(subs.get('position'))} 关键词高亮={bool(subs.get('keyword_highlight'))} "
        f"逐字={bool(subs.get('word_by_word'))}"
    )
    pack = as_dict(c.get("packaging"))
    pack_txt = "；".join(
        f"{k}={as_str(v, limit=60)}" for k, v in pack.items() if as_str(v)
    )
    if pack_txt:
        lines.append(f"- 包装：{pack_txt}")
    highlights = [h for h in as_list(c.get("highlights")) if isinstance(h, dict)]
    if highlights:
        lines.append(
            "- 高光："
            + "；".join(
                f"[{as_str(h.get('role'))}] {h.get('start')}-{h.get('end')} "
                f"「{as_str(h.get('quote'), limit=60)}」{as_str(h.get('why'), limit=40)}"
                for h in highlights[:12]
            )
        )
    unc = as_str_list(c.get("uncertainties"), limit=10)
    if unc:
        lines.append(f"- 工艺拆解的不确定项：{'；'.join(unc)}")
    return "\n".join(lines)


def build_card_prompt(
    *,
    work_meta: dict,
    craft: dict,
    transcript_text: str,
    measurements: dict | None = None,
) -> str:
    meta = as_dict(work_meta)
    header = (
        f"【作品】work_id={meta.get('content_id')}；标题：{as_str(meta.get('title'), limit=200)}；"
        f"平台：{as_str(meta.get('platform'))}；时长：{meta.get('duration_sec')}s；"
        f"发布时间：{as_str(meta.get('published_at'), limit=40)}"
    )
    transcript = as_str(transcript_text)
    if len(transcript) > CRAFT_TRANSCRIPT_LIMIT:
        transcript = (
            transcript[:CRAFT_TRANSCRIPT_LIMIT]
            + f"\n\n（转录被截断：原文 {len(transcript)} 字符，仅提供前 {CRAFT_TRANSCRIPT_LIMIT} 字符）"
        )
    parts = [
        "你是短视频内容拆卡分析员。请根据给定作品信息、工艺拆解、转录文本，产出这张视频卡片。",
        "硬性要求：\n" + _render_rules(CARD_HARD_RULES),
        "输出 JSON 结构：\n" + CARD_SCHEMA_LITERAL,
        header,
    ]
    if measurements:
        parts.append(measurements_prompt_block(measurements))
    parts.append(craft_prompt_block(craft))
    parts.append("【转录文本】\n" + (transcript or "（无转录文本）"))
    parts.append("只输出一个 JSON 对象。")
    return "\n\n".join(parts)


def _clamp_time(value: Any, duration: float) -> tuple[float | None, bool]:
    num = as_float(value)
    if num is None:
        return None, True
    if num < 0:
        return 0.0, True
    if duration > 0 and num > duration:
        return duration, True
    return num, False


def _range(
    start_raw: Any, end_raw: Any, duration: float, issues: list[dict], field: str
) -> tuple[float | None, float | None]:
    start, out_s = _clamp_time(start_raw, duration)
    end, out_e = _clamp_time(end_raw, duration)
    if start_raw is None or end_raw is None or out_s or out_e:
        issues.append(soft("time_clamped", f"{field} 时间缺失或越界，已钳制/留空", field=field))
    if start is not None and end is not None and end < start:
        issues.append(soft("invalid_range", f"{field} 结束时间早于开始时间，已交换", field=field))
        start, end = end, start
    return start, end


def _verify_quote(
    text: Any, transcript: str, issues: list[dict], field: str, *, required: bool = False
) -> str:
    quote = as_str(text, limit=400)
    if not quote:
        if required and transcript:
            issues.append(soft("quote_missing", f"{field} 缺少逐字引语", field=field))
        return ""
    if not transcript:
        issues.append(hard("quote_without_transcript", f"{field} 给出了引语但没有转录文本", field=field))
        return quote
    if find_quote_span(transcript, quote) is None:
        issues.append(hard("quote_not_verbatim", f"{field} 引语不是转录逐字子串：{quote[:24]}", field=field))
    return quote


def validate_video_card(card: Any, work_ctx: dict) -> tuple[dict, list[dict]]:
    """校验并归一化视频卡片；``work_ctx`` 需含 ``duration_sec``、``transcript_text``、``shot_ids``。"""
    issues: list[dict] = []
    ctx = as_dict(work_ctx)
    duration = as_float(ctx.get("duration_sec"))
    if duration is None or duration <= 0:
        duration = 0.0
    transcript = ctx.get("transcript_text") if isinstance(ctx.get("transcript_text"), str) else ""
    shot_ids = [as_str(s) for s in as_list(ctx.get("shot_ids")) if as_str(s)]
    shot_set = set(shot_ids)

    normalized: dict[str, Any] = {
        "contract_version": VIDEO_CARD_CONTRACT_VERSION,
        "topic": "",
        "content_type": "",
        "target_audience": "",
        "hook": {"type": "", "start_sec": None, "end_sec": None, "quote": "", "why": ""},
        "structure": [],
        "key_points": [],
        "quotes": [],
        "cta": {"present": False, "text": "", "type": ""},
        "craft_digest": {
            "shot_style": "",
            "editing_style": "",
            "sound_style": "",
            "packaging_style": "",
            "signature_moves": [],
            "reusable_template": "",
            "boundary": "",
        },
        "reusable_template": {
            "name": "",
            "when_to_use": "",
            "beats": [],
            "shot_plan": "",
            "sound_plan": "",
        },
        "evidence": {"shot_ids": [], "times": [], "quote_refs": []},
        "confidence": None,
        "not_covered": [],
        "uncertainties": [],
    }
    if not isinstance(card, dict):
        issues.append(hard("invalid_output", "视频卡片输出不是 JSON 对象", field=""))
        return normalized, issues

    normalized["topic"] = as_str(card.get("topic"), limit=300)
    normalized["content_type"] = as_str(card.get("content_type"), limit=60)
    normalized["target_audience"] = as_str(card.get("target_audience"), limit=200)

    hook_raw = as_dict(card.get("hook"))
    h_start, h_end = _range(hook_raw.get("start_sec"), hook_raw.get("end_sec"), duration, issues, "hook")
    hook_quote = _verify_quote(hook_raw.get("quote"), transcript, issues, "hook.quote")
    normalized["hook"] = {
        "type": as_str(hook_raw.get("type"), limit=80),
        "start_sec": h_start,
        "end_sec": h_end,
        "quote": hook_quote,
        "why": as_str(hook_raw.get("why"), limit=400),
    }

    for item in as_list(card.get("structure")):
        if not isinstance(item, dict):
            issues.append(soft("invalid_structure", "structure 元素不是对象，已丢弃", field="structure"))
            continue
        start, end = _range(item.get("start_sec"), item.get("end_sec"), duration, issues, "structure")
        role, changed = normalize_enum(
            item.get("role"), ("钩子", "展开", "转折", "高潮", "CTA", "其他")
        )
        if changed and as_str(item.get("role")):
            issues.append(soft("enum_normalized", "structure.role 未知，已归一为其他", field="structure"))
        part = as_str(item.get("part"), limit=120)
        summary = as_str(item.get("summary"), limit=500)
        if not part and not summary:
            continue
        normalized["structure"].append(
            {"part": part, "start_sec": start, "end_sec": end, "role": role, "summary": summary}
        )
        if len(normalized["structure"]) >= 20:
            break

    normalized["key_points"] = as_str_list(card.get("key_points"), limit=15, item_limit=300)

    for item in as_list(card.get("quotes")):
        if not isinstance(item, dict):
            issues.append(soft("invalid_quote", "quotes 元素不是对象，已丢弃", field="quotes"))
            continue
        text = as_str(item.get("text"), limit=400)
        if not text:
            continue
        _verify_quote(text, transcript, issues, "quotes.text")
        start, end = _range(item.get("start_sec"), item.get("end_sec"), duration, issues, "quotes")
        normalized["quotes"].append(
            {"text": text, "start_sec": start, "end_sec": end, "why": as_str(item.get("why"), limit=300)}
        )
        if len(normalized["quotes"]) >= 15:
            break

    cta_raw = as_dict(card.get("cta"))
    normalized["cta"] = {
        "present": as_bool(cta_raw.get("present")),
        "text": as_str(cta_raw.get("text"), limit=300),
        "type": as_str(cta_raw.get("type"), limit=80),
    }

    digest_raw = as_dict(card.get("craft_digest"))
    normalized["craft_digest"] = {
        "shot_style": as_str(digest_raw.get("shot_style"), limit=300),
        "editing_style": as_str(digest_raw.get("editing_style"), limit=300),
        "sound_style": as_str(digest_raw.get("sound_style"), limit=300),
        "packaging_style": as_str(digest_raw.get("packaging_style"), limit=300),
        "signature_moves": as_str_list(digest_raw.get("signature_moves"), limit=12, item_limit=160),
        "reusable_template": as_str(digest_raw.get("reusable_template"), limit=800),
        "boundary": as_str(digest_raw.get("boundary"), limit=400),
    }

    tpl_raw = as_dict(card.get("reusable_template"))
    normalized["reusable_template"] = {
        "name": as_str(tpl_raw.get("name"), limit=120),
        "when_to_use": as_str(tpl_raw.get("when_to_use"), limit=300),
        "beats": as_str_list(tpl_raw.get("beats"), limit=12, item_limit=200),
        "shot_plan": as_str(tpl_raw.get("shot_plan"), limit=400),
        "sound_plan": as_str(tpl_raw.get("sound_plan"), limit=400),
    }

    ev_raw = as_dict(card.get("evidence"))
    ev_shot_ids: list[str] = []
    for raw_sid in as_list(ev_raw.get("shot_ids")):
        sid = as_str(raw_sid)
        if not sid:
            continue
        if sid not in shot_set:
            issues.append(soft("unknown_shot_id", f"卡片证据引用了未知镜头 {sid}", field="evidence"))
            continue
        if sid not in ev_shot_ids:
            ev_shot_ids.append(sid)
    ev_times: list[float] = []
    for raw_t in as_list(ev_raw.get("times")):
        val, out = _clamp_time(raw_t, duration)
        if val is None:
            issues.append(soft("invalid_time", "卡片证据时间非法，已丢弃", field="evidence"))
            continue
        if out:
            issues.append(soft("time_clamped", "卡片证据时间越界，已钳制", field="evidence"))
        ev_times.append(round(val, 2))
    ev_quotes: list[str] = []
    for raw_q in as_list(ev_raw.get("quote_refs")):
        q = as_str(raw_q)
        if not q:
            continue
        if transcript and find_quote_span(transcript, q) is None:
            issues.append(hard("quote_not_verbatim", f"卡片 evidence.quote_refs 非逐字：{q[:24]}", field="evidence"))
            continue
        if q not in ev_quotes:
            ev_quotes.append(q)
    normalized["evidence"] = {"shot_ids": ev_shot_ids, "times": ev_times, "quote_refs": ev_quotes}

    normalized["confidence"] = normalize_confidence(card.get("confidence"), issues)
    normalized["not_covered"] = as_str_list(card.get("not_covered"), limit=15)
    normalized["uncertainties"] = as_str_list(card.get("uncertainties"), limit=15)

    if not (
        normalized["topic"]
        or normalized["key_points"]
        or normalized["quotes"]
        or normalized["hook"]["type"]
        or normalized["hook"]["quote"]
    ):
        issues.append(hard("empty_card", "视频卡片没有任何有效内容", field=""))
    return normalized, issues


# ============================================================
# 栏目划分（cluster）
# ============================================================


def build_cluster_prompt(cards: list[dict]) -> str:
    lines = []
    for card in cards:
        c = as_dict(card)
        lines.append(
            dumps(
                {
                    "work_id": c.get("work_id") or c.get("content_id"),
                    "title": as_str(c.get("title"), limit=120),
                    "topic": as_str(c.get("topic"), limit=160),
                    "content_type": as_str(c.get("content_type")),
                    "hook_type": as_str(as_dict(c.get("hook")).get("type")),
                    "key_points": as_str_list(c.get("key_points"), limit=5, item_limit=80),
                    "craft_digest": as_dict(c.get("craft_digest")),
                    "reusable_template_name": as_str(as_dict(c.get("reusable_template")).get("name")),
                }
            )
        )
    return "\n\n".join(
        [
            "你是短视频账号内容策略分析师。下面是同一博主的若干条视频卡片摘要。",
            "任务：\n"
            "1. 把这些作品划分成 2-5 个内容栏目（pillars），每个作品必须且只能归属一个栏目；\n"
            "2. 为后续栏目方法论分析提出多视角问题清单（questions），覆盖：受众/平台分发/创作执行/镜头剪辑/商业转化。\n"
            "硬性要求：\n"
            "1. work_ids 只能使用给定的 work_id，不能遗漏、不能重复、不能编造；\n"
            "2. 只输出 JSON 对象，不要解释、不要 Markdown 代码块。",
            "输出 JSON 结构：\n" + CLUSTER_SCHEMA_LITERAL,
            "【作品卡片摘要】\n" + "\n\n".join(lines),
        ]
    )


def normalize_cluster(raw: Any, work_ids: list[int]) -> tuple[dict, list[dict]]:
    return normalize_work_cluster(
        raw,
        work_ids,
        perspectives=PERSPECTIVES,
        default_perspective="受众",
    )


# ============================================================
# 证据校验
# ============================================================


def make_video_evidence_validator(ctx: dict):
    """生成视频轨证据校验回调；``ctx["works"]`` 为 work_id → work_ctx。"""
    works = as_dict(as_dict(ctx).get("works"))

    def validate(raw_items: Any, issues: list[dict], field: str) -> list[dict]:
        out: list[dict] = []
        for item in as_list(raw_items):
            if not isinstance(item, dict):
                issues.append(soft("invalid_evidence", f"{field} 的证据不是对象，已丢弃", field=field))
                continue
            wid = as_int(item.get("work_id"))
            if wid is None or wid not in works:
                issues.append(
                    hard("unknown_work_id", f"{field} 证据引用了未知 work_id：{item.get('work_id')}", field=field)
                )
                continue
            work = as_dict(works[wid])
            shot_set = {as_str(s) for s in as_list(work.get("shot_ids")) if as_str(s)}
            shot_ids: list[str] = []
            for raw_sid in as_list(item.get("shot_ids")):
                sid = as_str(raw_sid)
                if not sid:
                    continue
                if sid not in shot_set:
                    issues.append(
                        hard(
                            "unknown_shot_id",
                            f"{field} 证据引用了作品 {wid} 不存在的镜头 {sid}",
                            field=field,
                        )
                    )
                    continue
                if sid not in shot_ids:
                    shot_ids.append(sid)
            duration = as_float(work.get("duration_sec")) or 0.0
            times: list[float] = []
            for raw_t in as_list(item.get("times")):
                val, out_of_range = _clamp_time(raw_t, duration)
                if val is None:
                    issues.append(soft("invalid_time", f"{field} 证据时间非法，已丢弃", field=field))
                    continue
                if out_of_range:
                    issues.append(soft("time_clamped", f"{field} 证据时间越界，已钳制", field=field))
                times.append(round(val, 2))
            quote = as_str(item.get("quote"), limit=400)
            quote_ok = False
            if quote:
                transcript = work.get("transcript_text") if isinstance(work.get("transcript_text"), str) else ""
                if not transcript or find_quote_span(transcript, quote) is None:
                    issues.append(
                        hard(
                            "quote_not_verbatim",
                            f"{field} 证据引语不是作品 {wid} 转录逐字子串：{quote[:24]}",
                            field=field,
                        )
                    )
                    quote = ""
                else:
                    quote_ok = True
            if not shot_ids and not times and not quote_ok:
                issues.append(hard("evidence_empty", f"{field} 的证据缺少有效的镜头/时间/引语", field=field))
                continue
            out.append({"work_id": wid, "shot_ids": shot_ids, "times": times, "quote": quote})
            if len(out) >= 80:
                break
        return out

    return validate


# ============================================================
# 栏目方法论（pillar）与全局方法论（playbook）
# ============================================================


def build_pillar_prompt(
    pillar: dict,
    cards: list[dict],
    *,
    stats: list[dict],
    questions: list[dict],
) -> str:
    p = as_dict(pillar)
    card_lines = []
    for card in cards:
        c = as_dict(card)
        card_lines.append(
            dumps(
                {
                    "work_id": c.get("work_id") or c.get("content_id"),
                    "title": as_str(c.get("title"), limit=120),
                    "card": c.get("card") if isinstance(c.get("card"), dict) else c,
                }
            )
        )
    q_lines = "\n".join(
        f"- [{as_str(q.get('perspective'))}] {as_str(q.get('question'))}" for q in questions or []
    )
    stat_ids = ", ".join(as_str(s.get("id")) for s in stats or [] if isinstance(s, dict))
    return "\n\n".join(
        [
            "你是短视频账号方法论分析师。现在只分析下面这一个内容栏目，产出栏目级方法论。",
            f"【栏目】{as_str(p.get('id'))} · {as_str(p.get('name'))}：{as_str(p.get('summary'))}",
            "分析要求（增量筛选）：\n"
            "- 只保留能加深、推翻或新增认知的结论，不要复述卡片原文；\n"
            "- 保留反例/边界，写进 boundaries，不要抹平；\n"
            "- 每个关键章节至少 1 条有效证据；证据不足的章节标 insufficient_evidence: true 并说明缺口；\n"
            f"- 证据格式：{EVIDENCE_FORMAT_LITERAL}；work_id 只能是下面卡片里的 work_id；\n"
            f"- 可引用的统计 id（只能引用这些，写在 stat_refs）：{stat_ids or '（无）'}。",
            "硬性要求：\n" + _render_rules(PLAYBOOK_HARD_RULES),
            "输出 JSON 结构：\n" + PILLAR_SCHEMA_LITERAL,
            render_stats_block(stats),
            "【待回答的问题】\n" + (q_lines or "（无）"),
            "【本栏目的作品卡片】\n" + "\n\n".join(card_lines),
            "只输出一个 JSON 对象。",
        ]
    )


def _normalize_pillar(
    raw: Any,
    *,
    ctx: dict,
    validate_evidence,
    issues: list[dict],
    field_prefix: str = "pillar",
) -> dict:
    stat_ids = set(as_str(s) for s in ctx.get("stat_ids") or [] if as_str(s))
    pillar_ids = set(as_str(s) for s in ctx.get("pillar_ids") or [] if as_str(s))
    empty = {
        "pillar_id": "",
        "name": "",
        "summary": "",
        "sections": {},
        "when_to_use": [],
        "answers": [],
        "insufficient_evidence": False,
    }
    if not isinstance(raw, dict):
        issues.append(hard("invalid_pillar", f"{field_prefix} 不是对象", field=field_prefix))
        return empty
    pid = as_str(raw.get("pillar_id"), limit=32)
    if pillar_ids and pid not in pillar_ids:
        issues.append(
            hard("unknown_pillar_id", f"{field_prefix} 的 pillar_id 不在栏目清单里：{pid or '（空）'}", field="pillar_id")
        )
    name = as_str(raw.get("name"), limit=80)
    summary = as_str(raw.get("summary"), limit=1000)
    sections = normalize_sections(
        raw.get("sections"),
        VIDEO_PILLAR_SECTION_SPEC,
        validate_evidence=validate_evidence,
        stat_ids=stat_ids,
        issues=issues,
        field_prefix=f"{field_prefix}.sections",
    )
    when_to_use = as_str_list(raw.get("when_to_use"), limit=15, item_limit=200)
    answers: list[dict] = []
    for item in as_list(raw.get("answers")):
        if not isinstance(item, dict):
            issues.append(soft("invalid_answer", f"{field_prefix} answers 元素不是对象，已丢弃", field="answers"))
            continue
        question = as_str(item.get("question"), limit=300)
        answer = as_str(item.get("answer"), limit=1200)
        if not question and not answer:
            continue
        perspective, changed = normalize_enum(item.get("perspective"), PERSPECTIVES, default="受众")
        if changed:
            issues.append(soft("enum_normalized", "answer.perspective 未知，已归一为受众", field="answers"))
        evidence = validate_evidence(item.get("evidence"), issues, f"{field_prefix}.answers")
        answers.append(
            {"perspective": perspective, "question": question, "answer": answer, "evidence": evidence}
        )
        if len(answers) >= 20:
            break
    if not answers:
        issues.append(soft("no_answers", f"{field_prefix} 没有回答问题清单", field="answers"))
    insufficient = as_bool(raw.get("insufficient_evidence"))
    if not summary and not when_to_use and not insufficient and not any(
        s.get("summary") or s.get("items") for s in sections.values()
    ):
        issues.append(hard("empty_pillar", f"{field_prefix} 没有任何有效内容", field=field_prefix))
    return {
        "pillar_id": pid,
        "name": name,
        "summary": summary,
        "sections": sections,
        "when_to_use": when_to_use,
        "answers": answers,
        "insufficient_evidence": insufficient,
    }


def normalize_video_pillar(raw: Any, ctx: dict) -> tuple[dict, list[dict]]:
    issues: list[dict] = []
    validate_evidence = make_video_evidence_validator(ctx)
    normalized = _normalize_pillar(
        raw, ctx=ctx, validate_evidence=validate_evidence, issues=issues, field_prefix="pillar"
    )
    return normalized, issues


def build_global_prompt(
    *,
    cards: list[dict],
    pillars: list[dict],
    stats: list[dict],
    questions: list[dict],
) -> str:
    card_lines = []
    for card in cards:
        c = as_dict(card)
        card_lines.append(
            dumps(
                {
                    "work_id": c.get("work_id") or c.get("content_id"),
                    "title": as_str(c.get("title"), limit=100),
                    "topic": as_str(c.get("topic"), limit=120),
                    "content_type": as_str(c.get("content_type")),
                    "hook": as_dict(c.get("hook")),
                    "craft_digest": as_dict(c.get("craft_digest")),
                }
            )
        )
    q_lines = "\n".join(
        f"- [{as_str(q.get('perspective'))}] {as_str(q.get('question'))}" for q in questions or []
    )
    stat_ids = ", ".join(as_str(s.get("id")) for s in stats or [] if isinstance(s, dict))
    return "\n\n".join(
        [
            "你是短视频账号全局方法论分析师。请基于所有作品卡片与各栏目方法论，产出全局方法论 playbook。",
            "分析要求：\n"
            "- 全局章节要回答「这个账号可复用的方法论」，不要逐条复述栏目；\n"
            "- 每个关键章节至少 1 条有效证据，证据不足标 insufficient_evidence: true 并说明缺口；\n"
            "- 保留矛盾与反例（contradictions_or_counterexamples）、边界（boundaries）、什么会推翻结论（what_would_change）；\n"
            f"- 证据格式：{EVIDENCE_FORMAT_LITERAL}；work_id 必须是给定作品；\n"
            f"- 可引用的统计 id（只能引用这些，写在 stat_refs）：{stat_ids or '（无）'}。",
            "硬性要求：\n" + _render_rules(PLAYBOOK_HARD_RULES),
            "输出 JSON 结构：\n" + GLOBAL_SCHEMA_LITERAL,
            render_stats_block(stats),
            "【多视角问题清单】\n" + (q_lines or "（无）"),
            "【各栏目方法论】\n" + dumps(pillars),
            "【全部作品卡片摘要】\n" + "\n\n".join(card_lines),
            "只输出一个 JSON 对象（顶层只包含 overview / global_playbook / evidence_index / confidence / uncertainties）。",
        ]
    )


def validate_video_playbook(playbook: Any, ctx: dict) -> tuple[dict, list[dict]]:
    """校验完整的视频轨 playbook：``overview`` + ``pillars[]`` + ``global_playbook`` + 证据索引。"""
    issues: list[dict] = []
    c = as_dict(ctx)
    validate_evidence = make_video_evidence_validator(c)
    stat_ids = set(as_str(s) for s in c.get("stat_ids") or [] if as_str(s))
    pillar_ids = [as_str(s) for s in c.get("pillar_ids") or [] if as_str(s)]

    normalized: dict[str, Any] = {
        "contract_version": VIDEO_PLAYBOOK_CONTRACT_VERSION,
        "overview": {},
        "pillars": [],
        "global_playbook": {},
        "evidence_index": [],
        "confidence": None,
        "uncertainties": [],
    }
    if not isinstance(playbook, dict):
        issues.append(hard("invalid_output", "方法论输出不是 JSON 对象", field=""))
        return normalized, issues

    normalized["overview"] = normalize_overview(
        playbook.get("overview"),
        fields=("positioning", "audience", "promise", "platform_fit"),
        validate_evidence=validate_evidence,
        issues=issues,
        field="overview",
    )

    raw_pillars = as_list(playbook.get("pillars"))
    seen_pillar_ids: set[str] = set()
    for idx, item in enumerate(raw_pillars):
        pillar = _normalize_pillar(
            item,
            ctx=c,
            validate_evidence=validate_evidence,
            issues=issues,
            field_prefix=f"pillars[{idx}]",
        )
        if pillar["pillar_id"]:
            if pillar["pillar_id"] in seen_pillar_ids:
                issues.append(hard("duplicate_pillar_id", f"pillar_id 重复：{pillar['pillar_id']}", field="pillars"))
            seen_pillar_ids.add(pillar["pillar_id"])
        normalized["pillars"].append(pillar)
        if len(normalized["pillars"]) >= 10:
            break
    if not normalized["pillars"]:
        issues.append(hard("missing_pillars", "方法论缺少 pillars", field="pillars"))
    for pid in pillar_ids:
        if pid not in seen_pillar_ids:
            issues.append(hard("missing_pillar", f"缺少栏目 {pid} 的方法论", field="pillars"))

    normalized["global_playbook"] = normalize_sections(
        playbook.get("global_playbook"),
        VIDEO_GLOBAL_SECTION_SPEC,
        validate_evidence=validate_evidence,
        stat_ids=stat_ids,
        issues=issues,
        field_prefix="global_playbook",
    )
    normalized["evidence_index"] = normalize_evidence_index(
        playbook.get("evidence_index"),
        validate_evidence=validate_evidence,
        issues=issues,
        field="evidence_index",
    )
    normalized["confidence"] = normalize_confidence(playbook.get("confidence"), issues)
    normalized["uncertainties"] = as_str_list(playbook.get("uncertainties"), limit=20)
    return normalized, issues


def build_repair_prompt(
    raw: Any,
    issues: list[dict],
    *,
    scope: str = "global",
) -> str:
    """定向修复提示词：``scope`` 为 ``global``（overview/global_playbook/evidence_index）或 ``pillar``。"""
    if scope == "pillar":
        schema = PILLAR_SCHEMA_LITERAL
        title = "栏目方法论"
    else:
        schema = GLOBAL_SCHEMA_LITERAL
        title = "全局方法论"
    return "\n\n".join(
        [
            f"你是短视频博主蒸馏的{title}修复器。下面这份 JSON 未通过校验，请按问题清单逐条修正，"
            "重新输出**完整的**修正后 JSON（只输出 JSON，不要解释、不要 Markdown 代码块）。",
            "【问题清单】\n" + issues_for_prompt(issues),
            "【严格输出结构】\n" + schema,
            "【待修复 JSON】\n" + dumps(raw),
        ]
    )


def render_agent_schema() -> str:
    """P4 预留：对外执行方看的视频轨结构说明。"""
    return (
        f"# 视频轨博主蒸馏契约（卡片 {VIDEO_CARD_CONTRACT_VERSION} / 方法论 {VIDEO_PLAYBOOK_CONTRACT_VERSION}）\n\n"
        "卡片字段：\n" + CARD_SCHEMA_LITERAL + "\n\n"
        "栏目方法论：\n" + PILLAR_SCHEMA_LITERAL + "\n\n"
        "全局方法论：\n" + GLOBAL_SCHEMA_LITERAL + "\n"
    )

"""文章轨方法论契约：单篇卡片、栏目划分、方法论章节与校验（纯函数，无 DB/IO）。

文章轨与视频轨是两套独立逻辑：视频靠画面/声音/时间轨，文章靠 HTML 结构、文本统计与
字符区间。文章轨的红线：引语必须是正文逐字子串且字符区间与正文一致（缺区间由后端
``find_quote_span`` 回填）；数字只用后端测量/统计；证据不足必须标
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
    as_int,
    as_list,
    as_str,
    as_str_list,
    hard,
    normalize_enum,
    resolve_quote_span,
    soft,
)

ARTICLE_CARD_CONTRACT_VERSION = "article-card-v1"
ARTICLE_PLAYBOOK_CONTRACT_VERSION = "article-playbook-v1"

ARTICLE_PERSPECTIVES = ("读者", "平台分发", "写作执行", "语言风格", "商业转化")

#: 正文进提示词的上限（超出截断并在提示词里明说，引语只能从提供的节选里取）
ARTICLE_TEXT_LIMIT = 30000

ARTICLE_PILLAR_SECTION_SPEC: tuple[tuple[str, str, bool], ...] = (
    ("selection_rules", "选题规则", True),
    ("title_patterns", "标题模式", True),
    ("opening_moves", "开头动作", True),
    ("structure_templates", "结构模板", True),
    ("argumentation_habits", "论证与素材习惯", True),
    ("language_habits", "语言风格习惯", True),
    ("cta_moves", "CTA 与转化", True),
    ("boundaries", "边界与反例", False),
)

ARTICLE_GLOBAL_SECTION_SPEC: tuple[tuple[str, str, bool], ...] = (
    ("column_matrix", "栏目与选题矩阵", True),
    ("title_library", "标题库", True),
    ("opening_templates", "开头模板", True),
    ("structure_templates", "结构模板", True),
    ("argumentation_habits", "论证与素材习惯", True),
    ("image_layout_rules", "配图与排版规范", True),
    ("cta_monetization", "CTA 与转化", True),
    ("replication_sop", "复刻 SOP", True),
    ("boundaries", "边界与盲区", False),
    ("blind_spots", "盲区与未覆盖", False),
    ("contradictions", "矛盾与反例", False),
    ("what_would_change", "什么会推翻结论", False),
)

# ---------- 卡片字段 ----------

CARD_OUTPUT_FIELDS: tuple[OutputField, ...] = (
    OutputField("topic", '"这篇文章讲什么（一句话）"', "一句话主旨"),
    OutputField("target_reader", '"本文写给谁看"', "想学做菜的新手"),
    OutputField(
        "title_formula",
        '{"pattern": "标题公式", "features": "特征解释（数字/疑问/对比/利益等）"}',
        {"pattern": "数字 + 痛点 + 解决方案", "features": "用了具体数字和疑问"},
    ),
    OutputField(
        "opening_hook",
        '{"type": "开头类型", "quote": "正文逐字引语", "char_start": 0, "char_end": 10, "why": "为什么抓人"}',
        {"type": "痛点", "quote": "你是不是也", "char_start": 0, "char_end": 5, "why": "直击读者痛点"},
    ),
    OutputField(
        "structure",
        '[{"heading": "小标题（没有可空）", "role": "开头/引入/展开/论证/转折/案例/总结/CTA/其他", '
        '"summary": "这部分干了什么", "char_start": 0, "char_end": 100}]',
        [{"heading": "", "role": "开头", "summary": "抛出问题", "char_start": 0, "char_end": 100}],
    ),
    OutputField(
        "argumentation",
        '[{"type": "数据/案例/引用/类比/亲身经历/对比/其他", "quote": "正文逐字引语", '
        '"char_start": 0, "char_end": 10, "effect": "这段论证起了什么作用"}]',
        [{"type": "案例", "quote": "逐字引语", "char_start": 0, "char_end": 4, "effect": "增强可信度"}],
    ),
    OutputField(
        "language_fingerprint",
        '{"tone": "语气", "person": "人称习惯", "sentence_habit": "句长/句式习惯", "rhetoric": "修辞习惯", '
        '"catchphrases": [{"text": "口头禅逐字", "char_start": 0, "char_end": 4}]}',
        {
            "tone": "亲切",
            "person": "第二人称",
            "sentence_habit": "短句",
            "rhetoric": "反问",
            "catchphrases": [],
        },
    ),
    OutputField(
        "quotes",
        '[{"text": "正文逐字金句", "char_start": 0, "char_end": 10, "why": "为什么记这句"}]',
        [{"text": "逐字金句", "char_start": 0, "char_end": 4, "why": "有传播力"}],
    ),
    OutputField(
        "cta",
        '{"present": false, "type": "关注/转发/评论/购买/其他", "quote": "正文逐字引语", '
        '"char_start": 0, "char_end": 0}',
        {"present": False, "type": "", "quote": "", "char_start": None, "char_end": None},
    ),
    OutputField(
        "reusable_template",
        '{"name": "模板名", "when_to_use": "适用场景", "outline": ["大纲步骤"], '
        '"title_patterns": ["标题模式"], "opening_moves": ["开头动作"], "closing_moves": ["收尾动作"]}',
        {
            "name": "",
            "when_to_use": "",
            "outline": [],
            "title_patterns": [],
            "opening_moves": [],
            "closing_moves": [],
        },
    ),
    OutputField("boundaries", '{"when_not_to_use": "不适用场景", "risks": ["风险/反例"]}', {"when_not_to_use": "", "risks": []}),
    OutputField("confidence", "0-1 小数", 0.8),
    OutputField("uncertainties", '["拿不准的点"]', []),
)

CARD_HARD_RULES: tuple[HardRule, ...] = (
    HardRule(
        id="R1",
        text="只依据给定的正文、HTML 测量与文本统计写卡片；正文里没有的内容写进 uncertainties/boundaries，禁止编造。",
    ),
    HardRule(
        id="R2",
        text="字数、段数、标题层级等数字只引用后端测量块，不重算不新造统计数字。",
    ),
    HardRule(
        id="R3",
        text="所有引语（opening_hook.quote、argumentation[].quote、language_fingerprint.catchphrases[].text、"
        "quotes[].text、cta.quote）必须是正文逐字子串；给出的 char_start/char_end 必须满足 text[start:end] == 引语，"
        "拿不准区间就留 null 让后端回填；所有字符区间必须在 [0, 正文字符数] 内。",
    ),
    HardRule(
        id="R4",
        text="声称有小标题/分点/配图时，必须与测量块里的 HTML 大纲、列表、图片数一致；没有就不要声称。",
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
        text="所有统计数字只用后端 stats[] 提供的 id（写在 stat_refs 里），禁止新造或重算数字；正文与摘要必须写实际数值或指标含义，禁止把 article.xxx 这类统计 id 原样写进正文。",
    ),
    HardRule(
        id="R3",
        text="每条结论/条目都要带 evidence：work_id 必须是给定作品 id；quote 必须是该作品正文的逐字子串；"
        "char_start/char_end 必须与正文区间一致（拿不准就留 null 让后端回填）。",
    ),
    HardRule(
        id="R4",
        text="遇到反例或矛盾不要抹平，写进 boundaries / contradictions；每阶段只保留能加深、推翻或新增的结论，不要复述。",
    ),
    HardRule(id="R5", text="只输出 JSON 对象，不要解释、不要 Markdown 代码块。"),
)


def _render_fields(fields: tuple[OutputField, ...]) -> str:
    return "{\n" + ",\n".join(f'  "{f.key}": {f.prompt_literal}' for f in fields) + "\n}"


def _render_rules(rules: tuple[HardRule, ...]) -> str:
    return "".join(f"{i}. {r.text}\n" for i, r in enumerate(rules, start=1))


CARD_SCHEMA_LITERAL = _render_fields(CARD_OUTPUT_FIELDS)
EVIDENCE_FORMAT_LITERAL = (
    '{"work_id": 作品id, "quote": "该作品正文逐字引语", "char_start": 0, "char_end": 10}'
)
#: 方法论阶段原样复制证据的硬性提醒（实测推理/非推理模型都会把引语改写概括，
#: 触发 quote_not_verbatim；卡片阶段已校验过每一条引语，直接把卡片里的逐字
#: 引语做成「证据引语库」给模型照抄，兼顾准确性与可校验性）。
QUOTE_BANK_RULE = (
    "- evidence 的 work_id/quote/char_start/char_end 必须从下方【证据引语库】原样复制"
    "（字符完全一致，禁止改写、概括、拼接、增减标点或省略号）；"
    "引语库里没有适合该条目的引语时，把该条目 insufficient_evidence 设为 true 并说明缺口；\n"
)


def collect_card_quotes(cards: list[dict]) -> list[dict]:
    """收集已校验卡片里的全部逐字引语（work_id/quote/char_start/char_end，去重保序）。"""
    out: list[dict] = []
    seen: set[tuple[int, int, int, str]] = set()

    def walk(obj: Any, wid: int) -> None:
        if isinstance(obj, dict):
            for qk in ("quote", "text"):
                q = obj.get(qk)
                start, end = as_int(obj.get("char_start")), as_int(obj.get("char_end"))
                if (
                    isinstance(q, str)
                    and q.strip()
                    and start is not None
                    and end is not None
                    and end > start
                ):
                    key = (wid, start, end, q.strip())
                    if key not in seen:
                        seen.add(key)
                        out.append(
                            {
                                "work_id": wid,
                                "quote": q.strip(),
                                "char_start": start,
                                "char_end": end,
                            }
                        )
                    break
            for value in obj.values():
                walk(value, wid)
        elif isinstance(obj, list):
            for value in obj:
                walk(value, wid)

    for card in cards or []:
        c = as_dict(card)
        raw_wid = c.get("work_id") if c.get("work_id") is not None else c.get("content_id")
        wid = as_int(raw_wid)
        if wid is None:
            continue
        walk(c, wid)
    return out


def render_quote_bank(cards: list[dict]) -> str:
    """渲染「证据引语库」文本块；无引语时明确写（无）。"""
    quotes = collect_card_quotes(cards)
    if not quotes:
        return "【证据引语库】\n（无）"
    return (
        "【证据引语库（全部已核对为正文逐字子串；evidence 必须原样复制 work_id/quote/char_start/char_end）】\n"
        + "\n".join(dumps(q) for q in quotes)
    )
PILLAR_SCHEMA_LITERAL = (
    "{\n"
    '  "pillar_id": "p1",\n'
    '  "name": "栏目名",\n'
    '  "summary": "这个栏目的方法论一句话总结",\n'
    f'  "sections": {section_prompt_schema(ARTICLE_PILLAR_SECTION_SPEC)},\n'
    '  "when_to_use": ["适用场景"],\n'
    '  "answers": [{"perspective": "读者/平台分发/写作执行/语言风格/商业转化", '
    '"question": "问题", "answer": "回答", "evidence": [证据]}],\n'
    '  "insufficient_evidence": false\n'
    "}"
)
GLOBAL_SCHEMA_LITERAL = (
    "{\n"
    '  "overview": {"positioning": "账号定位", "reader_persona": "读者画像", "promise": "给读者的承诺", '
    '"evidence": [证据], "insufficient_evidence": false},\n'
    '  "pillars": [' + PILLAR_SCHEMA_LITERAL + "],\n"
    + ",\n".join(
        f'  "{key}": {{"summary": "{label}概述", "items": [{{"title": "", "detail": "", '
        f'"when_to_use": "", "stat_refs": [], "evidence": [], "insufficient_evidence": false}}], '
        f'"evidence": [], "insufficient_evidence": false}}  // '
        + ("关键章节（必须有证据或标 insufficient_evidence）" if critical else "非关键章节")
        for key, label, critical in ARTICLE_GLOBAL_SECTION_SPEC
    )
    + ',\n  "language_fingerprint": {"tone": "", "person": "", "sentence_habit": "", "rhetoric": "", '
    '"catchphrases": [{"text": "口头禅逐字", "work_id": 作品id, "char_start": 0, "char_end": 4}], '
    '"evidence": [], "insufficient_evidence": false},\n'
    '  "quote_library": [{"text": "逐字金句", "work_id": 作品id, "char_start": 0, "char_end": 10, "why": "为什么收录"}],\n'
    '  "evidence_index": [证据],\n'
    '  "confidence": 0.8,\n'
    '  "uncertainties": ["拿不准的点"]\n'
    "}"
)
CLUSTER_SCHEMA_LITERAL = (
    "{\n"
    '  "pillars": [{"id": "p1", "name": "栏目名", "work_ids": [作品id], '
    '"share_note": "占比说明", "summary": "一句话描述"}],\n'
    '  "questions": [{"perspective": "读者/平台分发/写作执行/语言风格/商业转化", "question": "要回答的问题"}]\n'
    "}"
)


# ============================================================
# 引语区间工具
# ============================================================


def normalize_quote_offsets(
    full_text: Any,
    quote: Any,
    char_start: Any = None,
    char_end: Any = None,
) -> tuple[str, int | None, int | None, dict | None]:
    """校验/回填文章引语区间，返回 ``(text, char_start, char_end, issue_or_None)``。"""
    text = full_text if isinstance(full_text, str) else ""
    resolved_text, span, issue = resolve_quote_span(text, quote, start=char_start, end=char_end)
    if span is None:
        return resolved_text, None, None, issue
    return resolved_text, span[0], span[1], issue


def _resolve_into(
    full_text: str,
    quote: Any,
    char_start: Any,
    char_end: Any,
    issues: list[dict],
    field: str,
    *,
    required: bool = False,
) -> dict:
    text, start, end, issue = normalize_quote_offsets(full_text, quote, char_start, char_end)
    if issue is not None:
        issue = dict(issue)
        issue["field"] = field
        issues.append(issue)
    if not text:
        if required:
            issues.append(hard("quote_missing", f"{field} 缺少逐字引语", field=field))
        return {"text": "", "char_start": None, "char_end": None}
    return {"text": text, "char_start": start, "char_end": end}


# ============================================================
# 卡片提示词与校验
# ============================================================


def _measurements_block(measurements: dict | None) -> str:
    if not measurements:
        return ""
    trimmed = dict(measurements)
    # 图片清单太长时只留数量与前 20 条，数字仍在
    imgs = trimmed.get("image_alts")
    if isinstance(imgs, list) and len(imgs) > 20:
        trimmed["image_alts"] = imgs[:20] + [f"...（共 {len(imgs)} 条，已截断）"]
    return "【后端确定性测量（数字只能引用这些）】\n" + dumps(trimmed)


def build_card_prompt(
    *,
    work_meta: dict,
    text: str,
    measurements: dict | None = None,
) -> str:
    meta = as_dict(work_meta)
    body = text if isinstance(text, str) else ""
    truncated = False
    if len(body) > ARTICLE_TEXT_LIMIT:
        body = body[:ARTICLE_TEXT_LIMIT]
        truncated = True
    header = (
        f"【作品】work_id={meta.get('content_id')}；标题：{as_str(meta.get('title'), limit=200)}；"
        f"平台：{as_str(meta.get('platform'))}；发布时间：{as_str(meta.get('published_at'), limit=40)}；"
        f"正文字符数：{len(text) if isinstance(text, str) else 0}"
    )
    parts = [
        "你是公众号文章拆解分析员。请根据给定作品信息、后端测量与正文，产出这篇文章的卡片。",
        "硬性要求：\n" + _render_rules(CARD_HARD_RULES),
        "输出 JSON 结构：\n" + CARD_SCHEMA_LITERAL,
        header,
    ]
    block = _measurements_block(measurements)
    if block:
        parts.append(block)
    parts.append(
        "【正文"
        + (f"（已截断为前 {ARTICLE_TEXT_LIMIT} 字符，引语只能取自以下节选）" if truncated else "")
        + "】\n"
        + (body or "（空正文）")
    )
    parts.append("只输出一个 JSON 对象。")
    return "\n\n".join(parts)


def validate_article_card(
    card: Any,
    text: Any,
    measurements: dict | None = None,
) -> tuple[dict, list[dict]]:
    """校验并归一化文章卡片；引语必须逐字命中正文，缺失区间自动回填。"""
    issues: list[dict] = []
    full_text = text if isinstance(text, str) else ""
    text_len = len(full_text)
    normalized: dict[str, Any] = {
        "contract_version": ARTICLE_CARD_CONTRACT_VERSION,
        "topic": "",
        "target_reader": "",
        "title_formula": {"pattern": "", "features": ""},
        "opening_hook": {"type": "", "quote": "", "char_start": None, "char_end": None, "why": ""},
        "structure": [],
        "argumentation": [],
        "language_fingerprint": {
            "tone": "",
            "person": "",
            "sentence_habit": "",
            "rhetoric": "",
            "catchphrases": [],
        },
        "quotes": [],
        "cta": {"present": False, "type": "", "quote": "", "char_start": None, "char_end": None},
        "reusable_template": {
            "name": "",
            "when_to_use": "",
            "outline": [],
            "title_patterns": [],
            "opening_moves": [],
            "closing_moves": [],
        },
        "boundaries": {"when_not_to_use": "", "risks": []},
        "confidence": None,
        "uncertainties": [],
    }
    if not isinstance(card, dict):
        issues.append(hard("invalid_output", "文章卡片输出不是 JSON 对象", field=""))
        return normalized, issues

    normalized["topic"] = as_str(card.get("topic"), limit=300)
    normalized["target_reader"] = as_str(card.get("target_reader"), limit=200)

    tf = as_dict(card.get("title_formula"))
    normalized["title_formula"] = {
        "pattern": as_str(tf.get("pattern"), limit=200),
        "features": as_str(tf.get("features"), limit=500),
    }

    oh = as_dict(card.get("opening_hook"))
    oh_quote = _resolve_into(
        full_text, oh.get("quote"), oh.get("char_start"), oh.get("char_end"), issues, "opening_hook.quote"
    )
    normalized["opening_hook"] = {
        "type": as_str(oh.get("type"), limit=80),
        "quote": oh_quote["text"],
        "char_start": oh_quote["char_start"],
        "char_end": oh_quote["char_end"],
        "why": as_str(oh.get("why"), limit=400),
    }

    def _clamp_range(raw_start: Any, raw_end: Any, field: str) -> tuple[int | None, int | None]:
        start, end = as_int(raw_start), as_int(raw_end)
        if start is None or end is None:
            issues.append(soft("invalid_range", f"{field} 字符区间缺失，已留空", field=field))
            return None, None
        clamped = False
        if start < 0:
            start, clamped = 0, True
        if end > text_len:
            end, clamped = text_len, True
        if start > end:
            issues.append(soft("invalid_range", f"{field} 结束早于开始，已交换", field=field))
            start, end = end, start
        elif clamped:
            issues.append(soft("range_clamped", f"{field} 字符区间越界，已钳制", field=field))
        return start, end

    for item in as_list(card.get("structure")):
        if not isinstance(item, dict):
            issues.append(soft("invalid_structure", "structure 元素不是对象，已丢弃", field="structure"))
            continue
        heading = as_str(item.get("heading"), limit=160)
        summary = as_str(item.get("summary"), limit=800)
        if not heading and not summary:
            continue
        role, changed = normalize_enum(
            item.get("role"), ("开头", "引入", "展开", "论证", "转折", "案例", "总结", "CTA", "其他")
        )
        if changed and as_str(item.get("role")):
            issues.append(soft("enum_normalized", "structure.role 未知，已归一为其他", field="structure"))
        start, end = _clamp_range(item.get("char_start"), item.get("char_end"), "structure")
        normalized["structure"].append(
            {"heading": heading, "role": role, "summary": summary, "char_start": start, "char_end": end}
        )
        if len(normalized["structure"]) >= 20:
            break

    if isinstance(measurements, dict):
        outline = as_list(measurements.get("heading_outline"))
        if not outline and any(s["heading"] for s in normalized["structure"]):
            issues.append(
                soft(
                    "heading_not_in_outline",
                    "卡片声称有小标题，但 HTML 大纲里没有标题元素",
                    field="structure",
                )
            )

    for item in as_list(card.get("argumentation")):
        if not isinstance(item, dict):
            issues.append(soft("invalid_argumentation", "argumentation 元素不是对象，已丢弃", field="argumentation"))
            continue
        atype, changed = normalize_enum(
            item.get("type"), ("数据", "案例", "引用", "类比", "亲身经历", "对比", "其他")
        )
        if changed and as_str(item.get("type")):
            issues.append(soft("enum_normalized", "argumentation.type 未知，已归一为其他", field="argumentation"))
        quote = _resolve_into(
            full_text, item.get("quote"), item.get("char_start"), item.get("char_end"), issues, "argumentation.quote"
        )
        effect = as_str(item.get("effect"), limit=500)
        if not quote["text"] and not effect:
            continue
        normalized["argumentation"].append(
            {
                "type": atype,
                "quote": quote["text"],
                "char_start": quote["char_start"],
                "char_end": quote["char_end"],
                "effect": effect,
            }
        )
        if len(normalized["argumentation"]) >= 20:
            break

    lf = as_dict(card.get("language_fingerprint"))
    catchphrases: list[dict] = []
    for item in as_list(lf.get("catchphrases")):
        if not isinstance(item, dict):
            issues.append(soft("invalid_catchphrase", "catchphrases 元素不是对象，已丢弃", field="language_fingerprint"))
            continue
        q = _resolve_into(
            full_text,
            item.get("text"),
            item.get("char_start"),
            item.get("char_end"),
            issues,
            "language_fingerprint.catchphrases",
        )
        if not q["text"]:
            continue
        catchphrases.append(q)
        if len(catchphrases) >= 15:
            break
    normalized["language_fingerprint"] = {
        "tone": as_str(lf.get("tone"), limit=200),
        "person": as_str(lf.get("person"), limit=120),
        "sentence_habit": as_str(lf.get("sentence_habit"), limit=300),
        "rhetoric": as_str(lf.get("rhetoric"), limit=300),
        "catchphrases": catchphrases,
    }

    for item in as_list(card.get("quotes")):
        if not isinstance(item, dict):
            issues.append(soft("invalid_quote", "quotes 元素不是对象，已丢弃", field="quotes"))
            continue
        q = _resolve_into(full_text, item.get("text"), item.get("char_start"), item.get("char_end"), issues, "quotes")
        if not q["text"]:
            continue
        why = as_str(item.get("why"), limit=300)
        normalized["quotes"].append({**q, "why": why})
        if len(normalized["quotes"]) >= 20:
            break

    cta_raw = as_dict(card.get("cta"))
    present = as_bool(cta_raw.get("present"))
    cta_quote = _resolve_into(
        full_text, cta_raw.get("quote"), cta_raw.get("char_start"), cta_raw.get("char_end"), issues, "cta.quote"
    )
    normalized["cta"] = {
        "present": present,
        "type": as_str(cta_raw.get("type"), limit=80),
        "quote": cta_quote["text"],
        "char_start": cta_quote["char_start"],
        "char_end": cta_quote["char_end"],
    }

    tpl = as_dict(card.get("reusable_template"))
    normalized["reusable_template"] = {
        "name": as_str(tpl.get("name"), limit=120),
        "when_to_use": as_str(tpl.get("when_to_use"), limit=300),
        "outline": as_str_list(tpl.get("outline"), limit=15, item_limit=200),
        "title_patterns": as_str_list(tpl.get("title_patterns"), limit=10, item_limit=160),
        "opening_moves": as_str_list(tpl.get("opening_moves"), limit=10, item_limit=160),
        "closing_moves": as_str_list(tpl.get("closing_moves"), limit=10, item_limit=160),
    }

    bd = as_dict(card.get("boundaries"))
    if isinstance(card.get("boundaries"), list):
        bd = {"when_not_to_use": "", "risks": card.get("boundaries")}
    normalized["boundaries"] = {
        "when_not_to_use": as_str(bd.get("when_not_to_use"), limit=500),
        "risks": as_str_list(bd.get("risks"), limit=15),
    }

    normalized["confidence"] = normalize_confidence(card.get("confidence"), issues)
    normalized["uncertainties"] = as_str_list(card.get("uncertainties"), limit=15)

    if not (
        normalized["topic"]
        or normalized["opening_hook"]["type"]
        or normalized["opening_hook"]["quote"]
        or normalized["quotes"]
        or normalized["reusable_template"]["name"]
    ):
        issues.append(hard("empty_card", "文章卡片没有任何有效内容", field=""))
    return normalized, issues


# ============================================================
# 栏目划分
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
                    "target_reader": as_str(c.get("target_reader"), limit=100),
                    "title_pattern": as_str(as_dict(c.get("title_formula")).get("pattern"), limit=120),
                    "key_points": as_str_list(c.get("key_points"), limit=5, item_limit=80),
                    "template_name": as_str(as_dict(c.get("reusable_template")).get("name"), limit=80),
                }
            )
        )
    return "\n\n".join(
        [
            "你是公众号账号内容策略分析师。下面是同一作者的若干篇文章卡片摘要。",
            "任务：\n"
            "1. 把这些文章划分成 2-5 个内容栏目（pillars），每篇文章必须且只能归属一个栏目；\n"
            "2. 为后续栏目方法论分析提出多视角问题清单（questions），覆盖：读者/平台分发/写作执行/语言风格/商业转化。\n"
            "硬性要求：\n"
            "1. work_ids 只能使用给定的 work_id，不能遗漏、不能重复、不能编造；\n"
            "2. 只输出 JSON 对象，不要解释、不要 Markdown 代码块。",
            "输出 JSON 结构：\n" + CLUSTER_SCHEMA_LITERAL,
            "【文章卡片摘要】\n" + "\n\n".join(lines),
        ]
    )


def normalize_cluster(raw: Any, work_ids: list[int]) -> tuple[dict, list[dict]]:
    return normalize_work_cluster(
        raw,
        work_ids,
        perspectives=ARTICLE_PERSPECTIVES,
        default_perspective="读者",
    )


# ============================================================
# 证据校验（文章：work_id + 逐字引语 + 字符区间）
# ============================================================


def make_article_evidence_validator(ctx: dict):
    """生成文章轨证据校验回调；``ctx["works"]`` 为 work_id → work_ctx（含 ``text``）。"""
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
            full_text = work.get("text") if isinstance(work.get("text"), str) else ""
            quote = as_str(item.get("quote"), limit=600)
            if not quote:
                issues.append(hard("evidence_empty", f"{field} 证据缺少逐字引语", field=field))
                continue
            text, start, end, issue = normalize_quote_offsets(
                full_text, quote, item.get("char_start"), item.get("char_end")
            )
            if issue is not None:
                issue = dict(issue)
                issue["field"] = field
                issues.append(issue)
                if issue.get("level") == "hard":
                    continue
            if start is None or end is None:
                issues.append(hard("evidence_empty", f"{field} 证据无法定位到正文区间", field=field))
                continue
            out.append({"work_id": wid, "quote": text, "char_start": start, "char_end": end})
            if len(out) >= 80:
                break
        return out

    return validate


# ============================================================
# 栏目方法论（pillar）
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
            "你是公众号账号方法论分析师。现在只分析下面这一个内容栏目，产出栏目级方法论。",
            f"【栏目】{as_str(p.get('id'))} · {as_str(p.get('name'))}：{as_str(p.get('summary'))}",
            "分析要求（增量筛选）：\n"
            "- 只保留能加深、推翻或新增认知的结论，不要复述卡片原文；\n"
            "- 保留反例/边界，写进 boundaries，不要抹平；\n"
            "- 每个关键章节至少 1 条有效证据；证据不足的章节标 insufficient_evidence: true 并说明缺口；\n"
            f"- 证据格式：{EVIDENCE_FORMAT_LITERAL}；work_id 只能是下面卡片里的 work_id；\n"
            + QUOTE_BANK_RULE
            + f"- 可引用的统计 id（只能引用这些，写在 stat_refs）：{stat_ids or '（无）'}。",
            "硬性要求：\n" + _render_rules(PLAYBOOK_HARD_RULES),
            "输出 JSON 结构：\n" + PILLAR_SCHEMA_LITERAL,
            render_stats_block(stats),
            "【待回答的问题】\n" + (q_lines or "（无）"),
            render_quote_bank(cards),
            "【本栏目的文章卡片】\n" + "\n\n".join(card_lines),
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
        ARTICLE_PILLAR_SECTION_SPEC,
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
        perspective, changed = normalize_enum(item.get("perspective"), ARTICLE_PERSPECTIVES, default="读者")
        if changed:
            issues.append(soft("enum_normalized", "answer.perspective 未知，已归一为读者", field="answers"))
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


def normalize_article_pillar(raw: Any, ctx: dict) -> tuple[dict, list[dict]]:
    issues: list[dict] = []
    validate_evidence = make_article_evidence_validator(ctx)
    normalized = _normalize_pillar(
        raw, ctx=ctx, validate_evidence=validate_evidence, issues=issues, field_prefix="pillar"
    )
    return normalized, issues


# ============================================================
# 全局方法论（playbook）
# ============================================================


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
                    "target_reader": as_str(c.get("target_reader"), limit=80),
                    "title_formula": as_dict(c.get("title_formula")),
                    "reusable_template": as_dict(c.get("reusable_template")),
                }
            )
        )
    q_lines = "\n".join(
        f"- [{as_str(q.get('perspective'))}] {as_str(q.get('question'))}" for q in questions or []
    )
    stat_ids = ", ".join(as_str(s.get("id")) for s in stats or [] if isinstance(s, dict))
    return "\n\n".join(
        [
            "你是公众号账号全局方法论分析师。请基于所有文章卡片与各栏目方法论，产出全局方法论 playbook。",
            "分析要求：\n"
            "- 全局章节要回答「这个作者可复用的方法论」，不要逐条复述栏目；\n"
            "- 每个关键章节至少 1 条有效证据，证据不足标 insufficient_evidence: true 并说明缺口；\n"
            "- 保留矛盾与反例（contradictions）、边界（boundaries）、盲区（blind_spots）、什么会推翻结论（what_would_change）；\n"
            "- language_fingerprint 把后端统计（句长/人称/问句比）与模型定性结合；quote_library 只收逐字金句；\n"
            f"- 证据格式：{EVIDENCE_FORMAT_LITERAL}；work_id 必须是给定作品；\n"
            + QUOTE_BANK_RULE
            + f"- 可引用的统计 id（只能引用这些，写在 stat_refs）：{stat_ids or '（无）'}。",
            "硬性要求：\n" + _render_rules(PLAYBOOK_HARD_RULES),
            "输出 JSON 结构：\n" + GLOBAL_SCHEMA_LITERAL,
            render_stats_block(stats),
            "【多视角问题清单】\n" + (q_lines or "（无）"),
            "【各栏目方法论】\n" + dumps(pillars),
            render_quote_bank(cards),
            "【全部文章卡片摘要】\n" + "\n\n".join(card_lines),
            "只输出一个 JSON 对象。",
        ]
    )


def _normalize_language_fingerprint(
    raw: Any,
    *,
    ctx: dict,
    issues: list[dict],
    field: str = "language_fingerprint",
) -> dict:
    empty = {
        "tone": "",
        "person": "",
        "sentence_habit": "",
        "rhetoric": "",
        "catchphrases": [],
        "evidence": [],
        "insufficient_evidence": False,
    }
    if not isinstance(raw, dict):
        issues.append(hard("invalid_section", f"章节 {field} 不是对象", field=field))
        return empty
    works = as_dict(ctx.get("works"))
    catchphrases: list[dict] = []
    for item in as_list(raw.get("catchphrases")):
        if not isinstance(item, dict):
            issues.append(soft("invalid_catchphrase", f"{field} catchphrases 元素不是对象，已丢弃", field=field))
            continue
        wid = as_int(item.get("work_id"))
        if wid is None or wid not in works:
            issues.append(
                hard("unknown_work_id", f"{field} catchphrase 引用了未知 work_id：{item.get('work_id')}", field=field)
            )
            continue
        work = as_dict(works[wid])
        full_text = work.get("text") if isinstance(work.get("text"), str) else ""
        quote = as_str(item.get("text"), limit=300)
        if not quote:
            continue
        text, start, end, issue = normalize_quote_offsets(
            full_text, quote, item.get("char_start"), item.get("char_end")
        )
        if issue is not None:
            issue = dict(issue)
            issue["field"] = field
            issues.append(issue)
            if issue.get("level") == "hard":
                continue
        if start is None:
            continue
        catchphrases.append({"text": text, "work_id": wid, "char_start": start, "char_end": end})
        if len(catchphrases) >= 30:
            break
    evidence = make_article_evidence_validator(ctx)(raw.get("evidence"), issues, field)
    insufficient = as_bool(raw.get("insufficient_evidence"))
    out = {
        "tone": as_str(raw.get("tone"), limit=200),
        "person": as_str(raw.get("person"), limit=120),
        "sentence_habit": as_str(raw.get("sentence_habit"), limit=300),
        "rhetoric": as_str(raw.get("rhetoric"), limit=300),
        "catchphrases": catchphrases,
        "evidence": evidence,
        "insufficient_evidence": insufficient,
    }
    if not any(out[k] for k in ("tone", "person", "sentence_habit", "rhetoric", "catchphrases")) and not insufficient:
        issues.append(hard("empty_section", f"章节 {field} 既无内容也未标 insufficient_evidence", field=field))
    if not evidence and not insufficient:
        issues.append(
            hard(
                "section_without_evidence",
                f"章节 {field} 没有任何有效证据且未标 insufficient_evidence",
                field=field,
            )
        )
    return out


def _normalize_quote_library(
    raw: Any, *, ctx: dict, issues: list[dict], field: str = "quote_library"
) -> list[dict]:
    works = as_dict(ctx.get("works"))
    out: list[dict] = []
    for item in as_list(raw):
        if not isinstance(item, dict):
            issues.append(soft("invalid_quote", f"{field} 元素不是对象，已丢弃", field=field))
            continue
        wid = as_int(item.get("work_id"))
        if wid is None or wid not in works:
            issues.append(
                hard("unknown_work_id", f"{field} 引用了未知 work_id：{item.get('work_id')}", field=field)
            )
            continue
        work = as_dict(works[wid])
        full_text = work.get("text") if isinstance(work.get("text"), str) else ""
        quote = as_str(item.get("text"), limit=600)
        if not quote:
            continue
        text, start, end, issue = normalize_quote_offsets(
            full_text, quote, item.get("char_start"), item.get("char_end")
        )
        if issue is not None:
            issue = dict(issue)
            issue["field"] = field
            issues.append(issue)
            if issue.get("level") == "hard":
                continue
        if start is None:
            continue
        out.append(
            {
                "text": text,
                "work_id": wid,
                "char_start": start,
                "char_end": end,
                "why": as_str(item.get("why"), limit=300),
            }
        )
        if len(out) >= 40:
            break
    return out


def validate_article_playbook(playbook: Any, ctx: dict) -> tuple[dict, list[dict]]:
    """校验完整的文章轨 playbook。"""
    issues: list[dict] = []
    c = as_dict(ctx)
    validate_evidence = make_article_evidence_validator(c)
    stat_ids = set(as_str(s) for s in c.get("stat_ids") or [] if as_str(s))
    pillar_ids = [as_str(s) for s in c.get("pillar_ids") or [] if as_str(s)]

    normalized: dict[str, Any] = {
        "contract_version": ARTICLE_PLAYBOOK_CONTRACT_VERSION,
        "overview": {},
        "pillars": [],
        "language_fingerprint": {},
        "quote_library": [],
        "evidence_index": [],
        "confidence": None,
        "uncertainties": [],
    }
    for key, _label, _critical in ARTICLE_GLOBAL_SECTION_SPEC:
        normalized[key] = {"summary": "", "items": [], "evidence": [], "insufficient_evidence": False}

    if not isinstance(playbook, dict):
        issues.append(hard("invalid_output", "方法论输出不是 JSON 对象", field=""))
        return normalized, issues

    normalized["overview"] = normalize_overview(
        playbook.get("overview"),
        fields=("positioning", "reader_persona", "promise"),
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

    # 顶层章节：直接取 playbook 顶层同名键
    sections = normalize_sections(
        {key: playbook.get(key) for key, _l, _c in ARTICLE_GLOBAL_SECTION_SPEC},
        ARTICLE_GLOBAL_SECTION_SPEC,
        validate_evidence=validate_evidence,
        stat_ids=stat_ids,
        issues=issues,
        field_prefix="",
    )
    for key, section in sections.items():
        normalized[key] = section

    normalized["language_fingerprint"] = _normalize_language_fingerprint(
        playbook.get("language_fingerprint"), ctx=c, issues=issues
    )
    normalized["quote_library"] = _normalize_quote_library(
        playbook.get("quote_library"), ctx=c, issues=issues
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
    cards: list[dict] | None = None,
) -> str:
    """定向修复提示词：``scope`` 为 ``global`` 或 ``pillar``。

    传入 ``cards`` 时附上「证据引语库」（从已校验卡片里收集的逐字引语），
    修复引语问题只能库内原样复制，避免模型再次改写概括。
    """
    if scope == "pillar":
        schema = PILLAR_SCHEMA_LITERAL
        title = "栏目方法论"
    else:
        schema = GLOBAL_SCHEMA_LITERAL
        title = "全局方法论"
    parts = [
        f"你是公众号博主蒸馏的{title}修复器。下面这份 JSON 未通过校验，请按问题清单逐条修正，"
        "重新输出**完整的**修正后 JSON（只输出 JSON，不要解释、不要 Markdown 代码块）。",
        "【问题清单】\n" + issues_for_prompt(issues),
    ]
    if cards:
        parts.append(
            "修复 evidence 引语问题：只能从下面【证据引语库】原样复制 work_id/quote/char_start/char_end"
            "（字符完全一致，禁止改写、概括、拼接、增减标点或省略号）；"
            "没有合适引语时把该条目 insufficient_evidence 设为 true。"
        )
        parts.append(render_quote_bank(cards))
    parts.append("【严格输出结构】\n" + schema)
    parts.append("【待修复 JSON】\n" + dumps(raw))
    return "\n\n".join(parts)


def render_agent_schema() -> str:
    """P4 预留：对外执行方看的文章轨结构说明。"""
    return (
        f"# 文章轨博主蒸馏契约（卡片 {ARTICLE_CARD_CONTRACT_VERSION} / 方法论 {ARTICLE_PLAYBOOK_CONTRACT_VERSION}）\n\n"
        "卡片字段：\n" + CARD_SCHEMA_LITERAL + "\n\n"
        "栏目方法论：\n" + PILLAR_SCHEMA_LITERAL + "\n\n"
        "全局方法论：\n" + GLOBAL_SCHEMA_LITERAL + "\n"
    )

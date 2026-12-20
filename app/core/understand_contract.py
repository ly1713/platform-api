"""视频理解的输出契约：字段表 + 归一化的唯一真相。

为什么需要它：视频理解现在有两条写入路径——内部 worker 跑模型、外部 agent 认领后
**回传**。两条路径各写一份校验，迟早出现「同一份非法输入，内部被拒、外部入库」这种
不可解释的分歧，而且没人能从代码上判断哪边是「对的」。这里收敛成唯一入口。

与 ``core.breakdown_contract`` 的关系：形状同源，语义不同。拆解要的是一份「为什么火」
的论证，理解要的是「画面里有什么」。**不要合并两个契约模块**——它们的字段表、归一化
规则、硬性要求都不一样，合并只会得到一个内部满是 if 的大文件。

红线：本模块不导入任何服务模块，保持无依赖。外部执行方（MCP resource / 文档）也能
单独取用，这是它存在的理由之一。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

# 契约版本：外部据此判断「我拿到的输入/输出结构是不是我认识的那一版」。
# 改字段名、增删必填项必须递增；只改说明文字不需要。
UNDERSTAND_CONTRACT_VERSION = "ext-v1"

# 单条素材的 timeline 最多保留多少条。太多说明模型在逐帧复述，时间轴反而失去
# 「哪里是重点」的作用（与拆解的 MAX_HOOK_MATCHES 同一判断）。
MAX_TIMELINE_ITEMS = 200


@dataclass(frozen=True)
class OutputField:
    """理解结果里的一个顶层字段。

    ``prompt_literal``：内部提示词里的人读版，可带中文约束说明；
    ``example``：修复轮 schema 与对外文档用的合法 JSON 样例值。
    """

    key: str
    prompt_literal: str
    example: Any


# 字段顺序即写入顺序，也是三种渲染的公共顺序。
OUTPUT_FIELDS: tuple[OutputField, ...] = (
    OutputField(
        key="summary",
        prompt_literal='"整体内容概要：这条视频讲了什么"',
        example="整体内容概要",
    ),
    OutputField(
        key="dimensions",
        prompt_literal='{"维度名": "该维度下的判断"}',
        example={"镜头语言": "手持跟拍"},
    ),
    OutputField(
        key="timeline",
        prompt_literal='[{"t": 秒数, "event": "这一时刻发生了什么"}]',
        example=[{"t": 0, "event": "开场画面"}],
    ),
)

# 类型表：给外部执行方读，不是运行时校验（校验见 ``normalize_result``）。
FIELD_TYPES: dict[str, str] = {
    "summary": "string",
    "dimensions": "object<string, string>",
    "timeline": "array<object> 每项为 t / event",
}


@dataclass(frozen=True)
class HardRule:
    id: str
    text: str


HARD_RULES: tuple[HardRule, ...] = (
    HardRule(
        id="R1",
        text="只描述你**真的看到/听到**的内容，禁止编造画面里没有的细节；看不到就留空。",
    ),
    HardRule(
        id="R2",
        text="timeline 的 t 是从本段起点的相对秒数，由系统加回原片偏移，不要自己换算。",
    ),
    HardRule(id="R3", text="只输出 JSON，不要解释、不要 Markdown 代码块。"),
)

PROMPT_PREAMBLE = (
    "你是短视频画面分析助手。根据给定的视频内容与转录，产出结构化的画面理解结果。"
)


def output_field_keys() -> tuple[str, ...]:
    return tuple(f.key for f in OUTPUT_FIELDS)


def build_system_prompt() -> str:
    """内部 system 提示词：类型专属的 Focus/维度由 ``_select_prompt`` 追加在后面。

    这里只给**通用**部分：角色、硬性要求、输出结构。类型专属部分不能写死在这里，
    否则「跳舞视频」和「带货口播」会拿到同一套判据。
    """
    rules = "".join(f"{i}. {r.text}\n" for i, r in enumerate(HARD_RULES, start=1))
    lines = [f'  "{f.key}": {f.prompt_literal}' for f in OUTPUT_FIELDS]
    schema = "{\n" + ",\n".join(lines) + "\n}"
    return PROMPT_PREAMBLE + "\n硬性要求：\n" + rules + "输出 JSON 结构：\n" + schema


def render_agent_schema() -> str:
    """对外执行方用的结构说明（MCP resource / 文档 / 料包）。"""
    field_lines = "\n".join(f"- {key}: {FIELD_TYPES.get(key, 'any')}" for key in output_field_keys())
    example = json.dumps(
        {f.key: f.example for f in OUTPUT_FIELDS}, ensure_ascii=False, indent=1
    )
    rules = "\n".join(f"- {r.id}: {r.text}" for r in HARD_RULES)
    return (
        f"# 视频理解结果结构（{UNDERSTAND_CONTRACT_VERSION}）\n\n"
        f"顶层字段：\n{field_lines}\n\n"
        f"硬性要求：\n{rules}\n\n"
        f"样例（材料里没有的信息留空，不要编造）：\n{example}\n"
    )


def build_external_prompt(
    *,
    category: str,
    label: str,
    focus: str,
    dimensions: list[dict],
    available_categories: list[dict],
    transcript: str,
    evidence_class: str = "words",
    note: str = "",
) -> str:
    """外部执行方用的完整提示词（料包 ``prompt`` 字段）。

    为什么不直接复用 ``understand_service.build_prompt``：那个函数输出的是内部格式
    ——``{"type": ..., "confidence": 0.0}``，而外部的类型由它自己修正后**单独回传**
    （``reported_category``），confidence 平台不采信。把内部格式原样发出去，外部会
    照抄，于是两条路径写进库的字段就永远差一层转换，早晚对不上。

    这里输出的是**契约里的三个字段**，不多不少。两者的共同点（硬性要求、字段表、
    截断文案）都来自本模块，差异只有「谁负责修改类型」这一件事。
    """
    # 类型校验是外部的强项：它有完整视频，而平台的判类只看标题/作者/时长/转录。
    # 所以允许它改判，但必须回传，平台据此修正 auto_category。
    cat_lines = "、".join(f"{c.get('key')}（{c.get('label')}）" for c in available_categories)
    dim_lines = "\n".join(
        f"- {d.get('key')}（{d.get('name')}）：{d.get('ask')}"
        + ("　※通用维度，若不适用于该类视频可省略" if d.get("generic") else "")
        for d in dimensions
        if isinstance(d, dict) and d.get("key")
    )
    rules = "".join(f"{i}. {r.text}\n" for i, r in enumerate(HARD_RULES, start=1))
    field_lines = "\n".join(f'  "{f.key}": {f.prompt_literal}' for f in OUTPUT_FIELDS)
    body = (
        f"{PROMPT_PREAMBLE}\n"
        f"【本类型】{label}（{category}）\n"
        f"【本类型关注点】{focus}\n"
        f"【维度定义】逐条判断；不适用的可省略，但不要编造：\n{dim_lines}\n"
        f"【可改判】平台的初判只看了标题与转录。若你观看视频后认为类型不对，"
        f"请把结论写进你的回答，并在回传时报出正确类型（可选：{cat_lines}）。\n"
        f"【输出 JSON 结构】\n{{\n{field_lines}\n}}\n"
        f"硬性要求：\n{rules}"
    )
    if evidence_class:
        # 与内部同源：缺了这段，模型会在「没有台词」的舞蹈视频上把结构填成空。
        from app.core.evidence_class import evidence_guidance

        body += "\n【证据优先级】" + evidence_guidance(evidence_class) + "\n"
    if note:
        body += "\n【补充说明】" + note + "\n"
    text = (transcript or "").strip()
    if text:
        body += f"\n【参考转录】\n{text}"
    else:
        # 与内部提示词同源：无人声/无字幕视频没有转录是内容事实，不是可留空的理由。
        from app.core.evidence_class import NO_TRANSCRIPT_GUIDANCE

        body += "\n【无转录说明】" + NO_TRANSCRIPT_GUIDANCE
    return body


def schema_description() -> dict:
    """结构化版本的输出契约（料包 ``rules.output_schema`` 用）。"""
    return {
        "contract_version": UNDERSTAND_CONTRACT_VERSION,
        "fields": [{"key": key, "type": FIELD_TYPES.get(key, "any")} for key in output_field_keys()],
        "example": {f.key: f.example for f in OUTPUT_FIELDS},
        "notes": [
            f"timeline 最多保留 {MAX_TIMELINE_ITEMS} 条。",
            "材料里没有的信息留空或 null，不要编造。",
        ],
    }


def hard_rule_descriptions() -> list[dict]:
    return [{"id": rule.id, "text": rule.text} for rule in HARD_RULES]


# ============================================================
# 输入截断：内部与外部必须看到同一份转录
# ============================================================


def truncate_transcript(text: object, limit: int) -> tuple[str, dict]:
    """截断转录并返回 ``(文本, 元信息)``。

    与 ``breakdown_contract.truncate_transcript`` 的差别只在**提示语文案**：理解这边
    还要说明「timeline 的秒数基于本段」。不复用拆解那个，是因为那会逼着两个契约模块
    互相 import——它们的共同点是「按字符截断」，只有十几行，各自写清比耦合更划算。
    """
    raw = text.strip() if isinstance(text, str) else ""
    if limit is None or limit <= 0:
        return raw, {"truncated": False, "original_chars": len(raw), "provided_chars": len(raw)}
    provided = raw[:limit]
    truncated = len(raw) > limit
    out = provided
    if truncated:
        out += (
            f"\n\n（转录在此处被截断：原文 {len(raw)} 字符，仅提供前 {limit} 字符）"
        )
    return out, {
        "truncated": truncated,
        "original_chars": len(raw),
        "provided_chars": len(provided),
    }


# ============================================================
# 结果归一化：内部链路与外部回传走同一套校验
# ============================================================


def normalize_timeline(raw: object, *, rejected: list[str] | None = None) -> list[dict]:
    """规整时间轴：每项必须有可读的 ``event`` 与有限的 ``t``。

    只有 ``t`` 没有 ``event`` 的条目是噪声（「某个时刻发生了某件事」），不写进结果。
    ``t`` 为负或非有限值时丢弃该项而不是改成 0：改成 0 会把一句无关的话钉在开场，
    比丢掉更误导。
    """
    import math

    if not isinstance(raw, list):
        if raw is not None and rejected is not None:
            rejected.append("timeline: 不是数组")
        return []
    out: list[dict] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            if rejected is not None:
                rejected.append(f"timeline[{index}]: 不是对象")
            continue
        event = item.get("event")
        if not isinstance(event, str) or not event.strip():
            if rejected is not None:
                rejected.append(f"timeline[{index}]: 缺少 event")
            continue
        try:
            t = float(item.get("t"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            if rejected is not None:
                rejected.append(f"timeline[{index}]: t 不是数字")
            continue
        if not math.isfinite(t) or t < 0:
            if rejected is not None:
                rejected.append(f"timeline[{index}]: t 非法（{item.get('t')!r}）")
            continue
        out.append({"t": round(t, 3), "event": event.strip()[:300]})
        if len(out) >= MAX_TIMELINE_ITEMS:
            break
    return out


def normalize_dimensions(raw: object, *, rejected: list[str] | None = None) -> dict:
    """维度字典：只保留「键是非空字符串、值可转成字符串」的项。

    值是数组/对象的项直接丢弃而不是 ``str()`` 强转：强转会写出
    ``"{'a': 1}"`` 这种 Python repr，前端只能原样显示，用户看到的是一段乱码。
    """
    if not isinstance(raw, dict):
        if raw is not None and rejected is not None:
            rejected.append("dimensions: 不是对象")
        return {}
    out: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            if rejected is not None:
                rejected.append(f"dimensions: 键非法（{key!r}）")
            continue
        if isinstance(value, str):
            text = value.strip()
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            text = str(value)
        else:
            if rejected is not None:
                rejected.append(f"dimensions['{key}']: 值不是字符串")
            continue
        if text:
            out[key.strip()[:64]] = text[:1000]
    return out


def normalize_result(parsed: object, *, rejected: list[str] | None = None) -> dict:
    """把模型/外部给出的原始对象归一化成可落库的字段。

    返回 ``{"summary", "dimensions", "timeline"}``。

    Raises:
        ValueError: 输入不是 JSON 对象（这是格式问题，调用方据此返回 422 或落 error）。
    """
    if not isinstance(parsed, dict):
        raise ValueError("视频理解结果不是 JSON 对象")
    summary = parsed.get("summary")
    return {
        "summary": summary.strip()[:4000] if isinstance(summary, str) else "",
        "dimensions": normalize_dimensions(parsed.get("dimensions"), rejected=rejected),
        "timeline": normalize_timeline(parsed.get("timeline"), rejected=rejected),
    }

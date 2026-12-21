"""两轨共用的方法论章节校验原语（纯函数，无 DB/IO）。

视频轨与文章轨的「单作品卡片」结构不同，但汇总后的方法论（playbook）章节形状是
同一套：

- 每个章节 ``section = {summary, items[], evidence[], insufficient_evidence}``；
- 每个条目 ``item = {title, detail, when_to_use, stat_refs[], evidence[],
  insufficient_evidence}``；
- 证据必须能过对应轨道的证据校验器；
- ``stat_refs`` 只能引用后端算好的统计 id；
- 关键章节（critical=True）没有任何有效证据时必须显式标
  ``insufficient_evidence: true``，否则记 hard 问题（交给修复或失败）。

这样报告渲染、校验、修复提示词只需针对同一形状写一次，轨道差异只体现在
「证据怎么验」这一个回调上。
"""

from __future__ import annotations

import json
from typing import Any, Callable

from app.core.evidence import (
    as_bool,
    as_dict,
    as_int,
    as_list,
    as_str,
    hard,
    normalize_enum,
    soft,
)

#: 校验回调签名：``(raw_evidence_list, issues, field) -> list[normalized_evidence]``
EvidenceValidator = Callable[[Any, list[dict], str], list[dict]]

MAX_SECTION_ITEMS = 40
MAX_EVIDENCE_INDEX = 80


def render_stats_block(stats: list[dict]) -> str:
    """把 ``stats[]`` 渲染成提示词里的数字清单（模型只能引用这些 id）。"""
    lines = ["【后端已算好的确定性统计（只能引用这些 id，禁止新造/重算数字）】"]
    for stat in stats or []:
        if not isinstance(stat, dict):
            continue
        val = stat.get("value")
        if val is None:
            val_txt = "不可用"
        elif isinstance(val, (dict, list)):
            val_txt = json.dumps(val, ensure_ascii=False)
        else:
            val_txt = str(val)
        unit = as_str(stat.get("unit"))
        note = as_str(stat.get("note"))
        suffix = f"{val_txt}{(' ' + unit) if unit else ''}"
        lines.append(
            f"- {as_str(stat.get('id'))}: {as_str(stat.get('label'))} = {suffix}"
            + (f"（{note}）" if note else "")
        )
    return "\n".join(lines)


def normalize_section(
    raw: Any,
    *,
    validate_evidence: EvidenceValidator,
    stat_ids: set[str],
    issues: list[dict],
    field: str,
    critical: bool = True,
) -> dict:
    """归一化一个方法论章节；结构/证据问题写入 ``issues``。"""
    if raw is None:
        issues.append(hard("missing_section", f"章节 {field} 缺失", field=field))
        return {"summary": "", "items": [], "evidence": [], "insufficient_evidence": False}
    if isinstance(raw, str):
        raw = {"summary": raw}
    if not isinstance(raw, dict):
        issues.append(hard("invalid_section", f"章节 {field} 不是对象", field=field))
        return {"summary": "", "items": [], "evidence": [], "insufficient_evidence": False}

    summary = as_str(raw.get("summary"), limit=2000)
    section_insufficient = as_bool(raw.get("insufficient_evidence"))
    section_evidence = validate_evidence(raw.get("evidence"), issues, field)

    items: list[dict] = []
    for item in as_list(raw.get("items")):
        if not isinstance(item, dict):
            issues.append(soft("invalid_item", f"{field} 的 item 不是对象，已丢弃", field=field))
            continue
        title = as_str(item.get("title"), limit=200)
        detail = as_str(item.get("detail"), limit=2000)
        if not title and not detail:
            issues.append(soft("empty_item", f"{field} 有空 item，已丢弃", field=field))
            continue
        stat_refs: list[str] = []
        for ref in as_list(item.get("stat_refs")):
            rid = as_str(ref)
            if not rid:
                continue
            if rid not in stat_ids:
                issues.append(
                    hard("unknown_stat_ref", f"{field} 引用了未知统计 id：{rid}", field=field)
                )
                continue
            if rid not in stat_refs:
                stat_refs.append(rid)
        item_evidence = validate_evidence(item.get("evidence"), issues, field)
        items.append(
            {
                "title": title,
                "detail": detail,
                "when_to_use": as_str(item.get("when_to_use"), limit=300),
                "stat_refs": stat_refs,
                "evidence": item_evidence,
                "insufficient_evidence": as_bool(item.get("insufficient_evidence")),
            }
        )
        if len(items) >= MAX_SECTION_ITEMS:
            break

    valid_evidence = len(section_evidence) + sum(len(i["evidence"]) for i in items)
    insufficient_any = section_insufficient or any(i["insufficient_evidence"] for i in items)

    if not summary and not items and not insufficient_any:
        issues.append(
            hard(
                "empty_section" if critical else "empty_section",
                f"章节 {field} 既无内容也未标 insufficient_evidence",
                field=field,
            )
        )
    if critical and not insufficient_any and valid_evidence == 0:
        issues.append(
            hard(
                "section_without_evidence",
                f"章节 {field} 没有任何有效证据且未标 insufficient_evidence",
                field=field,
            )
        )

    return {
        "summary": summary,
        "items": items,
        "evidence": section_evidence,
        "insufficient_evidence": section_insufficient,
    }


def normalize_lite_section(
    raw: Any,
    *,
    issues: list[dict],
    field: str,
    validate_evidence: EvidenceValidator,
    stat_ids: set[str],
) -> dict:
    """非关键章节（边界/反例/什么会推翻结论）：不强制证据，形状仍然统一。"""
    return normalize_section(
        raw,
        validate_evidence=validate_evidence,
        stat_ids=stat_ids,
        issues=issues,
        field=field,
        critical=False,
    )


def normalize_sections(
    raw: Any,
    spec: tuple[tuple[str, str, bool], ...],
    *,
    validate_evidence: EvidenceValidator,
    stat_ids: set[str],
    issues: list[dict],
    field_prefix: str = "",
) -> dict:
    """按 ``spec[(key, label, critical)]`` 逐个归一化章节，返回 key → section。"""
    data = raw if isinstance(raw, dict) else {}
    if not isinstance(raw, dict):
        issues.append(
            hard(
                "invalid_sections",
                f"{field_prefix or 'sections'} 不是对象",
                field=field_prefix or "sections",
            )
        )
    out: dict[str, dict] = {}
    for key, _label, critical in spec:
        field = f"{field_prefix}.{key}" if field_prefix else key
        out[key] = normalize_section(
            data.get(key),
            validate_evidence=validate_evidence,
            stat_ids=stat_ids,
            issues=issues,
            field=field,
            critical=critical,
        )
    return out


def normalize_overview(
    raw: Any,
    *,
    fields: tuple[str, ...],
    validate_evidence: EvidenceValidator,
    issues: list[dict],
    field: str = "overview",
) -> dict:
    """归一化 ``overview`` 对象：固定文本字段 + 证据 + insufficient_evidence。"""
    if not isinstance(raw, dict):
        issues.append(hard("invalid_overview", f"{field} 不是对象", field=field))
        return {
            **{name: "" for name in fields},
            "evidence": [],
            "insufficient_evidence": False,
        }
    out = {name: as_str(raw.get(name), limit=1500) for name in fields}
    evidence = validate_evidence(raw.get("evidence"), issues, field)
    insufficient = as_bool(raw.get("insufficient_evidence"))
    if not any(out.values()) and not insufficient:
        issues.append(hard("empty_overview", f"{field} 为空", field=field))
    if not evidence and not insufficient:
        issues.append(
            hard(
                "overview_without_evidence",
                f"{field} 没有任何有效证据且未标 insufficient_evidence",
                field=field,
            )
        )
    out["evidence"] = evidence
    out["insufficient_evidence"] = insufficient
    return out


def normalize_evidence_index(
    raw: Any,
    *,
    validate_evidence: EvidenceValidator,
    issues: list[dict],
    field: str = "evidence_index",
) -> list[dict]:
    items = validate_evidence(raw, issues, field)
    return items[:MAX_EVIDENCE_INDEX]


def normalize_confidence(raw: Any, issues: list[dict], field: str = "confidence") -> float | None:
    from app.core.evidence import clamp_float

    conf, out = clamp_float(raw, 0.0, 1.0)
    if conf is None:
        issues.append(soft("missing_confidence", "缺少 confidence，记为 null", field=field))
    elif out:
        issues.append(soft("confidence_clamped", "confidence 越界，已钳制到 [0,1]", field=field))
    return conf


def section_prompt_schema(keys: tuple[tuple[str, str, bool], ...]) -> str:
    """章节清单的提示词字面量（每个 key 一行说明）。"""
    lines = []
    for key, label, critical in keys:
        flag = "关键章节（必须有证据或标 insufficient_evidence）" if critical else "非关键章节"
        lines.append(f'  "{key}": {{"summary": "{label}概述", "items": [{{"title": "", "detail": "", "when_to_use": "", "stat_refs": [], "evidence": [], "insufficient_evidence": false}}], "evidence": [], "insufficient_evidence": false}}  // {flag}')
    return "{\n" + ",\n".join(lines) + "\n}"


def issues_for_prompt(issues: list[dict]) -> str:
    """问题清单的纯文本渲染（修复提示词用）。"""
    return "\n".join(
        f"- [{i.get('level')}] {i.get('code')}: {i.get('message')}" for i in issues
    ) or "（无）"


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=1, default=str)


def normalize_work_cluster(
    raw: Any,
    work_ids: list[int],
    *,
    perspectives: tuple[str, ...],
    default_perspective: str,
    issues: list[dict] | None = None,
) -> tuple[dict, list[dict]]:
    """归一化「栏目划分 + 多视角问题清单」输出（两轨共用同一形状）。

    - 未知 ``work_id`` 丢弃并记软问题；
    - 同一作品重复归属时保留首次归属；
    - 未归属作品兜底进第一个栏目（无栏目则回退为单一栏目）；
    - ``perspective`` 未知归一为 ``default_perspective``；
    - 栏目最多 10 个，问题最多 20 条。
    """
    out_issues = issues if issues is not None else []
    known = [int(w) for w in work_ids]
    known_set = set(known)
    normalized: dict[str, Any] = {"pillars": [], "questions": []}
    if not isinstance(raw, dict):
        out_issues.append(hard("invalid_output", "栏目划分输出不是 JSON 对象", field="cluster"))
        if known:
            normalized["pillars"] = [
                {
                    "id": "p1",
                    "name": "全部作品",
                    "work_ids": known,
                    "share_note": "",
                    "summary": "",
                }
            ]
        return normalized, out_issues

    assigned: set[int] = set()
    used_ids: set[str] = set()
    for idx, item in enumerate(as_list(raw.get("pillars"))):
        if not isinstance(item, dict):
            out_issues.append(soft("invalid_pillar", "pillars 元素不是对象，已丢弃", field="pillars"))
            continue
        pid = as_str(item.get("id"), limit=32) or f"p{idx + 1}"
        if pid in used_ids:
            pid = f"p{idx + 1}_{len(used_ids)}"
        used_ids.add(pid)
        wids: list[int] = []
        for raw_wid in as_list(item.get("work_ids")):
            wid = as_int(raw_wid)
            if wid is None or wid not in known_set:
                out_issues.append(
                    soft("unknown_work_id", f"栏目 {pid} 含未知 work_id：{raw_wid}", field="pillars")
                )
                continue
            if wid in assigned:
                out_issues.append(
                    soft("duplicate_work_id", f"work_id {wid} 重复归属，保留首次归属", field="pillars")
                )
                continue
            assigned.add(wid)
            wids.append(wid)
        normalized["pillars"].append(
            {
                "id": pid,
                "name": as_str(item.get("name"), limit=80) or f"栏目{idx + 1}",
                "work_ids": wids,
                "share_note": as_str(item.get("share_note"), limit=200),
                "summary": as_str(item.get("summary"), limit=400),
            }
        )
        if len(normalized["pillars"]) >= 10:
            break

    unassigned = [w for w in known if w not in assigned]
    if unassigned:
        if normalized["pillars"]:
            normalized["pillars"][0]["work_ids"].extend(unassigned)
            out_issues.append(
                soft(
                    "work_auto_assigned",
                    f"{len(unassigned)} 条未归属作品已兜底进第一个栏目",
                    field="pillars",
                )
            )
        else:
            normalized["pillars"].append(
                {
                    "id": "p1",
                    "name": "全部作品",
                    "work_ids": unassigned,
                    "share_note": "",
                    "summary": "",
                }
            )
            out_issues.append(
                soft("pillar_fallback", "模型未给出合法栏目，已回退为单一栏目", field="pillars")
            )
    normalized["pillars"] = [p for p in normalized["pillars"] if p["work_ids"]]

    for item in as_list(raw.get("questions")):
        if not isinstance(item, dict):
            continue
        question = as_str(item.get("question"), limit=300)
        if not question:
            continue
        perspective, changed = normalize_enum(
            item.get("perspective"), perspectives, default=default_perspective
        )
        if changed:
            out_issues.append(
                soft(
                    "enum_normalized",
                    f"question.perspective 未知，已归一为{default_perspective}",
                    field="questions",
                )
            )
        normalized["questions"].append({"perspective": perspective, "question": question})
        if len(normalized["questions"]) >= 20:
            break
    if not normalized["questions"]:
        out_issues.append(soft("missing_questions", "栏目划分未给出多视角问题清单", field="questions"))
    return normalized, out_issues

def pillar_has_content(pillar: Any) -> bool:
    """判断一个栏目（pillar）是否有实质内容（排除仅带占位标记的空壳）。"""
    if not isinstance(pillar, dict):
        return False
    if as_list(pillar.get("when_to_use")):
        return True
    for item in as_list(pillar.get("answers")):
        if isinstance(item, dict) and (as_str(item.get("question")) or as_str(item.get("answer"))):
            return True
    sections = pillar.get("sections")
    if isinstance(sections, dict):
        for section in sections.values():
            if not isinstance(section, dict):
                continue
            if (
                as_str(section.get("summary"))
                or as_list(section.get("items"))
                or as_list(section.get("evidence"))
            ):
                return True
    return False


def unresolved_pillar_hard_issues(synth: Any, repaired_pillars: Any) -> list[dict]:
    """找出修复阶段仍未解决的栏目阶段 hard 问题。

    ``synth["pillar_results"]`` 里每条记录保存栏目输出与问题；若该栏目曾有 hard
    问题（例如模型返回非法 JSON 后写入空占位），修复输出必须给出该栏目且具备实质
    内容，才能视为已修复。否则把原 hard 问题带回最终校验，避免空占位被归一化成
    soft 问题后整次 run 被标记 done。
    """
    if not isinstance(synth, dict):
        return []
    results = synth.get("pillar_results") or {}
    if not isinstance(results, dict):
        return []
    by_id: dict[str, dict] = {}
    for item in as_list(repaired_pillars):
        if isinstance(item, dict):
            pid = as_str(item.get("pillar_id")) or as_str(item.get("id"))
            if pid:
                by_id.setdefault(pid, item)
    cluster = synth.get("cluster") if isinstance(synth.get("cluster"), dict) else {}
    cluster_ids = [
        as_str(p.get("id"))
        for p in as_list(cluster.get("pillars"))
        if isinstance(p, dict) and as_str(p.get("id"))
    ]
    out: list[dict] = []
    for key, entry in results.items():
        if not isinstance(entry, dict):
            continue
        hard_issues = [
            i
            for i in as_list(entry.get("issues"))
            if isinstance(i, dict) and i.get("level") == "hard"
        ]
        if not hard_issues:
            continue
        pillar = entry.get("pillar") if isinstance(entry.get("pillar"), dict) else {}
        pid = as_str(pillar.get("pillar_id"))
        candidate = by_id.get(pid) if pid else None
        if candidate is None:
            try:
                idx = int(str(key))
            except (TypeError, ValueError):
                idx = -1
            if 0 <= idx < len(cluster_ids):
                candidate = by_id.get(cluster_ids[idx])
        if candidate is not None and pillar_has_content(candidate):
            continue
        out.extend(hard_issues)
    return out


"""视频工艺拆解契约：九层镜头/剪辑/声音拆解的字段表、硬规则、提示词与校验。

这份契约只描述「单条视频的工艺拆解」（``VideoCraftAnalysis.craft``）的输入输出形状。
它不依赖任何业务模块（无 DB/IO），提示词、修复 schema、校验共用同一份字段定义，
避免「提示词里要了、校验里没查」的漂移。

红线（与设计文档一致）：
- 模型只写看见/听见的；看不到/听不到必须显式进 ``uncertainties``；
- 数字（时长、镜头数、响度峰值、节拍）由后端确定性测量提供，模型只引用不重算；
- ``shots[]`` 必须逐一覆盖测量表里的 ``shot_id``（不多不少、顺序一致）；
- 时间都在 ``[0, duration]``，``highlights[].quote`` 必须是转录的逐字子串；
- 不确定的枚举用「其他」，只输出 JSON。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.core.breakdown_contract import HardRule, OutputField, truncate_transcript
from app.core.evidence import (
    as_bool,
    as_dict,
    as_float,
    as_list,
    as_str,
    as_str_list,
    clamp_float,
    find_quote_span,
    hard,
    normalize_enum,
    soft,
)

_WS_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")


def _one_line(value: Any, *, limit: int = 120) -> str:
    """把容器元数据等自由文本压成单行并截断，防止换行/控制字符混进提示词行结构。"""
    text = _WS_CTRL_RE.sub(" ", str(value if value is not None else ""))
    return " ".join(text.split())[:limit]

# craft-v2：测量块加入确定性镜头取证（逐镜制作方式/运动分级/入镜转场、制作方式占比、
# 转场分布、容器线索、包装层可用性），渲染格式随之变化，缓存按版本号失效重算。
VIDEO_CRAFT_CONTRACT_VERSION = "craft-v2"

SHOT_SIZE_VALUES = ("特写", "近景", "中景", "全景", "远景", "其他")
CAMERA_ANGLE_VALUES = ("平视", "仰拍", "俯拍", "航拍", "第一人称", "其他")
CAMERA_MOVE_VALUES = ("固定", "推", "拉", "摇", "移", "跟", "手持", "环绕", "其他")
TRANSITION_TYPE_VALUES = (
    "硬切",
    "叠化",
    "淡入淡出",
    "闪白",
    "闪黑",
    "遮挡",
    "推拉",
    "匹配剪辑",
    "声音先入",
    "其他",
)
EDITING_TECHNIQUE_VALUES = (
    "跳切",
    "匹配剪辑",
    "J-cut",
    "L-cut",
    "交叉剪辑",
    "蒙太奇",
    "变速",
    "定格",
    "推镜变焦",
    "分屏",
    "画中画",
    "卡点",
    "其他",
)
SFX_TYPE_VALUES = ("whoosh", "ding", "riser", "impact", "掌声", "笑声", "转场音", "其他")
HIGHLIGHT_ROLE_VALUES = ("钩子", "冲突", "反转", "高潮", "金句", "payoff", "其他")
SUBTITLE_POSITION_VALUES = ("底部", "顶部", "居中", "其他")

#: 单次送入模型的最大转录字符数（超长显式截断提示）。
CRAFT_TRANSCRIPT_LIMIT = 24000
#: 单条视频最多保留的高光条数。
MAX_HIGHLIGHTS = 12
#: 单条视频最多保留的剪辑技法/音效条数。
MAX_TECHNIQUES = 30
MAX_SFX = 30


OUTPUT_FIELDS: tuple[OutputField, ...] = (
    OutputField(
        key="shots",
        prompt_literal=(
            '[{"shot_id": "s1（必须与测量块镜头表一致）", '
            '"shot_size": "特写/近景/中景/全景/远景/其他", '
            '"camera_angle": "平视/仰拍/俯拍/航拍/第一人称/其他", '
            '"camera_move": "固定/推/拉/摇/移/跟/手持/环绕/其他", '
            '"subject": "画面主体与动作", "scene": "场景", "composition": "构图", '
            '"lighting": "光线", "on_screen_text": "画面文字（没有写空串）", '
            '"is_talking_head": false, "notes": "补充说明"}]'
        ),
        example=[
            {
                "shot_id": "s1",
                "shot_size": "近景",
                "camera_angle": "平视",
                "camera_move": "固定",
                "subject": "人物面对镜头开口",
                "scene": "室内",
                "composition": "居中",
                "lighting": "正面柔光",
                "on_screen_text": "",
                "is_talking_head": True,
                "notes": "",
            }
        ],
    ),
    OutputField(
        key="transitions",
        prompt_literal=(
            '[{"from_shot_id": "s1", "to_shot_id": "s2（必须相邻）", "time": 2.3, '
            '"type": "硬切/叠化/淡入淡出/闪白/闪黑/遮挡/推拉/匹配剪辑/声音先入/其他", '
            '"note": "转场手法说明"}]'
        ),
        example=[
            {
                "from_shot_id": "s1",
                "to_shot_id": "s2",
                "time": 2.3,
                "type": "硬切",
                "note": "",
            }
        ],
    ),
    OutputField(
        key="editing",
        prompt_literal=(
            '{"techniques": [{"type": "跳切/匹配剪辑/J-cut/L-cut/交叉剪辑/蒙太奇/变速/定格/'
            '推镜变焦/分屏/画中画/卡点/其他", "shot_ids": ["s1"], "time": 0, '
            '"evidence": "画面依据"}], "notes": "整体剪辑节奏说明"}'
        ),
        example={
            "techniques": [
                {"type": "卡点", "shot_ids": ["s1", "s2"], "time": 2.3, "evidence": "切点落鼓点"}
            ],
            "notes": "",
        },
    ),
    OutputField(
        key="sound",
        prompt_literal=(
            '{"model_hears_audio": true, "music": {"present": true, "mood": "轻快", '
            '"start": 0, "end": 30, "ducking": true, "evidence": "依据"}, '
            '"sfx": [{"type": "whoosh/ding/riser/impact/掌声/笑声/转场音/其他", '
            '"time": 2.3, "role": "作用"}], '
            '"voice": {"present": true, "tone": "语气", "pauses": "停顿习惯", "emphasis": "重音"}, '
            '"notes": "听不到就写空并说明"}'
        ),
        example={
            "model_hears_audio": True,
            "music": {
                "present": True,
                "mood": "轻快",
                "start": 0.0,
                "end": 30.0,
                "ducking": True,
                "evidence": "",
            },
            "sfx": [{"type": "whoosh", "time": 2.3, "role": "转场强调"}],
            "voice": {"present": True, "tone": "口语", "pauses": "", "emphasis": ""},
            "notes": "",
        },
    ),
    OutputField(
        key="subtitles",
        prompt_literal=(
            '{"present": true, "style": "字体/描边/底色", "position": "底部/顶部/居中/其他", '
            '"keyword_highlight": false, "word_by_word": false, "notes": "字号/关键词变色等"}'
        ),
        example={
            "present": True,
            "style": "粗体白字黑边",
            "position": "底部",
            "keyword_highlight": False,
            "word_by_word": False,
            "notes": "",
        },
    ),
    OutputField(
        key="packaging",
        prompt_literal=(
            '{"title_card": "片头标题卡", "cover_text": "封面大字", "stickers": "贴纸/花字", '
            '"effects": "特效", "intro_outro": "片头片尾", "watermark": "水印", '
            '"aspect_ratio": "画幅", "filter": "滤镜调色", "notes": "其他包装"}'
        ),
        example={
            "title_card": "",
            "cover_text": "",
            "stickers": "",
            "effects": "",
            "intro_outro": "",
            "watermark": "",
            "aspect_ratio": "9:16",
            "filter": "",
            "notes": "",
        },
    ),
    OutputField(
        key="highlights",
        prompt_literal=(
            '[{"role": "钩子/冲突/反转/高潮/金句/payoff/其他", "start": 0, "end": 3, '
            '"quote": "转录逐字引语（必须能在转录里原样找到）", "why": "为什么是亮点"}]'
        ),
        example=[
            {
                "role": "钩子",
                "start": 0.0,
                "end": 3.0,
                "quote": "先别划走",
                "why": "开场制造好奇",
            }
        ],
    ),
    OutputField(key="confidence", prompt_literal="0-1 小数（对本次拆解整体的置信度）", example=0.8),
    OutputField(key="uncertainties", prompt_literal='["看不清/听不到/拿不准的点"]', example=["音频细节无法确认"]),
)

HARD_RULES: tuple[HardRule, ...] = (
    HardRule(
        id="R1",
        text="只写你在视频/音频/转录里实际看到、听到的内容；看不到或听不到就留空并写进 uncertainties，禁止编造。",
    ),
    HardRule(
        id="R2",
        text=(
            "时长、镜头数、镜头起止、响度、节拍等数字，以及镜头取证给出的制作方式初判、"
            "运动分级、入镜转场与占比/分布已由后端测量块给出，只引用不重算，禁止新造统计数字；"
            "标注「不确定」的镜头不要当已确认事实。"
        ),
    ),
    HardRule(
        id="R3",
        text="shots[] 必须逐一覆盖测量块里本段的每个 shot_id（不多不少、顺序一致）；transitions[] 只能连接相邻的 from_shot_id → to_shot_id。",
    ),
    HardRule(
        id="R4",
        text="所有时间必须在 [0, duration] 内；highlights[].quote 必须是转录全文的逐字子串，不得改写。",
    ),
    HardRule(id="R5", text="拿不准的枚举一律填「其他」，拿不准的文字留空串，不要猜。"),
    HardRule(id="R6", text="只输出 JSON 对象，不要解释、不要 Markdown 代码块。"),
)

PROMPT_PREAMBLE = (
    "你是短视频视听语言拆解师。你会拿到一条视频（或长视频的一段）、后端确定性测量块"
    "（镜头表/响度/运动/节拍）与转录文本。请逐镜头拆解景别、机位、运镜、转场、剪辑技法、"
    "声音音乐音效、字幕与包装，产出严格符合给定 JSON 结构的工艺拆解。"
)


def render_prompt_schema() -> str:
    lines = [f'  "{f.key}": {f.prompt_literal}' for f in OUTPUT_FIELDS]
    return "{\n" + ",\n".join(lines) + "\n}"


def render_repair_schema() -> str:
    import json

    return json.dumps({f.key: f.example for f in OUTPUT_FIELDS}, ensure_ascii=False, indent=1)


def render_agent_schema() -> str:
    lines = "\n".join(f"- {f.key}" for f in OUTPUT_FIELDS)
    return (
        f"# 视频工艺拆解结构（{VIDEO_CRAFT_CONTRACT_VERSION}）\n\n"
        f"顶层字段：\n{lines}\n\n示例：\n{render_repair_schema()}\n"
    )


def render_hard_rules() -> str:
    return "".join(f"{i}. {r.text}\n" for i, r in enumerate(HARD_RULES, start=1))


def build_system_prompt() -> str:
    return (
        PROMPT_PREAMBLE
        + "\n硬性要求：\n"
        + render_hard_rules()
        + "输出 JSON 结构：\n"
        + render_prompt_schema()
    )


# ============================================================
# 测量块渲染
# ============================================================

_SHOT_MID = lambda shot: (float(shot.get("start", 0.0)) + float(shot.get("end", 0.0))) / 2.0  # noqa: E731


def summarize_shot_forensics(shots: list[dict]) -> dict:
    """从镜头表统计制作方式占比 / 入镜转场分布 / 运动分级（纯函数）。

    只读镜头上的取证字段（``production`` / ``production_group`` / ``transition_in`` /
    ``motion_level`` / ``motion_score``）；缺少字段的镜头跳过，不伪造 0。
    切片后由 ``slice_measurements`` 重算，保证本段统计与镜头表一致。
    """
    production: dict[str, dict] = {}
    dur_by_prod: dict[str, float] = {}
    transitions: dict[str, int] = {}
    motion_levels = {"低": 0, "中": 0, "高": 0}
    motion_values: list[float] = []
    total_dur = 0.0
    for shot in as_list(shots):
        if not isinstance(shot, dict):
            continue
        try:
            start = float(shot.get("start", 0.0))
            end = float(shot.get("end", start))
        except (TypeError, ValueError):
            continue
        dur = max(0.0, end - start)
        total_dur += dur
        prod = as_str(shot.get("production"))
        if prod:
            entry = production.setdefault(prod, {"shot_count": 0})
            entry["shot_count"] += 1
            dur_by_prod[prod] = dur_by_prod.get(prod, 0.0) + dur
        tr = shot.get("transition_in")
        # 只统计真实转场（首镜无入镜转场、匹配不到的「未知」不计入分布）
        if isinstance(tr, str) and tr in ("硬切", "跳切", "淡入淡出"):
            transitions[tr] = transitions.get(tr, 0) + 1
        level = shot.get("motion_level")
        if isinstance(level, str) and level in motion_levels:
            motion_levels[level] += 1
        mv = as_float(shot.get("motion_score"))
        if mv is not None:
            motion_values.append(mv)
    prod_count = sum(entry["shot_count"] for entry in production.values())
    if prod_count:
        for prod, entry in production.items():
            entry["ratio"] = round(entry["shot_count"] / prod_count, 3)
            entry["duration_share"] = (
                round(dur_by_prod.get(prod, 0.0) / total_dur, 3) if total_dur > 0 else None
            )
    ordered_prod = dict(sorted(production.items(), key=lambda kv: (-kv[1]["shot_count"], kv[0])))
    ordered_trans = dict(sorted(transitions.items(), key=lambda kv: (-kv[1], kv[0])))
    return {
        "production_share": ordered_prod,
        "transition_distribution": ordered_trans,
        "jump_cut_count": transitions.get("跳切", 0),
        "motion_grade": {
            "低": motion_levels["低"],
            "中": motion_levels["中"],
            "高": motion_levels["高"],
            "avg_motion": round(sum(motion_values) / len(motion_values), 3) if motion_values else None,
        },
    }


def slice_measurements(
    measurements: dict, *, chunk_start: float | None = None, chunk_end: float | None = None
) -> dict:
    """按块裁剪镜头表（按镜头中点归属），其余测量字段原样保留。

    附带镜头取证时，制作方式占比/转场分布/运动分级按**本段镜头**重算——不重算的话
    模型看到的是全片分布，却只输出本段 shots，统计和镜头表对不上。
    """
    view = dict(measurements or {})
    shots = [s for s in as_list(view.get("shots")) if isinstance(s, dict)]
    if chunk_start is not None or chunk_end is not None:
        lo = float(chunk_start) if chunk_start is not None else float("-inf")
        hi = float(chunk_end) if chunk_end is not None else float("inf")
        shots = [s for s in shots if lo <= _SHOT_MID(s) < hi]
    view["shots"] = shots
    if isinstance(view.get("forensics"), dict):
        updated = dict(view["forensics"])
        updated.update(summarize_shot_forensics(shots))
        view["forensics"] = updated
    return view


def _fmt_range(pair: Any) -> str:
    if isinstance(pair, dict):
        start, end = pair.get("start"), pair.get("end")
    elif isinstance(pair, (list, tuple)) and len(pair) >= 2:
        start, end = pair[0], pair[1]
    else:
        return as_str(pair, limit=40)
    try:
        return f"{float(start):.2f}-{float(end):.2f}s"
    except (TypeError, ValueError):
        return ""


def measurements_prompt_block(
    measurements: dict,
    *,
    chunk_start: float | None = None,
    chunk_end: float | None = None,
) -> str:
    m = as_dict(measurements)
    view = slice_measurements(m, chunk_start=chunk_start, chunk_end=chunk_end)
    shots = [s for s in as_list(view.get("shots")) if isinstance(s, dict)]
    duration = as_float(view.get("duration_sec")) or 0.0
    lines = ["【确定性测量（后端计算，禁止改写数字）】"]
    lines.append(
        f"- 时长：{duration:.2f}s；分辨率：{view.get('width') or '?'}x{view.get('height') or '?'}；"
        f"fps：{view.get('fps') or '?'}；有音轨：{'是' if view.get('has_audio') else '否'}"
    )
    lines.append(
        f"- 镜头来源：{as_str(view.get('shot_source')) or '未知'}；全片镜头数："
        f"{len(as_list(m.get('shots')))}；本段镜头数：{len(shots)}"
    )
    lines.append("- 镜头表（shot_id | 起-止 | 时长 | 制作方式初判 | 运动 | 入镜转场）：")
    for shot in shots:
        try:
            start = float(shot.get("start", 0.0))
            end = float(shot.get("end", 0.0))
        except (TypeError, ValueError):
            continue
        prod = as_str(shot.get("production")) or "未知"
        conf = as_float(shot.get("production_confidence"))
        if prod != "未知" and prod != "不确定" and conf is not None:
            prod_text = f"{prod}({conf:.2f})"
        else:
            prod_text = prod
        motion_level = as_str(shot.get("motion_level")) or "?"
        transition = as_str(shot.get("transition_in")) or "未知"
        lines.append(
            f"  {as_str(shot.get('shot_id'))} | {start:.2f}-{end:.2f} | {max(0.0, end - start):.2f}s"
            f" | {prod_text} | 运动{motion_level} | 入镜{transition}"
        )
    if not shots and (chunk_start is not None or chunk_end is not None):
        # 超长镜头横跨整段时，按中点归属本段可能一个镜头都没有（P2.1 实测 671s 视频
        # 第 3 块）。此时必须明确禁止模型编造 shot_id，否则触发 unknown_shot_id 硬错误。
        lines.append(
            "- 本段镜头表为空（该时间段没有中点落在本段的镜头）：shots 必须输出空数组 []，"
            "transitions 也必须输出空数组 []，不要编造 shot_id；"
            "仍请根据本段画面/音频填写 sound、subtitles、packaging、highlights（时间为全局时间）。"
        )
    loud = as_dict(view.get("loudness"))
    peaks = [_fmt_range(p) for p in as_list(loud.get("loud_peaks"))]
    peaks = [p for p in peaks if p]
    lines.append(f"- 响度峰值段：{', '.join(peaks[:8]) or '无'}")
    silent = [_fmt_range(p) for p in as_list(loud.get("silent_ranges"))]
    silent = [p for p in silent if p]
    lines.append(f"- 静音段：{', '.join(silent[:8]) or '无'}")
    motion = as_dict(view.get("motion"))
    mpeaks = [_fmt_range(p) for p in as_list(motion.get("motion_peaks"))]
    mpeaks = [p for p in mpeaks if p]
    lines.append(f"- 运动峰值段：{', '.join(mpeaks[:8]) or '无'}")
    beat = as_dict(view.get("beat"))
    if beat.get("available"):
        ratio = beat.get("cut_on_beat_ratio")
        if isinstance(ratio, (int, float)):
            lines.append(f"- 节拍：BPM {beat.get('bpm') or 0}；切点落拍比例 {ratio:.2f}")
        elif beat.get("rhythm_detected") is False:
            # 没有稳定节拍：bpm 只是 tempo 估计值，不能当实测 BPM 引用
            why = _one_line(as_str(beat.get("reason")), limit=120) or "未检测到稳定节拍"
            lines.append(f"- 节拍：{why}；不要引用 BPM 或落拍比例")
        else:
            why = _one_line(as_str(beat.get("reason")), limit=120)
            bpm = beat.get("bpm")
            bpm_part = f"BPM {bpm}；" if isinstance(bpm, (int, float)) else ""
            lines.append(
                f"- 节拍：{bpm_part}切点落拍比例 不可用"
                f"{f'（{why}）' if why else ''}"
            )
    else:
        lines.append(
            f"- 节拍：不可用（{_one_line(as_str(beat.get('reason')), limit=120) or '未计算'}）"
        )
    forensic = as_dict(view.get("forensics"))
    if forensic:
        if forensic.get("available") is False:
            lines.append(f"- 镜头取证：不可用（{as_str(forensic.get('reason')) or '未计算'}）")
        else:
            prov = as_dict(forensic.get("provenance"))
            clues: list[str] = []
            for key, label in (
                ("generator", "生成器"),
                ("editor", "剪辑软件"),
                ("camera", "拍摄设备"),
            ):
                values = as_str_list(prov.get(key), limit=4)
                if values:
                    clues.append(f"{label} {'/'.join(values)}")
            encoder = _one_line(as_str(prov.get("encoder")), limit=120)
            if encoder:
                clues.append(f"编码器 {encoder}")
            aigc = _one_line(as_str(prov.get("aigc_label")), limit=120)
            if aigc:
                clues.append(f"容器 AIGC 标识 {aigc}")
            if clues:
                lines.append(f"- 容器线索：{'；'.join(clues)}")
            share = as_dict(forensic.get("production_share"))
            if share:
                parts = []
                for label, info in share.items():
                    info = as_dict(info)
                    ratio = as_float(info.get("ratio"))
                    count = info.get("shot_count")
                    if ratio is not None and isinstance(count, (int, float)):
                        parts.append(f"{label} {ratio:.0%}（{int(count)} 镜）")
                if parts:
                    lines.append(f"- 制作方式分布（本段）：{'、'.join(parts)}")
            tdist = as_dict(forensic.get("transition_distribution"))
            if tdist:
                tparts = [f"{label} {int(count)} 次" for label, count in tdist.items()]
                lines.append(
                    f"- 入镜转场分布（本段）：{'、'.join(tparts)}；"
                    f"跳切 {int(forensic.get('jump_cut_count') or 0)} 次"
                )
            mg = as_dict(forensic.get("motion_grade"))
            if mg:
                avg = as_float(mg.get("avg_motion"))
                lines.append(
                    f"- 运动分级（本段）：低 {int(mg.get('低') or 0)} 镜 / "
                    f"中 {int(mg.get('中') or 0)} 镜 / 高 {int(mg.get('高') or 0)} 镜；"
                    f"平均运动量 {f'{avg:.2f}' if avg is not None else '未知'}"
                )
            pkg = as_dict(forensic.get("packaging"))
            if pkg and pkg.get("available") is False:
                lines.append(f"- 包装层测量：不可用（{as_str(pkg.get('reason')) or '未接入'}）")
            rhythm = as_dict(forensic.get("rhythm"))
            if rhythm:
                density = as_float(rhythm.get("cut_density"))
                avg_shot = as_float(rhythm.get("avg_shot_s"))
                rparts = []
                if density is not None:
                    rparts.append(f"切点密度 {density:.2f} 次/秒")
                if avg_shot is not None:
                    rparts.append(f"平均镜长 {avg_shot:.2f}s")
                if rhythm.get("bpm") is not None:
                    rparts.append(f"BPM {rhythm.get('bpm')}")
                if rparts:
                    lines.append(f"- 镜头节奏（全片）：{'；'.join(rparts)}")
    errs = as_str_list(view.get("errors"), limit=5)
    if errs:
        lines.append(f"- 采集异常：{'；'.join(errs)}")
    return "\n".join(lines)


def build_craft_prompt(
    measurements: dict,
    *,
    transcript_text: str = "",
    understanding_summary: str = "",
    chunk_note: str = "",
    chunk_start: float | None = None,
    chunk_end: float | None = None,
) -> str:
    """拼出送给视频模型的完整提示词（单条消息）。"""
    parts = [build_system_prompt()]
    if chunk_note:
        parts.append(f"【分段说明】{chunk_note}")
    parts.append(measurements_prompt_block(measurements, chunk_start=chunk_start, chunk_end=chunk_end))
    summary = as_str(understanding_summary, limit=2000)
    if summary:
        parts.append(f"【已有的视频理解摘要（参考，不作为证据来源）】\n{summary}")
    transcript, meta = truncate_transcript(transcript_text, CRAFT_TRANSCRIPT_LIMIT)
    parts.append(f"【转录文本（可能含时间戳）】\n{transcript or '（无转录文本）'}")
    if meta.get("truncated"):
        parts.append("（注意：转录已被截断，只能引用上面提供的部分）")
    parts.append(
        "请只输出一个 JSON 对象；shots 必须逐个覆盖上面镜头表里的 shot_id（顺序一致）。"
    )
    return "\n\n".join(parts)


def build_craft_repair_prompt(
    raw_text: str,
    issues: list[dict],
    measurements: dict,
    *,
    transcript_text: str = "",
    chunk_start: float | None = None,
    chunk_end: float | None = None,
) -> str:
    issue_lines = "\n".join(
        f"- [{i.get('level')}] {i.get('code')}: {i.get('message')}" for i in issues
    )
    parts = [
        "你是视频工艺拆解结果修复器。下面这份 JSON 未通过结构校验，请按问题清单逐条修正，"
        "重新输出**完整的**修正后 JSON（只输出 JSON，不要解释）。",
        "【问题清单】\n" + (issue_lines or "（无）"),
        "【严格 JSON 结构样例（照抄字段形状）】\n" + render_repair_schema(),
        measurements_prompt_block(measurements, chunk_start=chunk_start, chunk_end=chunk_end),
        f"【转录文本】\n{truncate_transcript(transcript_text, CRAFT_TRANSCRIPT_LIMIT)[0] or '（无）'}",
        "【待修复 JSON】\n" + (raw_text or "（空）"),
    ]
    return "\n\n".join(parts)


# ============================================================
# 校验与归一化
# ============================================================


def _clamp_time(value: Any, duration: float) -> tuple[float | None, bool]:
    num = as_float(value)
    if num is None:
        return None, True
    if num < 0:
        return 0.0, True
    if duration > 0 and num > duration:
        return duration, True
    return num, False


def _normalize_shot(item: dict, duration: float, issues: list[dict]) -> dict:
    sid = as_str(item.get("shot_id"))
    size, changed_s = normalize_enum(item.get("shot_size"), SHOT_SIZE_VALUES)
    angle, changed_a = normalize_enum(item.get("camera_angle"), CAMERA_ANGLE_VALUES)
    move, changed_m = normalize_enum(item.get("camera_move"), CAMERA_MOVE_VALUES)
    if changed_s:
        issues.append(soft("enum_normalized", f"{sid} 的 shot_size 未知，已归一为其他", field="shots"))
    if changed_a:
        issues.append(soft("enum_normalized", f"{sid} 的 camera_angle 未知，已归一为其他", field="shots"))
    if changed_m:
        issues.append(soft("enum_normalized", f"{sid} 的 camera_move 未知，已归一为其他", field="shots"))
    return {
        "shot_id": sid,
        "shot_size": size,
        "camera_angle": angle,
        "camera_move": move,
        "subject": as_str(item.get("subject"), limit=300),
        "scene": as_str(item.get("scene"), limit=200),
        "composition": as_str(item.get("composition"), limit=200),
        "lighting": as_str(item.get("lighting"), limit=200),
        "on_screen_text": as_str(item.get("on_screen_text"), limit=300),
        "is_talking_head": as_bool(item.get("is_talking_head")),
        "notes": as_str(item.get("notes"), limit=300),
    }


def _placeholder_shot(sid: str) -> dict:
    return {
        "shot_id": sid,
        "shot_size": "其他",
        "camera_angle": "其他",
        "camera_move": "其他",
        "subject": "",
        "scene": "",
        "composition": "",
        "lighting": "",
        "on_screen_text": "",
        "is_talking_head": False,
        "notes": "",
    }


def validate_craft(
    raw: Any, measurements: dict, transcript_text: str
) -> tuple[dict, list[dict]]:
    """校验并归一化单块/整片工艺拆解；返回 ``(normalized, issues)``。

    ``measurements`` 应为「本块视图」（见 :func:`slice_measurements`），
    ``shots`` 必须与该视图的 shot_id 集合一一对应、顺序一致。
    """
    issues: list[dict] = []
    m = as_dict(measurements)
    m_shots = [s for s in as_list(m.get("shots")) if isinstance(s, dict)]
    m_ids = [as_str(s.get("shot_id")) for s in m_shots]
    duration = as_float(m.get("duration_sec"))
    if duration is None or duration <= 0:
        duration = max([float(s.get("end", 0.0) or 0.0) for s in m_shots] + [0.0])
    transcript = transcript_text if isinstance(transcript_text, str) else ""

    normalized: dict[str, Any] = {
        "contract_version": VIDEO_CRAFT_CONTRACT_VERSION,
        "shots": [],
        "transitions": [],
        "editing": {"techniques": [], "notes": ""},
        "sound": {
            "model_hears_audio": None,
            "music": {"present": False, "mood": "", "start": None, "end": None, "ducking": False, "evidence": ""},
            "sfx": [],
            "voice": {"present": False, "tone": "", "pauses": "", "emphasis": ""},
            "notes": "",
        },
        "subtitles": {
            "present": False,
            "style": "",
            "position": "其他",
            "keyword_highlight": False,
            "word_by_word": False,
            "notes": "",
        },
        "packaging": {},
        "highlights": [],
        "confidence": None,
        "uncertainties": [],
    }

    if not isinstance(raw, dict):
        issues.append(hard("invalid_output", "模型输出不是 JSON 对象", field=""))
        return normalized, issues

    # ---------- shots ----------
    raw_shots = as_list(raw.get("shots"))
    by_id: dict[str, dict] = {}
    seen_order: list[str] = []
    for item in raw_shots:
        if not isinstance(item, dict):
            issues.append(hard("invalid_shot", "shots 数组元素不是对象", field="shots"))
            continue
        sid = as_str(item.get("shot_id"))
        if not sid:
            issues.append(hard("missing_shot_id", "shots 元素缺少 shot_id", field="shots"))
            continue
        if sid not in m_ids:
            issues.append(hard("unknown_shot_id", f"shot_id {sid} 不在测量表里", field="shots"))
            continue
        if sid in by_id:
            issues.append(hard("duplicate_shot_id", f"shot_id {sid} 重复出现", field="shots"))
            continue
        by_id[sid] = _normalize_shot(item, duration, issues)
        seen_order.append(sid)
    missing = [sid for sid in m_ids if sid not in by_id]
    if missing:
        issues.append(
            hard("missing_shots", f"缺少镜头：{', '.join(missing)}", field="shots")
        )
    expected_order = [sid for sid in m_ids if sid in by_id]
    if seen_order != expected_order:
        issues.append(hard("shot_order_mismatch", "shots 顺序与测量表不一致", field="shots"))
    normalized["shots"] = [by_id.get(sid) or _placeholder_shot(sid) for sid in m_ids]

    shot_index = {sid: i for i, sid in enumerate(m_ids)}

    # ---------- transitions ----------
    for item in as_list(raw.get("transitions")):
        if not isinstance(item, dict):
            issues.append(soft("invalid_transition", "transitions 元素不是对象，已丢弃", field="transitions"))
            continue
        fid = as_str(item.get("from_shot_id"))
        tid = as_str(item.get("to_shot_id"))
        if fid not in shot_index or tid not in shot_index:
            issues.append(
                hard("unknown_transition_shot", f"转场引用了未知镜头 {fid}→{tid}", field="transitions")
            )
            continue
        if shot_index[tid] != shot_index[fid] + 1:
            issues.append(
                hard("transition_not_adjacent", f"转场 {fid}→{tid} 不是相邻镜头", field="transitions")
            )
            continue
        ttype, changed = normalize_enum(item.get("type"), TRANSITION_TYPE_VALUES)
        if changed:
            issues.append(soft("enum_normalized", f"转场类型未知，已归一为其他（{fid}→{tid}）", field="transitions"))
        raw_time = item.get("time")
        default_time = float(m_shots[shot_index[tid]].get("start", 0.0) or 0.0)
        if raw_time is None or as_float(raw_time) is None:
            time_val, out = default_time, False
            issues.append(soft("transition_time_defaulted", f"转场 {fid}→{tid} 未给时间，按下一镜头起点", field="transitions"))
        else:
            time_val, out = _clamp_time(raw_time, duration)
            if out:
                issues.append(soft("time_clamped", f"转场 {fid}→{tid} 时间越界，已钳制", field="transitions"))
        normalized["transitions"].append(
            {
                "from_shot_id": fid,
                "to_shot_id": tid,
                "time": time_val,
                "type": ttype,
                "note": as_str(item.get("note"), limit=200),
            }
        )
        if len(normalized["transitions"]) >= len(m_ids) * 2:
            break

    # ---------- editing ----------
    editing_raw = as_dict(raw.get("editing"))
    techniques: list[dict] = []
    for item in as_list(editing_raw.get("techniques")):
        if not isinstance(item, dict):
            issues.append(soft("invalid_technique", "editing.techniques 元素不是对象，已丢弃", field="editing"))
            continue
        ttype, changed = normalize_enum(item.get("type"), EDITING_TECHNIQUE_VALUES)
        if changed:
            issues.append(soft("enum_normalized", "剪辑技法未知，已归一为其他", field="editing"))
        sids: list[str] = []
        for raw_sid in as_list(item.get("shot_ids")):
            sid = as_str(raw_sid)
            if sid in shot_index:
                if sid not in sids:
                    sids.append(sid)
            else:
                issues.append(soft("unknown_shot_id", f"剪辑技法引用了未知镜头 {sid}，已忽略", field="editing"))
        time_val: float | None = None
        if item.get("time") is not None:
            time_val, out = _clamp_time(item.get("time"), duration)
            if out:
                issues.append(soft("time_clamped", "剪辑技法时间越界，已钳制", field="editing"))
        techniques.append(
            {
                "type": ttype,
                "shot_ids": sids,
                "time": time_val,
                "evidence": as_str(item.get("evidence"), limit=300),
            }
        )
        if len(techniques) >= MAX_TECHNIQUES:
            break
    normalized["editing"] = {"techniques": techniques, "notes": as_str(editing_raw.get("notes"), limit=500)}

    # ---------- sound ----------
    sound_raw = as_dict(raw.get("sound"))
    music_raw = as_dict(sound_raw.get("music"))
    music = {
        "present": as_bool(music_raw.get("present")),
        "mood": as_str(music_raw.get("mood"), limit=120),
        "start": None,
        "end": None,
        "ducking": as_bool(music_raw.get("ducking")),
        "evidence": as_str(music_raw.get("evidence"), limit=300),
    }
    for key in ("start", "end"):
        if music_raw.get(key) is not None:
            val, out = _clamp_time(music_raw.get(key), duration)
            if out:
                issues.append(soft("time_clamped", f"music.{key} 时间越界，已钳制", field="sound"))
            music[key] = val
    if music["start"] is not None and music["end"] is not None and music["end"] < music["start"]:
        issues.append(soft("invalid_range", "music.end 小于 start，已交换", field="sound"))
        music["start"], music["end"] = music["end"], music["start"]
    sfx_list: list[dict] = []
    for item in as_list(sound_raw.get("sfx")):
        if not isinstance(item, dict):
            issues.append(soft("invalid_sfx", "sound.sfx 元素不是对象，已丢弃", field="sound"))
            continue
        stype, changed = normalize_enum(item.get("type"), SFX_TYPE_VALUES)
        if changed:
            issues.append(soft("enum_normalized", "音效类型未知，已归一为其他", field="sound"))
        time_val, out = _clamp_time(item.get("time"), duration)
        if out and item.get("time") is not None:
            issues.append(soft("time_clamped", "音效时间越界，已钳制", field="sound"))
        sfx_list.append({"type": stype, "time": time_val, "role": as_str(item.get("role"), limit=160)})
        if len(sfx_list) >= MAX_SFX:
            break
    voice_raw = as_dict(sound_raw.get("voice"))
    normalized["sound"] = {
        "model_hears_audio": (
            sound_raw.get("model_hears_audio")
            if isinstance(sound_raw.get("model_hears_audio"), bool)
            else None
        ),
        "music": music,
        "sfx": sfx_list,
        "voice": {
            "present": as_bool(voice_raw.get("present")),
            "tone": as_str(voice_raw.get("tone"), limit=160),
            "pauses": as_str(voice_raw.get("pauses"), limit=200),
            "emphasis": as_str(voice_raw.get("emphasis"), limit=200),
        },
        "notes": as_str(sound_raw.get("notes"), limit=500),
    }

    # ---------- subtitles ----------
    sub_raw = as_dict(raw.get("subtitles"))
    position, changed = normalize_enum(sub_raw.get("position"), SUBTITLE_POSITION_VALUES)
    if changed and sub_raw.get("position"):
        issues.append(soft("enum_normalized", "字幕位置未知，已归一为其他", field="subtitles"))
    normalized["subtitles"] = {
        "present": as_bool(sub_raw.get("present")),
        "style": as_str(sub_raw.get("style"), limit=200),
        "position": position,
        "keyword_highlight": as_bool(sub_raw.get("keyword_highlight")),
        "word_by_word": as_bool(sub_raw.get("word_by_word")),
        "notes": as_str(sub_raw.get("notes"), limit=300),
    }

    # ---------- packaging ----------
    pack_raw = as_dict(raw.get("packaging"))
    packaging_keys = (
        "title_card",
        "cover_text",
        "stickers",
        "effects",
        "intro_outro",
        "watermark",
        "aspect_ratio",
        "filter",
        "notes",
    )
    normalized["packaging"] = {k: as_str(pack_raw.get(k), limit=200) for k in packaging_keys}

    # ---------- highlights ----------
    highlights: list[dict] = []
    for item in as_list(raw.get("highlights")):
        if not isinstance(item, dict):
            issues.append(soft("invalid_highlight", "highlights 元素不是对象，已丢弃", field="highlights"))
            continue
        role, changed = normalize_enum(item.get("role"), HIGHLIGHT_ROLE_VALUES)
        if changed:
            issues.append(soft("enum_normalized", "highlight.role 未知，已归一为其他", field="highlights"))
        start, out_s = _clamp_time(item.get("start"), duration)
        end, out_e = _clamp_time(item.get("end"), duration)
        if item.get("start") is None or item.get("end") is None or out_s or out_e:
            issues.append(soft("highlight_time", "highlight 时间缺失或越界，已钳制/留空", field="highlights"))
        if start is not None and end is not None and end < start:
            issues.append(soft("invalid_range", "highlight.end 小于 start，已交换", field="highlights"))
            start, end = end, start
        quote = as_str(item.get("quote"), limit=500)
        if quote:
            if not transcript:
                issues.append(
                    hard("quote_without_transcript", "没有转录文本，却给出了转录引语", field="highlights")
                )
            elif find_quote_span(transcript, quote) is None:
                issues.append(
                    hard("quote_not_verbatim", f"highlight 引语不是转录逐字子串：{quote[:24]}", field="highlights")
                )
        highlights.append(
            {
                "role": role,
                "start": start,
                "end": end,
                "quote": quote,
                "why": as_str(item.get("why"), limit=300),
            }
        )
        if len(highlights) >= MAX_HIGHLIGHTS:
            break
    normalized["highlights"] = highlights

    # ---------- confidence / uncertainties ----------
    conf, out = clamp_float(raw.get("confidence"), 0.0, 1.0)
    if conf is None:
        issues.append(soft("missing_confidence", "缺少 confidence，记为 null", field="confidence"))
    elif out:
        issues.append(soft("confidence_clamped", "confidence 越界，已钳制到 [0,1]", field="confidence"))
    normalized["confidence"] = conf
    normalized["uncertainties"] = as_str_list(raw.get("uncertainties"), limit=20)
    return normalized, issues


# ============================================================
# 分块合并
# ============================================================


def _dedupe_key(*parts: Any) -> str:
    return "|".join("" if p is None else f"{p:.2f}" if isinstance(p, float) else str(p) for p in parts)


def merge_craft_parts(parts: list[dict], measurements: dict) -> dict:
    """把多块已校验的拆解按全局 ``shot_id`` 合并成一份整片拆解。

    - 每个全局镜头只在归属它的那一块里出现，按测量表顺序落位；
    - 转场/技法/音效/高光按关键字段去重保序；
    - 时间保持全局时间（提示词里给的镜头表就是全局时间）；
    - 声音/字幕/包装取第一个有内容的值（无法逐块平均的字段不硬拼）。
    """
    m = as_dict(measurements)
    m_shots = [s for s in as_list(m.get("shots")) if isinstance(s, dict)]
    m_ids = [as_str(s.get("shot_id")) for s in m_shots]

    by_shot: dict[str, dict] = {}
    transitions: list[dict] = []
    seen_tr: set[str] = set()
    techniques: list[dict] = []
    seen_tech: set[str] = set()
    sfx: list[dict] = []
    seen_sfx: set[str] = set()
    highlights: list[dict] = []
    seen_hl: set[str] = set()
    uncertainties: list[str] = []
    music: dict = {}
    voice: dict = {}
    notes_sound: list[str] = []
    subtitles: dict = {}
    packaging: dict = {}
    editing_notes: list[str] = []
    confidences: list[float] = []
    hears_audio: bool | None = None

    for part in parts:
        part = as_dict(part)
        for shot in as_list(part.get("shots")):
            if not isinstance(shot, dict):
                continue
            sid = as_str(shot.get("shot_id"))
            if sid and sid not in by_shot:
                by_shot[sid] = shot
        for tr in as_list(part.get("transitions")):
            if not isinstance(tr, dict):
                continue
            key = _dedupe_key(tr.get("from_shot_id"), tr.get("to_shot_id"))
            if key not in seen_tr:
                seen_tr.add(key)
                transitions.append(tr)
        editing = as_dict(part.get("editing"))
        for tech in as_list(editing.get("techniques")):
            if not isinstance(tech, dict):
                continue
            key = _dedupe_key(tech.get("type"), tech.get("time"), ",".join(as_list(tech.get("shot_ids"))))
            if key not in seen_tech:
                seen_tech.add(key)
                techniques.append(tech)
        if as_str(editing.get("notes")) and as_str(editing.get("notes")) not in editing_notes:
            editing_notes.append(as_str(editing.get("notes")))

        sound = as_dict(part.get("sound"))
        if hears_audio is None and isinstance(sound.get("model_hears_audio"), bool):
            hears_audio = sound.get("model_hears_audio")
        part_music = as_dict(sound.get("music"))
        if part_music.get("present") and not music.get("present"):
            music = part_music
        elif not music and part_music:
            music = part_music
        for item in as_list(sound.get("sfx")):
            if not isinstance(item, dict):
                continue
            key = _dedupe_key(item.get("type"), item.get("time"))
            if key not in seen_sfx:
                seen_sfx.add(key)
                sfx.append(item)
        part_voice = as_dict(sound.get("voice"))
        if (part_voice.get("present") or as_str(part_voice.get("tone"))) and not voice.get("present"):
            voice = part_voice
        elif not voice and part_voice:
            voice = part_voice
        if as_str(sound.get("notes")) and as_str(sound.get("notes")) not in notes_sound:
            notes_sound.append(as_str(sound.get("notes")))

        part_subs = as_dict(part.get("subtitles"))
        if not subtitles and any(part_subs.get(k) for k in ("present", "style", "notes")):
            subtitles = part_subs
        part_pack = as_dict(part.get("packaging"))
        if not packaging and any(as_str(v) for v in part_pack.values()):
            packaging = part_pack

        for hl in as_list(part.get("highlights")):
            if not isinstance(hl, dict):
                continue
            key = _dedupe_key(hl.get("role"), hl.get("quote"))
            if key not in seen_hl:
                seen_hl.add(key)
                highlights.append(hl)
        for item in as_str_list(part.get("uncertainties"), limit=20):
            if item not in uncertainties:
                uncertainties.append(item)
        conf = as_float(part.get("confidence"))
        if conf is not None:
            confidences.append(conf)

    if not transitions:
        transitions = []
    if not music:
        music = {
            "present": False,
            "mood": "",
            "start": None,
            "end": None,
            "ducking": False,
            "evidence": "",
        }
    if not voice:
        voice = {"present": False, "tone": "", "pauses": "", "emphasis": ""}
    if not subtitles:
        subtitles = {
            "present": False,
            "style": "",
            "position": "其他",
            "keyword_highlight": False,
            "word_by_word": False,
            "notes": "",
        }
    if not packaging:
        packaging = {
            k: ""
            for k in (
                "title_card",
                "cover_text",
                "stickers",
                "effects",
                "intro_outro",
                "watermark",
                "aspect_ratio",
                "filter",
                "notes",
            )
        }

    shots = [by_shot.get(sid) or _placeholder_shot(sid) for sid in m_ids]
    duration = as_float(m.get("duration_sec"))
    if duration is None or duration <= 0:
        duration = max([float(s.get("end", 0.0) or 0.0) for s in m_shots] + [0.0])
    # 合并后重新按整片时长钳制一次高光/转场时间（各块已按块视图时长校验过）
    for item in transitions:
        val, out = _clamp_time(item.get("time"), duration)
        if out:
            item["time"] = val
    for item in highlights:
        for k in ("start", "end"):
            if item.get(k) is not None:
                val, _ = _clamp_time(item.get(k), duration)
                item[k] = val

    return {
        "contract_version": VIDEO_CRAFT_CONTRACT_VERSION,
        "shots": shots,
        "transitions": transitions,
        "editing": {"techniques": techniques, "notes": "；".join(editing_notes)},
        "sound": {
            "model_hears_audio": hears_audio,
            "music": music,
            "sfx": sfx,
            "voice": voice,
            "notes": "；".join(notes_sound),
        },
        "subtitles": subtitles,
        "packaging": packaging,
        "highlights": highlights[:MAX_HIGHLIGHTS],
        "confidence": (sum(confidences) / len(confidences)) if confidences else None,
        "uncertainties": uncertainties[:20],
    }

"""视频轨工艺拆解服务：确定性测量 + 多模态模型九层拆解 + 按 source_hash 缓存。

一条素材对应 ``video_craft_analysis`` 一行。流程：

1. 解析本地视频路径与转录文本，算 ``source_hash``（契约版本 + 文件 size/mtime
   + 转录 hash + 镜头检测配置）；命中已完成且 hash 相同的行直接复用（不调模型）。
2. 确定性测量（``video_craft_measure.collect_measurements``）：镜头表、响度、
   运动峰值、节拍、卡点比——作为提示词里的锚点，模型只能引用不能篡改。
3. 长视频按 ``video_chunking`` 分块：每块先按内联上限编码（``video_prepare``），
   逐块送视频模型做工艺拆解，用本块镜头视图校验，最后按全局 ``shot_id`` 合并。
4. 结构校验出现 hard 问题时用 ``text_analysis`` 做至多 1 次定向修复。
5. 成功 upsert（status=done，存 measurements/craft/shot_count/duration_sec/
   model/usage/routing）；彻底失败写 status=error 并返回该行——**不抛给整次 run**，
   单条视频失败不应拖垮整个博主的蒸馏（``ModelConfigError`` 除外：配置缺失要
   让上层立刻失败，重试毫无意义）。

降级口径：模型听不到音频（``sound.model_hears_audio is False``）时，不伪造 BGM/SFX，
把「模型未能听音，声音层仅依据确定性统计」写入 ``craft.uncertainties``；测量自身的
降级（scenedetect 失败、librosa 缺失等）同样写入 ``uncertainties`` 供报告展示。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.process_settings import get_process_settings
from app.core.video_craft_contract import (
    VIDEO_CRAFT_CONTRACT_VERSION,
    build_craft_prompt,
    build_craft_repair_prompt,
    merge_craft_parts,
    slice_measurements,
    validate_craft,
)
from app.core.workspace import JobWorkspace
from app.models import MediaAsset, Transcript, VideoCraftAnalysis, VideoUnderstanding
from app.modules import video_chunking, video_craft_measure, video_forensics, video_prepare, vision
from app.modules.json_output import parse_json_object
from app.services.model_access_service import (
    ModelAccessService,
    ModelCallError,
    ModelConfigError,
)

logger = logging.getLogger("platform.video_craft")

#: 视频工艺拆解单次模型请求超时（秒）。一段 5 分钟视频拆镜头/转场/声音通常 1-3 分钟。
CRAFT_CALL_TIMEOUT_SECONDS = 300


# ------------------------------------------------------------------ 路径 / 文本

def asset_video_path(db: Session, asset: MediaAsset) -> str:
    """素材物理视频路径 = storage_root + relative_path + video_file。"""
    from app.core.storage import resolve_asset_dir, resolve_asset_file_path

    return resolve_asset_file_path(resolve_asset_dir(db, asset), asset.video_file or "")


def _transcript_text(db: Session, asset_id: int) -> str:
    tr = db.scalar(select(Transcript).where(Transcript.asset_id == asset_id))
    if tr is not None and isinstance(tr.full_text, str):
        return tr.full_text
    return ""


def _understanding_summary(db: Session, asset_id: int) -> str:
    row = db.scalar(select(VideoUnderstanding).where(VideoUnderstanding.asset_id == asset_id))
    if row is None:
        return ""
    return (row.summary or "").strip()


# ------------------------------------------------------------------ 缓存指纹

def _file_fingerprint(video_path: str) -> str:
    try:
        st = os.stat(video_path)
    except OSError:
        return ""
    return f"{st.st_size}:{st.st_mtime_ns}"


def shot_config() -> dict:
    """影响镜头表的检测配置；任一变化都会改变 source_hash 触发重算。"""
    return {
        "detector": video_craft_measure.SCENEDETECT_DETECTOR,
        "threshold": video_craft_measure.SCENEDETECT_THRESHOLD,
        "beat_tolerance_sec": video_craft_measure.BEAT_TOLERANCE_SECONDS,
        "measurements_version": video_craft_measure.MEASUREMENTS_VERSION,
        "forensics_version": video_forensics.FORENSICS_VERSION,
    }


def source_hash(asset: MediaAsset, transcript_text: str = "", *, video_path: str = "") -> str:
    """工艺拆解的缓存指纹：契约版本 + 文件 size/mtime_ns + 转录 hash + 镜头检测配置。"""

    def _h(value: str) -> str:
        return hashlib.sha256((value or "").encode("utf-8")).hexdigest()

    fingerprint = _file_fingerprint(video_path) if video_path else ""
    config = json.dumps(shot_config(), sort_keys=True, ensure_ascii=False)
    raw = "|".join([VIDEO_CRAFT_CONTRACT_VERSION, fingerprint, _h(transcript_text), config])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def get_cached(db: Session, asset_id: int, source_hash_value: str) -> VideoCraftAnalysis | None:
    """已完成且指纹一致的工艺拆解行；否则 None（需要重跑）。"""
    row = db.scalar(select(VideoCraftAnalysis).where(VideoCraftAnalysis.asset_id == asset_id))
    if row is None:
        return None
    if row.status != "done" or row.source_hash != source_hash_value:
        return None
    if not isinstance(row.craft, dict) or not row.craft:
        return None
    return row


# ------------------------------------------------------------------ 小工具

def _merge_usage(parts: list[dict]) -> dict:
    """合并多次调用的 usage（分块拆解会调用多次，账单必须累加）。"""
    total: dict = {}
    for usage in parts:
        if not isinstance(usage, dict):
            continue
        for key, value in usage.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            total[key] = total.get(key, 0) + value
    return total


def _chunk_note(chunk: "video_chunking.ChunkRange", total: int, duration: float) -> str:
    """分块说明：强调镜头表是全片 shot_id/全局时间，只需覆盖本段镜头。"""
    return (
        f"这是原片（总长 {video_prepare.mmss(duration)}）的第 {chunk.index + 1}/{total} 段，"
        f"对应原片 {video_prepare.mmss(chunk.start)}-{video_prepare.mmss(chunk.end)}。"
        "镜头表给出的是全片 shot_id 与全局时间（秒），请只为本段镜头表里的 shot_id 产出 shots；"
        "不要输出其他段的镜头，也不要把本段当成整条视频。"
    )


def _parse_result_json(result: Any) -> dict | None:
    data = getattr(result, "data", None)
    if isinstance(data, dict):
        if "__raw_text" in data:
            return parse_json_object(str(data.get("__raw_text") or ""))
        return data
    if isinstance(data, str):
        return parse_json_object(data)
    return None


def _raw_text(result: Any) -> str:
    data = getattr(result, "data", None)
    if isinstance(data, dict) and "__raw_text" in data:
        return str(data.get("__raw_text") or "")
    if isinstance(data, str):
        return data
    try:
        return json.dumps(data, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(data)


def _provider_label(db: Session) -> str:
    """兼容 ``vision.understand`` 的 provider 入参；真实协议由网关解析。"""
    from app.services.model_access_service import resolved_transport

    return "gemini" if resolved_transport(db, "video_understanding") == "gemini_inline" else "qwen"


def _degrade_uncertainties(craft: dict, measurements: dict) -> None:
    """把测量/听音降级写进 uncertainties，报告里可回查（不伪造缺失层）。"""
    uncertainties = craft.get("uncertainties")
    if not isinstance(uncertainties, list):
        uncertainties = []
        craft["uncertainties"] = uncertainties

    def _add(note: str) -> None:
        if note and note not in uncertainties:
            uncertainties.append(note)

    sound = craft.get("sound") if isinstance(craft.get("sound"), dict) else {}
    if sound.get("model_hears_audio") is False:
        _add("模型未能听到音频：声音层（BGM/SFX/人声）结论仅依据确定性响度/静音/节拍统计")
    errors = measurements.get("errors") if isinstance(measurements, dict) else None
    if isinstance(errors, list) and errors:
        _add("确定性测量存在降级：" + "；".join(str(e) for e in errors[:3])[:300])


# ------------------------------------------------------------------ 行读写

def _save_row(
    db: Session,
    asset: MediaAsset,
    *,
    source_hash_value: str,
    measurements: dict,
    craft: dict,
    status: str,
    error: str = "",
    models: list[str] | None = None,
    usage: dict | None = None,
    routing: dict | None = None,
) -> VideoCraftAnalysis:
    row = db.scalar(select(VideoCraftAnalysis).where(VideoCraftAnalysis.asset_id == asset.id))
    if row is None:
        row = VideoCraftAnalysis(asset_id=asset.id, content_id=int(asset.content_id or 0))
        db.add(row)
    row.content_id = int(asset.content_id or 0)
    row.contract_version = VIDEO_CRAFT_CONTRACT_VERSION
    row.source_hash = source_hash_value
    row.measurements = measurements if isinstance(measurements, dict) else {}
    row.craft = craft if isinstance(craft, dict) else {}
    shots = (measurements or {}).get("shots") if isinstance(measurements, dict) else None
    row.shot_count = len(shots) if isinstance(shots, list) else 0
    try:
        duration = float((measurements or {}).get("duration_sec") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    row.duration_sec = duration if duration > 0 else None
    row.status = status
    row.error = (error or "")[:2000]
    row.model = ",".join(dict.fromkeys(m for m in (models or []) if m))[:128]
    row.usage = usage if isinstance(usage, dict) else {}
    row.routing = routing if isinstance(routing, dict) else {}
    row.produced_by = "platform"
    db.flush()
    return row


# ------------------------------------------------------------------ 模型调用

async def _call_video_model(
    db: Session,
    *,
    video_path: str,
    prompt: str,
    asset_id: int,
    job_id: int | None,
    provider: str,
    max_mb: float,
    models: list[str],
    usages: list[dict],
    routed: dict,
) -> dict:
    """经统一网关发一次视频工艺拆解请求，记录路由/用量。"""
    gateway = ModelAccessService()

    async def call_model(*, request, parse_result, video_request=False, **kwargs):
        result = await gateway.call_with_fallback(
            db,
            work_type="video_understanding",
            operation="video_craft",
            request=request,
            parse_result=parse_result,
            asset_id=asset_id,
            job_id=job_id,
            video_request=video_request,
        )
        routed["video_understanding"] = result.to_routing()
        usages.append(dict(getattr(result, "usage", None) or {}))
        model = getattr(result, "used_model_key", "") or ""
        if model:
            models.append(str(model))
        return result

    return await vision.understand(
        video_path,
        prompt,
        provider=provider,
        max_mb=max_mb,
        timeout=CRAFT_CALL_TIMEOUT_SECONDS,
        call_model=call_model,
    )


async def _repair_craft(
    db: Session,
    *,
    prompt: str,
    asset_id: int,
    job_id: int | None,
    models: list[str],
    usages: list[dict],
    routed: dict,
) -> tuple[dict | None, Any]:
    """用 text_analysis 做一次工艺拆解修复，返回 (解析后的 dict 或 None, 原始结果)。"""
    gateway = ModelAccessService()
    result = await gateway.call_with_fallback(
        db,
        work_type="text_analysis",
        operation="video_craft_repair",
        request={
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "timeout": CRAFT_CALL_TIMEOUT_SECONDS,
        },
        parse_result=lambda text: {"__raw_text": text},
        asset_id=asset_id,
        job_id=job_id,
    )
    routed["text_analysis"] = result.to_routing()
    usages.append(dict(getattr(result, "usage", None) or {}))
    model = getattr(result, "used_model_key", "") or ""
    if model:
        models.append(str(model))
    return _parse_result_json(result), result


async def _validate_with_repair(
    db: Session,
    *,
    raw: dict | None,
    raw_text: str,
    view_measurements: dict,
    transcript_text: str,
    chunk_start: float | None,
    chunk_end: float | None,
    asset_id: int,
    job_id: int | None,
    models: list[str],
    usages: list[dict],
    routed: dict,
) -> tuple[dict, list[dict], bool]:
    """校验一块拆解；hard 问题做 ≤1 次定向修复。返回 (normalized, issues, repair_used)。"""
    if raw is None:
        normalized: dict = {}
        issues = [{"level": "hard", "code": "invalid_json", "message": "工艺拆解模型未返回合法 JSON 对象", "field": ""}]
    else:
        normalized, issues = validate_craft(raw, view_measurements, transcript_text)
    hard_issues = [i for i in issues if isinstance(i, dict) and i.get("level") == "hard"]
    if not hard_issues:
        return normalized, issues, False

    repair_prompt = build_craft_repair_prompt(
        raw_text,
        hard_issues,
        view_measurements,
        transcript_text=transcript_text,
        chunk_start=chunk_start,
        chunk_end=chunk_end,
    )
    repaired, result = await _repair_craft(
        db,
        prompt=repair_prompt,
        asset_id=asset_id,
        job_id=job_id,
        models=models,
        usages=usages,
        routed=routed,
    )
    if repaired is None:
        return normalized, [
            {"level": "hard", "code": "invalid_json", "message": "修复轮模型仍未返回合法 JSON 对象", "field": ""}
        ], True
    normalized, issues = validate_craft(repaired, view_measurements, transcript_text)
    return normalized, issues, True


# ------------------------------------------------------------------ 主流程

def _save_error_row(
    db: Session,
    asset: MediaAsset,
    new_hash: str,
    measurements: dict,
    message: str,
    models: list[str],
    usages: list[dict],
    routed: dict,
) -> VideoCraftAnalysis:
    return _save_row(
        db,
        asset,
        source_hash_value=new_hash,
        measurements=measurements,
        craft={},
        status="error",
        error=message,
        models=models,
        usage=_merge_usage(usages),
        routing=routed,
    )


async def analyze_asset(
    db: Session,
    asset: MediaAsset,
    *,
    job_id: int | None = None,
) -> VideoCraftAnalysis:
    """对一条视频素材做确定性测量 + 九层工艺拆解并落库。

    - 命中缓存（status=done 且 source_hash 一致）直接返回，不调模型；
    - 任何失败（缺文件/测量失败/模型输出校验不过/调用异常）写 status=error 并
      返回该行，不向上抛（``ModelConfigError`` 除外——配置缺失必须立刻让上层失败）。
    """
    if asset is None or getattr(asset, "deleted_at", None) is not None:
        raise ValueError("素材不存在或已删除")
    if not (asset.video_file or "").strip():
        return _save_row(
            db,
            asset,
            source_hash_value="",
            measurements={},
            craft={},
            status="error",
            error="素材没有视频文件",
        )
    video_path = asset_video_path(db, asset)
    transcript_text = _transcript_text(db, asset.id)
    if not os.path.exists(video_path):
        return _save_row(
            db,
            asset,
            source_hash_value="",
            measurements={},
            craft={},
            status="error",
            error=f"视频文件缺失：{asset.video_file}",
        )

    new_hash = source_hash(asset, transcript_text, video_path=video_path)
    cached = get_cached(db, asset.id, new_hash)
    if cached is not None:
        return cached

    provider = _provider_label(db)
    understanding_summary = _understanding_summary(db, asset.id)
    settings = get_process_settings(db)
    max_mb = float(settings.get("video_max_mb", 15) or 0)
    threshold = int(settings.get("chunk_threshold_sec", 600) or 0)
    chunk_seconds = int(settings.get("chunk_seconds", 300) or 300)
    overlap_seconds = int(settings.get("chunk_overlap_sec", 15) or 0)

    models: list[str] = []
    usages: list[dict] = []
    routed: dict[str, dict] = {}
    measurements: dict = {}
    craft: dict = {}
    workspace = JobWorkspace(job_id, asset.id, prefix="video-craft-")
    try:
        workspace.ensure()
        measures_dir = workspace.path / "measure"
        measurements = await video_craft_measure.collect_measurements(
            video_path, transcript_text=transcript_text, work_dir=measures_dir
        )
        duration = float(measurements.get("duration_sec") or 0)
        chunk_plan: list[video_chunking.ChunkRange] = []
        if video_chunking.needs_chunking(duration, threshold_seconds=threshold):
            chunk_plan = video_chunking.plan_chunks(
                duration,
                target_seconds=chunk_seconds,
                overlap_seconds=overlap_seconds,
            )

        repair_used = False
        if not chunk_plan:
            inline_dir = workspace.path / "inline"
            inline_path, _compression = await video_prepare.ensure_inline(
                video_path, max_mb, str(inline_dir)
            )
            prompt = build_craft_prompt(
                measurements,
                transcript_text=transcript_text,
                understanding_summary=understanding_summary,
            )
            result = await _call_video_model(
                db,
                video_path=inline_path,
                prompt=prompt,
                asset_id=asset.id,
                job_id=job_id,
                provider=provider,
                max_mb=max_mb,
                models=models,
                usages=usages,
                routed=routed,
            )
            raw = result.get("parsed") if isinstance(result.get("parsed"), dict) else None
            raw_text = str(result.get("text") or "")
            craft, issues, repair_used = await _validate_with_repair(
                db,
                raw=raw,
                raw_text=raw_text,
                view_measurements=measurements,
                transcript_text=transcript_text,
                chunk_start=None,
                chunk_end=None,
                asset_id=asset.id,
                job_id=job_id,
                models=models,
                usages=usages,
                routed=routed,
            )
            hard_issues = [i for i in issues if isinstance(i, dict) and i.get("level") == "hard"]
            if hard_issues:
                message = "；".join(str(i.get("message") or "") for i in hard_issues[:3]) or "工艺拆解校验失败"
                return _save_row(
                    db,
                    asset,
                    source_hash_value=new_hash,
                    measurements=measurements,
                    craft={},
                    status="error",
                    error=message,
                    models=models,
                    usage=_merge_usage(usages),
                    routing=routed,
                )
        else:
            total = len(chunk_plan)
            parts: list[dict] = []
            for chunk in chunk_plan:
                chunk_dir = workspace.path / f"chunk_{chunk.index:02d}"
                chunk_path = await video_prepare.cut_chunk(
                    video_path, chunk, str(chunk_dir), max_mb=max_mb
                )
                # 按块视图校验：模型只需覆盖本块镜头（按镜头中点归属）。
                view = slice_measurements(
                    measurements, chunk_start=chunk.start, chunk_end=chunk.end
                )
                try:
                    prompt = build_craft_prompt(
                        measurements,
                        transcript_text=transcript_text,
                        understanding_summary=understanding_summary,
                        chunk_note=_chunk_note(chunk, total, duration),
                        chunk_start=chunk.start,
                        chunk_end=chunk.end,
                    )
                    result = await _call_video_model(
                        db,
                        video_path=chunk_path,
                        prompt=prompt,
                        asset_id=asset.id,
                        job_id=job_id,
                        provider=provider,
                        max_mb=max_mb,
                        models=models,
                        usages=usages,
                        routed=routed,
                    )
                    raw = result.get("parsed") if isinstance(result.get("parsed"), dict) else None
                    raw_text = str(result.get("text") or "")
                    part, issues, used = await _validate_with_repair(
                        db,
                        raw=raw,
                        raw_text=raw_text,
                        view_measurements=view,
                        transcript_text=transcript_text,
                        chunk_start=chunk.start,
                        chunk_end=chunk.end,
                        asset_id=asset.id,
                        job_id=job_id,
                        models=models,
                        usages=usages,
                        routed=routed,
                    )
                    repair_used = repair_used or used
                    hard_issues = [i for i in issues if isinstance(i, dict) and i.get("level") == "hard"]
                    if hard_issues:
                        message = (
                            "；".join(str(i.get("message") or "") for i in hard_issues[:3])
                            or f"第 {chunk.index + 1} 段工艺拆解校验失败"
                        )
                        return _save_row(
                            db,
                            asset,
                            source_hash_value=new_hash,
                            measurements=measurements,
                            craft={},
                            status="error",
                            error=message,
                            models=models,
                            usage=_merge_usage(usages),
                            routing=routed,
                        )
                    parts.append(part)
                finally:
                    # 切块是临时文件，用完即删——长视频每块几十 MB。
                    try:
                        if os.path.exists(chunk_path):
                            os.remove(chunk_path)
                    except OSError:
                        pass
            craft = merge_craft_parts(parts, measurements)

        _degrade_uncertainties(craft, measurements)
        logger.info(
            "视频工艺拆解完成: asset=%s shots=%s chunks=%s repair=%s",
            asset.id,
            len(measurements.get("shots") or []),
            len(chunk_plan) or 1,
            repair_used,
        )
        return _save_row(
            db,
            asset,
            source_hash_value=new_hash,
            measurements=measurements,
            craft=craft,
            status="done",
            error="",
            models=models,
            usage=_merge_usage(usages),
            routing=routed,
        )
    except ModelConfigError:
        raise
    except ModelCallError as exc:
        if getattr(exc, "retryable", False):
            # 网络/限流/超时等可重试错误原样上抛，由 worker 整作业重试；
            # 已完成的作品/工艺有缓存，重试不会重复计费。
            raise
        message = str(exc) or type(exc).__name__
        logger.warning("视频工艺拆解失败（不可重试）: asset=%s %s", asset.id, message[:300])
        return _save_error_row(db, asset, new_hash, measurements, message, models, usages, routed)
    except Exception as exc:  # noqa: BLE001 单条视频失败不拖垮整次 run
        message = str(exc) or type(exc).__name__
        logger.warning("视频工艺拆解失败: asset=%s %s", asset.id, message[:300])
        try:
            return _save_error_row(
                db, asset, new_hash, measurements, message, models, usages, routed
            )
        except Exception:  # noqa: BLE001 记录失败行本身出错也不能吞掉原始错误
            db.rollback()
            raise
    finally:
        workspace.cleanup()

"""任务契约注册表：每种 job_type 的唯一事实来源。

以前同一个任务类型的信息散落在五处：入队处的 payload 约定、queue 的去重
（对整份 payload 做 sha256，``force`` 一变就变成另一个任务）、runner 的
handler 表、alerts 的归属（按 ``job.id`` 去重，同一条素材反复失败会亮一屏
告警）、以及 asset_state 里手写的字段映射。加一个字段往往只改了一处，其余
几处静默不同步。

这里把每种任务一次性声明清楚：

- ``payload_model``：载荷形状（Pydantic，``extra="allow"``，未知字段原样透传，
  这样工作流附加的 ``run_id`` / ``step`` 不会让历史调用方失败）；
- ``dedup_fields`` / ``identity``：显式声明「什么算同一个任务」。默认不再对
  整个 payload 取哈希——那会把重试参数、展示字段、协程追踪信息都算进身份；
- ``entity_type`` / ``entity_field``：这个任务在告警与事件里归属哪个业务实体
  （素材 / 订阅 / 采集任务 / 内容 / 模型），同一条素材的反复失败归并成一条告警。

未注册的 job_type 只用于测试里的假类型与历史遗留行：它们仍能入队/结算，
实体退回 ``("job", job_id)``，去重仍按 payload 兜底。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from pydantic import BaseModel, ConfigDict, ValidationError


class JobPayloadError(ValueError):
    """任务载荷不符合注册表里的契约。"""


class _Payload(BaseModel):
    model_config = ConfigDict(extra="allow")


class DownloadPayload(_Payload):
    asset_id: int
    url: str | None = None
    quality: str | None = None


class TranscribePayload(_Payload):
    asset_id: int
    options: dict | None = None


class AnalyzePayload(_Payload):
    asset_id: int


class SyncPayload(_Payload):
    subscription_id: int
    force: bool = False


class CrawlPayload(_Payload):
    task_id: int


class ContentPayload(_Payload):
    content_id: int


class UnderstandVideoPayload(_Payload):
    asset_id: int
    force_category: str | None = None
    use_cover: bool | None = None
    fallback: bool = False
    fallback_reason: str | None = None


class BreakdownPayload(_Payload):
    asset_id: int
    force: bool = False
    fallback: bool = False
    fallback_reason: str | None = None


class ProbeModelPayload(_Payload):
    model_id: int
    probe: dict | None = None


class DeleteAssetPayload(_Payload):
    asset_id: int
    audit_id: int | None = None


class KnowledgeExportPayload(_Payload):
    export_id: int
    cursor: int


class CreatorDistillPayload(_Payload):
    run_id: int
    phase: str = ""
    cursor: str = ""


class EmbedAssetsPayload(_Payload):
    asset_ids: list[int] | None = None
    all: bool = False
    force: bool = False
    batch_size: int | None = None
    cursor: int | None = None
    priority: int | None = None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if text and text.lstrip("-").isdigit():
        return int(text)
    return None


def _field_identity(field: str) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    """按单个业务主键去重：``{"asset_id": 1}`` 与 ``{"asset_id": 1, "force": true}``
    是同一个任务。``force`` 决定的是「已完成后要不要重跑」，不是「是不是同一件事」。
    """

    def identity(payload: Mapping[str, Any]) -> dict[str, Any]:
        return {field: _as_int(payload.get(field))}

    return identity


def _embed_identity(payload: Mapping[str, Any]) -> dict[str, Any]:
    """向量索引任务的身份。

    - 精确列表：排序后的 id 集合 + force；
    - 全量分批：``all + cursor + force``。cursor 必须算进身份：续跑任务是在
      当前任务仍 running 时入队的，若只按 ``all`` 去重会命中当前任务本身，
      批量扫描在第一批就静默停住。
    """
    force = bool(payload.get("force"))
    raw_ids = payload.get("asset_ids")
    if isinstance(raw_ids, (list, tuple)) and raw_ids:
        ids = sorted({x for x in (_as_int(v) for v in raw_ids) if x is not None})
        if ids:
            return {"asset_ids": ids, "force": force}
    return {
        "all": bool(payload.get("all")),
        "cursor": _as_int(payload.get("cursor")) or 0,
        "force": force,
    }


@dataclass(frozen=True)
class JobSpec:
    job_type: str
    payload_model: type[BaseModel]
    dedup_fields: tuple[str, ...]
    identity: Callable[[Mapping[str, Any]], dict[str, Any]]
    entity_type: str
    entity_field: str | None
    #: 该类型进入终态/重试时需要同步的业务投影（文档性字段，便于排查）。
    outcome_hooks: tuple[str, ...] = ("workflow", "asset_state", "alerts", "events")


JOB_SPECS: dict[str, JobSpec] = {
    "download": JobSpec(
        "download",
        DownloadPayload,
        ("asset_id",),
        _field_identity("asset_id"),
        "asset",
        "asset_id",
        ("workflow", "asset_state", "alerts", "events", "creator_distill_supplement"),
    ),
    "transcribe": JobSpec(
        "transcribe",
        TranscribePayload,
        ("asset_id",),
        _field_identity("asset_id"),
        "asset",
        "asset_id",
        ("workflow", "asset_state", "alerts", "events", "creator_distill_supplement"),
    ),
    "analyze": JobSpec(
        "analyze",
        AnalyzePayload,
        ("asset_id",),
        _field_identity("asset_id"),
        "asset",
        "asset_id",
    ),
    "sync": JobSpec(
        "sync",
        SyncPayload,
        ("subscription_id",),
        _field_identity("subscription_id"),
        "subscription",
        "subscription_id",
        ("asset_state", "alerts", "events", "run_reconciler"),
    ),
    "crawl": JobSpec(
        "crawl",
        CrawlPayload,
        ("task_id",),
        _field_identity("task_id"),
        "crawl_task",
        "task_id",
        ("asset_state", "alerts", "events", "run_reconciler"),
    ),
    "fetch_comments": JobSpec(
        "fetch_comments",
        ContentPayload,
        ("content_id",),
        _field_identity("content_id"),
        "content",
        "content_id",
        ("alerts", "events"),
    ),
    "refresh_metrics": JobSpec(
        "refresh_metrics",
        ContentPayload,
        ("content_id",),
        _field_identity("content_id"),
        "content",
        "content_id",
        ("alerts", "events"),
    ),
    "understand_video": JobSpec(
        "understand_video",
        UnderstandVideoPayload,
        ("asset_id",),
        _field_identity("asset_id"),
        "asset",
        "asset_id",
    ),
    "breakdown": JobSpec(
        "breakdown",
        BreakdownPayload,
        ("asset_id",),
        _field_identity("asset_id"),
        "asset",
        "asset_id",
    ),
    "probe_model": JobSpec(
        "probe_model",
        ProbeModelPayload,
        ("model_id",),
        _field_identity("model_id"),
        "model",
        "model_id",
        ("asset_state", "alerts", "events"),
    ),
    "delete_asset": JobSpec(
        "delete_asset",
        DeleteAssetPayload,
        ("asset_id",),
        _field_identity("asset_id"),
        "asset",
        "asset_id",
        ("alerts", "events"),
    ),
    "knowledge_export": JobSpec(
        "knowledge_export",
        KnowledgeExportPayload,
        ("export_id", "cursor"),
        lambda data: {"export_id": data["export_id"], "cursor": data["cursor"]},
        "knowledge_export",
        "export_id",
        ("alerts", "events"),
    ),
    "embed_assets": JobSpec(
        "embed_assets",
        EmbedAssetsPayload,
        ("asset_id",),
        _embed_identity,
        "embed_batch",
        None,
        ("alerts", "events"),
    ),
    "creator_distill_video": JobSpec(
        "creator_distill_video",
        CreatorDistillPayload,
        ("run_id", "phase", "cursor"),
        lambda data: {
            "run_id": _as_int(data.get("run_id")),
            "phase": str(data.get("phase") or ""),
            "cursor": str(data.get("cursor") or ""),
        },
        "creator_distill_run",
        "run_id",
        ("creator_distill", "alerts", "events"),
    ),
    "creator_distill_article": JobSpec(
        "creator_distill_article",
        CreatorDistillPayload,
        ("run_id", "phase", "cursor"),
        lambda data: {
            "run_id": _as_int(data.get("run_id")),
            "phase": str(data.get("phase") or ""),
            "cursor": str(data.get("cursor") or ""),
        },
        "creator_distill_run",
        "run_id",
        ("creator_distill", "alerts", "events"),
    ),
}


def get_spec(job_type: str) -> JobSpec | None:
    return JOB_SPECS.get(job_type)


def validate_job_payload(job_type: str, payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """校验载荷形状；通过时返回原 dict（不塞默认值、不改键）。

    返回原样 payload 是刻意的：调用方/测试会断言队列里存的 payload 就是它提交
    的那份（例如 ``{"subscription_id": 1, "force": true}``），补默认值会改写
    接口契约。
    """
    data = dict(payload or {})
    spec = JOB_SPECS.get(job_type)
    if spec is None:
        return data
    try:
        spec.payload_model.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(part) for part in first.get("loc") or ())
        msg = first.get("msg") or "格式不正确"
        raise JobPayloadError(
            f"任务 {job_type} 载荷无效: {loc + ': ' if loc else ''}{msg}"
        ) from exc
    return data


def dedup_identity(job_type: str, payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """计算去重身份；未注册类型退回整份 payload（仅兼容历史行/测试假类型）。"""
    data = payload or {}
    spec = JOB_SPECS.get(job_type)
    if spec is None:
        return {"payload": data}
    return spec.identity(data)


def dedup_key(job_type: str, payload: Mapping[str, Any] | None) -> str:
    canonical = json.dumps(
        {"job_type": job_type, "identity": dedup_identity(job_type, payload)},
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def business_entity(
    job_type: str, payload: Mapping[str, Any] | None, job_id: int | None
) -> tuple[str, str]:
    """任务在告警/事件里的业务归属 ``(entity_type, entity_id)``。

    同一条素材的下载、转录、理解各自失败，会共享同一个 ``("asset", id)``；
    告警按 ``(kind, entity_type, entity_id)`` 归并，成功一次即整组消除。
    """
    spec = JOB_SPECS.get(job_type)
    data = payload or {}
    if spec is None:
        return ("job", str(job_id))
    if spec.entity_type == "embed_batch":
        canonical = json.dumps(_embed_identity(data), sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
        return ("embed_batch", digest)
    field = spec.entity_field
    raw = data.get(field) if field else None
    if raw is None or raw == "":
        return ("job", str(job_id))
    return (spec.entity_type, str(raw)[:64])


def alert_dedup_key(kind: str, entity_type: str, entity_id: str) -> str:
    return f"{kind}:{entity_type}:{entity_id}"

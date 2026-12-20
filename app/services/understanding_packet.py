"""视频理解料包：让外部 agent 拿到与内部链路**同一份**材料。

与 ``breakdown_packet`` 的关系：形状同源（都一次给全，避免外部漏读某段后「按自己
的常识」作答），但材料完全不同。拆解要的是文本（转录+评论+互动数字），理解要的是
**视频本体** + 转录 + 类型专属的焦点与维度。

因此料包里有三块拆解没有的东西：

- ``media``：短时签名下载地址（外部自己拉视频，平台不代理它的算力）；
- ``category_spec``：已判定的类型 + 可用类型清单 + 该类型的焦点与维度键；
- ``prompt``：可直接喂给外部模型的完整提示词，与内部同源（同一份契约模块）。

不含：任何凭证、其他账号的数据、绝对路径。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import understand_contract as contract
from app.core.evidence_class import evidence_class_of
from app.core.media_signature import DEFAULT_TTL_SECONDS, sign_media_url
from app.core.process_settings import (
    get_common_dimensions,
    get_taxonomy,
    get_type_prompts,
)
from app.domain.transcription import NO_SPEECH_STATUS
from app.models import ContentItem, MediaAsset, Transcript
from app.services.storage_lifecycle import get_live_asset

# 料包默认转录上限。比拆解小：理解的材料主体是视频，转录只是辅助证据。
DEFAULT_MAX_CHARS = 24000


class UnderstandPacketError(Exception):
    """料包凑不齐（未下载 / 转录尚未完成）。调用方据此返回 409。"""


def _content_block(content: ContentItem) -> dict:
    return {
        "platform": content.platform,
        "title": content.title or "",
        "author": content.author_name or "",
        "url": content.url or "",
        "duration_sec": content.duration_sec or 0,
        "published_at": content.published_at.isoformat() if content.published_at else None,
    }


def _category_spec(db: Session, category: str) -> tuple[dict, list[dict], str]:
    """返回 ``(类型段, 维度清单, focus)``。

    维度清单里带 ``generic`` 标记：通用维度（时长、节奏等）对所有类型都问，但对外部
    要说明「不适用可以省略」，否则它会在跳舞视频上硬填一条「论点」。
    """
    from app.services.understand_service import _select_prompt

    # 复用内部选择器：它负责「未知类型归一为 other」这条逻辑，外部必须看到同一份
    # 归一结果，否则它按 other 作答、平台却按别的类型校验维度。
    resolved, label, focus, dimensions = _select_prompt(db, category)
    common_count = len(get_common_dimensions(db))
    marked: list[dict] = []
    for index, dim in enumerate(dimensions):
        if not isinstance(dim, dict) or not dim.get("key"):
            continue
        marked.append(
            {
                "key": dim["key"],
                "name": dim.get("name", ""),
                "ask": dim.get("ask", ""),
                "generic": index < common_count,
            }
        )
    taxonomy = get_taxonomy(db)
    return (
        {
            "category": resolved,
            "label": label,
            "platform_guess": category,
            "guess_differs": resolved != category,
            "available_categories": [
                {"key": key, "label": value} for key, value in taxonomy.items()
            ],
        },
        marked,
        focus,
    )


def _media_block(db: Session, asset: MediaAsset, key_id: int | None) -> dict:
    """视频本体信息 + 签名下载地址。

    没有视频文件就给空串，让调用方决定：纯图文素材本来就不该走视频理解，外部拿到
    空的 ``download_path`` 应直接放弃认领，而不是去下载一个不存在的文件。
    """
    from app.core import storage

    path = storage.resolve_asset_file(db, asset)
    size = 0
    if path:
        import os

        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
    signed = sign_media_url(asset.id, key_id=key_id) if path else None
    return {
        "download_path": signed["path"] if signed else "",
        "expires_at": signed["expires_at"] if signed else None,
        "expires_in": signed["expires_in"] if signed else 0,
        "ttl_seconds": DEFAULT_TTL_SECONDS,
        "size_bytes": size,
        "video_file": asset.video_file or "",
    }


def _transcript_block(
    db: Session, asset: MediaAsset, max_chars: int
) -> tuple[dict, str]:
    """返回 ``(transcript 段, 截断后的文本)``。

    空转录有两种完全不同的原因，必须在入口区分：
    - 转录还没完成（无文本且状态不是 done/no_speech）→ 拒绝，避免外部把「还没转写」
      误当成「视频没人声」直接交一份只看画面的报告；
    - 转录已正常结束但素材无人声/无音轨（``no_speech``，内容事实）或历史空转录
      （状态为 done）→ 允许空文本继续，提示词会明确告知外部以画面/声音为依据。
    """
    row = db.scalar(select(Transcript).where(Transcript.asset_id == asset.id))
    raw = row.full_text if row is not None else ""
    if not raw.strip() and asset.transcribe_status not in ("done", NO_SPEECH_STATUS):
        raise UnderstandPacketError("素材还没有转录，视频理解需要先完成语音转文字")
    text, meta = contract.truncate_transcript(raw, max_chars)
    return {
        "language": (row.language if row is not None else "") or "",
        "text": text,
        "truncation": meta,
    }, text


def build_packet(
    db: Session,
    asset_id: int,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    key_id: int | None = None,
) -> dict:
    """组装一条素材的理解料包。

    Raises:
        UnderstandPacketError: 素材不存在 / 未下载完成 / 缺转录（调用方映射为 409）。
    """
    asset = get_live_asset(db, asset_id)
    if asset is None:
        raise UnderstandPacketError(f"素材不存在: {asset_id}")
    if asset.download_status != "done":
        raise UnderstandPacketError("素材尚未下载完成，无法交给外部理解")
    content = db.get(ContentItem, asset.content_id)
    if content is None:
        raise UnderstandPacketError(f"素材 #{asset_id} 未关联内容（content_id={asset.content_id}）")

    transcript_block, transcript_text = _transcript_block(db, asset, max_chars)
    category_spec, dimensions, focus = _category_spec(db, content.auto_category or "other")
    evidence = evidence_class_of(category_spec["category"])
    media = _media_block(db, asset, key_id)

    # 视频取不到时必须明说：外部会照常跑模型，然后交一份「只靠转录」的理解，
    # 结果标成 done，用户看到一份没看过画面的报告却无从得知。
    notes: list[str] = []
    if not media["download_path"]:
        notes.append("本条素材没有可下载的视频文件，只能依据转录作答；不涉及的画面维度留空。")
    if not transcript_text.strip():
        notes.append(
            "本条素材没有语音转录（无人声/无音轨或转录未产出文字），"
            "请依据画面与声音表现作答，不要因缺少台词留空字段。"
        )
    if transcript_block["truncation"]["truncated"]:
        notes.append(
            f"转录已截断（原文 {transcript_block['truncation']['original_chars']} 字符，"
            f"提供前 {transcript_block['truncation']['provided_chars']} 字符）。"
        )

    return {
        "asset_id": asset_id,
        "contract_version": contract.UNDERSTAND_CONTRACT_VERSION,
        "content": _content_block(content),
        "media": media,
        "transcript": transcript_block,
        "category_spec": category_spec,
        "dimensions": dimensions,
        "evidence_class": evidence,
        "prompt": contract.build_external_prompt(
            category=category_spec["category"],
            label=category_spec["label"],
            focus=focus,
            dimensions=dimensions,
            available_categories=category_spec["available_categories"],
            transcript=transcript_text,
            evidence_class=evidence,
            note=" ".join(notes),
        ),
        "output_schema": contract.schema_description(),
        "hard_rules": contract.hard_rule_descriptions(),
        "instructions": (
            "pipeline: 下载 media.download_path → 运行 prompt → 按 output_schema 得到 JSON → "
            "POST /api/agent/understanding/{asset_id}/report 并带上 lease_token。"
            "链接过期（expires_in 秒）就重新取 packet，不要缓存。"
        ),
    }


__all__ = [
    "DEFAULT_MAX_CHARS",
    "UnderstandPacketError",
    "build_packet",
]

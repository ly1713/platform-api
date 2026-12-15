"""单篇文章导入编排：解析结果 -> ContentItem + MediaAsset + Transcript。

设计说明：文章没有音视频，复用平台的"文本本体"存储 —— 正文写入 Transcript.full_text，
这样 AI 分析（handle_analyze 读 transcript）与导出（/api/assets/export）零改动即支持文章。
download_status 置 done 表示"无需下载"（文章的抓取就是它自己的下载）。
"""
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.storage import render_subdir
from app.models import MediaAsset, PlatformAccount, Transcript
from app.modules import article_import
from app.services import content_service

logger = logging.getLogger("platform.import_service")


def _system_owner(db: Session, platform: str) -> PlatformAccount:
    """无明确账号归属的导入使用每平台一个隐藏系统账号，保证 content.account_id 非空。"""
    owner = db.scalar(
        select(PlatformAccount).where(
            PlatformAccount.platform == platform,
            PlatformAccount.is_system.is_(True),
        )
    )
    if owner is None:
        owner = PlatformAccount(
            platform=platform,
            display_name="系统导入",
            external_id="__system_import__",
            credential_kind="system",
            status="active",
            is_system=True,
        )
        db.add(owner)
        db.flush()
    return owner


async def import_wechat_article(
    db: Session, url: str, account_id: int | None = None
) -> tuple[MediaAsset, bool]:
    """导入单篇公众号文章，返回 (MediaAsset, 是否新建素材)。幂等：同 external_id 复用。"""
    owner = db.get(PlatformAccount, account_id) if account_id is not None else None
    if owner is not None and (owner.is_system or owner.status == "deleted"):
        raise ValueError("指定账号已停用、系统账号或不可用")
    if owner is None:
        owner = _system_owner(db, "wechat_mp")
    owner_id = owner.id
    item = await article_import.fetch_article(url)

    content, _content_created = content_service.ingest(
        db,
        platform="wechat_mp",
        external_id=item["external_id"],
        account_id=owner_id,
        source_kind="import",
        source_id=None,
        item={
            **item,
            "content_type": "article",
            "extra": {"html": item["html"]},
        },
    )

    asset = content_service.live_asset_for_content(db, content.id)
    if asset is not None:
        return asset, False

    asset, _asset_created = content_service.ensure_asset(
        db,
        content,
        download_status="done",  # 文章的抓取即下载
        transcribe_status="done",  # 正文已在 transcript，无需转录
        analyze_status="",
        relative_path=render_subdir(
            "{platform}/{creator}/{date}/{content_id}",
            platform="wechat_mp",
            creator=item["author_name"],
            date=item["published_at"] or content.created_at,
            content_id=item["external_id"],
        ),
    )
    db.add(
        Transcript(
            asset_id=asset.id,
            language="zh",
            model="wechat_article",
            segments=[],
            full_text=item["text"],
        )
    )
    db.flush()
    # 下游登记：分析任务（有模型就排、没模型标 skipped）+ 语义索引（配了嵌入模型才排）。
    content_service.register_downstream(db, asset)
    db.commit()
    db.refresh(asset)
    logger.info("文章已入库 asset_id=%s title=%s", asset.id, item["title"])
    return asset, True

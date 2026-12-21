"""任务处理器：按 job_type 分发。

- download：yt-dlp 下载视频到 storage_root + relative_path，抽音频备转录。
- transcribe：faster-whisper 转录音频/视频，写 transcript。
- analyze：调外部大模型对转录全文做摘要/标签，写 analysis_result。
- sync：执行一次订阅同步（也可由调度器直接调）。
- crawl：执行一次关键词采集。

每个 handler 形如 async def(db, payload) -> None，抛异常即视为失败（runner 负责重试）。
真实下载/转录需要有效凭证与本地依赖（ffmpeg/whisper 模型），缺失时抛出可读错误。
"""

import asyncio
import logging
import random
from datetime import datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import events, queue
from app.domain.download import DOWNLOAD_ERR_AUTH, DOWNLOAD_ERR_NO_URL, DOWNLOAD_ERR_RATE_LIMITED
from app.domain.jobs import JobOutcome, PartResult, RetryClass
from app.domain.workflow import SKIP_REASON_NOT_VIDEO
from app.modules.media_naming import build_media_filename, sanitize_component
from app.services.asset_state import commit_asset_outputs
from app.core.storage import (
    StorageUnavailable,
    render_subdir,
    resolve_account_root,
    resolve_asset_dir,
    resolve_asset_file_path,
)
from app.models import (
    AiModel,
    AnalysisResult,
    ContentItem,
    MediaAsset,
    PlatformAccount,
    StorageRoot,
    Subscription,
    Transcript,
)
from app.modules import media_download

logger = logging.getLogger("platform.worker.handlers")

# 未指定子目录模板时的兜底（内容 ID 段保证同目录不重名）。
_DEFAULT_SUBDIR = "{platform}/{account}/{creator}/{date}/{content_id}"

# 下载串行化 + 间隔：批量同步一次会入队几十条下载，密集打 CDN 很容易触发限流。
# 用一个进程级锁把下载排成队列，并在相邻两次之间留出随机间隔（照抄抖小云下载循环里的
# Task.Delay，且抖小云整条下载 job 是 [DisallowConcurrentExecution] 串行跑的）。
_download_gate = asyncio.Lock()
_last_download_at: float = 0.0


async def _await_download_slot(gap_seconds: float | None = None) -> None:
    """获取下载槽位：与上一次下载至少相隔 ``gap_seconds`` 秒。

    ``gap_seconds`` 由调用方按设置页的随机区间抽样传入（照抄抖小云下载循环里的
    ``Task.Delay(random.Next(1,4)*1000)``）；未传时回退到旧的固定 gap+抖动配置。
    """
    from app.config import settings

    global _last_download_at
    async with _download_gate:
        if gap_seconds is None:
            gap = max(0.0, float(getattr(settings, "download_min_gap_seconds", 2.0)))
            jitter = max(0.0, float(getattr(settings, "download_jitter_seconds", 3.0)))
            gap_seconds = gap + random.uniform(0, jitter)
        wait = 0.0
        if _last_download_at:
            elapsed = asyncio.get_running_loop().time() - _last_download_at
            wait = float(gap_seconds) - elapsed
        if wait > 0:
            await asyncio.sleep(wait)
        _last_download_at = asyncio.get_running_loop().time()


def _account_segment(account) -> str:
    """账号目录段：优先用可读的显示名，退回平台账号 ID。"""
    if account is None:
        return ""
    name = (getattr(account, "display_name", "") or "").strip()
    if name:
        return name
    return f"account-{account.id}"


def _subscription_for_content(db: Session, content: ContentItem) -> Subscription | None:
    if content.source_kind == "subscription" and content.source_id:
        return db.get(Subscription, content.source_id)
    return None


def _account_subdir_template(db: Session, content: ContentItem) -> str:
    """取内容所属订阅的子目录模板；采集/无订阅内容用默认模板。"""
    sub = _subscription_for_content(db, content)
    if sub is not None and (sub.subdir_template or "").strip():
        return sub.subdir_template
    return _DEFAULT_SUBDIR


def _download_output_name(content: ContentItem, fallback_url: str) -> str:
    """下载文件名：``标题_内容ID``（唯一实现：``media_naming.build_media_filename``）。

    带内容 ID 才能保证：同名不同视频不互相覆盖；标题变了也还能对上同一条素材。
    长度预算由 ``media_naming`` 统一按 UTF-8 字节分配，后缀（内容 ID / 分P）优先保留。
    """
    title = content.title or ""
    cid = content.external_id or ""
    if not str(title).strip() and not str(cid).strip():
        # 标题和 ID 都没有（老数据）：退回 URL 作为主名。
        return build_media_filename(sanitize_component(fallback_url, fallback="video"))
    return build_media_filename(title, cid=cid)


async def _download_content(content: ContentItem, target_dir, cookie: str, policy=None):
    """按平台选择下载方式。

    - 抖音：抓取时已存 play_addr 直链 → 带 Cookie 直连下载（照抄抖小云，
      不依赖 yt-dlp；页面下载要 fresh cookies，很脆）。
    - B站：view + playurl 取 DASH 视频/音频流 → 多 CDN 轮换 + Range 分片并行
      + ffmpeg 合并（照抄 bili-sync）。**不用 yt-dlp**：B站对 yt-dlp 直接 412 风控。
    - 其它平台 / 老数据：回退 yt-dlp。
    """
    from app.domain.download import DownloadPolicy

    if policy is None:
        policy = DownloadPolicy()
    if content.platform == "douyin":
        extra = content.extra or {}
        direct = str(extra.get("download_url") or "")
        if direct:
            if policy.max_height is not None:
                # Prefer a bounded mirror when the source payload exposes one;
                # otherwise the signed default URL is still the only executable
                # choice and the policy remains an upper-bound hint.
                mirrors = [
                    str(u) for u in (extra.get("download_urls") or [])
                    if isinstance(u, str) and _douyin_url_height(u) <= policy.max_height
                ]
            else:
                mirrors = [str(u) for u in (extra.get("download_urls") or []) if isinstance(u, str)]
            # 抖音直链带签名会过期/被限流：失败时轮换同一视频的其它镜像（照抄抖小云）。
            return await media_download.download_direct(
                direct, target_dir, cookie=cookie, mirror_urls=mirrors,
                name=_download_output_name(content, content.url),
            )
        # 老数据没有直链：按 BV/aweme 号现取一次
        kwargs = {"audio_only": policy.audio_only, "cookie": cookie}
        if policy.max_height is not None:
            kwargs["max_height"] = policy.max_height
        return await media_download.download(content.url, target_dir, **kwargs)

    if content.platform == "bilibili":
        # 用 Cookie 解析 DASH；B站 CDN 只需 UA+Referer，Cookie 用于身份/高清晰度。
        bvid = str(content.external_id or "")
        if not bvid and "/video/" in (content.url or ""):
            bvid = content.url.rsplit("/video/", 1)[-1].split("/")[0]
        from app.modules.platform_http import PlatformAuthError, PlatformRateLimitError

        try:
            resolved = await _resolve_bili_urls(cookie=cookie, bvid=bvid, max_height=policy.max_height)
        except (PlatformAuthError, PlatformRateLimitError):
            # 登录失效/风控必须让上层看见并标记账号，不能被 yt-dlp 回退吞掉。
            raise
        except Exception as exc:  # noqa: BLE001 其它解析失败回退 yt-dlp，别让整条链路断
            logger.warning("B站 playurl 解析失败（%s），回退 yt-dlp：%s", bvid, exc)
            resolved = None
        if resolved:
            return await _download_bili_pages(content, cookie, resolved, target_dir)
        kwargs = {"audio_only": policy.audio_only, "cookie": cookie}
        if policy.max_height is not None:
            kwargs["max_height"] = policy.max_height
        return await media_download.download(content.url, target_dir, **kwargs)

    # 其它平台（YouTube / X / Reddit 等）：统一走 yt-dlp，按平台选代理与 Cookie。
    kwargs = {
        "audio_only": policy.audio_only,
        "cookie": cookie,
        "platform": content.platform,
    }
    if policy.max_height is not None:
        kwargs["max_height"] = policy.max_height
    return await media_download.download(content.url, target_dir, **kwargs)


async def _download_bili_pages(content: ContentItem, cookie: str, resolved: dict, target_dir) -> object:
    """按分P下载：单P行为不变；多P每集单独命名 + 各自字幕/弹幕/NFO。

    返回 DownloadResult（video_file 指向第一个分P产物，兼容既有状态判断）。
    """
    pages = resolved.get("pages") or [{
        "cid": resolved.get("cid"), "page": 1, "part": "",
        "video": resolved["video"], "audio": resolved.get("audio") or [],
    }]
    multi = len(pages) > 1
    parts: list[PartResult] = []
    first_ok: media_download.DownloadResult | None = None
    failures: list[str] = []
    target_root = Path(target_dir)
    for idx, page in enumerate(pages, start=1):
        if multi:
            page_title = page.get("part") or f"P{page.get('page') or idx}"
            # 分P命名交给唯一实现：后缀（编号/分P标题/内容ID）优先保留，
            # 长标题只吃剩余预算，不会把内容 ID 或分P标题挤掉导致互相覆盖。
            name = build_media_filename(
                content.title or "",
                cid=content.external_id or "",
                part=f"{idx:02d}",
                part_title=page_title,
            )
            part_key = f"p{idx:02d}"
        else:
            name = _download_output_name(content, content.url)
            part_key = "p01"
        # 断点续跑：上一次尝试已经完整下载过的分P（文件非空）不重新下载，
        # 只补失败的那几P，避免一个 50P 合集反复从头拉。
        existing = _existing_bili_page(target_root, name)
        if existing is not None:
            outputs = {"video_file": existing.name}
            parts.append(PartResult(key=part_key, ok=True, outputs=outputs))
            if first_ok is None:
                first_ok = media_download.DownloadResult(
                    ok=True, video_file=existing.name, message="已存在，跳过"
                )
            continue
        if page.get("resolve_error") or not page.get("video"):
            message = str(page.get("resolve_error") or "没有可用的视频地址")
            failures.append(f"{part_key}: {message}")
            parts.append(
                PartResult(
                    key=part_key,
                    ok=False,
                    error=message,
                    code=page.get("resolve_error_code") or DOWNLOAD_ERR_NO_URL,
                    retryable=bool(page.get("resolve_retryable", False)),
                )
            )
            continue
        result = await media_download.download_dash(
            page["video"], page.get("audio") or [], target_dir, name, cookie=cookie
        )
        if result.ok:
            await _write_bili_extras(content, cookie, page, target_dir, name=name)
            parts.append(
                PartResult(
                    key=part_key,
                    ok=True,
                    outputs={
                        "video_file": result.video_file,
                        "audio_file": result.audio_file,
                    },
                )
            )
            if first_ok is None:
                first_ok = result
        else:
            message = result.message or "下载失败"
            failures.append(f"{part_key}: {message}")
            parts.append(
                PartResult(
                    key=part_key,
                    ok=False,
                    error=message,
                    code=result.error_code,
                    retryable=result.retryable,
                )
            )
    if failures:
        failed_parts = [part for part in parts if not part.ok]
        return media_download.DownloadResult(
            ok=False,
            video_file=first_ok.video_file if first_ok is not None else "",
            audio_file=first_ok.audio_file if first_ok is not None else "",
            message="；".join(failures),
            parts=parts,
            error_code=next((p.code for p in failed_parts if p.code), "download_failed"),
            retryable=any(p.retryable for p in failed_parts),
        )
    if first_ok is None:
        return media_download.DownloadResult(ok=False, message="没有可下载的分P", parts=parts)
    return media_download.DownloadResult(
        ok=True,
        video_file=first_ok.video_file,
        audio_file=first_ok.audio_file,
        message=first_ok.message,
        parts=parts,
    )


def _existing_bili_page(target_root: Path, name: str) -> Path | None:
    """该分P的既有产物（非空 mp4）；没有返回 None。"""
    safe = sanitize_component(name, fallback="video")
    candidate = target_root / f"{safe}.mp4"
    try:
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    except OSError:
        return None
    return None


def _douyin_url_height(url: str) -> int:
    """Parse a bounded height from common play URL query parameters."""
    import re

    match = re.search(r"(?:ratio|height|resolution)=(\\d{3,4})p?", url or "", re.IGNORECASE)
    return int(match.group(1)) if match else 0


async def _resolve_bili_urls(*, cookie: str, bvid: str, max_height: int | None = None):
    """把 cookie 串还原成适配器需要的 credential dict，再解析 DASH 地址。"""
    from app.modules import bilibili as bili_module

    cred: dict = {}
    for part in (cookie or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k in ("SESSDATA", "bili_jct", "buvid3", "DedeUserID", "ac_time_value"):
            cred[k.lower() if k != "DedeUserID" else "dedeuserid"] = v.strip()
    return await bili_module.resolve_play_urls(cred, bvid, max_height=max_height)


async def _write_bili_extras(content: ContentItem, cookie: str, resolved: dict, target_dir,
                             name: str | None = None) -> None:
    """B站下载成功后补齐字幕/弹幕/NFO（对齐 bili-sync 的媒体库体验）。

    属于增强项：任一失败只记日志，绝不翻转已完成的下载状态。
    """
    from app.modules import bili_extras

    bvid = str(content.external_id or "")
    cid = resolved.get("cid")
    if not bvid or not cid:
        return
    cred: dict = {}
    for part in (cookie or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k in ("SESSDATA", "bili_jct", "buvid3", "DedeUserID", "ac_time_value"):
            cred[k.lower() if k != "DedeUserID" else "dedeuserid"] = v.strip()
    try:
        await bili_extras.fetch_subtitles(cred, bvid, int(cid), target_dir, stem=name)
    except Exception:  # noqa: BLE001 增强项失败不翻转下载
        logger.warning("B站字幕抓取失败 %s，已忽略", bvid, exc_info=True)
    try:
        await bili_extras.fetch_danmaku(
            cred, bvid, int(cid), resolved.get("duration") or content.duration_sec or 0,
            target_dir, stem=name,
        )
    except Exception:  # noqa: BLE001
        logger.warning("B站弹幕抓取失败 %s，已忽略", bvid, exc_info=True)
    try:
        published = content.published_at.isoformat() if content.published_at else None
        bili_extras.write_nfo(
            target_dir,
            name or bvid,
            bvid=bvid,
            title=content.title or bvid,
            author=content.author_name or "",
            published_at=published,
        )
    except Exception:  # noqa: BLE001
        logger.warning("B站 NFO 写入失败 %s，已忽略", bvid, exc_info=True)


async def handle_download(db: Session, payload: dict) -> JobOutcome:
    asset_id = payload["asset_id"]
    asset = db.get(MediaAsset, asset_id)
    if asset is None:
        return JobOutcome.failure(f"素材 #{asset_id} 不存在", retry=RetryClass.NEVER, code="asset_missing")
    if asset.deleted_at is not None:
        return JobOutcome.success()
    content = db.get(ContentItem, asset.content_id)
    if content is None or not content.url:
        # 内容缺失/没有可下载 URL 是数据事实，重试同一素材不会变好：直接确定失败，
        # 不占用重试额度，也不把素材留在「下载中」。
        message = "内容缺少可下载 URL"
        asset.download_status = "error"
        asset.error = message
        events.publish("asset_status", {"asset_id": asset_id, "download": "error"}, db=db)
        db.commit()
        return JobOutcome.failure(message, retry=RetryClass.NEVER, code="content_missing")
    if (content.content_type or "video").strip().lower() != "video":
        # 文章等非视频内容没有可下载的视频本体；不建失败任务，也不反复重试。
        # 文章导入时 download_status 已经是 done（抓取即下载），迟到的下载任务
        # 不能把它降级成 skipped。
        if asset.download_status == "done":
            return JobOutcome.success()
        if asset.download_status != "skipped":
            asset.download_status = "skipped"
            asset.error = ""
            events.publish("asset_status", {"asset_id": asset_id, "download": "skipped"}, db=db)
            db.commit()
        return JobOutcome.success(skip_reason=SKIP_REASON_NOT_VIDEO)

    asset.download_status = "downloading"
    events.publish("asset_status", {"asset_id": asset_id, "download": "downloading"}, db=db)
    db.commit()

    # 计算保存目录：根目录优先取订阅级覆盖，其次账号绑定，最后默认根 + 订阅子目录模板。
    account = db.get(PlatformAccount, content.account_id)
    sub = _subscription_for_content(db, content)
    root = None
    if sub is not None and sub.storage_root_id is not None:
        root = db.get(StorageRoot, sub.storage_root_id)
    if root is None:
        root = resolve_account_root(db, account)
    if asset.storage_root_id is None and root is not None:
        asset.storage_root_id = root.id
    template = _account_subdir_template(db, content)
    rel = asset.relative_path or render_subdir(
        template,
        platform=content.platform,
        account=_account_segment(account),
        creator=content.author_name,
        date=content.published_at or content.created_at,
        content_id=content.external_id,
    )
    asset.relative_path = rel
    try:
        target_dir = resolve_asset_dir(db, asset)
    except StorageUnavailable as exc:
        message = str(exc)
        asset.download_status = "error"
        asset.error = message[:500]
        events.publish("asset_status", {"asset_id": asset_id, "download": "error"}, db=db)
        db.commit()
        return JobOutcome.failure(message, retry=RetryClass.NEVER, code="storage_unavailable")

    # 下载策略按平台分派（见 _download_content）：
    # 抖音走 play_addr 直链 + Cookie（照抄抖小云），B站走 playurl DASH + ffmpeg（照抄 bili-sync）。
    cookie = _content_cookie(db, content)
    if account is not None:
        from app.core import search_guard

        remain = search_guard.active_cooldown_remaining(db, content.platform, account.id)
        if remain > 0:
            message = f"平台风控冷却中，约 {max(1, remain // 60)} 分钟后重试下载"
            asset.download_status = "error"
            asset.error = message[:500]
            events.publish("asset_status", {"asset_id": asset_id, "download": "error"}, db=db)
            db.commit()
            return JobOutcome.failure(
                message,
                retry=RetryClass.RISK_COOLDOWN,
                code="download_cooling",
                retry_after_seconds=remain,
            )
    # 节流：所有下载共用一条串行通道 + 最小间隔，避免批量同步打爆 CDN 触发限流。
    # 相邻下载随机等待：从设置页配置的区间抽样（每个下载任务各抽一次）。
    from app.core.sync_settings import get_sync_settings, pick_download_gap_seconds

    await _await_download_slot(pick_download_gap_seconds(get_sync_settings(db)))
    from app.domain.download import DownloadPolicy

    quality = str(payload.get("quality") or (sub.download_quality if sub is not None else "best"))
    policy = DownloadPolicy(quality)
    try:
        policy.validate_for(content.platform)
    except ValueError as exc:
        asset.download_status = "error"
        asset.error = str(exc)[:500]
        events.publish("asset_status", {"asset_id": asset_id, "download": "error"}, db=db)
        db.commit()
        return JobOutcome.failure(str(exc), retry=RetryClass.NEVER, code="download_policy")
    from app.modules.platform_http import PlatformAuthError, PlatformRateLimitError

    try:
        result = await _download_content(content, target_dir, cookie, policy=policy)
    except PlatformAuthError as exc:
        _mark_content_account_expired(db, content, exc)
        message = str(exc)
        asset.download_status = "error"
        asset.error = message[:500]
        events.publish("asset_status", {"asset_id": asset_id, "download": "error"}, db=db)
        db.commit()
        return JobOutcome.failure(message, retry=RetryClass.NEVER, code="download_auth")
    except PlatformRateLimitError as exc:
        from app.core import search_guard

        message = str(exc)
        remain = search_guard.record_risk_cooldown(
            db,
            content.platform,
            content.account_id,
            op="download",
            kind=search_guard.classify_search_failure(exc),
        )
        asset.download_status = "error"
        asset.error = message[:500]
        events.publish("asset_status", {"asset_id": asset_id, "download": "error"}, db=db)
        db.commit()
        return JobOutcome.failure(
            message,
            retry=RetryClass.RISK_COOLDOWN,
            code="download_rate_limited",
            retry_after_seconds=max(1, remain),
        )
    except StorageUnavailable as exc:
        message = str(exc)
        asset.download_status = "error"
        asset.error = message[:500]
        events.publish("asset_status", {"asset_id": asset_id, "download": "error"}, db=db)
        db.commit()
        return JobOutcome.failure(message, retry=RetryClass.NEVER, code="storage_unavailable")
    except ValueError as exc:
        asset.download_status = "error"
        asset.error = str(exc)[:500]
        events.publish("asset_status", {"asset_id": asset_id, "download": "error"}, db=db)
        db.commit()
        return JobOutcome.failure(str(exc), retry=RetryClass.NEVER, code="download_policy")
    # download() 返回 DownloadResult(dataclass)，不是 dict —— 这里必须属性访问。
    if not result.ok:
        # 下载失败别谎报 done，也**绝不能**把 video_file/audio_file 写回素材：
        # 重新下载失败时 DownloadResult 的这两个字段是空串，旧代码在判 ok 之前
        # 就赋值，会把原本可播放的文件清空，素材变成「有记录没文件」的空壳。
        asset.download_status = "error"
        asset.error = (result.message or "下载失败")[:500]
        events.publish("asset_status", {"asset_id": asset_id, "download": "error"}, db=db)
        db.commit()
        code = result.error_code or "download_failed"
        retry_after: int | None = None
        if code == DOWNLOAD_ERR_RATE_LIMITED:
            from app.core import search_guard

            retry = RetryClass.RISK_COOLDOWN
            retry_after = max(
                1,
                search_guard.record_risk_cooldown(
                    db,
                    content.platform,
                    content.account_id,
                    op="download",
                    kind="rate_limit",
                ),
            )
            db.commit()
        elif not result.retryable or code == DOWNLOAD_ERR_AUTH:
            retry = RetryClass.NEVER
        else:
            retry = RetryClass.BACKOFF
        return JobOutcome.failure(
            result.message or "下载失败",
            retry=retry,
            code=code,
            parts=tuple(getattr(result, "parts", ()) or ()),
            retry_after_seconds=retry_after,
        )
    outputs = {"video_file": result.video_file, "audio_file": result.audio_file}
    # 文件输出只从这一处在成功时落库（直接调 handler 的测试也立刻可见）。
    commit_asset_outputs(db, asset_id, outputs, commit=True)
    asset.download_status = "done"
    asset.error = ""
    events.publish("asset_status", {"asset_id": asset_id, "download": "done"}, db=db)
    db.commit()
    # 下载完成后按动态热度门控自动决定是否升级到高级档（设计 §6.1）。采集/同步时素材尚未
    # 下载完，门控只对已下载素材生效，故真正的自动分档在此触发。失败不得翻转下载成功状态。
    from app.core.process_settings import get_process_settings
    from app.services.auto_process import enqueue_auto_process
    from app.services.process_gate import enqueue_process_jobs

    settings = get_process_settings(db)
    try:
        enqueue_process_jobs(db, [content], settings=settings)
    except Exception:  # noqa: BLE001 分档加工是增强项，失败不得翻转已完成的下载
        db.rollback()
        logger.exception("素材 #%s 下载后分档入队失败，已忽略", asset_id)
    # 显式自动转录 / 自动分析（订阅级或全局默认）：绕过热度门控直接入队。
    try:
        enqueue_auto_process(db, asset, content, settings)
        db.commit()
    except Exception:  # noqa: BLE001 自动加工是增强项，失败不得翻转已完成的下载
        db.rollback()
        logger.exception("素材 #%s 自动加工入队失败，已忽略", asset_id)
    # 自动加工统一注册到内容工作流。下载只负责登记依赖与放行就绪步骤，不再把
    # 转录/理解/拆解同时抢跑；爆款命中仍由 auto_breakdown 的纯判定函数决定。
    try:
        from app.services.auto_breakdown import enqueue_auto_breakdown

        enqueue_auto_breakdown(db, asset, content, settings=settings)
    except Exception:  # noqa: BLE001 自动拆解是增强项，失败不得翻转已完成的下载
        db.rollback()
        logger.exception("素材 #%s 自动爆款拆解入队失败，已忽略", asset_id)
    return JobOutcome.success(
        outputs=outputs, parts=tuple(getattr(result, "parts", ()) or ())
    )


async def handle_transcribe(db: Session, payload: dict) -> JobOutcome:
    from app.domain.transcription import NO_SPEECH_STATUS, SKIP_REASON_NO_SPEECH
    from app.modules import transcription

    asset_id = payload["asset_id"]
    asset = db.get(MediaAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        return JobOutcome.success()
    content = db.get(ContentItem, asset.content_id)
    if content is not None and (content.content_type or "video").strip().lower() != "video":
        # 文章正文已经作为 Transcript 存在，transcribe_status=done；迟到的转录
        # 任务不能把完成状态改写成 skipped，否则详情页会误以为正文被清掉。
        if asset.transcribe_status == "done":
            return JobOutcome.success()
        if asset.transcribe_status != "skipped":
            asset.transcribe_status = "skipped"
            asset.error = ""
            events.publish("asset_status", {"asset_id": asset_id, "transcribe": "skipped"}, db=db)
            db.commit()
        return JobOutcome.success(skip_reason=SKIP_REASON_NOT_VIDEO)

    def _fail(message: str, code: str) -> JobOutcome:
        """确定性转录失败：不重试（重试同一素材状态不会变好），如实投影到素材。"""
        asset.transcribe_status = "error"
        asset.error = message[:500]
        events.publish("asset_status", {"asset_id": asset_id, "transcribe": "error"}, db=db)
        db.commit()
        return JobOutcome.failure(message, retry=RetryClass.NEVER, code=code)

    if asset.download_status != "done":
        return _fail("素材尚未下载完成，无法转录", "transcribe_not_ready")
    try:
        media_path = resolve_asset_dir(db, asset)
    except StorageUnavailable as exc:
        return _fail(str(exc), "storage_unavailable")
    audio = asset.audio_file or asset.video_file
    if not audio:
        return _fail("素材没有可转录的音视频文件", "transcribe_no_media")
    try:
        full_media = resolve_asset_file_path(media_path, audio, label="转录文件名")
    except ValueError as exc:
        return _fail(f"素材音视频路径不安全：{exc}", "transcribe_unsafe_path")

    asset.transcribe_status = "transcribing"
    events.publish("asset_status", {"asset_id": asset_id, "transcribe": "transcribing"}, db=db)
    db.commit()

    try:
        result = await transcription.transcribe(full_media, payload.get("options", {}))
    except FileNotFoundError as exc:
        return _fail(str(exc), "transcribe_file_missing")

    no_speech = bool(result.get("no_speech"))
    skip_reason = (
        str(result.get("no_speech_reason") or SKIP_REASON_NO_SPEECH)
        if no_speech
        else ""
    )
    existing = db.query(Transcript).filter(Transcript.asset_id == asset_id).first()
    if existing is None:
        existing = Transcript(asset_id=asset_id)
        db.add(existing)
    existing.language = result["language"]
    existing.model = result["model"]
    existing.segments = result["segments"]
    existing.full_text = result["full_text"]
    # 无音轨 / 无人声是内容事实，不是转录失败：状态单独记为 no_speech，
    # 让工作流跳过下游步骤，不重试、不产生告警。
    transcribe_status = NO_SPEECH_STATUS if no_speech else "done"
    asset.transcribe_status = transcribe_status
    # 记录「普通」档：转录即 basic。不得把高级（视频理解）降级回 basic。
    if asset.process_tier != "advanced":
        asset.process_tier = "basic"
    asset.error = ""
    events.publish(
        "asset_status", {"asset_id": asset_id, "transcribe": transcribe_status}, db=db
    )
    # 转录是「这条素材的文字变多了」的主要来源，向量的文字指纹因此过期。
    # 配了嵌入模型就顺手排一次重建（force 不需要：指纹不等自然重建）；
    # 没配则什么都不发生——这是用户的明确选择，不是失败。
    from app.services import semantic_search

    semantic_search.enqueue_asset_index(db, [asset_id])
    db.commit()
    if no_speech:
        logger.info("素材 #%s 无人声（%s），转录步骤按内容事实跳过", asset_id, skip_reason)
        return JobOutcome.success(skip_reason=skip_reason)
    # 下游 analyze / understand / breakdown 由 runner 在转录 job 的 success
    # 终态统一放行；handler 不再维护一套并行的链式触发。
    return JobOutcome.success()


async def handle_analyze(db: Session, payload: dict, job=None) -> JobOutcome:
    from app.modules import analysis
    from app.services.model_access_service import ModelCallError

    asset_id = payload["asset_id"]
    asset = db.get(MediaAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        return JobOutcome.success()
    transcript = db.query(Transcript).filter(Transcript.asset_id == asset_id).first()
    if transcript is None or not (transcript.full_text or "").strip():
        # 没有可分析的文本是素材本身的内容事实（例如纯音乐/无人声），不是
        # 运行故障：按跳过结算，不重试也不触发告警。
        return JobOutcome.success(skip_reason="empty_transcript")

    asset.analyze_status = "analyzing"
    db.commit()

    content = db.get(ContentItem, asset.content_id)
    from app.services.model_access_service import ModelAccessService

    async def call_model(*, request, parse_result, **kwargs):
        return await ModelAccessService().call_with_fallback(
            db,
            work_type="text_analysis",
            operation="analyze",
            request=request,
            parse_result=parse_result,
            validate_result=kwargs.get("validate_result"),
            asset_id=asset_id,
            job_id=kwargs.get("job_id") or (job.id if job is not None else None),
        )

    try:
        result = await analysis.analyze(
            title=content.title if content else "",
            full_text=transcript.full_text,
            call_model=call_model,
        )
    except ModelCallError as exc:
        # Deterministic failures (missing/disabled assignments, capability
        # mismatches, invalid JSON, auth/bad request) need a user change, not
        # three automatic retries and three operational alerts. Transient
        # network/timeout/5xx failures still propagate for normal retry.
        if not exc.retryable:
            raise queue.NonRetryableJobError(str(exc)) from exc
        raise

    existing = db.query(AnalysisResult).filter(AnalysisResult.asset_id == asset_id).first()
    if existing is None:
        existing = AnalysisResult(asset_id=asset_id)
        db.add(existing)
    existing.summary = result["summary"]
    existing.tags = result["tags"]
    existing.model = result["model"]
    if result.get("routing"):
        existing.routing = {"text_analysis": result["routing"]}
    asset.analyze_status = "done"
    asset.error = ""
    events.publish("asset_status", {"asset_id": asset_id, "analyze": "done"}, db=db)
    db.commit()
    return JobOutcome.success()


async def handle_sync(db: Session, payload: dict, job=None) -> JobOutcome:
    from app.domain.runs import (
        AUTH_EXPIRED_ERROR_PREFIX,
        RATE_LIMIT_ERROR_PREFIX,
        RUN_SKIPPED,
        RUN_SUCCESS,
    )
    from app.models import Subscription
    from app.services.sync_service import run_subscription_sync

    sub = db.get(Subscription, payload["subscription_id"])
    if sub is None:
        # 队列里的旧任务指向已物理删除的订阅：确定性跳过，不重试不告警。
        return JobOutcome.success(skip_reason="订阅不存在")
    run = await run_subscription_sync(
        db,
        sub,
        force=bool(payload.get("force", False)),
        job_id=job.id if job is not None else None,
    )
    if run.status == RUN_SKIPPED:
        # 平台按配置/事实选择不做（账号未启用、未录凭证、来源不支持等）。
        return JobOutcome.success(skip_reason=(run.error or "订阅同步已跳过")[:64])
    if run.status != RUN_SUCCESS:
        message = run.error or "订阅同步失败"
        if message.startswith(AUTH_EXPIRED_ERROR_PREFIX):
            return JobOutcome.failure(message, retry=RetryClass.NEVER, code="sync_auth")
        if message.startswith(RATE_LIMIT_ERROR_PREFIX):
            from app.core import search_guard

            remain = search_guard.active_cooldown_remaining(db, sub.platform, sub.account_id)
            return JobOutcome.failure(
                message,
                retry=RetryClass.RISK_COOLDOWN,
                code="sync_rate_limited",
                retry_after_seconds=remain or None,
            )
        return JobOutcome.failure(message, code="sync_failed")
    return JobOutcome.success()


async def handle_crawl(db: Session, payload: dict, job=None) -> JobOutcome:
    from app.domain.runs import (
        AUTH_EXPIRED_ERROR_PREFIX,
        RATE_LIMIT_ERROR_PREFIX,
        RUN_SKIPPED,
        RUN_SUCCESS,
    )
    from app.services.crawl_service import run_crawl_task

    try:
        run = await run_crawl_task(
            db, payload["task_id"], job_id=job.id if job is not None else None
        )
    except ValueError as exc:
        # 任务在排队后被删除，或平台本身不支持采集：确定性事实，跳过而不是重试。
        return JobOutcome.success(skip_reason=str(exc)[:64] or "采集任务已失效")
    if run.status == RUN_SKIPPED:
        return JobOutcome.success(skip_reason=(run.error or "关键词采集已跳过")[:64])
    if run.status != RUN_SUCCESS:
        message = run.error or "关键词采集失败"
        if message.startswith(AUTH_EXPIRED_ERROR_PREFIX):
            return JobOutcome.failure(message, retry=RetryClass.NEVER, code="crawl_auth")
        if message.startswith(RATE_LIMIT_ERROR_PREFIX):
            from app.core import search_guard
            from app.models import CrawlTask

            task = db.get(CrawlTask, payload["task_id"])
            remain = (
                search_guard.active_cooldown_remaining(
                    db, task.platform, getattr(run, "account_id", None)
                )
                if task is not None
                else 0
            )
            return JobOutcome.failure(
                message,
                retry=RetryClass.RISK_COOLDOWN,
                code="crawl_rate_limited",
                retry_after_seconds=remain or None,
            )
        return JobOutcome.failure(message, code="crawl_failed")
    return JobOutcome.success()


def _content_account(db: Session, content: ContentItem):
    """内容所属且当前可调用的账号；不可用（系统/过期/沉默期）返回 None。"""
    from app.models import PlatformAccount
    from app.services.account_state import is_callable

    account = db.get(PlatformAccount, content.account_id)
    return account if is_callable(account) else None


def _content_cookie(db: Session, content: ContentItem) -> str:
    """取内容所属账号的 cookie；账号不可调用（系统/过期/沉默期）/无凭证返回空。"""
    from app.services.crawl_service import _account_cookie

    account = _content_account(db, content)
    if account is None:
        return ""
    return _account_cookie(account)


def _mark_content_account_expired(db: Session, content: ContentItem, exc: Exception) -> None:
    """内容所属账号被平台判定登录态失效：标 expired，后续调用在源头被拦截。"""
    account = db.get(PlatformAccount, content.account_id)
    if account is None or account.is_system:
        return
    account.status = "expired"
    account.status_message = str(exc)[:512]
    account.last_checked_at = datetime.utcnow()
    db.commit()


def _content_credential(db: Session, content: ContentItem) -> dict:
    """取内容所属账号的凭证明文 dict（分字段凭证平台用）；系统账号/无凭证返回空 dict。"""
    from app.services.crawl_service import _account_credential

    account = db.get(PlatformAccount, content.account_id)
    if account is None or account.is_system or account.status != "active":
        return {}
    return _account_credential(account)


def _ts_to_dt(ts) -> datetime | None:
    try:
        return datetime.utcfromtimestamp(int(ts)) if ts else None
    except (TypeError, ValueError):
        return None


async def handle_fetch_comments(db: Session, payload: dict) -> JobOutcome:
    """抓作品一级评论：复用账号 cookie，幂等写库 + state。

    适配器只在「平台成功响应且确实没有评论」时返回 []；风控/登录失效/信封错误
    都抛 PlatformError。因此空结果可以安全写 state，不再出现「空结果永远重抓」。
    """
    from app.core.comment_settings import get_comment_settings
    from app.models import Comment, CommentFetchState, ContentItem
    from app.modules import crawler
    from app.modules.platform_http import (
        PlatformApiError,
        PlatformAuthError,
        PlatformRateLimitError,
    )
    from app.services.comment_gate import COMMENT_PLATFORMS

    content_id = payload["content_id"]
    content = db.get(ContentItem, content_id)
    if content is None:
        return JobOutcome.success(skip_reason="content_missing")
    if content.platform not in COMMENT_PLATFORMS:
        logger.info("跳过非评论平台的内容 %s（platform=%s）", content_id, content.platform)
        return JobOutcome.success(skip_reason="platform_not_supported")

    cookie = _content_cookie(db, content)
    if not cookie:
        return JobOutcome.success(skip_reason="no_online_account")
    from app.core import search_guard

    account = _content_account(db, content)
    if account is not None:
        remain = search_guard.active_cooldown_remaining(db, content.platform, account.id)
        if remain > 0:
            return JobOutcome.failure(
                f"平台风控冷却中，约 {max(1, remain // 60)} 分钟后重试评论抓取",
                retry=RetryClass.RISK_COOLDOWN,
                code="comments_cooling",
                retry_after_seconds=remain,
            )

    s = get_comment_settings(db)
    try:
        comments = await crawler.fetch_comments(
            aweme_id=content.external_id, cookie=cookie,
            pages=s["pages"], per_page=s["per_page"], top_n=s["top_n"], interval=s["interval"],
            platform=content.platform,
            extra={**(getattr(content, "extra", None) or {}), "url": content.url},
            with_sub_comments=bool(s.get("with_sub_comments")),
        )
    except PlatformAuthError as exc:
        _mark_content_account_expired(db, content, exc)
        return JobOutcome.failure(str(exc), retry=RetryClass.NEVER, code="comments_auth")
    except PlatformRateLimitError as exc:
        from app.core import search_guard

        remain = search_guard.record_risk_cooldown(
            db,
            content.platform,
            account.id if account is not None else content.account_id,
            op="comments",
            kind=search_guard.classify_search_failure(exc),
        )
        db.commit()
        return JobOutcome.failure(
            str(exc),
            retry=RetryClass.RISK_COOLDOWN,
            code="comments_rate_limited",
            retry_after_seconds=max(1, remain),
        )
    except PlatformApiError as exc:
        # 平台业务错误（参数/权限/内容不存在）确定性失败不重试；5xx/408 等
        # 瞬时上游故障交给队列退避重试。异常路径不写 CommentFetchState，
        # 门控之后仍会重抓，不会被「半截失败」永久跳过。
        return JobOutcome.failure(
            str(exc),
            retry=RetryClass.BACKOFF if exc.retryable else RetryClass.NEVER,
            code="comments_api_error",
        )

    existing = {c.comment_id for c in db.query(Comment).filter(Comment.content_id == content_id).all()}
    added = 0
    for it in comments:
        if it["comment_id"] in existing:
            continue
        db.add(Comment(
            content_id=content_id, platform=content.platform, comment_id=it["comment_id"],
            parent_comment_id=it.get("parent_comment_id", "0"), user_id=it.get("user_id", ""),
            nickname=it.get("nickname", ""), avatar=it.get("avatar", ""), content=it.get("content", ""),
            like_count=it.get("like_count", 0), ip_location=it.get("ip_location", ""),
            created_at=_ts_to_dt(it.get("created_at")),
        ))
        existing.add(it["comment_id"])
        added += 1

    # 成功响应即代表平台确认过状态：即使没有评论也写 state，避免门控反复重抓；
    # 已有 state 且本次全是重复评论时保留原计数，不被清零。
    st = db.get(CommentFetchState, content_id)
    if st is None:
        st = CommentFetchState(content_id=content_id, fetched_count=0)
        db.add(st)
    st.last_fetched_at = datetime.utcnow()
    if added:
        st.fetched_count = added
    elif st.fetched_count is None:
        st.fetched_count = 0
    db.commit()
    if not comments:
        return JobOutcome.success(skip_reason="no_comments")
    return JobOutcome.success()


async def handle_refresh_metrics(db: Session, payload: dict) -> JobOutcome:
    """刷新单条内容的互动指标快照（评论门控/趋势分析依赖最新值）。"""
    from app.models import ContentMetricSnapshot, ContentItem
    from app.modules import content_metrics
    from app.modules.platform_http import (
        PlatformApiError,
        PlatformAuthError,
        PlatformRateLimitError,
    )

    content = db.get(ContentItem, payload["content_id"])
    if content is None:
        return JobOutcome.success(skip_reason="content_missing")
    if content.platform not in content_metrics.METRIC_PLATFORMS:
        return JobOutcome.success(skip_reason="metrics_not_supported")
    cookie = _content_cookie(db, content)
    credential = _content_credential(db, content)
    if not cookie and not credential:
        return JobOutcome.success(skip_reason="no_online_account")
    from app.core import search_guard

    account = _content_account(db, content)
    if account is not None:
        remain = search_guard.active_cooldown_remaining(db, content.platform, account.id)
        if remain > 0:
            return JobOutcome.failure(
                f"平台风控冷却中，约 {max(1, remain // 60)} 分钟后重试指标刷新",
                retry=RetryClass.RISK_COOLDOWN,
                code="metrics_cooling",
                retry_after_seconds=remain,
            )
    try:
        metrics = await content_metrics.fetch_metrics(
            content.platform,
            content.external_id,
            cookie,
            getattr(content, "extra", None),
            credential=credential,
        )
    except PlatformAuthError as exc:
        _mark_content_account_expired(db, content, exc)
        return JobOutcome.failure(str(exc), retry=RetryClass.NEVER, code="metrics_auth")
    except PlatformRateLimitError as exc:
        remain = search_guard.record_risk_cooldown(
            db,
            content.platform,
            account.id if account is not None else content.account_id,
            op="metrics",
            kind=search_guard.classify_search_failure(exc),
        )
        db.commit()
        return JobOutcome.failure(
            str(exc),
            retry=RetryClass.RISK_COOLDOWN,
            code="metrics_rate_limited",
            retry_after_seconds=max(1, remain),
        )
    except PlatformApiError as exc:
        return JobOutcome.failure(
            str(exc),
            retry=RetryClass.BACKOFF if exc.retryable else RetryClass.NEVER,
            code="metrics_api_error",
        )
    if not metrics:
        return JobOutcome.success(skip_reason="metrics_unavailable")
    from app.domain.metrics import normalize_metrics

    values = normalize_metrics(metrics)
    db.add(ContentMetricSnapshot(
        content_id=content.id,
        **values,
    ))
    db.commit()
    return JobOutcome.success()


async def handle_understand_video(db: Session, payload: dict, job=None) -> JobOutcome:
    """高级档视频理解：判类 → 类型专属提示词 → 调 vision → 写 VideoUnderstanding。

    外派模式下这个 job 本来不该存在（``understand_dispatch.decide`` 返回 external 时
    ``workflow_engine`` 只把步骤标成 external、不入队）。但手动 ``force`` 重跑、兜底
    路径、或改造前遗留的历史 job 仍可能落到这里，所以按开关二次分流：不跑模型，只把
    步骤重新标成待外部处理。少了这道闸，用户以为交给了外部 agent，平台却偷偷花了一次
    大模型钱，而两边都不知道对方做了什么。
    """
    from app.services.understand_service import (
        UnderstandInputError,
        VideoTooLarge,
        run_understand,
    )
    from app.services.model_access_service import ModelCallError

    asset_id = payload["asset_id"]
    asset = db.get(MediaAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        return JobOutcome.success()
    content = db.get(ContentItem, asset.content_id)
    if content is not None and (content.content_type or "video").strip().lower() != "video":
        asset.understand_status = "skipped"
        asset.error = ""
        events.publish("asset_status", {"asset_id": asset_id, "understand": "skipped"}, db=db)
        db.commit()
        return JobOutcome.success(skip_reason=SKIP_REASON_NOT_VIDEO)

    if not payload.get("fallback") and not _is_fallback_job(db, asset_id, job=job):
        from app.core.understand_settings import EXECUTOR_EXTERNAL, get_understand_settings

        if get_understand_settings(db)["executor"] == EXECUTOR_EXTERNAL:
            _park_understand_external(db, asset_id, job=job)
            db.commit()
            return JobOutcome.success()

    try:
        await run_understand(
            db,
            asset_id,
            force_category=payload.get("force_category") or None,
            use_cover=payload.get("use_cover"),
            job_id=job.id if job is not None else None,
        )
    except UnderstandInputError as exc:
        # 数据问题（素材/内容缺失）不可重试，直接置 error，避免无谓重试。
        raise queue.NonRetryableJobError(str(exc)) from exc
    except VideoTooLarge as exc:
        # 压到画质下限仍超限是**确定性**失败：同样的文件重跑三遍结果完全一样，
        # 只会把一次失败放大成三次 + 三条告警。修复要用户改配置或换素材。
        raise queue.NonRetryableJobError(str(exc)) from exc
    except ModelCallError as exc:
        # 配置/格式等确定性失败不可重试；瞬时网络/超时/5xx 仍走正常重试。
        if not exc.retryable:
            raise queue.NonRetryableJobError(str(exc)) from exc
        raise
    return JobOutcome.success()


def _is_fallback_job(db: Session, asset_id: int, *, job=None) -> bool:
    """这个 job 是不是「外部没交作业 → 用户开了兜底 → 改由平台跑」的那一次。

    兜底标记有两个载体：步骤 payload 的 ``fallback``（入队清空 error 后仍保留），
    以及步骤 error 的 ``FALLBACK_ERROR_PREFIX``（兼容旧数据）。优先定位本 job
    自己的步骤行，避免同素材多轮运行/多条历史步骤时取错行。
    """
    from app.models import PipelineRun, PipelineStep
    from app.services import workflow_engine
    from app.services.workflow_engine import FALLBACK_ERROR_PREFIX

    step = None
    if job is not None:
        step = workflow_engine.step_for_job(db, job, require_owner=False)
    if step is None or step.step != "understand_video":
        step = db.scalar(
            select(PipelineStep)
            .join(PipelineRun, PipelineRun.id == PipelineStep.run_id)
            .where(
                PipelineRun.asset_id == asset_id,
                PipelineStep.step == "understand_video",
            )
            .order_by(PipelineStep.id.desc())
            .limit(1)
        )
    if step is None:
        return False
    return bool(
        (step.payload or {}).get("fallback")
        or (step.error or "").startswith(FALLBACK_ERROR_PREFIX)
    )


def _park_understand_external(db: Session, asset_id: int, *, job=None) -> None:
    """把一条理解步骤退回「等外部 agent」，并保证队列里没有残留 job。

    只改步骤状态不够：contract 里的 run 可能是靠这个 job 推进的，job 完成后
    ``complete_step`` 会再去写一次步骤状态，把它从 external 覆盖成 done。所以这里先把
    关联的 job 摘掉（``job_id=None``），让 job 收尾时按 ``(run_id, step)`` 找不到归属。
    """
    from app.services import workflow_engine

    workflow_engine.park_external(
        db, job=job, asset_id=asset_id, step="understand_video"
    )


async def handle_breakdown(db: Session, payload: dict, job=None) -> JobOutcome:
    """爆款拆解：拼装转录/L3/评论/确定性数字 → 调 LLM → 写 ViralBreakdown。

    外部执行器下这个 job 不该存在（``breakdown_dispatch`` 不入队），但手动
    ``force`` 重跑、兜底路径或历史遗留 job 仍可能落到这里。因此这里按开关分流：
    - ``external`` 且**不是兜底**：不跑模型，只把记录保持为待外部处理，
      避免「用户以为交给了外部，平台却偷偷花了一次大模型钱」；
    - ``internal`` 或兜底：照旧跑内部链路。
    """
    from app.modules.breakdown import BreakdownFormatError
    from app.services.breakdown_dispatch import is_external
    from app.services.breakdown_service import BreakdownInputError, run_breakdown
    from app.services.model_access_service import ModelCallError

    asset_id = payload["asset_id"]
    asset = db.get(MediaAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        return JobOutcome.success()
    content = db.get(ContentItem, asset.content_id)
    if content is not None and (content.content_type or "video").strip().lower() != "video":
        return JobOutcome.success(skip_reason=SKIP_REASON_NOT_VIDEO)
    fallback = bool(payload.get("fallback"))
    if is_external(db) and not fallback:
        from app.services import workflow_engine
        from app.services.breakdown_dispatch import ensure_pending

        ensure_pending(db, asset_id, force=bool(payload.get("force", False)))
        # 执行器在入队之后被切到了外部：这不是「平台做完了」，而是「改由外部做」。
        # 把步骤退回 external 并摘掉 job_id；随后 job 收尾时按归属校验找不到它，
        # 不会再把仍在等报告的步骤标成 done（审计：报告 pending、步骤却已 DONE）。
        workflow_engine.park_external(db, job=job, asset_id=asset_id, step="breakdown")
        db.commit()
        return JobOutcome.success()
    try:
        kwargs = {"force": bool(payload.get("force", False))}
        if job is not None:
            kwargs["job_id"] = job.id
        kwargs["fallback"] = fallback
        kwargs["fallback_reason"] = str(payload.get("fallback_reason") or "")
        await run_breakdown(db, asset_id, **kwargs)
    except BreakdownInputError as exc:
        # 数据问题（素材/内容缺失）不可重试，直接置 error，避免无谓重试。
        raise queue.NonRetryableJobError(str(exc)) from exc
    except BreakdownFormatError as exc:
        # 模型两轮都没产出合法 JSON：确定性结果格式失败，重试只会再花一次钱。
        raise queue.NonRetryableJobError(str(exc)) from exc
    except ModelCallError as exc:
        if not exc.retryable:
            raise queue.NonRetryableJobError(str(exc)) from exc
        raise
    return JobOutcome.success()


async def _assign_after_probe(db: Session) -> None:
    """探测结束后补齐空的工作槽位；这里失败不能把探测本身判成失败。"""
    from app.services.xingsuan_provision import assign_after_probe

    try:
        filled = assign_after_probe(db)
    except Exception:  # noqa: BLE001 分配是收尾动作，探测结论已经落库，不该被它回滚
        db.rollback()
        logger.exception("探测后自动分配工作模型失败")
        return
    if filled:
        logger.info("探测完成后自动分配工作模型：%s", "、".join(filled))


async def handle_probe_model(db: Session, payload: dict, job=None) -> None:
    """执行模型能力探测；模型被删除时安全退出，重复探测不互相覆盖。"""
    from app.services.model_probe import probe_model

    model_id = payload.get("model_id")
    if not isinstance(model_id, int):
        raise queue.NonRetryableJobError("probe_model 缺少 model_id")
    if db.get(AiModel, model_id) is None:
        return
    spec = payload.get("probe") or {}
    try:
        await probe_model(
            db,
            model_id,
            text=bool(spec.get("text", True)),
            image=bool(spec.get("image", True)),
            video=bool(spec.get("video", True)),
        )
        # 「登录一次就配好」的最后一步在这里：能力是实测出来的，分配必须等实测
        # 通过。放在 worker 而不是等前端来点，是因为用户点完登录就可能关页面；
        # 分配不该依赖某个标签页还开着。
        await _assign_after_probe(db)
    except Exception:
        model = db.get(AiModel, model_id)
        if model is not None and model.probe_status == "testing":
            model.probe_status = "failed"
            model.probe_error = "探测未能开始或异常中断"
            model.probe_started_at = None
            db.commit()
        raise


def _log_embed_result(db: Session, job, detail: dict) -> None:
    """把建索引的统计写进任务日志。

    ``JobOutcome`` 只有 ok/retry/code/message，装不下 ``indexed/skipped/failed``；
    这些数字是排查「为什么没索引上」的唯一线索，所以写 TaskLog（流水线详情页
    读的就是它），而不是塞进 message 里等它被截断。

    没有 job 时（单测直接调 handler）什么都不做——日志是增强项，不能因为
    少个 job 行就让 handler 崩。
    """
    if job is None:
        return
    from app.services import foundation

    try:
        foundation.log_task(
            db,
            job.id,
            "embed_assets",
            "info",
            f"向量索引：新增 {detail.get('indexed', 0)} / 跳过 {detail.get('skipped', 0)} / 失败 {detail.get('failed', 0)}",
            detail=detail,
        )
    except Exception:  # noqa: BLE001 日志写入失败不得翻转任务结果
        logger.exception("向量索引任务日志写入失败，已忽略（任务 #%s）", getattr(job, "id", None))


async def handle_embed_assets(db: Session, payload: dict, job=None) -> JobOutcome:
    """为素材建立/刷新向量索引（语义检索用）。

    两种调用方式：
    - ``{"asset_ids": [...]}`` 精确建这几条（单条素材加工完顺手建）；
    - ``{"all": true}`` 扫整个素材库补齐缺的与过期的（用户主动点「建立索引」）。
    第二条刻意做成**可续**的：一次只处理一批，剩下的重新入队，这样 9k 条素材
    不会把 worker 的一轮占满十几分钟，也不会因为进程重启前功尽弃。

    续跑靠 ``cursor``（已处理到的素材 id）而不是「做完再看还剩多少未索引」：
    后者要求每一批都重新算一遍差集，而且**永远扫不到「已有向量但文字变了」**
    的过期素材——转录晚到、标题被改的素材会一直留着旧向量。``index_assets``
    自己按 ``content_hash`` 判过期（没变就跳过，不花钱），所以这里索性按 id
    顺序扫完全表，把「缺的」和「过期的」一并交给它。

    ``force`` 语义仍然是「不管指纹，全部重算」；不带 force 时只重建指纹不等的。
    """
    from app.core import queue as queue_mod
    from app.services import semantic_search

    asset_ids = payload.get("asset_ids")
    batch_size = int(payload.get("batch_size") or 200)
    force = bool(payload.get("force"))
    if isinstance(asset_ids, list) and asset_ids:
        ids = [int(x) for x in asset_ids if isinstance(x, int) or str(x).isdigit()]
        try:
            result = await semantic_search.index_assets(db, ids, force=force)
        except semantic_search.SemanticSearchUnavailable:
            # 没配向量模型是用户的选择，不是任务失败：走「内容/配置事实跳过」，
            # 不重试、不告警，素材其他加工步骤不受影响。
            _log_embed_result(
                db,
                job,
                {"indexed": 0, "skipped": len(ids), "failed": 0, "reason": "no_embedding_model"},
            )
            return JobOutcome.success(skip_reason="no_embedding_model")
        _log_embed_result(db, job, result.as_dict())
        return _embed_outcome(result)

    if not payload.get("all"):
        raise queue_mod.NonRetryableJobError("embed_assets 需要 asset_ids 或 all=true")

    resolved = semantic_search.resolve_retrieval_model(db, "embedding")
    if resolved is None:
        # 与 asset_ids 分支同一语义：没配模型是跳过，不是失败。
        _log_embed_result(
            db,
            job,
            {"indexed": 0, "skipped": 0, "failed": 0, "reason": "no_embedding_model"},
        )
        return JobOutcome.success(skip_reason="no_embedding_model")
    model_key = resolved[0].model_key

    cursor = int(payload.get("cursor") or 0)
    pending_stmt = (
        select(MediaAsset.id)
        .where(MediaAsset.deleted_at.is_(None), MediaAsset.id > cursor)
        .order_by(MediaAsset.id)
        .limit(batch_size)
    )
    batch = [int(x) for x in db.scalars(pending_stmt).all()]
    if not batch:
        _log_embed_result(
            db, job, {"indexed": 0, "remaining": 0, "done": True, "model_key": model_key}
        )
        return JobOutcome.success()

    result = await semantic_search.index_assets(db, batch, force=force)
    remaining = int(
        db.scalar(
            select(func.count())
            .select_from(MediaAsset)
            .where(MediaAsset.deleted_at.is_(None), MediaAsset.id > batch[-1])
        )
        or 0
    )
    outcome = _embed_outcome(result)
    if not outcome.ok:
        # 本批有失败时不能悄悄成功，也不能把 cursor 推过去：已成功的不需要重做
        # （下次按内容指纹跳过），失败的要靠重试本批补回来。
        _log_embed_result(
            db,
            job,
            {**result.as_dict(), "remaining": remaining, "done": False, "model_key": model_key},
        )
        return outcome
    if remaining:
        # 续跑：cursor 前进到本批最后一条；force/batch_size 原样带上，否则续跑的
        # 批次会在 force 语义上不同（用户要全量重建，后一半却按指纹跳过）。
        queue_mod.enqueue(
            db,
            "embed_assets",
            {
                "all": True,
                "batch_size": batch_size,
                "force": force,
                "cursor": batch[-1],
                "priority": int(payload.get("priority") or 200),
            },
            priority=int(payload.get("priority") or 200),
        )
    _log_embed_result(
        db,
        job,
        {
            **result.as_dict(),
            "remaining": remaining,
            "done": not remaining,
            "model_key": model_key,
        },
    )
    return outcome


def _embed_outcome(result) -> JobOutcome:
    """把批量索引进度翻译成任务结果：有失败就必须暴露，不能记成绿色成功。"""
    if result.failed:
        reasons = "；".join(
            f"{reason}（{count} 条）" for reason, count in result.errors.items()
        ) or "未知错误"
        if result.indexed == 0 and result.skipped == 0:
            message = f"向量索引失败 {result.failed} 条：{reasons}"
        else:
            message = (
                f"向量索引部分失败 {result.failed} 条（成功 {result.indexed} 条）：{reasons}"
            )
        return JobOutcome.failure(
            message[:500], retry=RetryClass.BACKOFF, code="embed_failed"
        )
    return JobOutcome.success()


async def handle_delete_asset(db: Session, payload: dict, job=None) -> JobOutcome:
    from app.services.storage_lifecycle import complete_asset_deletion

    complete_asset_deletion(db, payload)
    return JobOutcome.success()


async def handle_knowledge_export(db: Session, payload: dict) -> JobOutcome:
    from app.services.knowledge_snapshot import build_page

    build_page(db, payload["export_id"], payload["cursor"])
    return JobOutcome.success()


async def handle_creator_distill_article(db: Session, payload: dict, job=None) -> JobOutcome:
    from app.services.article_distill_service import handle_job

    return await handle_job(db, payload, job=job)


async def handle_creator_distill_video(db: Session, payload: dict, job=None) -> JobOutcome:
    from app.services.video_distill_service import handle_job

    return await handle_job(db, payload, job=job)


HANDLERS = {
    "knowledge_export": handle_knowledge_export,
    "download": handle_download,
    "transcribe": handle_transcribe,
    "analyze": handle_analyze,
    "sync": handle_sync,
    "crawl": handle_crawl,
    "fetch_comments": handle_fetch_comments,
    "refresh_metrics": handle_refresh_metrics,
    "understand_video": handle_understand_video,
    "breakdown": handle_breakdown,
    "probe_model": handle_probe_model,
    "delete_asset": handle_delete_asset,
    "embed_assets": handle_embed_assets,
    "creator_distill_article": handle_creator_distill_article,
    "creator_distill_video": handle_creator_distill_video,
}

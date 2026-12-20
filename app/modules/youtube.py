"""YouTube 账号适配器与抓取实现。

凭证 JSON: { cookie }（从已登录的 youtube.com 复制的整段 Cookie）。
能力：博主追更（频道视频）、关键词搜索、关注列表导入、视频下载（经 yt-dlp）。
不实现评论抓取；指标刷新依赖频道 RSS（需要 extra.channel_id，由抓取阶段写入）。

匿名可用：关键词搜索、频道视频列表、频道 RSS。
需要 Cookie：视频详情/下载（YouTube 会对无 Cookie 请求弹「Sign in to confirm
you're not a bot」）、我的订阅频道列表（feed/channels）、账号体检。
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

import httpx

from app.core import rate_limit

from app.modules import ytdlp_util
from app.modules.base import CheckResult, QrPoll, QrStart, register
from app.modules.platform_http import PlatformError

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_RSS_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _to_int(value) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _best_thumbnail(thumbnails) -> str:
    best_url = ""
    best_width = -1
    for item in thumbnails or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        width = _to_int(item.get("width")) or 0
        if url and width >= best_width:
            best_url = url
            best_width = width
    return best_url


def _fallback_cover(video_id: str) -> str:
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg" if video_id else ""


def _channel_url(remote_id: str) -> str:
    rid = (remote_id or "").strip()
    if rid.startswith("http://") or rid.startswith("https://"):
        return rid
    if rid.startswith("@"):
        return f"https://www.youtube.com/{rid}/videos"
    if rid.startswith("UC"):
        return f"https://www.youtube.com/channel/{rid}/videos"
    # 其余当作 handle（如 GoogleDevelopers）
    return f"https://www.youtube.com/@{rid}/videos"


_SUBSCRIBER_LABEL_RE = re.compile(
    r'"accessibilityLabel":"([^"]{0,160}(?:subscribers?|位订阅者|订阅者|訂閱者|登録者|구독자|'
    r'abonnés|Abonnenten|подписчик\w*|suscriptores|iscritti|inscritos|subskrybent\w*|'
    r'abone|subskrybenci|pelanggan|người đăng ký|ผู้ติดตาม)[^"]{0,60})"',
    re.IGNORECASE,
)

_SUBSCRIBER_COUNT_RE = re.compile(
    r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*(亿|万|萬|千|[KkMmBb])?"
)

_COUNT_MULTIPLIERS = {
    "": 1,
    "千": 1_000,
    "k": 1_000,
    "万": 10_000,
    "萬": 10_000,
    "m": 1_000_000,
    "b": 1_000_000_000,
    "亿": 100_000_000,
}


def _parse_subscriber_text(text: str) -> int:
    """从频道页的订阅者文案（如「5.31亿位订阅者」「1.2K subscribers」）解析数量。"""
    match = _SUBSCRIBER_COUNT_RE.search(text or "")
    if not match:
        return 0
    number = match.group(1).replace(",", "")
    unit = (match.group(2) or "").lower()
    try:
        return int(round(float(number) * _COUNT_MULTIPLIERS.get(unit, 1)))
    except (TypeError, ValueError):
        return 0


def _parse_channel_rss(xml_text: str) -> dict[str, dict]:
    """解析频道 Atom feed，返回 video_id → 发布/播放/点赞/封面。"""
    out: dict[str, dict] = {}
    if not xml_text or not xml_text.strip():
        return out
    root = ET.fromstring(xml_text)
    for entry in root:
        if _local(entry.tag) != "entry":
            continue
        video_id = ""
        published_at = ""
        cover_url = ""
        play = None
        like = None
        for el in entry.iter():
            tag = _local(el.tag)
            if tag == "videoId" and el.text and not video_id:
                video_id = el.text.strip()
            elif tag == "published" and el.text and not published_at:
                published_at = el.text.strip()
            elif tag == "thumbnail" and not cover_url:
                cover_url = str(el.attrib.get("url") or "").strip()
            elif tag == "statistics":
                play = _to_int(el.attrib.get("views"))
            elif tag == "starRating":
                like = _to_int(el.attrib.get("count"))
        if video_id:
            out[video_id] = {
                "published_at": published_at,
                "cover_url": cover_url,
                "play": play,
                "like": like,
            }
    return out


async def fetch_channel_rss(channel_id: str, cookie: str = "") -> dict[str, dict]:
    """拉取频道 RSS（最新约 15 条）；失败当作增强项缺失，返回空 dict。"""
    if not channel_id:
        return {}
    headers = {"User-Agent": _UA}
    if cookie:
        headers["Cookie"] = cookie
    try:
        async with rate_limit.http_client("youtube", headers=headers, timeout=15) as client:
            resp = await client.get(_RSS_URL.format(channel_id=channel_id))
        if getattr(resp, "status_code", 0) != 200:
            return {}
        return _parse_channel_rss(getattr(resp, "text", "") or "")
    except Exception:  # noqa: BLE001 RSS 是增强项，失败不影响列表拉取
        return {}


def _entry_to_item(
    entry: dict,
    *,
    channel_id: str = "",
    channel_name: str = "",
    channel_url: str = "",
    rss: dict | None = None,
) -> dict | None:
    video_id = str(entry.get("id") or "").strip()
    if not video_id:
        return None
    rss = rss or {}
    cid = str(entry.get("channel_id") or channel_id or "").strip()
    cname = str(
        entry.get("channel")
        or entry.get("uploader")
        or channel_name
        or ""
    ).strip()
    metrics: dict = {}
    play = rss.get("play")
    if play is None:
        play = _to_int(entry.get("view_count"))
    like = rss.get("like")
    if play is not None:
        metrics["play"] = play
    if like is not None:
        metrics["like"] = like
    published_at = str(rss.get("published_at") or "").strip()
    if not published_at:
        ts = entry.get("timestamp") or entry.get("release_timestamp")
        ts_int = _to_int(ts)
        if ts_int:
            from datetime import datetime, timezone

            published_at = datetime.fromtimestamp(ts_int, tz=timezone.utc).isoformat()
    duration = _to_int(entry.get("duration"))
    return {
        "external_id": video_id,
        "content_type": "video",
        "title": str(entry.get("title") or "").strip(),
        "author_name": cname,
        "author_id": cid,
        "url": str(entry.get("url") or "").strip()
        or f"https://www.youtube.com/watch?v={video_id}",
        "cover_url": str(rss.get("cover_url") or "").strip()
        or _best_thumbnail(entry.get("thumbnails"))
        or _fallback_cover(video_id),
        "published_at": published_at,
        "duration_sec": duration if duration and duration > 0 else None,
        "metrics": metrics,
        "extra": {
            "channel_id": cid,
            "channel_url": channel_url or (f"https://www.youtube.com/channel/{cid}" if cid else ""),
        },
    }


async def search_youtube(keyword: str, cookie: str, limit: int, sort: str) -> list[dict]:
    """关键词搜索（ytsearch）。sort 参数对 YouTube 搜索不生效（保持接口一致）。"""
    count = max(1, min(int(limit or 20), 100))
    info = await ytdlp_util.extract(
        f"ytsearch{count}:{keyword}",
        platform="youtube",
        flat=True,
        limit=count,
        cookie=cookie,
    )
    entries = info.get("entries") if isinstance(info, dict) else None
    items: list[dict] = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        item = _entry_to_item(
            entry,
            channel_id=str(entry.get("channel_id") or ""),
            channel_name=str(entry.get("channel") or entry.get("uploader") or ""),
            channel_url=str(entry.get("channel_url") or entry.get("uploader_url") or ""),
        )
        if item is not None:
            items.append(item)
        if len(items) >= count:
            break
    return items


async def fetch_youtube_metrics(video_id: str, cookie: str, extra: dict | None = None) -> dict | None:
    """指标刷新：用抓取阶段保存的 channel_id 重新读频道 RSS。"""
    extra = extra or {}
    channel_id = str(extra.get("channel_id") or "").strip()
    if not channel_id:
        return None
    rss = await fetch_channel_rss(channel_id, cookie=cookie)
    row = rss.get(str(video_id or "").strip())
    if not row:
        return None
    metrics = {}
    if row.get("play") is not None:
        metrics["play"] = row["play"]
    if row.get("like") is not None:
        metrics["like"] = row["like"]
    return metrics or None


class YouTubeAdapter:
    platform = "youtube"
    label = "YouTube"
    credential_kind = "cookie"
    supports_qr = False
    credential_fields = [
        {
            "key": "cookie",
            "label": "YouTube Cookie 字符串（整段粘贴，需含已登录的 Cookie）",
            "required": True,
        },
    ]
    hint_cookie_keys = ("SAPISID", "__Secure-3PSID", "SID")
    singleton_sync_sources: tuple[str, ...] = ()

    def parse_manual_input(self, raw: dict) -> dict:
        cookie = str((raw or {}).get("cookie") or "").strip()
        if not cookie:
            raise ValueError("YouTube 凭证需要整段 Cookie 字符串")
        return {"cookie": cookie}

    async def qr_start(self) -> QrStart:  # pragma: no cover - 平台无扫码
        raise ValueError("YouTube 暂不支持扫码登录，请手动粘贴 Cookie")

    async def qr_poll(self, session_data: dict) -> QrPoll:  # pragma: no cover - 平台无扫码
        raise ValueError("YouTube 暂不支持扫码登录，请手动粘贴 Cookie")

    async def check(self, credential: dict) -> CheckResult:
        cookie = str((credential or {}).get("cookie") or "").strip()
        if not cookie:
            return CheckResult(ok=False, message="缺少 Cookie")
        headers = {
            "User-Agent": _UA,
            "Cookie": cookie,
            "Accept-Language": "en-US,en;q=0.9",
        }
        try:
            async with rate_limit.http_client(
                "youtube", headers=headers, timeout=20, follow_redirects=True
            ) as client:
                resp = await client.get("https://www.youtube.com/account")
        except httpx.HTTPError as exc:
            return CheckResult(ok=False, message=f"请求失败: {exc}")
        status = int(getattr(resp, "status_code", 0) or 0)
        final_url = str(getattr(resp, "url", "") or "")
        low_url = final_url.lower()
        if status == 429:
            return CheckResult(ok=False, message="YouTube 限流，请稍后再试")
        if (
            "accounts.google.com" in low_url
            or "servicelogin" in low_url
            or "signin" in low_url
            or status in (401, 403)
        ):
            return CheckResult(ok=False, message="登录态无效（Cookie 已失效或未包含登录 Cookie）")
        if status >= 400:
            return CheckResult(ok=False, message=f"体检失败（HTTP {status}）")
        text = str(getattr(resp, "text", "") or "")
        cid_match = re.search(r'"(?:externalId|channelId)":"(UC[^"]+)"', text)
        handle_match = re.search(r'"channelHandle":"(@[^"]+)"', text)
        title_match = re.search(r'"channelMetadataRenderer":\{"title":"([^"]{1,120})"', text)
        display = ""
        if title_match:
            display = title_match.group(1)
        elif handle_match:
            display = handle_match.group(1)
        return CheckResult(
            ok=True,
            message="在线",
            external_id=cid_match.group(1) if cid_match else "",
            display_name=display,
        )

    async def fetch_source(
        self,
        credential: dict,
        source_type: str,
        remote_id: str,
        limit: int,
        *,
        full: bool = False,
    ) -> list[dict]:
        if source_type != "creator":
            return []
        cookie = str((credential or {}).get("cookie") or "")
        url = _channel_url(remote_id)
        count = max(1, int(limit or 1))
        info = await ytdlp_util.extract(
            url,
            platform="youtube",
            flat=True,
            limit=count,
            cookie=cookie,
        )
        if not isinstance(info, dict):
            return []
        entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
        channel_id = str(info.get("channel_id") or "").strip()
        if not channel_id:
            for entry in entries:
                candidate = str(entry.get("channel_id") or "").strip()
                if candidate.startswith("UC"):
                    channel_id = candidate
                    break
        channel_name = str(
            info.get("channel") or info.get("uploader") or info.get("title") or ""
        ).strip()
        channel_url = str(info.get("channel_url") or info.get("webpage_url") or url).strip()
        rss = await fetch_channel_rss(channel_id, cookie=cookie) if channel_id else {}
        items: list[dict] = []
        for entry in entries:
            item = _entry_to_item(
                entry,
                channel_id=channel_id,
                channel_name=channel_name,
                channel_url=channel_url,
                rss=rss.get(str(entry.get("id") or "").strip()) or {},
            )
            if item is not None:
                items.append(item)
            if len(items) >= count:
                break
        return items

    async def list_followings(self, credential: dict, limit: int | None = None) -> list[dict]:
        cookie = str((credential or {}).get("cookie") or "")
        if not cookie:
            raise PlatformError("YouTube 缺少 Cookie，无法读取订阅频道列表", platform="youtube")
        info = await ytdlp_util.extract(
            "https://www.youtube.com/feed/channels",
            platform="youtube",
            flat=True,
            limit=limit,
            cookie=cookie,
        )
        if not isinstance(info, dict):
            return []
        items: list[dict] = []
        for entry in info.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            cid = str(entry.get("channel_id") or entry.get("id") or "").strip()
            if not cid.startswith("UC"):
                url = str(entry.get("url") or "")
                match = re.search(r"/channel/(UC[\w-]{22})", url)
                cid = match.group(1) if match else ""
            if not cid:
                continue
            name = str(
                entry.get("channel") or entry.get("title") or entry.get("uploader") or cid
            ).strip()
            items.append(
                {
                    "author_id": cid,
                    "author_name": name,
                    "avatar": _best_thumbnail(entry.get("thumbnails")),
                    "home_url": str(entry.get("url") or f"https://www.youtube.com/channel/{cid}"),
                    "signature": str(entry.get("description") or ""),
                    "verified": False,
                    "follower_count": _to_int(entry.get("channel_follower_count")) or 0,
                    "like_count": 0,
                    "raw": {"channel_id": cid},
                }
            )
            if limit is not None and len(items) >= int(limit):
                break
        return items

    async def fetch_follower_count(self, credential: dict, remote_id: str) -> int:
        cookie = str((credential or {}).get("cookie") or "")
        headers = {"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"}
        if cookie:
            headers["Cookie"] = cookie
        try:
            async with rate_limit.http_client(
                "youtube", headers=headers, timeout=20, follow_redirects=True
            ) as client:
                resp = await client.get(_channel_url(remote_id))
        except httpx.HTTPError:
            return 0
        if getattr(resp, "status_code", 0) != 200:
            return 0
        text = str(getattr(resp, "text", "") or "")
        match = _SUBSCRIBER_LABEL_RE.search(text)
        if match:
            return _parse_subscriber_text(match.group(1))
        return 0


register(YouTubeAdapter())

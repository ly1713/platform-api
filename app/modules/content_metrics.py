"""内容指标刷新：按平台拉取最新互动数，用于趋势分析与评论门控。

采集/同步时只写入一次指标快照；作品热度会持续变化，评论门控与看板需要最新值。
本模块按平台拉详情并归一化为统一的 metrics dict，失败返回 None（由调用方决定重试）。
"""

from __future__ import annotations

from app.domain.metrics import optional_int as _int_or_none

# 有指标详情适配器的平台。不在集合内是「平台不支持」，不是失败。
METRIC_PLATFORMS = frozenset(
    {"bilibili", "douyin", "xhs", "kuaishou", "zhihu", "youtube", "x", "reddit"}
)

_BILI_VIEW = "https://api.bilibili.com/x/web-interface/view"
_DOUYIN_DETAIL = "/aweme/v1/web/aweme/detail/"
_XHS_FEED = "/api/sns/web/v1/feed"
_KS_GRAPHQL = "https://www.kuaishou.com/graphql"
_KS_DETAIL_QUERY = """
query visionVideoDetail($photoId: String, $page: String) {
  visionVideoDetail(photoId: $photoId, page: $page) {
    status
    photo {
      id
      viewCount
      likeCount
      commentCount
    }
  }
}
"""


def _bili_http():
    from app.modules.bilibili import _http

    return _http()


def _bili_credential(cookie: str) -> dict:
    cred: dict = {}
    for part in (cookie or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k in ("SESSDATA", "bili_jct", "buvid3", "DedeUserID", "ac_time_value"):
            cred[k.lower() if k != "DedeUserID" else "dedeuserid"] = v.strip()
    return cred


async def fetch_bilibili_metrics(bvid: str, credential: dict) -> dict | None:
    """B站视频指标：view/like/reply/favorite/share。"""
    from app.modules.bilibili import _cookies
    from app.modules.platform_http import call_platform, raise_for_http_status

    async with _bili_http() as client:
        resp = await client.get(_BILI_VIEW, params={"bvid": bvid}, cookies=_cookies(credential))
        raise_for_http_status(
            getattr(resp, "status_code", 200),
            platform="bilibili",
            context="B站指标拉取失败",
            risk_statuses=(403, 412),
        )
        payload = resp.json()
    call_platform("bilibili", payload, context="B站指标拉取失败")
    data = payload.get("data") if isinstance(payload, dict) else None
    stat = data.get("stat") if isinstance(data, dict) else None
    if not isinstance(stat, dict) or not stat:
        # 接口成功但没有统计块（作品已删除/不可见）：返回 None 由 handler 记为跳过。
        return None
    return {
        "play": _int_or_none(stat.get("view")),
        "like": _int_or_none(stat.get("like")),
        "comment": _int_or_none(stat.get("reply")),
        "favorite": _int_or_none(stat.get("favorite")),
        "share": _int_or_none(stat.get("share")),
    }


async def fetch_douyin_metrics(aweme_id: str, cookie: str) -> dict | None:
    """抖音作品指标：走受管浏览器同源请求（平台自身完成签名）。"""
    from app.modules import douyin_browser_fetch

    from app.modules.platform_http import call_platform

    data = await douyin_browser_fetch.fetch_json(
        _DOUYIN_DETAIL, {"aweme_id": str(aweme_id)}, cookie,
        method="GET", referer="https://www.douyin.com/",
    )
    call_platform("douyin", data, context="抖音指标拉取失败")
    aw = data.get("aweme_detail") or {}
    stats = aw.get("statistics") or {}
    if not isinstance(aw, dict) or not aw or not isinstance(stats, dict) or not stats:
        return None
    return {
        "play": _int_or_none(stats.get("play_count")),
        "like": _int_or_none(stats.get("digg_count")),
        "comment": _int_or_none(stats.get("comment_count")),
        "favorite": _int_or_none(stats.get("collect_count")),
        "share": _int_or_none(stats.get("share_count")),
    }


async def fetch_metrics(
    platform: str,
    external_id: str,
    cookie: str,
    extra: dict | None = None,
    credential: dict | None = None,
) -> dict | None:
    """统一入口：不支持的平台返回 None；支持但拉取失败会抛 PlatformError。"""
    if platform not in METRIC_PLATFORMS:
        return None
    if platform == "bilibili":
        return await fetch_bilibili_metrics(external_id, _bili_credential(cookie))
    if platform == "douyin":
        return await fetch_douyin_metrics(external_id, cookie)
    if platform == "xhs":
        return await fetch_xhs_metrics(external_id, cookie, extra)
    if platform == "kuaishou":
        return await fetch_kuaishou_metrics(external_id, cookie)
    if platform == "zhihu":
        from app.modules import zhihu_metrics

        return await zhihu_metrics.fetch_metrics(external_id, cookie, extra)
    if platform == "youtube":
        from app.modules.youtube import fetch_youtube_metrics

        return await fetch_youtube_metrics(external_id, cookie, extra)
    if platform == "x":
        from app.modules.x import fetch_metrics_x

        return await fetch_metrics_x(external_id, cookie, extra)
    if platform == "reddit":
        from app.modules.reddit import fetch_metrics_reddit

        return await fetch_metrics_reddit(external_id, credential or {})
    return None


async def fetch_xhs_metrics(note_id: str, cookie: str, extra: dict | None = None) -> dict | None:
    """小红书笔记指标：/api/sns/web/v1/feed，需搜索阶段留存的 xsec_token。"""
    from app.modules.crawler import xhs_sign
    from app.core import rate_limit

    extra = extra or {}
    payload = {
        "source_note_id": note_id,
        "image_formats": ["jpg", "webp", "avif"],
        "extra": {"need_body_topic": 1},
        "xsec_source": extra.get("xsec_source") or "pc_search",
        "xsec_token": extra.get("xsec_token") or "",
    }
    from app.modules.platform_http import call_platform, raise_for_http_status

    sig = xhs_sign.sign(_XHS_FEED, payload, cookie, "POST")
    async with rate_limit.http_client("xhs", headers={"Cookie": cookie}, timeout=20) as c:
        resp = await c.post(f"https://edith.xiaohongshu.com{_XHS_FEED}", json=payload, headers=sig)
        raise_for_http_status(
            getattr(resp, "status_code", 200),
            platform="xhs",
            context="小红书指标拉取失败",
            risk_statuses=(461, 471),
        )
        data = resp.json()
    call_platform("xhs", data, context="小红书指标拉取失败")
    items = (data.get("data") or {}).get("items") or []
    if not items:
        return None
    inter = (items[0].get("note_card") or {}).get("interact_info") or {}
    if not isinstance(inter, dict) or not inter:
        return None
    return {
        "play": _int_or_none(inter.get("view_count")),
        "like": _int_or_none(inter.get("liked_count")),
        "comment": _int_or_none(inter.get("comment_count")),
        "favorite": _int_or_none(inter.get("collected_count")),
        "share": _int_or_none(inter.get("share_count")),
    }


async def fetch_kuaishou_metrics(photo_id: str, cookie: str) -> dict | None:
    """快手视频指标：GraphQL visionVideoDetail（查询文档在仓库内自行定义）。"""
    from app.core import rate_limit

    body = {
        "operationName": "visionVideoDetail",
        "variables": {"photoId": str(photo_id), "page": "search"},
        "query": _KS_DETAIL_QUERY,
    }
    headers = {
        "Cookie": cookie,
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "https://www.kuaishou.com",
        "Referer": "https://www.kuaishou.com",
    }
    from app.modules.platform_http import classify_failure, raise_for_http_status

    async with rate_limit.http_client("kuaishou", headers=headers, timeout=20) as c:
        resp = await c.post(_KS_GRAPHQL, json=body)
        raise_for_http_status(
            getattr(resp, "status_code", 200),
            platform="kuaishou",
            context="快手指标拉取失败",
            risk_statuses=(403, 412),
        )
        payload = resp.json() or {}
    if not isinstance(payload, dict):
        return None
    errors = payload.get("errors")
    if errors:
        raise classify_failure("kuaishou", errors, context="快手指标拉取失败")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    photo = ((data.get("visionVideoDetail") or {}).get("photo")) or {}
    if not photo:
        return None
    return {
        "play": _int_or_none(photo.get("viewCount")),
        "like": _int_or_none(photo.get("likeCount")),
        "comment": _int_or_none(photo.get("commentCount")),
        "favorite": None,
        "share": None,
    }

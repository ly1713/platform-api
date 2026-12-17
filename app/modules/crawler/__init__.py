"""关键词采集统一入口。

各平台抓取实现见 ``client.py`` 及同目录模块；签名依赖第三方库或平台页面自身完成，
不打包或改写非商业许可的第三方抓取代码。
"""

import logging

from app.modules.crawler import client as _client

# 已抽离为纯 Python 抓取的平台（现覆盖全部支持的采集平台）
_NATIVE = {"bilibili", "douyin", "xhs", "kuaishou", "zhihu", "youtube", "x", "reddit"}

_logger = logging.getLogger("platform.crawl")


def _drop_items_without_id(items: list[dict], *, platform: str, keyword: str) -> list[dict]:
    """丢掉没有 ``external_id`` 的条目。

    为什么必须在**统一入口**做，而不是各平台自己判：``content_item`` 上有唯一约束
    ``(platform, external_id, account_id)``，空 id 会命中这条约束，后果是**静默丢内容**——
    第二次抓到另一个同样没有 id 的作品时，``_upsert`` 认为「已存在」，直接返回旧行。
    表面上只少了一条，实际是**所有无 id 的条目共用一个身份**，越抓越少。

    还会产出 ``https://www.bilibili.com/video/`` 这种指不回任何作品的死链，以及一条
    永远下载不了的素材行。

    2026-12-09 NAS 实测触发：B 站搜索 20 条里就有 1 条 ``bvid`` 为空，
    入库成 ``content_item.id=9941``（``external_id=''``、``url`` 是死链）。

    各平台本来只有 ``kuaishou._normalize_feed`` 做了 ``if not photo_id: return None``，
    bilibili / douyin / xhs 都没做。与其逐平台补一遍再等着下次漏，不如在出口处统一
    兜住：这里是所有平台的唯一返回值汇聚点。
    """
    kept: list[dict] = []
    dropped = 0
    for item in items:
        # 归一化后有的平台给 str、有的可能给 int；统一按「去空白后非空」判断。
        if str(item.get("external_id") or "").strip():
            kept.append(item)
        else:
            dropped += 1
    if dropped:
        _logger.warning(
            "采集到 %s 条没有 external_id 的条目，已丢弃（平台=%s 关键词=%r）；"
            "这类条目无法入库也无法生成链接",
            dropped,
            platform,
            keyword,
        )
    return kept


async def search(
    *,
    platform: str,
    keyword: str,
    sort: str = "popular",
    limit: int = 50,
    with_comments: bool = False,
    cookie: str = "",
    credential: dict | None = None,
) -> list[dict]:
    """统一抓取入口。crawl_service 调用此函数。全部平台走纯 Python 直连。

    ``credential`` 供分字段凭证的平台使用（如 Reddit OAuth 五字段）；整段 Cookie
    的平台仍走 ``cookie``，两者都传时由各平台实现自行取舍。
    """
    if platform not in _NATIVE:
        raise ValueError(f"不支持的采集平台: {platform}")
    items = await _client.search(
        platform=platform,
        keyword=keyword,
        cookie=cookie,
        limit=limit,
        sort=sort,
        credential=credential,
    )
    return _drop_items_without_id(items, platform=platform, keyword=keyword)


async def fetch_comments(*, aweme_id: str, cookie: str, pages: int = 2, per_page: int = 20,
                         top_n: int = 20, interval: float = 1.0, platform: str = "douyin",
                         extra: dict | None = None, with_sub_comments: bool = False) -> list[dict]:
    """评论抓取分发：抖音走浏览器同源，B站走 aid + reply/wbi/main。"""
    if platform == "bilibili":
        from app.modules import bili_comments

        return await bili_comments.fetch_comments(
            bvid=aweme_id, cookie=cookie, pages=pages, per_page=per_page,
            top_n=top_n, interval=interval, with_sub_comments=with_sub_comments,
        )
    if platform == "kuaishou":
        from app.modules import ks_comments

        return await ks_comments.fetch_comments(
            photo_id=aweme_id, cookie=cookie, pages=pages, per_page=per_page,
            top_n=top_n, interval=interval, with_sub_comments=with_sub_comments,
        )
    if platform == "xhs":
        from app.modules import xhs_comments

        extra = extra or {}
        return await xhs_comments.fetch_comments(
            note_id=aweme_id, xsec_token=extra.get("xsec_token", ""), cookie=cookie,
            pages=pages, per_page=per_page, top_n=top_n, interval=interval,
            with_sub_comments=with_sub_comments,
        )
    if platform == "zhihu":
        from app.modules import zhihu_comments

        extra = extra or {}
        return await zhihu_comments.fetch_comments(
            content_url=extra.get("url", ""), content_id=aweme_id, cookie=cookie,
            pages=pages, per_page=per_page, top_n=top_n, interval=interval,
            with_sub_comments=with_sub_comments,
        )
    return await _client.fetch_comments(
        aweme_id=aweme_id, cookie=cookie, pages=pages, per_page=per_page,
        top_n=top_n, interval=interval, with_sub_comments=with_sub_comments,
    )

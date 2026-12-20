"""Reddit 平台适配器：OAuth 五字段凭证、体检、社区/用户/收藏/关注与关键词搜索。

凭证 JSON（在 https://www.reddit.com/prefs/apps 创建 **script** 类型应用后得到）::

    {
      "client_id": "...",
      "client_secret": "...",
      "username": "reddit 用户名",
      "password": "reddit 密码",
      "user_agent": "xsai-platform/1.0 (by /u/用户名)"   # 可省略，自动生成
    }

实现要点：
- 走 Reddit 官方 OAuth password grant：``POST https://www.reddit.com/api/v1/access_token``
  （HTTP Basic = client_id/client_secret），拿到 ``access_token`` 后调用
  ``https://oauth.reddit.com``。token 在进程内按凭证摘要缓存（不落盘、不存明文），
  接口返回 401 时强制刷新一次再重试。
- 所有出站请求都经过 ``rate_limit.http_client("reddit", ...)``（逐请求限速 + 按平台
  代理策略出站）。
- 内容条目统一契约：``external_id = "t3_<post_id>"``（与 Reddit fullname 一致，指标
  刷新 ``/by_id/t3_xxx`` 直接可用）；``author_id`` 对社区来源是社区名（``rust``），
  ``author_name`` 是 ``r/rust``；用户投稿则是作者名。
- 不实现评论抓取；下载经 yt-dlp（公开帖匿名可下，见 ``app.modules.media_download``）。
"""

from __future__ import annotations

import hashlib
import html
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.core import rate_limit
from app.modules.base import CheckResult, QrPoll, QrStart, register
from app.modules.platform_http import (
    PlatformApiError,
    PlatformAuthError,
    PlatformError,
    PlatformRateLimitError,
)

_ACCOUNT = "reddit"
_TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
_API_BASE = "https://oauth.reddit.com"
_DEFAULT_UA_PREFIX = "xsai-platform/1.0"
_REQUIRED_FIELDS = ("client_id", "client_secret", "username", "password")
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif")

# 进程内 token 缓存：凭证摘要 -> (access_token, expires_at 时间戳)。
_token_cache: dict[str, tuple[str, float]] = {}
_TOKEN_SKEW_SECONDS = 60.0


def reset_token_cache() -> None:
    """清空 OAuth token 缓存（测试用）。"""
    _token_cache.clear()


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _require_credential(credential: Any) -> dict:
    """规整并校验五字段凭证；缺字段抛 PlatformAuthError。"""
    raw = credential if isinstance(credential, dict) else {}
    client_id = str(raw.get("client_id") or "").strip()
    client_secret = str(raw.get("client_secret") or "").strip()
    username = str(raw.get("username") or "").strip()
    password = str(raw.get("password") or "")
    user_agent = str(raw.get("user_agent") or "").strip()
    values = {
        "client_id": client_id,
        "client_secret": client_secret,
        "username": username,
        "password": password.strip(),
    }
    missing = [key for key in _REQUIRED_FIELDS if not values[key]]
    if missing:
        raise PlatformAuthError(
            "Reddit 凭证不完整，缺少 " + "、".join(missing)
            + "（需要 script 应用的 client_id/client_secret 与 Reddit 账号密码）",
            platform=_ACCOUNT,
        )
    if not user_agent:
        user_agent = f"{_DEFAULT_UA_PREFIX} (by /u/{username})"
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "username": username,
        "password": password,
        "user_agent": user_agent,
    }


def _cache_key(cred: dict) -> str:
    raw = "|".join(
        [cred["client_id"], cred["client_secret"], cred["username"], cred["password"], cred["user_agent"]]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- HTTP / OAuth


def _status_error(status: int, message: str, context: str) -> PlatformError:
    prefix = context or "Reddit 请求失败"
    suffix = f"：{message}" if message else ""
    if status == 401:
        return PlatformAuthError(
            f"{prefix}：登录态无效或凭证被拒绝（HTTP 401）{suffix}", platform=_ACCOUNT, http_status=status
        )
    if status == 403:
        return PlatformApiError(
            f"{prefix}：无权访问（HTTP 403，可能是私有/被封禁社区或账号受限）{suffix}",
            platform=_ACCOUNT,
            http_status=status,
        )
    if status == 429:
        return PlatformRateLimitError(
            f"{prefix}：Reddit 限流，请稍后再试（HTTP 429）", platform=_ACCOUNT, http_status=status
        )
    return PlatformApiError(
        f"{prefix}：请求失败（HTTP {status}）{suffix}", platform=_ACCOUNT, http_status=status
    )


def _resp_message(resp) -> str:
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 非 JSON 响应按文本截断
        body = None
    if isinstance(body, dict):
        msg = body.get("message") or body.get("error")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    text = str(getattr(resp, "text", "") or "").strip()
    return text[:160]


async def _fetch_token(cred: dict) -> tuple[str, float]:
    headers = {"User-Agent": cred["user_agent"], "Accept": "application/json"}
    try:
        async with rate_limit.http_client(_ACCOUNT, headers=headers, timeout=20) as client:
            resp = await client.post(
                _TOKEN_URL,
                data={
                    "grant_type": "password",
                    "username": cred["username"],
                    "password": cred["password"],
                },
                auth=(cred["client_id"], cred["client_secret"]),
            )
    except httpx.HTTPError as exc:
        raise PlatformApiError(f"Reddit 登录接口网络错误：{exc}", platform=_ACCOUNT) from exc
    status = int(getattr(resp, "status_code", 0) or 0)
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001 非 JSON 错误页
        payload = None
    payload = payload if isinstance(payload, dict) else {}
    error = str(payload.get("error") or "").strip()
    message = str(payload.get("message") or "").strip()
    if status == 429:
        raise PlatformRateLimitError(
            "Reddit 登录接口限流，请稍后再试", platform=_ACCOUNT, http_status=status
        )
    if status >= 400 or error:
        detail = error or message or f"HTTP {status}"
        if status in (401, 403) or error in (
            "invalid_grant",
            "invalid_client",
            "unauthorized_client",
            "invalid_token",
        ):
            raise PlatformAuthError(
                f"Reddit 凭证无效或登录失败：{detail}（请检查 client_id/client_secret/用户名/密码，"
                "且 App 类型为 script）",
                platform=_ACCOUNT,
                http_status=status,
            )
        raise PlatformApiError(
            f"Reddit 登录接口返回错误：{detail}", platform=_ACCOUNT, http_status=status
        )
    token = str(payload.get("access_token") or "").strip()
    if not token:
        raise PlatformAuthError(
            "Reddit 登录接口未返回 access_token（请检查 App 类型是否为 script 及账号密码）",
            platform=_ACCOUNT,
        )
    expires_in = _to_int(payload.get("expires_in")) or 3600
    return token, time.time() + max(60, expires_in)


async def _get_token(cred: dict, *, force: bool = False) -> str:
    key = _cache_key(cred)
    if not force:
        cached = _token_cache.get(key)
        if cached is not None and cached[1] - _TOKEN_SKEW_SECONDS > time.time():
            return cached[0]
    token, expires_at = await _fetch_token(cred)
    _token_cache[key] = (token, expires_at)
    return token


async def _get_json(cred: dict, path: str, params: dict | None = None, *, context: str = "") -> dict:
    """GET oauth.reddit.com 接口；401 时强制刷新 token 重试一次。"""
    query = dict(params or {})
    query.setdefault("raw_json", 1)
    context = context or "Reddit 请求失败"
    for attempt in (0, 1):
        token = await _get_token(cred, force=attempt == 1)
        headers = {
            "User-Agent": cred["user_agent"],
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        try:
            async with rate_limit.http_client(
                _ACCOUNT, headers=headers, timeout=25, follow_redirects=True
            ) as client:
                resp = await client.get(f"{_API_BASE}{path}", params=query)
        except httpx.HTTPError as exc:
            raise PlatformApiError(f"{context}：网络错误：{exc}", platform=_ACCOUNT) from exc
        status = int(getattr(resp, "status_code", 0) or 0)
        if status == 401 and attempt == 0:
            _token_cache.pop(_cache_key(cred), None)
            continue
        if not (200 <= status < 300):
            raise _status_error(status, _resp_message(resp), context)
        try:
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001 非 JSON 通常意味着被拦截或登录失效
            raise PlatformApiError(
                f"{context}：平台返回非 JSON 响应（可能被拦截或登录态失效）",
                platform=_ACCOUNT,
                http_status=status,
            ) from exc
        if not isinstance(payload, dict):
            raise PlatformApiError(f"{context}：平台返回格式异常（非 JSON 对象）", platform=_ACCOUNT)
        error = payload.get("error")
        if isinstance(error, int) or (isinstance(error, str) and error.isdigit()):
            code = int(error)
            message = str(payload.get("message") or "").strip()
            if code == 429:
                raise PlatformRateLimitError(
                    f"{context}：Reddit 限流，请稍后再试", platform=_ACCOUNT, code=code
                )
            if code == 401:
                raise PlatformAuthError(
                    f"{context}：登录态无效（code=401）", platform=_ACCOUNT, code=code
                )
            raise PlatformApiError(
                f"{context}：Reddit 返回错误（code={code}）{('：' + message) if message else ''}",
                platform=_ACCOUNT,
                code=code,
            )
        return payload
    raise PlatformAuthError(f"{context}：登录态无效（access_token 被拒绝）", platform=_ACCOUNT)


# ---------------------------------------------------------------- 数据映射


def _listing_children(payload: Any) -> list[dict]:
    data = (payload or {}).get("data") if isinstance(payload, dict) else None
    children = (data or {}).get("children") if isinstance(data, dict) else None
    return [child for child in (children or []) if isinstance(child, dict)]


def _listing_posts(payload: Any) -> list[dict]:
    """只取 t3（帖子）子项；评论（t1）等其它 kind 直接跳过。"""
    out: list[dict] = []
    for child in _listing_children(payload):
        if child.get("kind") != "t3":
            continue
        data = child.get("data")
        if isinstance(data, dict):
            out.append(data)
    return out


def _listing_after(payload: Any) -> str:
    data = (payload or {}).get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return ""
    return str(data.get("after") or "").strip()


def _cover_url(post: dict, link: str, *, is_image: bool) -> str:
    thumb = str(post.get("thumbnail") or "").strip()
    if not thumb.startswith("http"):
        thumb = ""
    preview = ""
    images = ((post.get("preview") or {}).get("images") or []) if isinstance(post.get("preview"), dict) else []
    if images and isinstance(images[0], dict):
        source = images[0].get("source") or {}
        if isinstance(source, dict):
            preview = html.unescape(str(source.get("url") or "")).strip()
    if is_image:
        return preview or thumb or link
    return thumb or preview


def _is_image_link(link: str) -> bool:
    if not link:
        return False
    try:
        path = urlsplit(link).path.lower()
    except ValueError:
        return False
    return path.endswith(_IMAGE_EXTS)


def _post_to_item(post: dict) -> dict | None:
    """Reddit 帖子（t3）→ 统一 content item。"""
    pid = str(post.get("id") or "").strip()
    if not pid:
        return None
    subreddit = str(post.get("subreddit") or "").strip()
    author = str(post.get("author") or "").strip()
    permalink = str(post.get("permalink") or "").strip()
    link = str(post.get("url_overridden_by_dest") or post.get("url") or "").strip()
    if permalink.startswith("/"):
        url = f"https://www.reddit.com{permalink}"
    elif permalink.startswith("http"):
        url = permalink
    else:
        url = link or f"https://www.reddit.com/comments/{pid}"

    reddit_video = ((post.get("media") or {}).get("reddit_video") or {}) if isinstance(post.get("media"), dict) else {}
    is_video = bool(post.get("is_video")) or bool(isinstance(reddit_video, dict) and reddit_video.get("fallback_url"))
    is_image = (not is_video) and (
        str(post.get("post_hint") or "").strip() == "image"
        or (not post.get("is_self") and _is_image_link(link))
        or bool(post.get("is_gallery"))
    )
    if is_video:
        content_type = "video"
    elif is_image:
        content_type = "image"
    else:
        content_type = "article"

    title = str(post.get("title") or "").strip()
    if not title:
        selftext = str(post.get("selftext") or "").strip()
        title = selftext[:120] or f"Reddit 帖子 {pid}"

    created = post.get("created_utc")
    published_at = ""
    try:
        ts = float(created) if created not in (None, "") else 0.0
    except (TypeError, ValueError):
        ts = 0.0
    if ts > 0:
        published_at = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()

    metrics: dict = {}
    score = _to_int(post.get("score"))
    comments = _to_int(post.get("num_comments"))
    if score is not None:
        metrics["like"] = score
    if comments is not None:
        metrics["comment"] = comments

    # 博主维度：社区来源以社区为创作者（r/<sub>）；用户投稿（作者非该社区的唯一归属）仍以帖子作者记。
    creator_name = f"r/{subreddit}" if subreddit else ""
    creator_id = subreddit or author
    extra: dict = {
        "subreddit": subreddit,
        "author": author,
        "permalink": permalink,
    }
    if is_image and link:
        extra["download_url"] = link

    return {
        "external_id": f"t3_{pid}",
        "content_type": content_type,
        "title": title,
        "author_name": creator_name or author,
        "author_id": creator_id,
        "url": url,
        "cover_url": _cover_url(post, link, is_image=is_image),
        "published_at": published_at,
        "duration_sec": None,
        "metrics": metrics,
        "extra": extra,
    }


def _parse_target(remote_id: str) -> tuple[str, str]:
    """把创作者标识解析成 (kind, name)：kind 为 ``subreddit`` 或 ``user``。

    支持 ``rust`` / ``r/rust`` / ``/r/rust`` / ``https://www.reddit.com/r/rust/``
    与 ``u/name`` / ``user/name`` / ``@name`` / ``https://www.reddit.com/user/name``。
    裸名称默认按社区（subreddit）处理。
    """
    text = str(remote_id or "").strip()
    if not text:
        return "subreddit", ""
    if text.startswith(("http://", "https://")):
        text = urlsplit(text).path
    text = text.strip("/")
    if text.startswith("@"):
        return "user", text[1:].strip()
    parts = [part for part in text.split("/") if part]
    if len(parts) >= 2 and parts[0].lower() in ("r", "subreddit"):
        return "subreddit", parts[1].strip()
    if len(parts) >= 2 and parts[0].lower() in ("u", "user", "users"):
        return "user", parts[1].strip()
    if parts:
        return "subreddit", parts[0].strip()
    return "subreddit", ""


async def _paged_posts(cred: dict, path: str, *, limit: int, context: str) -> list[dict]:
    """按 after 游标翻页拉取帖子列表，直到够 limit 条或没有下一页。"""
    target = max(1, int(limit or 20))
    items: list[dict] = []
    after = ""
    while len(items) < target:
        page_size = min(100, target - len(items))
        params: dict = {"limit": page_size}
        if after:
            params["after"] = after
        payload = await _get_json(cred, path, params, context=context)
        posts = _listing_posts(payload)
        if not posts:
            break
        for post in posts:
            item = _post_to_item(post)
            if item is not None:
                items.append(item)
            if len(items) >= target:
                break
        after = _listing_after(payload)
        if not after:
            break
    return items[:target]


# ---------------------------------------------------------------- 搜索 / 指标


async def search_reddit(keyword: str, credential: dict, limit: int, sort: str) -> list[dict]:
    """关键词搜索帖子（/search?type=link）。popular → relevance，latest → new。"""
    cred = _require_credential(credential)
    count = max(1, min(int(limit or 25), 100))
    sort_param = "new" if sort == "latest" else "relevance"
    items: list[dict] = []
    after = ""
    while len(items) < count:
        page_size = min(100, count - len(items))
        params: dict = {
            "q": keyword,
            "sort": sort_param,
            "type": "link",
            "limit": page_size,
        }
        if after:
            params["after"] = after
        payload = await _get_json(cred, "/search", params, context="Reddit 搜索失败")
        posts = _listing_posts(payload)
        if not posts:
            break
        for post in posts:
            item = _post_to_item(post)
            if item is not None:
                items.append(item)
            if len(items) >= count:
                break
        after = _listing_after(payload)
        if not after:
            break
    return items[:count]


async def fetch_metrics_reddit(external_id: str, credential: dict) -> dict | None:
    """指标刷新：/by_id/t3_<id> 取 score 与 num_comments；失败返回 None。"""
    try:
        cred = _require_credential(credential)
    except PlatformError:
        return None
    name = str(external_id or "").strip()
    if not name:
        return None
    if not name.startswith("t3_"):
        name = f"t3_{name}"
    try:
        payload = await _get_json(cred, f"/by_id/{name}", context="Reddit 指标刷新失败")
    except PlatformError:
        return None
    posts = _listing_posts(payload)
    if not posts:
        return None
    post = posts[0]
    metrics = {
        "like": _to_int(post.get("score")),
        "comment": _to_int(post.get("num_comments")),
    }
    return metrics if any(v is not None for v in metrics.values()) else None


# ---------------------------------------------------------------- 适配器


class RedditAdapter:
    platform = "reddit"
    label = "Reddit"
    credential_kind = "cookie"
    supports_qr = False
    credential_fields = [
        {"key": "client_id", "label": "Reddit App client_id（script 应用的 14 位 ID）", "required": True},
        {"key": "client_secret", "label": "Reddit App client_secret", "required": True},
        {"key": "username", "label": "Reddit 用户名", "required": True},
        {"key": "password", "label": "Reddit 密码", "required": True},
        {
            "key": "user_agent",
            "label": "User-Agent（可选，默认 xsai-platform/1.0 (by /u/用户名)）",
            "required": False,
        },
    ]
    singleton_sync_sources: tuple[str, ...] = ("favorite",)

    def parse_manual_input(self, raw: dict) -> dict:
        raw = raw if isinstance(raw, dict) else {}
        labels = {
            "client_id": "client_id",
            "client_secret": "client_secret",
            "username": "username",
            "password": "password",
        }
        missing = [
            label
            for key, label in labels.items()
            if not str(raw.get(key) or "").strip()
        ]
        if missing:
            raise ValueError("Reddit 凭证缺少必填字段：" + "、".join(missing))
        # password 保持用户输入原样（不 strip），其余由 _require_credential 规整
        return _require_credential(raw)

    async def qr_start(self) -> QrStart:  # pragma: no cover - 平台无扫码
        raise ValueError("Reddit 暂不支持扫码登录，请填写 OAuth 应用凭证")

    async def qr_poll(self, session_data: dict) -> QrPoll:  # pragma: no cover - 平台无扫码
        raise ValueError("Reddit 暂不支持扫码登录，请填写 OAuth 应用凭证")

    async def check(self, credential: dict) -> CheckResult:
        try:
            cred = _require_credential(credential)
        except PlatformError as exc:
            return CheckResult(ok=False, message=str(exc))
        try:
            me = await _get_json(cred, "/api/v1/me", context="Reddit 体检失败")
        except PlatformAuthError as exc:
            return CheckResult(ok=False, message=f"登录态无效：{exc}")
        except PlatformError as exc:
            return CheckResult(ok=False, message=str(exc))
        name = str(me.get("name") or cred["username"]).strip()
        return CheckResult(ok=True, message="在线", external_id=name, display_name=name)

    async def fetch_source(
        self,
        credential: dict,
        source_type: str,
        remote_id: str,
        limit: int,
        *,
        full: bool = False,
    ) -> list[dict]:
        if source_type not in ("creator", "favorite"):
            return []
        cred = _require_credential(credential)
        target = max(1, int(limit or 20))
        if full:
            target = max(target, 1000)
        if source_type == "favorite":
            return await _paged_posts(
                cred,
                f"/user/{cred['username']}/saved",
                limit=target,
                context="Reddit 收藏拉取失败",
            )
        kind, name = _parse_target(remote_id)
        if not name:
            raise PlatformApiError(
                "Reddit 博主标识为空：请填 r/社区名、u/用户名 或对应链接", platform=_ACCOUNT
            )
        if kind == "user":
            return await _paged_posts(
                cred, f"/user/{name}/submitted", limit=target, context=f"Reddit 用户 u/{name} 投稿拉取失败"
            )
        return await _paged_posts(
            cred, f"/r/{name}/new", limit=target, context=f"Reddit 社区 r/{name} 拉取失败"
        )

    async def list_sources(self, credential: dict, source_type: str) -> list[dict]:
        if source_type == "favorite":
            return [{"remote_id": "saved", "title": "我的收藏"}]
        return []

    async def list_followings(self, credential: dict, limit: int | None = None) -> list[dict]:
        """我加入的社区（/subreddits/mine/subscriber）→ 关注列表。"""
        cred = _require_credential(credential)
        max_count = None if limit is None else max(1, int(limit))
        items: list[dict] = []
        after = ""
        while True:
            page_size = 100 if max_count is None else min(100, max_count - len(items))
            if page_size <= 0:
                break
            params: dict = {"limit": page_size}
            if after:
                params["after"] = after
            payload = await _get_json(
                cred, "/subreddits/mine/subscriber", params, context="Reddit 关注列表拉取失败"
            )
            children = _listing_children(payload)
            if not children:
                break
            for child in children:
                data = child.get("data") if child.get("kind") == "t5" else None
                if not isinstance(data, dict):
                    continue
                name = str(data.get("display_name") or "").strip()
                if not name:
                    continue
                icon = html.unescape(str(data.get("icon_img") or data.get("community_icon") or "")).strip()
                items.append(
                    {
                        "author_id": name,
                        "author_name": f"r/{name}",
                        "avatar": icon,
                        "home_url": f"https://www.reddit.com/r/{name}",
                        "signature": str(data.get("public_description") or "").strip(),
                        "verified": False,
                        "follower_count": _to_int(data.get("subscribers")) or 0,
                        "like_count": 0,
                        "raw": {"subreddit": name, "over18": bool(data.get("over18"))},
                    }
                )
                if max_count is not None and len(items) >= max_count:
                    break
            after = _listing_after(payload)
            if not after or (max_count is not None and len(items) >= max_count):
                break
        return items

    async def fetch_follower_count(self, credential: dict, remote_id: str) -> int:
        """社区订阅数（/r/<name>/about → subscribers）；用户返回 0。"""
        try:
            cred = _require_credential(credential)
            kind, name = _parse_target(remote_id)
            if kind != "subreddit" or not name:
                return 0
            payload = await _get_json(
                cred, f"/r/{name}/about", context="Reddit 社区信息拉取失败"
            )
        except PlatformError:
            return 0
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return 0
        return _to_int(data.get("subscribers")) or 0


register(RedditAdapter())

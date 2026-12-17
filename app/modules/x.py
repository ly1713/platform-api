"""X（Twitter）平台适配器：Cookie 凭证、体检、推文/书签/关注/指标与关键词搜索。

凭证 JSON：``{"cookie": "auth_token=...; ct0=...; twid=u%3D<uid>; ..."}``
（从已登录的 x.com 复制的整段 Cookie；可选 ``external_id`` 由 ``twid`` 解析出来）。

实现要点：
- 网络层用 twscrape（MIT）完成 X GraphQL 请求与 ``x-client-transaction-id`` 签名；
  本模块只负责凭证解析、请求编排、把 twscrape 模型映射为平台统一 item，以及把
  twscrape 的静默失败（账号被标 inactive / 限流锁）翻译成平台异常。
- twscrape 在 import 时即启动 PostHog 遥测，必须在导入前关闭
  （``TWS_TELEMETRY=0`` / ``DO_NOT_TRACK=1``）。本模块顶层就设置这两个环境变量，
  且真正 import twscrape 延迟到首次调用。
- twscrape 把认证失效、限流等错误在内部吞掉（``HandledError`` → 换账号重试或
  静默产出空结果），所以**每次调用后必须回读账号池**：``active=False`` 视为
  登录态失效，带未到期锁视为限流。否则「Cookie 过期」会被误当成「没有内容」。
- 不落盘保存 Cookie：每次调用在临时目录建一次性账号库，用完即删；账号名用
  Cookie 摘要，避免不同凭证共享 twscrape 进程内的 XClIdGen 缓存与锁。
- 出站统一先过 ``rate_limit.acquire("x")``，代理按平台策略 ``proxy_for("x")``。
- 不实现评论抓取；下载经 yt-dlp（见 ``app.modules.media_download``）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, TypeVar
from urllib.parse import unquote, urlsplit

# 必须在 import twscrape 之前关闭遥测（telemetry 在 import 时读环境变量）。
os.environ.setdefault("TWS_TELEMETRY", "0")
os.environ.setdefault("DO_NOT_TRACK", "1")

from app.core import rate_limit  # noqa: E402
from app.core.egress import proxy_for  # noqa: E402
from app.modules.base import CheckResult, QrPoll, QrStart, register  # noqa: E402
from app.modules.platform_http import (  # noqa: E402
    PlatformApiError,
    PlatformAuthError,
    PlatformError,
    PlatformRateLimitError,
)

T = TypeVar("T")

_ACCOUNT = "x"
_REQUIRED_COOKIES = ("auth_token", "ct0")

# 认证/封禁类错误文本特征（twscrape 的 _check_rep 报错里出现这些即视为登录态问题）
_AUTH_TEXT_MARKERS = (
    "(32)",
    "could not authenticate",
    "suspended",
    "(64)",
    "(326)",
    "denied by access control",
    "logged-out",
    "missing authentication cookies",
    "unauthorized",
    "not authorized",
    "csrf",
)


# ---------------------------------------------------------------- 凭证解析


def _parse_cookie_map(raw: str) -> dict[str, str]:
    """把 Cookie 字符串 / JSON / 浏览器扩展导出（base64 或列表）解析成 dict。"""
    text = str(raw or "").strip()
    if not text:
        return {}
    candidate = text
    # 浏览器扩展导出的 base64 文本：仅在严格 base64 校验通过时采用，避免误判普通 Cookie 串
    try:
        decoded = base64.b64decode(text, validate=True).decode("utf-8")
        if decoded.strip():
            candidate = decoded
    except Exception:  # noqa: BLE001
        candidate = text
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError:
        pairs: dict[str, str] = {}
        for part in candidate.split(";"):
            if "=" not in part:
                continue
            key, val = part.split("=", 1)
            key = key.strip()
            if key:
                pairs[key] = val.strip()
        value = pairs
    if isinstance(value, dict) and "cookies" in value:
        value = value["cookies"]
    if isinstance(value, list):
        try:
            value = {item["name"]: item["value"] for item in value}
        except (KeyError, TypeError):
            raise ValueError("无效的 X Cookie 格式") from None
    if not isinstance(value, dict):
        raise ValueError("无效的 X Cookie 格式")
    return {str(k): str(v) for k, v in value.items() if str(k).strip()}


def _uid_from_cookies(cookies: dict[str, str]) -> str:
    """从 ``twid`` Cookie（``u%3D<uid>``）解析当前登录账号数字 uid。"""
    twid = str(cookies.get("twid") or "").strip()
    if not twid:
        return ""
    text = unquote(twid)
    if "%" in text:
        text = unquote(text)
    match = re.search(r"(?:^|[&|;])u=(\d+)", text) or re.search(r"u=(\d+)", text)
    return match.group(1) if match else ""


def _require_cookie(raw: str) -> str:
    cookie = str(raw or "").strip()
    if not cookie:
        raise PlatformAuthError(
            "缺少 X Cookie，请先在账号中心录入（需包含 auth_token 与 ct0）", platform="x"
        )
    try:
        cookies = _parse_cookie_map(cookie)
    except ValueError as exc:
        raise PlatformAuthError(f"无效的 X Cookie：{exc}", platform="x") from exc
    missing = [key for key in _REQUIRED_COOKIES if not cookies.get(key)]
    if missing:
        raise PlatformAuthError(
            "X Cookie 需要包含 auth_token 与 ct0（请从已登录的 x.com 复制整段 Cookie）",
            platform="x",
        )
    return cookie


def _credential_cookie(credential: dict | None) -> str:
    return str((credential or {}).get("cookie") or "")


# ---------------------------------------------------------------- twscrape 会话


_TW: Any = None


def _tw():
    """延迟导入 twscrape（同时确保遥测已关闭）。"""
    global _TW
    if _TW is None:
        os.environ.setdefault("TWS_TELEMETRY", "0")
        os.environ.setdefault("DO_NOT_TRACK", "1")
        import twscrape

        _TW = twscrape
    return _TW


@dataclass
class _Session:
    tmp: tempfile.TemporaryDirectory
    pool: Any
    api: Any
    username: str


def _account_name(cookie: str) -> str:
    # 用 Cookie 摘要当 twscrape 账号名：不同凭证互不共享 XClIdGen 缓存/锁
    return "x_" + hashlib.sha256(cookie.encode("utf-8")).hexdigest()[:16]


async def _open_session(cookie: str) -> _Session:
    tw = _tw()
    await rate_limit.acquire(_ACCOUNT)
    tmp = tempfile.TemporaryDirectory(prefix="xsai-x-")
    username = _account_name(cookie)
    pool = tw.AccountsPool(
        db_file=os.path.join(tmp.name, "accounts.db"),
        raise_when_no_account=True,
        wait_timeout=0.0,
        wait_interval=0.1,
    )
    try:
        await pool.add_account_cookies(username, cookie)
    except ValueError as exc:
        tmp.cleanup()
        raise PlatformAuthError(
            "X Cookie 需要包含 auth_token 与 ct0（请从已登录的 x.com 复制整段 Cookie）",
            platform="x",
        ) from exc
    api = tw.API(pool=pool, proxy=proxy_for("x"))
    return _Session(tmp=tmp, pool=pool, api=api, username=username)


def _lock_pending(account) -> bool:
    now = datetime.now(timezone.utc)
    for until in (getattr(account, "locks", None) or {}).values():
        if not isinstance(until, datetime):
            continue
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        if until > now:
            return True
    return False


async def _pool_problem(session: _Session) -> PlatformError | None:
    """回读 twscrape 账号池状态：被标 inactive → 登录失效；带未到期锁 → 限流。"""
    try:
        account = await session.pool.get(session.username)
    except Exception:  # noqa: BLE001 读池失败不覆盖原始结果
        return None
    if account is None:
        return None
    if not bool(getattr(account, "active", True)):
        detail = str(getattr(account, "error_msg", "") or "").strip()
        suffix = f"（{detail[:160]}）" if detail else ""
        return PlatformAuthError(
            f"X 登录态无效或账号受限{suffix}，请重新导出 Cookie",
            platform="x",
        )
    if _lock_pending(account):
        return PlatformRateLimitError("X 接口限流，请稍后再试", platform="x")
    return None


def _error_text(exc: BaseException) -> str:
    parts = [str(exc)]
    errors = getattr(exc, "errors", None)
    if errors:
        parts.extend(str(item) for item in errors)
    return " ".join(parts).lower()


async def _translate_error(session: _Session, exc: BaseException) -> PlatformError:
    """把 twscrape 异常翻译成平台异常（优先参考账号池状态）。"""
    problem = await _pool_problem(session)
    if problem is not None:
        return problem
    tw = _tw()
    text = _error_text(exc)
    if isinstance(exc, tw.NoAccountError):
        return PlatformAuthError(
            "X 账号不可用（登录态可能已失效或被限流），请重新导出 Cookie 后再试",
            platform="x",
        )
    if isinstance(exc, tw.GqlFeaturesOutdatedError):
        return PlatformApiError(
            "X 接口字段已变化（GQL features 过期），需要升级 twscrape 依赖", platform="x"
        )
    if isinstance(exc, tw.ApiError):
        if "rate limit" in text or "(88)" in text or "429" in text:
            return PlatformRateLimitError(f"X 接口限流：{exc}", platform="x")
        if any(marker in text for marker in _AUTH_TEXT_MARKERS):
            return PlatformAuthError(f"X 登录态无效：{exc}", platform="x")
        return PlatformApiError(f"X 接口错误：{exc}", platform="x")
    if isinstance(exc, tw.AbortReqError):
        if "cloudflare" in text or "blocked by" in text:
            return PlatformRateLimitError(f"X 请求被拦截（风控）：{exc}", platform="x")
        if any(marker in text for marker in _AUTH_TEXT_MARKERS):
            return PlatformAuthError(f"X 登录态无效：{exc}", platform="x")
        return PlatformApiError(f"X 请求被中止：{exc}", platform="x")
    if isinstance(exc, tw.XClIdParseError):
        return PlatformError(
            f"无法生成 X 请求签名（X 页面结构变化或网络受限）：{exc}", platform="x"
        )
    if isinstance(exc, (tw.NetworkError, tw.ConnectError, tw.HttpError)):
        return PlatformError(f"X 网络请求失败：{exc}", platform="x")
    if isinstance(exc, (tw.ParseError, tw.UserParseError)):
        return PlatformApiError(f"X 响应解析失败：{exc}", platform="x")
    if "rate limit" in text or "too many requests" in text or "429" in text:
        return PlatformRateLimitError(f"X 接口限流：{exc}", platform="x")
    return PlatformError(f"X 请求失败：{exc}", platform="x")


async def _call(cookie: str, fn: Callable[[_Session], Awaitable[T]]) -> T:
    """在一次性 twscrape 会话里执行 ``fn``，并统一翻译异常与检查账号池状态。"""
    session = await _open_session(cookie)
    try:
        try:
            result = await fn(session)
        except PlatformError as exc:
            problem = await _pool_problem(session)
            if problem is not None:
                raise problem from exc
            raise
        except Exception as exc:  # noqa: BLE001 twscrape 异常统一翻译
            raise await _translate_error(session, exc) from exc
        # twscrape 会把认证失效/限流吞成空结果：正常返回后同样要回读账号池
        problem = await _pool_problem(session)
        if problem is not None:
            raise problem
        return result
    finally:
        session.tmp.cleanup()


async def _drain(gen) -> list:
    return [item async for item in gen]


# ---------------------------------------------------------------- 模型映射


def _best_video_url(video) -> str:
    variants = list(getattr(video, "variants", None) or [])
    if not variants:
        return ""
    mp4 = [v for v in variants if "mp4" in str(getattr(v, "contentType", "") or "").lower()]
    pool = mp4 or variants
    best = max(pool, key=lambda v: int(getattr(v, "bitrate", 0) or 0))
    return str(getattr(best, "url", "") or "")


def _to_int(value, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _tweet_metrics(tweet) -> dict:
    metrics: dict[str, int] = {}
    views = getattr(tweet, "viewCount", None)
    if views is not None:
        parsed = _to_int(views, default=-1)
        if parsed >= 0:
            metrics["play"] = parsed
    metrics["like"] = _to_int(getattr(tweet, "likeCount", 0))
    metrics["comment"] = _to_int(getattr(tweet, "replyCount", 0))
    metrics["favorite"] = _to_int(getattr(tweet, "bookmarkedCount", 0))
    metrics["share"] = _to_int(getattr(tweet, "retweetCount", 0)) + _to_int(
        getattr(tweet, "quoteCount", 0)
    )
    return metrics


def _clean_text(value) -> str:
    return " ".join(str(value or "").split())


def _published_iso(value: Any) -> str | None:
    if not isinstance(value, datetime):
        return None
    dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _tweet_to_item(tweet) -> dict | None:
    """把 twscrape Tweet 映射为平台统一 item。

    转推（retweetedTweet 非空）以原推文作为内容主体，external_id 也用原推文 id：
    同一条原推被转多次时应收敛成同一条内容，而不是重复入库。
    """
    source = getattr(tweet, "retweetedTweet", None) or tweet
    tid = str(getattr(source, "id_str", "") or getattr(source, "id", "") or "").strip()
    if not tid:
        return None
    user = getattr(source, "user", None)
    username = str(getattr(user, "username", "") or "").strip()
    author_id = str(getattr(user, "id", "") or "").strip()
    author_name = str(getattr(user, "displayname", "") or username or author_id).strip()

    media = getattr(source, "media", None)
    if media is None:
        media = getattr(tweet, "media", None)
    videos = list(getattr(media, "videos", None) or [])
    animated = list(getattr(media, "animated", None) or [])
    photos = list(getattr(media, "photos", None) or [])

    content_type = "article"
    cover_url = ""
    download_url = ""
    duration_sec: int | None = None
    if videos:
        video = max(videos, key=lambda v: _to_int(getattr(v, "duration", 0)))
        content_type = "video"
        download_url = _best_video_url(video)
        cover_url = str(getattr(video, "thumbnailUrl", "") or "")
        ms = _to_int(getattr(video, "duration", 0))
        duration_sec = max(1, round(ms / 1000)) if ms > 0 else None
    elif animated:
        gif = animated[0]
        content_type = "video"
        download_url = str(getattr(gif, "videoUrl", "") or "")
        cover_url = str(getattr(gif, "thumbnailUrl", "") or "")
    elif photos:
        content_type = "image"
        cover_url = str(getattr(photos[0], "url", "") or "")
    if not cover_url and photos:
        cover_url = str(getattr(photos[0], "url", "") or "")

    article = getattr(source, "article", None)
    title = _clean_text(getattr(source, "rawContent", ""))[:120]
    if not title and article is not None:
        title = _clean_text(getattr(article, "title", ""))[:120]
    if not title:
        title = f"@{username or author_id or 'x'} 的推文"

    url = str(getattr(source, "url", "") or "") or (
        f"https://x.com/{username or 'i'}/status/{tid}"
    )
    extra: dict[str, Any] = {}
    if username:
        extra["username"] = username
    if download_url:
        extra["download_url"] = download_url
    return {
        "external_id": tid,
        "content_type": content_type,
        "title": title,
        "author_name": author_name,
        "author_id": author_id,
        "url": url,
        "cover_url": cover_url,
        "published_at": _published_iso(getattr(source, "date", None)),
        "duration_sec": duration_sec,
        "metrics": _tweet_metrics(source),
        "extra": extra,
    }


def _normalize_handle(remote_id: str) -> str:
    text = str(remote_id or "").strip()
    if text.startswith(("http://", "https://")):
        path = urlsplit(text).path.strip("/")
        text = path.split("/")[0] if path else ""
    return text.lstrip("@")


async def _resolve_user(api, remote_id: str):
    text = str(remote_id or "").strip()
    if text.isdigit():
        return await api.user_by_id(int(text))
    handle = _normalize_handle(text)
    if not handle:
        return None
    return await api.user_by_login(handle)


# ---------------------------------------------------------------- 搜索 / 指标


async def search_x(keyword: str, cookie: str, limit: int, sort: str) -> list[dict]:
    """X 关键词搜索：需要登录态（Cookie 含 auth_token + ct0）。"""
    cookie = _require_cookie(cookie)
    count = max(1, int(limit or 20))
    product = "Top" if sort == "popular" else "Latest"

    async def run(session: _Session) -> list:
        return await _drain(
            session.api.search(keyword, limit=count, kv={"product": product})
        )

    tweets = await _call(cookie, run)
    items = [item for item in (_tweet_to_item(t) for t in tweets) if item is not None]
    return items[:count]


async def fetch_metrics_x(
    external_id: str, cookie: str, extra: dict | None = None
) -> dict | None:
    """指标刷新：按推文 id 重新拉详情。失败返回 None（由调用方决定重试）。"""
    try:
        cookie = _require_cookie(cookie)
        twid = int(str(external_id or "").strip())
    except (PlatformError, ValueError):
        return None

    async def run(session: _Session):
        return await session.api.tweet_details(twid)

    try:
        tweet = await _call(cookie, run)
    except PlatformError:
        return None
    if tweet is None:
        return None
    return _tweet_metrics(tweet)


# ---------------------------------------------------------------- 适配器


class XAdapter:
    platform = "x"
    label = "X"
    credential_kind = "cookie"
    supports_qr = False
    credential_fields = [
        {
            "key": "cookie",
            "label": "X Cookie 字符串（整段粘贴，需包含 auth_token 与 ct0）",
            "required": True,
        },
    ]
    hint_cookie_keys = ("auth_token", "ct0")
    singleton_sync_sources: tuple[str, ...] = ("favorite",)

    def parse_manual_input(self, raw: dict) -> dict:
        cookie = str((raw or {}).get("cookie") or "").strip()
        if not cookie:
            raise ValueError("X 凭证需要整段 Cookie 字符串（需包含 auth_token 与 ct0）")
        try:
            cookies = _parse_cookie_map(cookie)
        except ValueError as exc:
            raise ValueError(f"无效的 X Cookie：{exc}") from exc
        missing = [key for key in _REQUIRED_COOKIES if not cookies.get(key)]
        if missing:
            raise ValueError(
                "X Cookie 需要包含 auth_token 与 ct0（请从已登录的 x.com 复制整段 Cookie）"
            )
        out = {"cookie": cookie}
        uid = _uid_from_cookies(cookies)
        if uid:
            out["external_id"] = uid
        return out

    async def qr_start(self) -> QrStart:  # pragma: no cover - 平台无扫码
        raise ValueError("X 暂不支持扫码登录，请手动粘贴 Cookie")

    async def qr_poll(self, session_data: dict) -> QrPoll:  # pragma: no cover
        raise ValueError("X 暂不支持扫码登录，请手动粘贴 Cookie")

    async def check(self, credential: dict) -> CheckResult:
        cookie = str((credential or {}).get("cookie") or "").strip()
        try:
            cookie = _require_cookie(cookie)
        except PlatformError as exc:
            return CheckResult(ok=False, message=str(exc))
        uid = _uid_from_cookies(_parse_cookie_map(cookie))
        if not uid:
            uid = str((credential or {}).get("external_id") or "").strip()

        async def probe(session: _Session) -> CheckResult:
            if uid and uid.isdigit():
                user = await session.api.user_by_id(int(uid))
                if user is not None:
                    display = str(
                        getattr(user, "displayname", "")
                        or getattr(user, "username", "")
                        or ""
                    ).strip()
                    return CheckResult(
                        ok=True,
                        message="登录态有效",
                        external_id=str(getattr(user, "id", "") or uid),
                        display_name=display,
                    )
            # 没有 twid 或查不到自身资料：用书签接口探活（需要登录态，不依赖用户名）
            async for _ in session.api.bookmarks(limit=1):
                break
            return CheckResult(ok=True, message="登录态有效", external_id=uid, display_name="")

        try:
            return await _call(cookie, probe)
        except PlatformError as exc:
            return CheckResult(ok=False, message=str(exc))

    async def fetch_source(
        self,
        credential: dict,
        source_type: str,
        remote_id: str,
        limit: int,
        *,
        full: bool = False,
    ) -> list[dict]:
        if source_type not in ("favorite", "creator"):
            return []
        cookie = _require_cookie(_credential_cookie(credential))
        count = max(1, int(limit or 20))
        if source_type == "favorite":

            async def run_bookmarks(session: _Session) -> list:
                return await _drain(session.api.bookmarks(limit=count))

            tweets = await _call(cookie, run_bookmarks)
        else:

            async def run_creator(session: _Session) -> list:
                user = await _resolve_user(session.api, remote_id)
                if user is None:
                    raise PlatformApiError(f"找不到 X 用户：{remote_id}", platform="x")
                return await _drain(session.api.user_tweets(int(user.id), limit=count))

            tweets = await _call(cookie, run_creator)
        items = [item for item in (_tweet_to_item(t) for t in tweets) if item is not None]
        return items[:count]

    async def list_sources(self, credential: dict, source_type: str) -> list[dict]:
        if source_type == "favorite":
            return [{"remote_id": "bookmarks", "title": "我的书签"}]
        return []

    def _uid(self, credential: dict) -> str:
        uid = str((credential or {}).get("external_id") or "").strip()
        if uid.isdigit():
            return uid
        try:
            cookies = _parse_cookie_map(_credential_cookie(credential))
        except ValueError:
            return ""
        return _uid_from_cookies(cookies)

    async def list_followings(self, credential: dict, limit: int | None = None) -> list[dict]:
        cookie = _require_cookie(_credential_cookie(credential))
        uid = self._uid(credential)
        if not uid.isdigit():
            raise PlatformAuthError(
                "X Cookie 缺少 twid，无法确定当前登录账号；请重新导出完整 Cookie",
                platform="x",
            )
        max_count = -1 if limit is None else max(1, int(limit))

        async def run(session: _Session) -> list:
            return await _drain(session.api.following(int(uid), limit=max_count))

        users = await _call(cookie, run)
        items: list[dict] = []
        for user in users:
            author_id = str(getattr(user, "id", "") or "").strip()
            if not author_id:
                continue
            username = str(getattr(user, "username", "") or "").strip()
            items.append(
                {
                    "author_id": author_id,
                    "author_name": str(
                        getattr(user, "displayname", "") or username or author_id
                    ).strip(),
                    "avatar": str(getattr(user, "profileImageUrl", "") or ""),
                    "home_url": str(getattr(user, "url", "") or "")
                    or (f"https://x.com/{username}" if username else ""),
                    "signature": str(getattr(user, "rawDescription", "") or ""),
                    "verified": bool(
                        getattr(user, "verified", False) or getattr(user, "blue", False)
                    ),
                    "follower_count": _to_int(getattr(user, "followersCount", 0)),
                    "like_count": _to_int(getattr(user, "favouritesCount", 0)),
                    "raw": {
                        "screen_name": username,
                        "following_count": _to_int(getattr(user, "friendsCount", 0)),
                        "tweet_count": _to_int(getattr(user, "statusesCount", 0)),
                    },
                }
            )
            if limit is not None and len(items) >= int(limit):
                break
        return items

    async def fetch_follower_count(self, credential: dict, remote_id: str) -> int:
        cookie = _require_cookie(_credential_cookie(credential))

        async def run(session: _Session) -> int:
            user = await _resolve_user(session.api, remote_id)
            if user is None:
                return 0
            return _to_int(getattr(user, "followersCount", 0))

        try:
            return await _call(cookie, run)
        except PlatformError:
            return 0


register(XAdapter())

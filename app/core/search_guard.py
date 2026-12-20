"""关键词搜索风控底座：缓存、跨进程 single-flight、共享预算、冷却与错误分类。

搜索是「一次 MCP 调用 → 多次平台出站请求」最容易放大的入口：
- 同一个关键词反复搜：先查 ``FetchCache`` 缓存，命中零出站。
- 两个进程/用户同时搜同一个词：``search_inflight`` 表做跨进程占位，只有一个真正打上游。
- 多个 API / worker 进程各自限速会乘以进程数：``rate_limit_bucket`` 表做跨进程令牌桶，
  按「平台全局」和「平台+账号」两层扣预算，并按预估上游页数计费。
- 命中风控/限流：写平台级与账号级冷却，冷却期内不换账号硬试，有缓存仍可回缓存。
- 错误分类：auth / risk / rate_limit / network，供上层翻成明确的状态码与 Retry-After。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.core import fetch_cache, rate_limit
from app.models import RateLimitBucket, SearchInflight

logger = logging.getLogger("platform.search_guard")

# 各平台搜索一页大致返回多少条（用来把 limit 折算成上游请求页数预算）。
# 快手 GraphQL 游标循环没有显式页大小，保守按 10 条/页算。
_PAGE_SIZES: dict[str, int] = {
    "bilibili": 20,
    "douyin": 15,
    "xhs": 20,
    "zhihu": 20,
    "kuaishou": 10,
    "youtube": 20,
    "x": 20,
    "reddit": 100,
}
_DEFAULT_PAGE_SIZE = 20


class SearchBudgetError(Exception):
    """共享搜索预算不足，在等待上限内拿不到令牌。"""

    def __init__(self, message: str, *, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(1, int(retry_after_seconds))


class SearchBusyError(Exception):
    """同一个搜索 key 正在被别的进程执行，且等待超时/对方失败未留缓存。"""

    def __init__(self, message: str, *, retry_after_seconds: int = 5) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(1, int(retry_after_seconds))


@dataclass
class SearchCooldown:
    retry_after_seconds: int
    scope: str = "platform"


# ---------------- 缓存 key / 页数估算 ----------------


def normalize_keyword(keyword: str) -> str:
    """空白归一 + 大小写归一：` 露营  装备 ` 和 `露营 装备` 命中同一缓存。"""
    return " ".join((keyword or "").split()).casefold()


def search_cache_key(platform: str, keyword: str, sort: str, limit: int) -> str:
    raw = f"{platform}|{normalize_keyword(keyword)}|{sort}|{int(limit)}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]
    return f"search:{platform}:{digest}"


def estimate_search_pages(platform: str, limit: int) -> int:
    page_size = _PAGE_SIZES.get(platform, _DEFAULT_PAGE_SIZE)
    return max(1, math.ceil(max(1, int(limit)) / page_size))


def load_search_cache(db: Session, key: str) -> dict | None:
    data = fetch_cache.get_cache(db, key)
    if not isinstance(data, dict) or "items" not in data:
        return None
    return data


def save_search_cache(db: Session, key: str, payload: dict) -> None:
    count = len(payload.get("items") or [])
    ttl = (
        settings.search_empty_cache_ttl_seconds
        if count == 0
        else settings.search_cache_ttl_seconds
    )
    fetch_cache.set_cache(db, key, payload, ttl_seconds=ttl)
    db.commit()


# ---------------- 冷却 ----------------


#: 账号级冷却的读侧 key 集合。除各操作自己的 key 外还包含 ``all``：
#: 任何入口（搜索/采集/订阅同步/关注列表/评论/指标）命中风控或限流后写
#: ``all``，所有出站调用都按同一个账号冷却期统一拦截，避免换入口绕过冷却。
_ACCOUNT_COOLDOWN_OPS = (
    "all",
    "search",
    "crawl",
    "videos",
    "followings",
    "sources",
    "comments",
    "metrics",
    "download",
)


def platform_risk_key(platform: str) -> str:
    return f"cooldown:platform:{platform}:risk"


def account_cooldown_key(platform: str, account_id: int, op: str = "all") -> str:
    return f"cooldown:{platform}:{account_id}:{op}"


def account_cooldown_keys(platform: str, account_id: int) -> list[str]:
    return [account_cooldown_key(platform, account_id, op) for op in _ACCOUNT_COOLDOWN_OPS]


def platform_cooldown_remaining(db: Session, platform: str) -> int:
    return fetch_cache.cooldown_remaining(db, platform_risk_key(platform))


def account_cooldown_remaining(db: Session, platform: str, account_id: int) -> int:
    return max(
        (fetch_cache.cooldown_remaining(db, key) for key in account_cooldown_keys(platform, account_id)),
        default=0,
    )


def active_cooldown_remaining(db: Session, platform: str, account_id: int | None) -> int:
    """该平台（以及指定账号）当前还剩多少秒冷却；平台级与账号级取最大值。"""
    remain = platform_cooldown_remaining(db, platform)
    if account_id is not None:
        remain = max(remain, account_cooldown_remaining(db, platform, account_id))
    return remain


def set_cooldown_at_least(db: Session, key: str, seconds: int) -> int:
    """只延长不缩短已有冷却；返回设置后的剩余秒数。"""
    seconds = max(1, int(seconds))
    existing = fetch_cache.cooldown_remaining(db, key)
    if existing < seconds:
        fetch_cache.set_cooldown(db, key, seconds=seconds)
        return seconds
    return existing


def record_risk_cooldown(
    db: Session,
    platform: str,
    account_id: int | None = None,
    *,
    op: str | None = None,
    kind: str = "risk",
    seconds: int | None = None,
) -> int:
    """统一记录一次风控/限流冷却，返回本次后最长的剩余秒数。

    - 平台级 key：整个平台暂停出站（不换账号硬试）；
    - 账号级 ``all`` key：该账号所有入口（搜索/采集/同步/关注/评论/指标）都看到；
    - 操作级 key（如 ``search``/``crawl``）保留可读性与旧数据兼容。
    """
    if seconds is None:
        seconds = (
            settings.search_rate_limit_cooldown_seconds
            if kind == "rate_limit"
            else settings.search_risk_cooldown_seconds
        )
    seconds = max(1, int(seconds))
    remain = set_cooldown_at_least(db, platform_risk_key(platform), seconds)
    if account_id is not None:
        keys = [account_cooldown_key(platform, account_id, "all")]
        if op and op != "all":
            keys.append(account_cooldown_key(platform, account_id, op))
        for key in keys:
            remain = max(remain, set_cooldown_at_least(db, key, seconds))
    return remain


# ---------------- 跨进程共享令牌桶 ----------------


def platform_bucket_key(platform: str) -> str:
    return f"search:platform:{platform}"


def account_bucket_key(platform: str, account_id: int) -> str:
    return f"search:platform:{platform}:account:{account_id}"


def _dialect_name(db: Session) -> str:
    bind = db.get_bind()
    return getattr(getattr(bind, "dialect", None), "name", "") or ""


def _ensure_bucket(db: Session, key: str, initial_tokens: float, now: datetime) -> None:
    """确保桶行存在；并发创建时后到者忽略冲突。"""
    if _dialect_name(db) == "postgresql":
        stmt = text(
            "INSERT INTO rate_limit_bucket (key, tokens, updated_at) "
            "VALUES (:key, :tokens, :now) ON CONFLICT (key) DO NOTHING"
        )
    else:
        stmt = text(
            "INSERT OR IGNORE INTO rate_limit_bucket (key, tokens, updated_at) "
            "VALUES (:key, :tokens, :now)"
        )
    db.execute(stmt, {"key": key, "tokens": initial_tokens, "now": now})
    db.commit()


def _try_consume_bucket(
    db: Session,
    *,
    key: str,
    cost: int,
    capacity: int,
    per_minute: int,
) -> float:
    """尝试消耗 ``cost`` 个令牌；成功返回 0，不足返回还需等待的秒数。

    大请求（页数 > 配置容量）允许桶容量临时抬到该请求的页数，否则大 limit
    永远拿不到令牌；小请求仍受原容量约束，避免突发。
    """
    cost = max(1, int(cost))
    per_minute = max(1, int(per_minute))
    effective_capacity = max(1, int(capacity), cost)
    rate_per_second = per_minute / 60.0

    now = datetime.utcnow()
    _ensure_bucket(db, key, float(effective_capacity), now)

    row = db.scalar(
        select(RateLimitBucket).where(RateLimitBucket.key == key).with_for_update()
    )
    if row is None:  # 极少数竞态下被清理，保守等待重试
        return 60.0 / per_minute

    elapsed = max(0.0, (now - row.updated_at).total_seconds())
    tokens = min(float(effective_capacity), float(row.tokens) + elapsed * rate_per_second)

    if tokens + 1e-9 >= cost:
        row.tokens = max(0.0, tokens - cost)
        row.updated_at = now
        db.commit()
        return 0.0

    # 不足：不写回（下次按原始 updated_at 重算时间等价），释放锁让别的请求先看见。
    db.commit()
    return (cost - tokens) / rate_per_second


def _refund_bucket(
    db: Session,
    *,
    key: str,
    cost: int,
    capacity: int,
    per_minute: int,
) -> None:
    cost = max(1, int(cost))
    per_minute = max(1, int(per_minute))
    effective_capacity = max(1, int(capacity), cost)
    now = datetime.utcnow()
    try:
        row = db.scalar(
            select(RateLimitBucket).where(RateLimitBucket.key == key).with_for_update()
        )
        if row is None:
            return
        elapsed = max(0.0, (now - row.updated_at).total_seconds())
        tokens = min(
            float(effective_capacity),
            float(row.tokens) + elapsed * (per_minute / 60.0),
        )
        row.tokens = min(float(effective_capacity), tokens + cost)
        row.updated_at = now
        db.commit()
    except Exception:  # noqa: BLE001 退款失败只记日志，不掩盖主错误
        logger.warning("搜索预算退款失败 key=%s", key, exc_info=True)
        db.rollback()


async def acquire_search_budget(
    db: Session,
    *,
    platform: str,
    account_id: int,
    pages: int,
    timeout_seconds: float | None = None,
) -> float:
    """按「账号桶 → 平台全局桶」扣搜索预算，返回累计等待秒数。

    测试环境通过 ``rate_limit.disable()`` 关闭限速时整个预算旁路，避免既有用例变慢。
    """
    if rate_limit.is_disabled():
        return 0.0

    pages = max(1, int(pages))
    timeout = float(
        settings.search_budget_wait_seconds if timeout_seconds is None else timeout_seconds
    )
    deadline = time.monotonic() + max(0.0, timeout)
    waited = 0.0

    acct_key = account_bucket_key(platform, account_id)
    plat_key = platform_bucket_key(platform)
    acct_capacity = settings.search_account_budget_capacity
    plat_capacity = settings.search_budget_capacity
    acct_rate = settings.search_account_rate_limit_per_minute
    plat_rate = settings.search_rate_limit_per_minute

    acct_acquired = False
    plat_acquired = False
    try:
        while not acct_acquired:
            wait = _try_consume_bucket(
                db,
                key=acct_key,
                cost=pages,
                capacity=acct_capacity,
                per_minute=acct_rate,
            )
            if wait <= 0:
                acct_acquired = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0 or wait > remaining:
                raise SearchBudgetError(
                    f"{platform} 账号 #{account_id} 搜索预算已用完",
                    retry_after_seconds=math.ceil(wait),
                )
            await asyncio.sleep(wait)
            waited += wait

        while not plat_acquired:
            wait = _try_consume_bucket(
                db,
                key=plat_key,
                cost=pages,
                capacity=plat_capacity,
                per_minute=plat_rate,
            )
            if wait <= 0:
                plat_acquired = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0 or wait > remaining:
                raise SearchBudgetError(
                    f"{platform} 平台搜索预算已用完",
                    retry_after_seconds=math.ceil(wait),
                )
            await asyncio.sleep(wait)
            waited += wait
    except BaseException:
        if acct_acquired and not plat_acquired:
            _refund_bucket(
                db,
                key=acct_key,
                cost=pages,
                capacity=acct_capacity,
                per_minute=acct_rate,
            )
        raise
    return waited


# ---------------- 跨进程 single-flight ----------------


def claim_inflight(db: Session, key: str) -> str | None:
    """尝试占位；成功返回 owner token，已被占用返回 None。"""
    owner = uuid.uuid4().hex
    now = datetime.utcnow()
    expires_at = now + timedelta(seconds=max(1, settings.search_inflight_ttl_seconds))

    db.execute(
        delete(SearchInflight).where(
            SearchInflight.key == key,
            SearchInflight.expires_at <= now,
        )
    )
    if _dialect_name(db) == "postgresql":
        stmt = text(
            "INSERT INTO search_inflight (key, owner, expires_at) "
            "VALUES (:key, :owner, :expires_at) ON CONFLICT (key) DO NOTHING"
        )
    else:
        stmt = text(
            "INSERT OR IGNORE INTO search_inflight (key, owner, expires_at) "
            "VALUES (:key, :owner, :expires_at)"
        )
    result = db.execute(stmt, {"key": key, "owner": owner, "expires_at": expires_at})
    db.commit()
    return owner if (result.rowcount or 0) > 0 else None


def release_inflight(db: Session, key: str, owner: str | None) -> None:
    if not owner:
        return
    try:
        db.execute(
            delete(SearchInflight).where(
                SearchInflight.key == key,
                SearchInflight.owner == owner,
            )
        )
        db.commit()
    except Exception:  # noqa: BLE001 best-effort 清理，不能掩盖主异常
        logger.warning("释放 single-flight 占位失败 key=%s", key, exc_info=True)
        db.rollback()


def is_inflight(db: Session, key: str) -> bool:
    now = datetime.utcnow()
    row = db.get(SearchInflight, key)
    return row is not None and row.expires_at > now


async def wait_for_search_cache_or_release(
    db: Session,
    key: str,
    *,
    wait_seconds: float | None = None,
) -> dict | None:
    """等待占位者产出缓存。

    返回缓存 dict；若占位者已结束但没留下缓存则返回 None（调用方可重试占位）。
    等满仍被占用则抛 ``SearchBusyError``。
    """
    timeout = float(
        settings.search_singleflight_wait_seconds if wait_seconds is None else wait_seconds
    )
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        # 跨进程写入后要清掉本 Session 的 identity map，避免读到旧快照。
        db.expire_all()
        cached = load_search_cache(db, key)
        if cached is not None:
            return cached
        if not is_inflight(db, key):
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SearchBusyError("相同搜索仍在进行中，等待超时")
        await asyncio.sleep(min(0.2, remaining))


# ---------------- 错误分类 ----------------


def classify_search_failure(exc: BaseException) -> str:
    """把平台异常分为 auth / risk / rate_limit / business / network。"""
    from app.modules.platform_http import (
        PlatformApiError,
        PlatformAuthError,
        PlatformRateLimitError,
    )

    if isinstance(exc, PlatformAuthError):
        return "auth"
    if isinstance(exc, PlatformApiError):
        return "business"
    text_value = str(exc)
    low = text_value.lower()
    if isinstance(exc, PlatformRateLimitError):
        # 明确的 HTTP 429 或只提限流不通风控，归为可恢复限流；其余按风控处理。
        if getattr(exc, "http_status", None) == 429:
            return "rate_limit"
        if any(
            marker in low
            for marker in ("too many requests", "rate limit", "429", "requests per minute")
        ) and not any(
            marker in low for marker in ("风控", "captcha", "验证码", "blocked", "verify", "argus")
        ):
            return "rate_limit"
        return "risk"

    risk_markers = (
        "风控",
        "安全验证",
        "环境异常",
        "滑块",
        "captcha",
        "verify",
        "blocked",
        "argus",
        "-352",
        "-412",
        "请求被拦截",
    )
    if any(marker in low for marker in risk_markers):
        return "risk"
    if any(
        marker in low
        for marker in ("too many requests", "rate limit", "429", "请求过于频繁", "访问频繁")
    ):
        return "rate_limit"
    return "network"

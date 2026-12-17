"""yt-dlp 受控调用层（YouTube 抓取与通用下载共用）。

安全红线：禁用插件、自更新、ExecPP、file:// URL、任意外部下载器参数；
只暴露受控高层选项（URL、输出目录、仅音频、画质上限、Cookie、代理）。
所有调用前走平台限速，并按平台选择出站代理；超时/重试都有上限，避免任务挂死。
"""

from __future__ import annotations

import asyncio
import os
import shutil

from app.modules.platform_http import (
    PlatformAuthError,
    PlatformError,
    PlatformRateLimitError,
)

_SAFE_EXTRACT_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "no_color": True,
    "ignoreconfig": True,
    "no_check_certificates": False,
    "allow_unplayable_formats": False,
    "enable_file_urls": False,
    "geo_bypass": False,
    "socket_timeout": 15,
    "retries": 1,
    "extractor_retries": 1,
    "skip_download": True,
}

_AUTH_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "login required",
    "private video",
    "members-only",
    "cookies",
    "sign in",
    "requires authentication",
    "age-restricted",
)


def node_runtime_config() -> dict | None:
    """存在 Node.js 时返回 yt-dlp 的 js_runtimes 配置。

    YouTube 的签名挑战需要 JS 运行时；yt-dlp 默认只启用 deno，而部署机器通常
    只有 node。这里显式探测 node 并给出绝对路径，避免服务工作进程的 PATH 不含
    node 目录时悄悄退回不存在的 deno 导致解析失败。
    """
    candidates = [
        shutil.which("node"),
        os.path.expanduser("~/.local/node/bin/node"),
        "/usr/local/bin/node",
        "/usr/bin/node",
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return {"node": {"path": path}}
    return None


def build_extract_opts(
    *,
    flat: bool = True,
    limit: int | None = None,
    cookie: str = "",
    proxy: str | None = None,
    extra: dict | None = None,
) -> dict:
    opts = dict(_SAFE_EXTRACT_OPTS)
    if flat:
        opts["extract_flat"] = "in_playlist"
    if limit is not None and int(limit) > 0:
        opts["playlistend"] = max(1, int(limit))
    if cookie:
        opts["http_headers"] = {"Cookie": cookie}
    if proxy:
        opts["proxy"] = proxy
    js = node_runtime_config()
    if js:
        opts["js_runtimes"] = js
    if extra:
        opts.update(extra)
    return opts


def _run_extract(url: str, opts: dict):
    import yt_dlp

    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def translate_ytdlp_error(exc: Exception, *, platform: str) -> PlatformError:
    """把 yt-dlp 的异常文本映射成统一的平台异常类型。"""
    text = str(exc)
    low = text.lower()
    if any(k in low for k in _AUTH_MARKERS):
        return PlatformAuthError(
            f"{platform} 需要有效登录 Cookie：{text[:300]}", platform=platform
        )
    if any(
        k in low
        for k in ("429", "too many requests", "rate limit", "rate-limit", "try again later", "blocked")
    ):
        return PlatformRateLimitError(
            f"{platform} 被限流或风控：{text[:300]}", platform=platform
        )
    return PlatformError(f"{platform} 抓取失败：{text[:300]}", platform=platform)


async def extract(
    url: str,
    *,
    platform: str,
    flat: bool = True,
    limit: int | None = None,
    cookie: str = "",
    extra: dict | None = None,
):
    """在线程池里跑一次 yt-dlp 元数据提取，异常统一映射为平台异常。"""
    from app.core import rate_limit
    from app.core.egress import proxy_for

    await rate_limit.acquire(platform)
    opts = build_extract_opts(
        flat=flat,
        limit=limit,
        cookie=cookie,
        proxy=proxy_for(platform),
        extra=extra,
    )
    try:
        return await asyncio.to_thread(_run_extract, url, opts)
    except PlatformError:
        raise
    except ImportError as exc:
        raise PlatformError(f"{platform} 抓取失败：yt-dlp 未安装", platform=platform) from exc
    except Exception as exc:  # noqa: BLE001 yt-dlp 异常种类繁多，统一映射
        raise translate_ytdlp_error(exc, platform=platform) from exc

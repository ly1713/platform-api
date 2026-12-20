"""通用媒体下载：yt-dlp 安全封装。协议来源：yt-dlp（Unlicense）。

安全红线（见开发总纲 §3.9）：默认禁用插件、自更新、ExecPP、file:// URL、
任意外部下载器参数。只暴露受控的高层选项：目标 URL、输出目录、是否仅音频。
外部 API/skill 不得提交绝对输出路径或任意 yt-dlp 参数。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

from app.domain.download import (
    DOWNLOAD_ERR_AUTH,
    DOWNLOAD_ERR_DIR_UNCONFIGURED,
    DOWNLOAD_ERR_EMPTY_OUTPUT,
    DOWNLOAD_ERR_FAILED,
    DOWNLOAD_ERR_HTTP,
    DOWNLOAD_ERR_INVALID_CONTENT,
    DOWNLOAD_ERR_MERGE,
    DOWNLOAD_ERR_NETWORK,
    DOWNLOAD_ERR_NO_URL,
    DOWNLOAD_ERR_RATE_LIMITED,
    DOWNLOAD_ERR_TOOL_MISSING,
)
from app.modules.media_naming import sanitize_component


@dataclass
class DownloadResult:
    ok: bool
    video_file: str = ""  # 相对输出目录的文件名
    audio_file: str = ""
    title: str = ""
    duration: int = 0
    message: str = ""
    # 多P/多产物下载的逐项结果（PartResult），由 handler 汇总上报。
    parts: list = field(default_factory=list)
    # 失败分类：error_code 给 handler 映射重试策略；retryable=False 表示确定性失败，
    # 重试同一配置/同一 URL 不会变好，不应走退避重试。
    error_code: str = ""
    retryable: bool = True


class _InvalidMediaContent(RuntimeError):
    """上游返回的不是媒体（HTML/JSON 错误页等），不能当成视频落盘。"""


_MEDIA_CONTENT_TYPES = ("video/", "audio/")
_BINARY_CONTENT_TYPES = (
    "application/octet-stream",
    "binary/octet-stream",
    "application/mp4",
    "application/ogg",
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
)


def _is_media_content_type(content_type: str) -> bool:
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if not ctype:
        return True  # 有些 CDN 不给 Content-Type，靠首块嗅探兜底
    if ctype.startswith(_MEDIA_CONTENT_TYPES) or ctype in _BINARY_CONTENT_TYPES:
        return True
    # 明确的文本/错误页类型一定不是媒体；未知 application/* 先放行，由首块嗅探决定，
    # 避免误伤使用特殊 MIME 的 CDN。
    if ctype.startswith(("text/", "image/")):
        return False
    if ctype in (
        "application/json",
        "application/xml",
        "application/javascript",
        "application/xhtml+xml",
        "application/x-www-form-urlencoded",
    ):
        return False
    return True


def _looks_like_text_document(head: bytes) -> bool:
    """首块是否是 HTML/XML/JSON 错误页（而不是媒体二进制）。"""
    sample = (head or b"")[:64].lstrip().lower()
    if not sample:
        return False
    return sample.startswith((b"<!doctype", b"<html", b"<head", b"<body", b"<?xml", b"<xml", b"{", b"["))


def _invalid_media_message(prefix: str, content_type: str = "") -> str:
    detail = f"（Content-Type: {content_type}）" if content_type else ""
    return (
        f"{prefix}：上游返回的不是媒体文件{detail}，可能是网页/JSON 错误响应"
        "（登录态失效、链接过期或触发风控）"
    )


def _http_failure(status_code: int, prefix: str = "直链下载失败") -> DownloadResult:
    if status_code == 429:
        return DownloadResult(
            ok=False,
            message=f"{prefix}：HTTP {status_code}（平台限流）",
            error_code=DOWNLOAD_ERR_RATE_LIMITED,
            retryable=True,
        )
    if 400 <= status_code < 500:
        return DownloadResult(
            ok=False,
            message=f"{prefix}：HTTP {status_code}",
            error_code=DOWNLOAD_ERR_HTTP,
            retryable=False,
        )
    return DownloadResult(
        ok=False,
        message=f"{prefix}：HTTP {status_code}",
        error_code=DOWNLOAD_ERR_NETWORK,
        retryable=True,
    )


# yt-dlp 安全基线选项：关掉一切危险开关
_SAFE_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "no_color": True,
    "ignoreconfig": True,  # 不读用户 yt-dlp 配置
    "no_check_certificates": False,
    "allow_unplayable_formats": False,
    "enable_file_urls": False,  # 禁 file:// URL
    "geo_bypass": False,
}


def _as_dir(out_dir) -> Path | None:
    """统一把输出目录规整成 Path；空目录返回 None（调用方需判空）。

    ``resolve_asset_dir`` 返回的是 str（storage_root + relative_path 拼出来的），
    而本模块按 Path 使用（``.mkdir()`` / ``.glob()``）。在边界处归一化，
    避免 ``'str' object has no attribute 'mkdir'`` 这类只在真实下载时才炸的错。
    注意 ``Path("")`` 会变成 ``"."``，所以空值必须在这里就挡掉。
    """
    if out_dir is None:
        return None
    if isinstance(out_dir, Path):
        return out_dir
    text = str(out_dir).strip()
    return Path(text) if text else None


def _build_opts(
    out_dir: Path,
    audio_only: bool,
    cookie: str = "",
    max_height: int | None = None,
    proxy: str | None = None,
) -> dict:
    opts = dict(_SAFE_OPTS)
    opts["outtmpl"] = str(out_dir / "%(id)s.%(ext)s")
    opts["paths"] = {"home": str(out_dir)}
    if audio_only:
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "wav", "preferredquality": "192"}
        ]
    else:
        if max_height:
            opts["format"] = (
                f"bestvideo[height<={max_height}][ext=mp4]+bestaudio[ext=m4a]/"
                f"best[height<={max_height}][ext=mp4]/"
                f"bestvideo[height<={max_height}]+bestaudio/best[height<={max_height}]"
            )
        else:
            opts["format"] = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
        opts["merge_output_format"] = "mp4"
    if cookie:
        opts["http_headers"] = {"Cookie": cookie}
    if proxy:
        opts["proxy"] = proxy
    from app.modules.ytdlp_util import node_runtime_config

    js = node_runtime_config()
    if js:
        opts["js_runtimes"] = js
    return opts


def _run_download(
    url: str,
    out_dir: Path,
    audio_only: bool,
    cookie: str,
    max_height: int | None = None,
    platform: str = "media",
) -> DownloadResult:
    try:
        import yt_dlp
    except ImportError:
        return DownloadResult(
            ok=False,
            message="yt-dlp 未安装（uv sync 时应已包含）",
            error_code=DOWNLOAD_ERR_TOOL_MISSING,
            retryable=False,
        )

    out_dir = _as_dir(out_dir)
    if out_dir is None:
        return DownloadResult(
            ok=False,
            message="未指定下载目录（存储根未配置）",
            error_code=DOWNLOAD_ERR_DIR_UNCONFIGURED,
            retryable=False,
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    from app.core.egress import proxy_for

    opts = _build_opts(
        out_dir, audio_only, cookie, max_height=max_height, proxy=proxy_for(platform)
    )
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as exc:  # yt-dlp 内部异常种类繁多，统一兜住
        from app.modules.platform_http import looks_like_auth

        message = f"下载失败: {exc}"
        auth_failure = looks_like_auth(str(exc))
        return DownloadResult(
            ok=False,
            message=message,
            error_code=DOWNLOAD_ERR_AUTH if auth_failure else DOWNLOAD_ERR_FAILED,
            retryable=not auth_failure,
        )

    vid = info.get("id", "")
    title = info.get("title", "")
    duration = int(info.get("duration") or 0)
    # 找出实际产物文件名
    produced = sorted(p.name for p in out_dir.glob(f"{vid}.*"))
    video_file = next((n for n in produced if n.endswith(".mp4")), "")
    audio_file = next((n for n in produced if n.endswith((".wav", ".m4a", ".mp3"))), "")
    if audio_only and not audio_file:
        audio_file = produced[0] if produced else ""
    if not audio_only and not video_file:
        video_file = produced[0] if produced else ""
    return DownloadResult(
        ok=bool(produced),
        video_file=video_file,
        audio_file=audio_file,
        title=title,
        duration=duration,
        message="下载完成" if produced else "未产出文件",
        error_code="" if produced else DOWNLOAD_ERR_EMPTY_OUTPUT,
        retryable=bool(produced),
    )


async def download(
    url: str,
    out_dir: "Path | str",
    audio_only: bool = False,
    cookie: str = "",
    *,
    max_height: int | None = None,
    platform: str = "media",
) -> DownloadResult:
    """异步包装：yt-dlp 是同步阻塞的，丢到线程池执行。

    ``out_dir`` 允许是 str（``resolve_asset_dir`` 的返回值），内部会归一化成 Path。
    ``platform`` 用于按平台选择出站代理（缺省沿用通用的 media 代理）。
    """
    return await asyncio.to_thread(
        _run_download, url, out_dir, audio_only, cookie, max_height, platform
    )

async def download_direct(
    url: str,
    out_dir: "Path | str",
    cookie: str = "",
    *,
    mirror_urls: list[str] | None = None,
    retries: int = 3,
    name: str = "",
) -> DownloadResult:
    """直链下载（照抄抖小云 TryDownloadOnceAsync + DownloadAsync 的镜像轮换重试）。

    抖小云抓取时就把 `video.play_addr` 的直链存下来，下载阶段只做一次带 Cookie 的
    HTTP GET，不依赖 yt-dlp（抖音页面下载要求 fresh cookies，很脆）。

    抖音直链带 ``sign=`` 签名，会过期、也可能被 CDN 限流。抖小云的做法是失败后
    轮换同一视频的其它镜像 URL 并把重试延迟翻倍；这里照做：
    ``mirror_urls`` 给出全部候选地址，逐条尝试，全部失败才判失败。
    """
    import httpx

    out_dir = _as_dir(out_dir)
    if out_dir is None:
        return DownloadResult(
            ok=False,
            message="未指定下载目录（存储根未配置）",
            error_code=DOWNLOAD_ERR_DIR_UNCONFIGURED,
            retryable=False,
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": _UA_FOR_DOWNLOAD, "Referer": "https://www.douyin.com/"}
    if cookie:
        headers["Cookie"] = cookie
    # 文件名：优先调用方给的「标题_内容ID」（照抄抖小云 SanitizeLinuxFileName(desc, awemeId)），
    # 没给才从直链里挑 aweme/video id 兜底。
    name = _safe_name(name) if (name or "").strip() else _guess_name(url)

    candidates: list[str] = []
    for u in [url, *(mirror_urls or [])]:
        if isinstance(u, str) and u.strip() and u not in candidates:
            candidates.append(u)
    if not candidates:
        return DownloadResult(
            ok=False,
            message="直链下载失败：没有可用的下载地址",
            error_code=DOWNLOAD_ERR_NO_URL,
            retryable=False,
        )

    last = DownloadResult(ok=False, message="直链下载失败", error_code=DOWNLOAD_ERR_FAILED)
    attempts = max(1, min(retries, len(candidates)))
    for idx in range(attempts):
        candidate = candidates[idx]
        try:
            result = await _download_one(candidate, out_dir, name, headers)
        except Exception as exc:  # noqa: BLE001 网络异常种类多，统一兜成可读错误
            result = DownloadResult(
                ok=False,
                message=f"直链下载失败: {exc}",
                error_code=DOWNLOAD_ERR_NETWORK,
                retryable=True,
            )
        if result.ok:
            return result
        last = result
        # 还有镜像时继续轮换（签名过期/单个 CDN 403 换镜像可能就好）；只有
        # 可重试失败（网络/限流）才需要退避，确定性失败不睡也不重复打同一地址。
        if idx < attempts - 1 and result.retryable:
            await asyncio.sleep(min(3.0 * (2 ** idx), 30.0))
    return last


def _platform_of(url: str) -> str:
    host = (url or "").lower()
    if "bilibili" in host or "biliapi" in host:
        return "bilibili"
    if "douyin" in host or "douyinpic" in host:
        return "douyin"
    if "xiaohongshu" in host or "xhscdn" in host:
        return "xhs"
    return "media"


async def _download_one(url: str, out_dir: Path, name: str, headers: dict) -> DownloadResult:
    """单次直链下载尝试：流式落盘、按 Content-Type 修正扩展名。

    上游在登录失效/风控时经常返回 200 + HTML/JSON 错误页；这里必须校验
    Content-Type 与首块内容，拒绝把错误页保存成 .mp4。校验失败时**不碰**
    已经存在的正式文件（重新下载失败不能毁掉旧的可播放文件）。
    """
    from app.core.egress import managed_client

    safe = _safe_name(name)
    target = out_dir / f"{safe}.mp4"
    part = out_dir / f".{safe}.mp4.part"
    written = 0
    async with managed_client(
        _platform_of(url), headers=headers, timeout=300, follow_redirects=True
    ) as c:
        async with c.stream("GET", url) as r:
            if r.status_code != 200:
                return _http_failure(r.status_code)
            raw_ctype = r.headers.get("content-type") or ""
            ctype = raw_ctype.lower()
            if not _is_media_content_type(raw_ctype):
                return DownloadResult(
                    ok=False,
                    message=_invalid_media_message("直链下载失败", raw_ctype),
                    error_code=DOWNLOAD_ERR_INVALID_CONTENT,
                    retryable=False,
                )
            if "audio" in ctype and "video" not in ctype:
                target = out_dir / f"{safe}.m4a"
                part = out_dir / f".{safe}.m4a.part"
            checked = False
            try:
                with open(part, "wb") as fh:
                    async for chunk in r.aiter_bytes(64 * 1024):
                        if not checked and chunk:
                            checked = True
                            if _looks_like_text_document(chunk):
                                return DownloadResult(
                                    ok=False,
                                    message=_invalid_media_message("直链下载失败", raw_ctype),
                                    error_code=DOWNLOAD_ERR_INVALID_CONTENT,
                                    retryable=False,
                                )
                        fh.write(chunk)
                        written += len(chunk)
                if written > 0:
                    part.replace(target)
            finally:
                part.unlink(missing_ok=True)
    if written <= 0:
        return DownloadResult(
            ok=False,
            message="直链下载失败：未写入任何数据",
            error_code=DOWNLOAD_ERR_EMPTY_OUTPUT,
            retryable=False,
        )
    return DownloadResult(ok=True, video_file=target.name, message="下载完成")


def _guess_name(url: str) -> str:
    """从直链里挑一个稳定文件名：优先 aweme/video id，否则用哈希。"""
    import hashlib
    import re

    m = re.search(r"/(?:video|aweme)/?(\d{10,})", url)
    if m:
        return m.group(1)
    # 抖音 play_addr 直链形如 .../play/?video_id=v0200xxx&ratio=1080p
    for pat in (r"[?&]video_id=(v?[0-9a-zA-Z]+)", r"[?&]vid=([0-9a-zA-Z]+)"):
        m2 = re.search(pat, url)
        if m2:
            return m2.group(1)
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


_UA_FOR_DOWNLOAD = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# DASH 下载（B站）：视频/音频分离，多 CDN 轮换 + Range 分片并行 + ffmpeg 合并。
# 协议来源：bili-sync（MIT）downloader.rs —— multi_fetch / multi_fetch_and_merge /
# fetch_parallel。B站 CDN 要求 User-Agent + Referer（缺任一个直接 403），
# 且每个流有多个 backupUrl，主地址失败必须轮换。
# ---------------------------------------------------------------------------

_UA_BILIBILI = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _bili_headers(cookie: str = "") -> dict:
    headers = {"User-Agent": _UA_BILIBILI, "Referer": "https://www.bilibili.com/"}
    if cookie:
        headers["Cookie"] = cookie
    return headers


async def _fetch_to_file(
    client,
    urls: list[str],
    target: Path,
    headers: dict,
    *,
    is_stream: bool = True,
    parallel_above: int = 20 * 1024 * 1024,  # 保守档：对齐 bili-sync 默认阈值
    concurrency: int = 2,                    # 保守档：bili-sync 默认 4，我们减半
) -> DownloadResult:
    """把一组候选 URL 依次尝试，任一成功即落盘 target（照抄 bili-sync multi_fetch_internal）。

    is_stream=True 时用 Range GET 探测是否支持分片（B站流 HEAD 常 404 但 GET 正常），
    文件够大则并行分片；否则串行流式下载。大文件并行能显著提速且更抗 CDN 限速。
    """
    if not urls:
        return DownloadResult(
            ok=False,
            message="没有可用的下载地址",
            error_code=DOWNLOAD_ERR_NO_URL,
            retryable=False,
        )
    last = ""
    attempts = 0
    invalid_attempts = 0
    try:
        for url in urls:
            attempts += 1
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                size = await _probe_size(client, url, headers, is_stream)
                if size and size >= parallel_above:
                    await _fetch_parallel(client, url, target, headers, size, concurrency)
                else:
                    await _fetch_serial(client, url, target, headers)
                if target.exists() and target.stat().st_size > 0:
                    return DownloadResult(ok=True, video_file=target.name, message="下载完成")
                last = "未写入任何数据"
            except _InvalidMediaContent as exc:
                last = str(exc)
                invalid_attempts += 1
                # 单条地址返回错误页：继续试下一个备份，全部都是错误页才判确定性失败。
            except Exception as exc:  # noqa: BLE001 单条地址失败换下一个备份
                last = f"{type(exc).__name__}: {exc}"
    except BaseException:
        # 取消/超时退出：不能留下写了一半的 target，否则下次续跑会把残缺文件
        # 当成「已下载完成」直接跳过。
        target.unlink(missing_ok=True)
        raise
    target.unlink(missing_ok=True)
    if attempts and invalid_attempts == attempts:
        return DownloadResult(
            ok=False,
            message=f"全部 {len(urls)} 个地址均失败：{last}",
            error_code=DOWNLOAD_ERR_INVALID_CONTENT,
            retryable=False,
        )
    return DownloadResult(
        ok=False,
        message=f"全部 {len(urls)} 个地址均失败：{last}",
        error_code=DOWNLOAD_ERR_FAILED,
        retryable=True,
    )


async def _probe_size(client, url: str, headers: dict, is_stream: bool) -> int:
    """探测文件大小；不支持 Range/未返回长度时返回 0（走串行）。

    用 ``client.stream`` 发 Range 探测并**不读响应体**：若 CDN 忽略 Range 返回 200，
    旧写法 ``client.get`` 会把整个视频读进内存才丢弃；stream 在退出时直接断开连接。
    """
    if is_stream:
        async with client.stream("GET", url, headers={**headers, "Range": "bytes=0-0"}) as r:
            if r.status_code != 206:
                return 0
            cr = r.headers.get("content-range") or ""
        if "/" in cr:
            try:
                return int(cr.rsplit("/", 1)[1])
            except ValueError:
                return 0
        return 0
    r = await client.head(url, headers=headers)
    if r.status_code != 200:
        return 0
    ar = (r.headers.get("accept-ranges") or "none").lower()
    if ar == "none":
        return 0
    try:
        return int(r.headers.get("content-length") or 0)
    except ValueError:
        return 0


# 流空闲超时：多久没收到新数据就判定卡死（照抄抖小云 TryDownloadOnceAsync 的
# streamTimeout —— 它默认 60s，避免连接挂着但永远不结束）。
_STREAM_STALL_SECONDS = 60.0


async def _fetch_serial(client, url: str, target: Path, headers: dict) -> None:
    """串行流式下载 + 长度校验 + 空闲超时。

    - 长度校验照抄 bili-sync fetch_serial（收到的字节必须等于 Content-Length）；
    - 空闲超时照抄抖小云 streamTimeout：写出一个 _STREAM_STALL_SECONDS 计时器，
      每收到一段数据就重置；计时器先触发说明 CDN 卡住，直接失败换备份地址。
    """
    async with client.stream("GET", url, headers=headers) as r:
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        raw_ctype = r.headers.get("content-type") or ""
        if not _is_media_content_type(raw_ctype):
            raise _InvalidMediaContent(_invalid_media_message("流媒体下载失败", raw_ctype))
        expected = int(r.headers.get("content-length") or 0)
        written = 0
        checked = False
        stall = asyncio.get_running_loop().time() + _STREAM_STALL_SECONDS
        with open(target, "wb") as fh:
            it = r.aiter_bytes(256 * 1024).__aiter__()
            while True:
                timeout = max(0.1, stall - asyncio.get_running_loop().time())
                try:
                    chunk = await asyncio.wait_for(it.__anext__(), timeout=timeout)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError as exc:
                    raise RuntimeError(f"流读取超时（{_STREAM_STALL_SECONDS:.0f}秒无数据）") from exc
                if not checked and chunk:
                    checked = True
                    if _looks_like_text_document(chunk):
                        raise _InvalidMediaContent(
                            _invalid_media_message("流媒体下载失败", raw_ctype)
                        )
                fh.write(chunk)
                written += len(chunk)
                stall = asyncio.get_running_loop().time() + _STREAM_STALL_SECONDS
    if expected and written != expected:
        raise RuntimeError(f"字节数不符：期望 {expected} 实收 {written}")


async def _fetch_parallel(
    client, url: str, target: Path, headers: dict, size: int, concurrency: int
) -> None:
    """Range 分片并行下载（照抄 bili-sync fetch_parallel）。

    按 concurrency 等分总长度，各片独立并发写同一文件的对应偏移；
    每片校验实收字节数。任何一片失败即整体失败，由上层轮换备份地址。
    """
    chunk = size // concurrency
    with open(target, "wb") as fh:
        fh.truncate(size)

    async def _one(idx: int) -> None:
        start = idx * chunk
        end = size - 1 if idx == concurrency - 1 else start + chunk - 1
        expected = end - start + 1
        # 流式写盘到各自偏移：旧写法先 ``r.content`` 把整片读进内存，4K 大文件
        # 两个分片同时进内存会直接吃掉几百 MB。现在按块落盘，内存恒定。
        async with client.stream(
            "GET", url, headers={**headers, "Range": f"bytes={start}-{end}"}
        ) as r:
            if r.status_code != 206:
                raise RuntimeError(f"分片 {idx} HTTP {r.status_code}")
            raw_ctype = r.headers.get("content-type") or ""
            if not _is_media_content_type(raw_ctype):
                raise _InvalidMediaContent(_invalid_media_message("流媒体下载失败", raw_ctype))
            received = 0
            checked = False
            stall = asyncio.get_running_loop().time() + _STREAM_STALL_SECONDS
            with open(target, "r+b") as fh:
                fh.seek(start)
                it = r.aiter_bytes(256 * 1024).__aiter__()
                while True:
                    timeout = max(0.1, stall - asyncio.get_running_loop().time())
                    try:
                        data = await asyncio.wait_for(it.__anext__(), timeout=timeout)
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError as exc:
                        raise RuntimeError(
                            f"分片 {idx} 读取超时（{_STREAM_STALL_SECONDS:.0f}秒无数据）"
                        ) from exc
                    if not checked and data:
                        checked = True
                        if _looks_like_text_document(data):
                            raise _InvalidMediaContent(
                                _invalid_media_message("流媒体下载失败", raw_ctype)
                            )
                    fh.write(data)
                    received += len(data)
                    stall = asyncio.get_running_loop().time() + _STREAM_STALL_SECONDS
            if received != expected:
                raise RuntimeError(
                    f"分片 {idx} 字节数不符：期望 {expected} 实收 {received}"
                )

    await asyncio.gather(*[_one(i) for i in range(concurrency)])


async def _merge_dash(
    video: Path, audio: Path | None, target: Path, ffmpeg_path: str = "ffmpeg"
) -> DownloadResult:
    """用 ffmpeg -c copy 把 DASH 视频/音频合并成 mp4（照抄 bili-sync multi_fetch_and_merge）。"""
    if audio is None:
        if video != target:
            video.replace(target)
        return DownloadResult(ok=True, video_file=target.name, message="下载完成（无音轨）")
    from app.core import proc as proc_mod

    cmd = [
        ffmpeg_path, "-y",
        "-i", str(video), "-i", str(audio),
        "-c", "copy", "-strict", "unofficial",
        "-f", "mp4", str(target),
    ]
    # 统一经 proc.run_tool：带超时 + 取消即杀进程组。旧写法 communicate() 无超时，
    # ffmpeg 卡在某段损坏流上会永远挂着，worker 槽位被一条任务堵死。
    try:
        res = await proc_mod.run_tool(cmd, timeout=600)
    except BaseException:
        # 取消/异常：target 是调用方给的临时合并文件，交给它 finally 清；
        # 这里不再自行处理，直接向上传播。
        raise
    if not res.ok:
        if res.timed_out:
            return DownloadResult(
                ok=False,
                message="ffmpeg 合并超时（600 秒）",
                error_code=DOWNLOAD_ERR_MERGE,
                retryable=True,
            )
        return DownloadResult(
            ok=False,
            message=f"ffmpeg 合并失败: {res.tail(300)}",
            error_code=DOWNLOAD_ERR_MERGE,
            retryable=False,
        )
    return DownloadResult(ok=True, video_file=target.name, message="下载完成")


async def download_dash(
    video_urls: list[str],
    audio_urls: list[str],
    out_dir: "Path | str",
    name: str,
    cookie: str = "",
    *,
    merge: bool = True,
) -> DownloadResult:
    """B站 DASH 下载：视频流 + 音频流分别取最优地址，合并成 mp4。

    - 每条流的多 CDN 备份地址依次轮换（主地址失败不放弃）。
    - 大文件走 Range 分片并行。
    - 用 ffmpeg -c copy 合并（不重编码，秒级完成）。
    """
    from app.core.egress import managed_client

    out_dir = _as_dir(out_dir)
    if out_dir is None:
        return DownloadResult(
            ok=False,
            message="未指定下载目录（存储根未配置）",
            error_code=DOWNLOAD_ERR_DIR_UNCONFIGURED,
            retryable=False,
        )
    if not video_urls:
        return DownloadResult(
            ok=False,
            message="没有可用的视频地址",
            error_code=DOWNLOAD_ERR_NO_URL,
            retryable=False,
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    headers = _bili_headers(cookie)
    safe = _safe_name(name)
    video_tmp = out_dir / f".{safe}.video.m4s"
    audio_tmp = out_dir / f".{safe}.audio.m4s"
    # 先写隐藏临时文件，确认完整后再原子替换 target：失败/取消/崩溃都不会把
    # 半截 .mp4 留在正式文件名上（会被续跑逻辑误当成已完成）。
    merged_tmp = out_dir / f".{safe}.merged.mp4"
    single_tmp = out_dir / f".{safe}.single.part"
    target = out_dir / f"{safe}.mp4"

    try:
        async with managed_client("bilibili", timeout=300, follow_redirects=True) as client:
            # 已经是混合流（durl/flv）或不需要合并：直接落 target
            if not audio_urls or not merge:
                res = await _fetch_to_file(client, video_urls, single_tmp, headers)
                if res.ok:
                    single_tmp.replace(target)
                    return DownloadResult(
                        ok=True, video_file=target.name, message=res.message
                    )
                return res
            vres = await _fetch_to_file(client, video_urls, video_tmp, headers)
            if not vres.ok:
                return DownloadResult(
                    ok=False,
                    message=f"视频流下载失败：{vres.message}",
                    error_code=vres.error_code,
                    retryable=vres.retryable,
                )
            ares = await _fetch_to_file(client, audio_urls, audio_tmp, headers)
            if not ares.ok:
                return DownloadResult(
                    ok=False,
                    message=f"音频流下载失败：{ares.message}",
                    error_code=ares.error_code,
                    retryable=ares.retryable,
                )

        result = await _merge_dash(video_tmp, audio_tmp, merged_tmp)
        if result.ok:
            merged_tmp.replace(target)
            return DownloadResult(
                ok=True, video_file=target.name, message=result.message
            )
        return result
    finally:
        # 无论成功、失败、取消还是异常，临时分片都清掉：以前失败/取消会在素材目录
        # 留下几十 MB 的隐藏 .m4s 文件，越积越多没人清。
        video_tmp.unlink(missing_ok=True)
        audio_tmp.unlink(missing_ok=True)
        merged_tmp.unlink(missing_ok=True)
        single_tmp.unlink(missing_ok=True)


def _safe_name(name: str) -> str:
    """把名字规整成安全文件名（唯一实现在 ``media_naming.sanitize_component``）。

    这里**不再截断**：截断属于命名策略，由 ``build_media_filename`` 按字节预算
    统一分配（标题、分P、内容 ID 谁优先让位由它决定），清理和截断混在一起会把
    唯一标识（内容 ID / 分P序号）截掉，导致同名互相覆盖。
    """
    return sanitize_component(name, fallback="video")

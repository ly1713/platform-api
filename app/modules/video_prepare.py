"""视频内联准备：时长/码率探测、按上限压缩、按时间分块切出。

从 ``understand_service`` 抽出的共用模块：视频理解（understand）与视频工艺拆解
（video_craft）都要把本地视频压进模型内联上限，长视频还要按时间分块。

为了不破坏旧测试对 ``understand_service._ffprobe_duration`` 等名字的 monkeypatch，
``ensure_inline`` / ``cut_chunk`` 的关键依赖以可注入 callable 传入；默认用本模块实现。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable

from app.core import proc

logger = logging.getLogger("platform.video_prepare")

MB = 1024 * 1024
# 单次 ffmpeg 压缩/切块超时（秒）。长视频 720p 转码也就几分钟，给足余量但不无限挂。
FFMPEG_TIMEOUT_SECONDS = 1800


class VideoTooLarge(RuntimeError):
    """压缩到可用画质下限仍超过内联体积上限。

    继承 RuntimeError 以免被 ``except ValueError`` 顺手接走；调用方（worker）
    要把它当**不可重试**——同样的输入重跑三遍只会得到同样的失败。
    """


def mmss(value: float) -> str:
    try:
        total = int(round(float(value)))
    except (TypeError, ValueError):
        return "?"
    if total < 0:
        return "?"
    return f"{total // 60}:{total % 60:02d}"


def short_side_filter(short_side: int) -> str:
    """按「短边」缩放的 ffmpeg 滤镜：横屏压高度，竖屏压宽度。

    早期写成 `scale=-2:min(720,ih)`（只限高度），竖屏 1080x1920 会被压成 406x720，
    宽度只剩 37.5%，画面文字直接糊掉。实测同一段竖屏素材：按高度压到 720 时
    模型只能读回 72% 的文字，按短边压到 720 时能读回 100%，而体积只差一倍。
    竖屏是抖音/快手/小红书的主流体裁，必须按短边算。
    """
    return (
        f"scale=w='if(gte(iw,ih),-2,min({short_side},iw))':"
        f"h='if(gte(iw,ih),min({short_side},ih),-2)'"
    )


async def video_bitrate_kbps(video_path: str) -> int:
    """视频流码率（kbps）；探测失败返回 0（不影响主流程）。"""
    try:
        res = await proc.run_tool(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=bit_rate",
                "-of", "default=nw=1:nk=1", video_path,
            ],
            timeout=30,
        )
        return int((res.stdout or "").strip() or 0) // 1000
    except (OSError, ValueError):
        return 0


async def probe_duration(video_path: str) -> float:
    """视频时长（秒）；探测失败返回 0。"""
    try:
        res = await proc.run_tool(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=nw=1:nk=1", video_path,
            ],
            timeout=30,
        )
        return max(0.0, float((res.stdout or "").strip() or 0))
    except (OSError, ValueError):
        return 0.0


def bitrate_plan(max_mb: float, duration: float) -> tuple[int, int]:
    """按体积上限与时长反算 (视频 kbps, 音频 kbps)。

    体积目标 = 上限 × 0.9（留 10% 给 mp4 容器与索引开销）；
    音频预算 = 总量 × 25%，夹在 24~96 kbps（低于 24k 人声就糊，高于 96k 浪费）；
    其余给视频，且不低于 48 kbps（再低画面完全不可看，不如直接报错）。
    """
    total_kbps = int(float(max_mb) * MB * 0.9 * 8 / max(duration, 1.0) / 1000)
    audio_kbps = max(24, min(96, int(total_kbps * 0.25)))
    video_kbps = max(48, total_kbps - audio_kbps)
    return video_kbps, audio_kbps


async def ensure_inline(
    video_path: str,
    max_mb: float,
    work_dir: str,
    *,
    ffprobe_duration: Callable[[str], Awaitable[float]] | None = None,
    bitrate_plan_fn: Callable[[float, float], tuple[int, int]] | None = None,
    short_side_filter_fn: Callable[[int], str] | None = None,
    video_bitrate_kbps_fn: Callable[[str], Awaitable[int]] | None = None,
) -> tuple[str, dict]:
    """体积超限时把视频压到内联上限以下。

    为什么改成「按体积反算码率」：原来用固定 CRF 逐级降质，CRF 是**恒定质量**，
    画面越复杂码率越高。18 分钟的口播视频压到 480p/CRF34 仍有 30MB 以上，
    永远压不到 15MB——三档试完还是超限，然后 vision 抛错、worker 重试三次，
    表现成 100% 失败。要命中体积目标，只能反算码率。

    分配方式：目标总码率 = 上限字节 × 0.9 / 时长（留 10% 给容器开销）；
    音频预算 = min(96, 总码率 × 0.25) kbps，其余给视频。
    视频用 `-b:v` + `-maxrate`/`-bufsize` 钉住平均码率；单帧再复杂也超不过上限。

    Returns:
        ``(可送入模型的路径, 压缩信息)``。压缩信息形如
        ``{"compressed": True, "scale": 720, "kbps": 210, "audio_kbps": 48, "crf": None}``。
        调用方要把「画面被压过」写进提示词——模型不会自己知道小字已经糊了。

    Raises:
        VideoTooLarge: 按最低可用画质压完仍超限。带上明确修复建议，
            且**不可重试**（重试只会把同一个确定失败再跑三遍）。
        RuntimeError: ffmpeg 本身失败（可重试）。
    """
    ffprobe_duration = ffprobe_duration or probe_duration
    bitrate_plan_fn = bitrate_plan_fn or bitrate_plan
    short_side_filter_fn = short_side_filter_fn or short_side_filter
    video_bitrate_kbps_fn = video_bitrate_kbps_fn or video_bitrate_kbps

    limit = float(max_mb or 0)
    if limit <= 0:
        return video_path, {"compressed": False}
    try:
        size = os.path.getsize(video_path)
    except OSError:
        return video_path, {"compressed": False}
    if size <= limit * MB:
        return video_path, {"compressed": False}

    os.makedirs(work_dir, exist_ok=True)
    out = os.path.join(work_dir, "inline.mp4")
    duration = await ffprobe_duration(video_path)
    if duration <= 0:
        # 时长探测失败：退回固定 CRF，让 vision 的体积校验兜底（至少不会卡死）。
        duration = None

    # 逐级降画质。每档都按体积反算码率；压不下才降分辨率，
    # 因为「分辨率」才是小字可读性的决定因素，码率只是体积。
    attempts: list[int] = [720, 540, 480]
    target_bytes = limit * MB * 0.9
    last_kbps = 0
    for short_side in attempts:
        if duration:
            total_kbps = int(target_bytes * 8 / duration / 1000)
            # 极低码率下限：低于 ~80kbps 画面基本不可看，继续降分辨率已无意义。
            if total_kbps < 80:
                break
            video_kbps, audio_kbps = bitrate_plan_fn(limit, duration)
            rate_args = [
                "-b:v", f"{video_kbps}k",
                "-maxrate", f"{int(video_kbps * 1.5)}k",
                "-bufsize", f"{video_kbps * 2}k",
            ]
        else:
            audio_kbps, video_kbps = 96, 0
            rate_args = ["-crf", "30"]
        last_kbps = video_kbps
        res = await proc.run_tool(
            [
                "ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", video_path,
                "-vf", short_side_filter_fn(short_side),
                "-c:v", "libx264", "-preset", "veryfast", *rate_args,
                "-c:a", "aac", "-b:a", f"{audio_kbps}k", out,
            ],
            timeout=FFMPEG_TIMEOUT_SECONDS,
        )
        if res.timed_out:
            raise RuntimeError(f"ffmpeg 压缩视频超时（{FFMPEG_TIMEOUT_SECONDS} 秒）")
        if res.returncode != 0 or not os.path.exists(out):
            tail = (res.stderr or "").strip().splitlines()[-3:]
            raise RuntimeError("ffmpeg 压缩视频失败: " + " | ".join(tail))
        if os.path.getsize(out) <= limit * MB:
            info = {
                "compressed": True,
                "scale": short_side,
                "kbps": await video_bitrate_kbps_fn(out) or video_kbps,
                "audio_kbps": audio_kbps,
            }
            logger.info("视频内联压缩: %s -> %s (%s)", video_path, out, info)
            return out, info

    actual_mb = os.path.getsize(out) / MB if os.path.exists(out) else size / MB
    raise VideoTooLarge(
        f"视频 {actual_mb:.1f}MB 压到下限仍超过内联上限 {limit:g}MB（时长 {duration or 0:.0f}s）。"
        "建议：调大「视频体积上限」，或把「分块阈值」调小让长视频分块理解，"
        "或改用支持更大内联体积的模型。"
    )


async def cut_chunk(
    video_path: str,
    chunk: "ChunkRangeLike",
    work_dir: str,
    *,
    max_mb: float,
    bitrate_plan_fn: Callable[[float, float], tuple[int, int]] | None = None,
    short_side_filter_fn: Callable[[int], str] | None = None,
) -> str:
    """切出一块并**直接按内联上限编码**，返回可直接送模型的路径。

    为什么一步到位而不是「先切再压」：早期实现是 `-crf 23` 切块再走一遍
    `ensure_inline`，一条 300 秒的竖屏块切出 27MB、再压成 13MB——同一段画面
    被编码两次。实测 18 分钟视频切 4 块要跑 375 秒（2 块），几乎全部耗在
    第二次全量转码上。按目标码率一次编码即可，画质由码率决定，不受影响。

    为什么用输出侧 `-t` + **输入侧** `-ss`：`-ss` 放 `-i` 之前会跳到最近的关键帧，
    但 ffmpeg 在转码时默认开着 `-accurate_seek`，会解码并按输出时间丢弃多出的小段，
    切点仍然精确；而 `-ss` 放 `-i` 之后需要从文件开头逐帧解码，最后一块要白白
    解码 855 秒的素材。转码场景下前者又快又准。
    """
    bitrate_plan_fn = bitrate_plan_fn or bitrate_plan
    short_side_filter_fn = short_side_filter_fn or short_side_filter

    os.makedirs(work_dir, exist_ok=True)
    out = os.path.join(work_dir, f"chunk_{chunk.index:02d}.mp4")
    video_kbps, audio_kbps = bitrate_plan_fn(max_mb, chunk.duration)
    res = await proc.run_tool(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-y",
            "-ss", f"{chunk.start:.3f}", "-i", video_path,
            "-t", f"{chunk.duration:.3f}",
            "-vf", short_side_filter_fn(720),
            "-c:v", "libx264", "-preset", "veryfast",
            "-b:v", f"{video_kbps}k",
            "-maxrate", f"{int(video_kbps * 1.5)}k",
            "-bufsize", f"{video_kbps * 2}k",
            "-c:a", "aac", "-b:a", f"{audio_kbps}k",
            out,
        ],
        timeout=FFMPEG_TIMEOUT_SECONDS,
    )
    if res.timed_out:
        raise RuntimeError(f"ffmpeg 切块超时（{FFMPEG_TIMEOUT_SECONDS} 秒）")
    if res.returncode != 0 or not os.path.exists(out):
        tail = (res.stderr or "").strip().splitlines()[-3:]
        raise RuntimeError("ffmpeg 切块失败: " + " | ".join(tail))
    return out


class ChunkRangeLike:
    """``cut_chunk`` 只需要 index/start/end/duration；类型占位避免循环 import。"""

    index: int
    start: float
    end: float

    @property
    def duration(self) -> float:  # pragma: no cover - 仅类型说明
        return self.end - self.start

"""视频内联准备单测：码率反算、压缩逐级降分辨率、切块命令构造。"""

import asyncio
import os

import pytest

from app.core.proc import ToolResult
from app.modules import video_prepare as vp
from app.modules.video_chunking import ChunkRange


def test_mmss():
    assert vp.mmss(65.4) == "1:05"
    assert vp.mmss(0) == "0:00"
    assert vp.mmss(-3) == "?"
    assert vp.mmss(None) == "?"


def test_short_side_filter_uses_short_side():
    f = vp.short_side_filter(720)
    assert "min(720,iw)" in f
    assert "min(720,ih)" in f


def test_bitrate_plan_bounds():
    # 15MB / 600s
    video, audio = vp.bitrate_plan(15, 600)
    total = int(15 * vp.MB * 0.9 * 8 / 600 / 1000)
    assert audio == max(24, min(96, int(total * 0.25)))
    assert video == max(48, total - audio)
    assert video + audio == total
    # 短时长：音频封顶 96
    _v, audio_short = vp.bitrate_plan(15, 30)
    assert audio_short == 96
    # 超长时长：视频不低于 48
    video_long, audio_long = vp.bitrate_plan(15, 100000)
    assert video_long == 48
    assert audio_long == 24


def _touch(path, size):
    with open(path, "wb") as f:
        f.write(b"\0" * int(size))


def test_ensure_inline_small_file_returns_as_is(tmp_path, monkeypatch):
    src = tmp_path / "small.mp4"
    _touch(src, 100)

    async def fail_run_tool(*args, **kwargs):
        raise AssertionError("不应调用 ffmpeg")

    monkeypatch.setattr(vp.proc, "run_tool", fail_run_tool)
    path, info = asyncio.run(vp.ensure_inline(str(src), 15, str(tmp_path / "out")))
    assert path == str(src)
    assert info == {"compressed": False}


def test_ensure_inline_compresses_with_bitrate_plan(tmp_path, monkeypatch):
    src = tmp_path / "big.mp4"
    _touch(src, 2 * vp.MB)
    calls = []

    async def fake_run_tool(args, *, timeout=None, **kwargs):
        calls.append(list(args))
        out = args[-1]
        _touch(out, 0.5 * vp.MB)
        return ToolResult(returncode=0)

    async def fake_kbps(_path):
        return 190

    monkeypatch.setattr(vp.proc, "run_tool", fake_run_tool)
    path, info = asyncio.run(
        vp.ensure_inline(
            str(src),
            1.0,
            str(tmp_path / "out"),
            ffprobe_duration=lambda _p: _async(60.0),
            bitrate_plan_fn=lambda _mb, _dur: (200, 48),
            video_bitrate_kbps_fn=fake_kbps,
        )
    )
    assert path.endswith("inline.mp4")
    assert os.path.exists(path)
    assert info["compressed"] is True
    assert info["scale"] == 720
    assert info["kbps"] == 190
    assert info["audio_kbps"] == 48
    assert len(calls) == 1
    argv = calls[0]
    assert "-b:v" in argv and argv[argv.index("-b:v") + 1] == "200k"
    assert "-b:a" in argv and argv[argv.index("-b:a") + 1] == "48k"
    filter_arg = argv[argv.index("-vf") + 1]
    assert "min(720,iw)" in filter_arg


def test_ensure_inline_falls_back_to_lower_scale(tmp_path, monkeypatch):
    src = tmp_path / "big.mp4"
    _touch(src, 2 * vp.MB)
    scales = []

    async def fake_run_tool(args, *, timeout=None, **kwargs):
        out = args[-1]
        vf = args[args.index("-vf") + 1]
        scale = 720 if "min(720," in vf else 540
        scales.append(scale)
        # 720 压完仍超限；540 压到限内
        _touch(out, (2.0 if scale == 720 else 0.5) * vp.MB)
        return ToolResult(returncode=0)

    monkeypatch.setattr(vp.proc, "run_tool", fake_run_tool)
    path, info = asyncio.run(
        vp.ensure_inline(
            str(src),
            1.0,
            str(tmp_path / "out"),
            ffprobe_duration=lambda _p: _async(60.0),
            bitrate_plan_fn=lambda _mb, _dur: (200, 48),
            video_bitrate_kbps_fn=lambda _p: _async(0),
        )
    )
    assert scales == [720, 540]
    assert info["scale"] == 540
    assert info["kbps"] == 200  # 探测为 0 时回退到计划值


def test_ensure_inline_raises_video_too_large(tmp_path, monkeypatch):
    src = tmp_path / "big.mp4"
    _touch(src, 2 * vp.MB)

    async def fake_run_tool(args, *, timeout=None, **kwargs):
        _touch(args[-1], 2 * vp.MB)
        return ToolResult(returncode=0)

    monkeypatch.setattr(vp.proc, "run_tool", fake_run_tool)
    with pytest.raises(vp.VideoTooLarge) as exc:
        asyncio.run(
            vp.ensure_inline(
                str(src),
                1.0,
                str(tmp_path / "out"),
                ffprobe_duration=lambda _p: _async(60.0),
                bitrate_plan_fn=lambda _mb, _dur: (200, 48),
                video_bitrate_kbps_fn=lambda _p: _async(0),
            )
        )
    assert "内联上限" in str(exc.value)


def test_ensure_inline_breaks_before_ffmpeg_when_bitrate_too_low(tmp_path, monkeypatch):
    src = tmp_path / "huge.mp4"
    _touch(src, 2 * vp.MB)

    async def fail_run_tool(*args, **kwargs):
        raise AssertionError("总码率低于下限时不应尝试 ffmpeg")

    monkeypatch.setattr(vp.proc, "run_tool", fail_run_tool)
    with pytest.raises(vp.VideoTooLarge):
        asyncio.run(
            vp.ensure_inline(
                str(src),
                1.0,
                str(tmp_path / "out"),
                ffprobe_duration=lambda _p: _async(100000.0),
                bitrate_plan_fn=lambda _mb, _dur: (48, 24),
                video_bitrate_kbps_fn=lambda _p: _async(0),
            )
        )


def test_ensure_inline_unknown_duration_uses_crf(tmp_path, monkeypatch):
    src = tmp_path / "big.mp4"
    _touch(src, 2 * vp.MB)
    calls = []

    async def fake_run_tool(args, *, timeout=None, **kwargs):
        calls.append(list(args))
        _touch(args[-1], 0.5 * vp.MB)
        return ToolResult(returncode=0)

    monkeypatch.setattr(vp.proc, "run_tool", fake_run_tool)
    info = asyncio.run(
        vp.ensure_inline(
            str(src),
            1.0,
            str(tmp_path / "out"),
            ffprobe_duration=lambda _p: _async(0.0),
            video_bitrate_kbps_fn=lambda _p: _async(0),
        )
    )[1]
    assert info["compressed"] is True
    argv = calls[0]
    assert "-crf" in argv


def test_cut_chunk_command_and_output(tmp_path, monkeypatch):
    src = tmp_path / "src.mp4"
    _touch(src, 100)
    calls = []

    async def fake_run_tool(args, *, timeout=None, **kwargs):
        calls.append(list(args))
        _touch(args[-1], 100)
        return ToolResult(returncode=0)

    monkeypatch.setattr(vp.proc, "run_tool", fake_run_tool)
    chunk = ChunkRange(index=1, start=300.0, end=600.0)
    out = asyncio.run(
        vp.cut_chunk(
            str(src),
            chunk,
            str(tmp_path / "chunk_01"),
            max_mb=15,
            bitrate_plan_fn=lambda _mb, dur: (int(dur), 48),  # 300 → (300, 48)
        )
    )
    assert out.endswith("chunk_01.mp4")
    argv = calls[0]
    assert argv.index("-ss") < argv.index("-i")
    assert argv[argv.index("-ss") + 1] == "300.000"
    assert argv[argv.index("-t") + 1] == "300.000"
    assert argv[argv.index("-b:v") + 1] == "300k"
    assert argv[argv.index("-b:a") + 1] == "48k"


def test_cut_chunk_failure_and_timeout(tmp_path, monkeypatch):
    src = tmp_path / "src.mp4"
    _touch(src, 100)
    chunk = ChunkRange(index=0, start=0.0, end=300.0)

    async def fail_run_tool(args, *, timeout=None, **kwargs):
        return ToolResult(returncode=1, stderr="boom line")

    monkeypatch.setattr(vp.proc, "run_tool", fail_run_tool)
    with pytest.raises(RuntimeError, match="ffmpeg 切块失败"):
        asyncio.run(vp.cut_chunk(str(src), chunk, str(tmp_path / "c0"), max_mb=15))

    async def timeout_run_tool(args, *, timeout=None, **kwargs):
        return ToolResult(returncode=0, timed_out=True)

    monkeypatch.setattr(vp.proc, "run_tool", timeout_run_tool)
    with pytest.raises(RuntimeError, match="超时"):
        asyncio.run(vp.cut_chunk(str(src), chunk, str(tmp_path / "c0"), max_mb=15))


async def _async(value):
    return value

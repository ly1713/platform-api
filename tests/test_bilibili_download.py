"""B站下载：view+playurl 解析 DASH + 多 CDN 轮换 + ffmpeg 合并（看齐上游 bili-sync）。

回归背景（实测）：
- 我们此前 B站没有 download_url，一律落 yt-dlp；而 B站对 yt-dlp 的元数据请求直接
  回 412 风控 —— 连公开视频都下不动。
- bili-sync 的正确做法：/x/web-interface/view 拿 cid → /x/player/playurl 拿 dash 流，
  取最高画质视频流 + 最高码率音频流，各流有多个 backupUrl 轮换，Range 分片并行，
  最后 ffmpeg -c copy 合并。
- B站 CDN 要求 User-Agent + Referer，缺任一个直接 403（实测）。
"""

import asyncio
from pathlib import Path

import pytest

from app.modules import bilibili, media_download


def _stream(urls, sid=80, bw=2000000):
    return {"id": sid, "bandwidth": bw, "baseUrl": urls[0], "backupUrl": urls[1:]}


def test_pick_best_video_prefers_highest_quality_then_bandwidth():
    streams = [
        {"id": 32, "bandwidth": 999999},
        {"id": 80, "bandwidth": 100},
        {"id": 80, "bandwidth": 5000000},
    ]
    best = bilibili._pick_best_video_stream(streams)
    assert best["id"] == 80 and best["bandwidth"] == 5000000, "清晰度优先，同档取高码率"


def test_stream_urls_includes_all_backups_and_dedups():
    urls = bilibili._stream_urls(_stream(["a", "b", "a", "c"]))
    assert urls == ["a", "b", "c"]


def test_audio_urls_from_dash():
    """音频按 id（音质档位）优先，同档取高码率。

    B站 id 越大音质越高：30216=64k < 30232=132k < 30280=192k(Hi-Res)，
    所以 30280 应当胜过 bandwidth 更大的低档。
    """
    streams = [{"id": 30216, "bandwidth": 999999}, {"id": 30280, "bandwidth": 1}]
    assert bilibili._pick_best_audio_stream(streams)["id"] == 30280
    same_tier = [{"id": 30280, "bandwidth": 1}, {"id": 30280, "bandwidth": 500}]
    assert bilibili._pick_best_audio_stream(same_tier)["bandwidth"] == 500


# ------------------------------------------------------------------ download_dash

@pytest.mark.asyncio
async def test_download_dash_rotates_to_backup_url(tmp_path, monkeypatch):
    """主 CDN 失败必须轮换 backupUrl（照抄 bili-sync multi_fetch_internal）。"""
    calls = []

    async def fake_probe(client, url, headers, is_stream):
        calls.append(("probe", url))
        return 0

    async def fake_serial(client, url, target, headers):
        calls.append(("get", url))
        if "primary" in url:
            raise RuntimeError("HTTP 403")
        Path(target).write_bytes(b"x" * 1024)

    monkeypatch.setattr(media_download, "_probe_size", fake_probe)
    monkeypatch.setattr(media_download, "_fetch_serial", fake_serial)

    async def fake_merge(video, audio, target, ffmpeg_path="ffmpeg"):
        Path(target).write_bytes(b"merged")
        return media_download.DownloadResult(ok=True, video_file=Path(target).name)

    monkeypatch.setattr(media_download, "_merge_dash", fake_merge)

    res = await media_download.download_dash(
        ["https://primary/x", "https://backup/x"], ["https://a/x"], tmp_path, "n", cookie="SESSDATA=1"
    )
    assert res.ok
    assert ("get", "https://backup/x") in calls, "主地址失败后应轮换备份"


@pytest.mark.asyncio
async def test_download_dash_reports_all_urls_failed(tmp_path, monkeypatch):
    async def fake_probe(client, url, headers, is_stream):
        return 0

    async def fake_serial(client, url, target, headers):
        raise RuntimeError("HTTP 403")

    monkeypatch.setattr(media_download, "_probe_size", fake_probe)
    monkeypatch.setattr(media_download, "_fetch_serial", fake_serial)

    res = await media_download.download_dash(
        ["https://a/x", "https://b/x"], ["https://c/x"], tmp_path, "n"
    )
    assert not res.ok
    assert "均失败" in res.message


@pytest.mark.asyncio
async def test_download_dash_rejects_empty_video_urls(tmp_path):
    res = await media_download.download_dash([], ["https://a/x"], tmp_path, "n")
    assert not res.ok and "视频地址" in res.message


def test_bili_headers_include_ua_and_referer():
    """B站 CDN 缺 UA 或 Referer 直接 403（实测）。"""
    h = media_download._bili_headers("SESSDATA=abc")
    assert "bilibili.com" in h["Referer"]
    assert "Mozilla" in h["User-Agent"]
    assert h["Cookie"] == "SESSDATA=abc"
    assert "Cookie" not in media_download._bili_headers("")


def test_safe_name_strips_illegal_and_falls_back():
    """``_safe_name`` 只负责清洗，不做截断（长度预算统一由 media_naming 管）。"""
    name = media_download._safe_name("a/b:c*d?e\"f<g>h|i")
    assert "/" not in name and ":" not in name and '"' not in name
    assert name == "a_b_c_d_e_f_g_h_i"
    assert media_download._safe_name("") == "video"
    assert media_download._safe_name("  ") == "video"
    # 不截断多字节字符中间
    assert "\ufffd" not in media_download._safe_name("中" * 100)


@pytest.mark.asyncio
async def test_fetch_serial_times_out_on_stall(tmp_path, monkeypatch):
    """CDN 挂着不返回数据时必须按空闲超时失败（照抄抖小云 streamTimeout）。

    否则一条卡住的流会让 worker 槽永久占用。
    """
    monkeypatch.setattr(media_download, "_STREAM_STALL_SECONDS", 0.3)

    class _Resp:
        status_code = 200
        headers = {"content-length": "100"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def aiter_bytes(self, n):
            async def _gen():
                await asyncio.sleep(5)  # 远超空闲超时
                yield b"x"
            return _gen()

    class _Client:
        def stream(self, method, url, headers=None):
            return _Resp()

    import asyncio as _asyncio
    with pytest.raises(RuntimeError, match="超时"):
        await _asyncio.wait_for(
            media_download._fetch_serial(_Client(), "https://x/y", tmp_path / "f.bin", {}),
            timeout=3,
        )


@pytest.mark.asyncio
async def test_fetch_serial_ok_when_complete(tmp_path):
    """正常流：字节数与 Content-Length 相符时成功。"""
    payload = b"y" * 4096

    class _Resp:
        status_code = 200
        headers = {"content-length": str(len(payload))}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def aiter_bytes(self, n):
            async def _gen():
                yield payload
            return _gen()

    class _Client:
        def stream(self, method, url, headers=None):
            return _Resp()

    target = tmp_path / "ok.bin"
    await media_download._fetch_serial(_Client(), "https://x/y", target, {})
    assert target.read_bytes() == payload


@pytest.mark.asyncio
async def test_download_dash_success_replaces_target_and_cleans_temps(tmp_path, monkeypatch):
    from app.core.proc import ToolResult

    async def fake_fetch(client, urls, target, headers, **kwargs):
        Path(target).write_bytes(b"stream")
        return media_download.DownloadResult(ok=True, video_file=Path(target).name)

    async def fake_run_tool(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"merged-mp4")
        return ToolResult(returncode=0)

    monkeypatch.setattr(media_download, "_fetch_to_file", fake_fetch)
    monkeypatch.setattr("app.core.proc.run_tool", fake_run_tool)

    res = await media_download.download_dash(
        ["https://v/x"], ["https://a/x"], tmp_path, "视频_123", cookie="SESSDATA=1"
    )
    assert res.ok
    target = tmp_path / "视频_123.mp4"
    assert target.read_bytes() == b"merged-mp4"
    assert sorted(p.name for p in tmp_path.iterdir()) == [target.name]


@pytest.mark.asyncio
async def test_download_dash_merge_timeout_cleans_all_temp_files(tmp_path, monkeypatch):
    from app.core.proc import ToolResult

    async def fake_fetch(client, urls, target, headers, **kwargs):
        Path(target).write_bytes(b"stream")
        return media_download.DownloadResult(ok=True, video_file=Path(target).name)

    async def fake_run_tool(cmd, **kwargs):
        return ToolResult(returncode=-9, timed_out=True)

    monkeypatch.setattr(media_download, "_fetch_to_file", fake_fetch)
    monkeypatch.setattr("app.core.proc.run_tool", fake_run_tool)

    res = await media_download.download_dash(
        ["https://v/x"], ["https://a/x"], tmp_path, "n", cookie="SESSDATA=1"
    )
    assert not res.ok
    assert "超时" in res.message
    # 隐藏临时分片（.m4s/.merged.mp4）和正式 target 都不能残留。
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_fetch_to_file_removes_partial_target_on_cancelled(tmp_path, monkeypatch):
    import asyncio

    target = tmp_path / "part.mp4"

    async def fake_probe(client, url, headers, is_stream):
        return 0

    async def fake_serial(client, url, target_path, headers):
        Path(target_path).write_bytes(b"partial")
        raise asyncio.CancelledError("任务被取消")

    monkeypatch.setattr(media_download, "_probe_size", fake_probe)
    monkeypatch.setattr(media_download, "_fetch_serial", fake_serial)

    with pytest.raises(asyncio.CancelledError):
        await media_download._fetch_to_file(None, ["https://x"], target, {})
    assert not target.exists()


@pytest.mark.asyncio
async def test_probe_size_streams_range_without_reading_body():
    """Range 探测只读状态行与头部；即使 CDN 忽略 Range 返回 200 也不能读整包。"""
    class _Resp:
        status_code = 206
        headers = {"content-range": "bytes 0-0/4096"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def aiter_bytes(self, n):
            raise AssertionError("探测阶段不应读取响应体")

    class _Client:
        def __init__(self):
            self.calls = []

        def stream(self, method, url, headers=None):
            self.calls.append((method, url, headers))
            return _Resp()

    client = _Client()
    size = await media_download._probe_size(client, "https://x/v", {"Referer": "r"}, True)
    assert size == 4096
    assert client.calls == [("GET", "https://x/v", {"Referer": "r", "Range": "bytes=0-0"})]


@pytest.mark.asyncio
async def test_fetch_parallel_streams_chunks_into_offsets(tmp_path):
    """Range 分片必须边读边写到目标偏移，而不是把整片塞进内存。"""
    payload = b"0123456789"
    ranges: list[str] = []

    class _Resp:
        status_code = 206
        headers = {}

        def __init__(self, data: bytes):
            self.data = data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def aiter_bytes(self, n):
            async def _gen():
                for i in range(0, len(self.data), 2):
                    yield self.data[i : i + 2]

            return _gen()

    class _Client:
        def stream(self, method, url, headers=None):
            rng = headers["Range"]
            ranges.append(rng)
            start, end = (int(x) for x in rng.split("=", 1)[1].split("-"))
            return _Resp(payload[start : end + 1])

    target = tmp_path / "parallel.bin"
    await media_download._fetch_parallel(
        _Client(), "https://x/y", target, {}, len(payload), 2
    )
    assert target.read_bytes() == payload
    assert sorted(ranges) == ["bytes=0-4", "bytes=5-9"]

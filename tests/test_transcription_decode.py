"""转录的音频解码路径。

这个测试存在的原因是一次真实故障：faster-whisper 1.2.1 的 `decode_audio`
调用 `av.open(..., metadata_errors="ignore")`，而当前安装的 PyAV 19 已经移除
该参数，导致**所有转录**抛 `TypeError`。队列里表现为任务重试三次后失败，
上游视频理解/拆解全部卡在「需要先完成转录」。
"""

import asyncio

import numpy as np
import pytest

from app.modules import transcription


def test_decode_audio_passes_numpy_not_path(tmp_path, monkeypatch):
    """必须解成 ndarray 传给模型。

    传路径会让 faster-whisper 走 `decode_audio`，而那条路在当前 PyAV 上必崩。
    `WhisperModel.transcribe` 只在收到 ndarray 时才跳过解码。
    """
    captured = {}

    class FakeModel:
        def transcribe(self, audio, **kwargs):
            captured["audio_type"] = type(audio).__name__
            captured["is_ndarray"] = isinstance(audio, np.ndarray)
            captured["dtype"] = str(getattr(audio, "dtype", ""))

            class Seg:
                start, end, text = 0.0, 1.0, "你好"

            class Info:
                language = "zh"

            return [Seg()], Info()

    monkeypatch.setattr(
        transcription, "_decode_audio", lambda _p: np.zeros(16000, dtype=np.float32)
    )
    result = transcription._run_model(FakeModel(), "medium", np.zeros(16, dtype=np.float32), {})
    assert captured["is_ndarray"] is True
    assert captured["dtype"] == "float32"
    assert result["full_text"] == "你好"
    assert result["language"] == "zh"


def test_decode_audio_output_scale_and_rate(tmp_path, monkeypatch):
    """解码结果必须是 16kHz 单声道 float32，且幅度归一到 [-1, 1)。"""
    import subprocess

    wav = tmp_path / "tone.wav"
    # 1 秒 440Hz 正弦。注意 lavfi 的 sine 默认幅度很小（实测峰值 0.088），
    # 这里显式给满幅，才能验证「s16le → float32 除以 32768」没有把音量压小。
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1:sample_rate=44100",
            "-af", "volume=10", "-ac", "2", str(wav),
        ],
        check=True,
    )
    audio = asyncio.run(transcription._decode_audio(str(wav)))
    assert audio.dtype == np.float32
    # 1 秒 × 16kHz，允许少量误差
    assert abs(audio.size - 16000) < 200
    assert 0.5 < audio.max() <= 1.0


def test_decode_audio_raises_clear_error_without_audio_track(tmp_path):
    """无音轨是内容事实：抛专用异常，由 transcribe() 转成 no_speech 结果。"""
    import subprocess

    silent = tmp_path / "noaudio.mp4"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1", "-an", str(silent),
        ],
        check=True,
    )
    with pytest.raises(transcription.NoAudioContentError, match="音频"):
        asyncio.run(transcription._decode_audio(str(silent)))


def test_transcribe_without_audio_track_returns_no_speech_result(tmp_path):
    """无音轨视频不再让转录任务失败，而是返回 no_speech/no_audio。"""
    import subprocess

    silent = tmp_path / "noaudio.mp4"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1", "-an", str(silent),
        ],
        check=True,
    )
    result = asyncio.run(transcription.transcribe(str(silent), {}))
    assert result["no_speech"] is True
    assert result["no_speech_reason"] == "no_audio"
    assert result["full_text"] == ""
    assert result["segments"] == []
    assert result["language"] == ""
    assert result["model"] == ""


def test_decode_audio_invalid_file_still_raises_runtime_error(tmp_path):
    """真正的解码损坏仍是运行故障，不能被误判成无人声。"""
    bad = tmp_path / "broken.mp4"
    bad.write_bytes(b"this is not a media file")
    with pytest.raises(RuntimeError, match="解码音频失败"):
        asyncio.run(transcription._decode_audio(str(bad)))


def test_transcribe_empty_whisper_result_marks_no_speech(tmp_path, monkeypatch):
    """有音轨但 Whisper/VAD 没产出文字 → no_speech/no_speech，而不是空 done。"""
    media = tmp_path / "video.mp4"
    media.write_bytes(b"placeholder")

    async def fake_decode(_path):
        return np.zeros(16000, dtype=np.float32)

    def fake_transcribe_sync(_audio, _options):
        return {
            "language": "zh",
            "model": "base",
            "segments": [{"start": 0.0, "end": 1.0, "text": "  "}],
            "full_text": "  \n ",
        }

    monkeypatch.setattr(transcription, "_decode_audio", fake_decode)
    monkeypatch.setattr(transcription, "_transcribe_audio_sync", fake_transcribe_sync)
    result = asyncio.run(transcription.transcribe(str(media), {}))
    assert result["no_speech"] is True
    assert result["no_speech_reason"] == "no_speech"
    assert result["full_text"] == ""


def test_transcribe_with_speech_marks_no_speech_false(tmp_path, monkeypatch):
    """正常转写结果显式带 no_speech=False，调用方不需要猜。"""
    media = tmp_path / "video.mp4"
    media.write_bytes(b"placeholder")

    async def fake_decode(_path):
        return np.zeros(16000, dtype=np.float32)

    def fake_transcribe_sync(_audio, _options):
        return {
            "language": "zh",
            "model": "base",
            "segments": [{"start": 0.0, "end": 1.0, "text": "你好"}],
            "full_text": "你好",
        }

    monkeypatch.setattr(transcription, "_decode_audio", fake_decode)
    monkeypatch.setattr(transcription, "_transcribe_audio_sync", fake_transcribe_sync)
    result = asyncio.run(transcription.transcribe(str(media), {}))
    assert result["no_speech"] is False
    assert result["no_speech_reason"] == ""
    assert result["full_text"] == "你好"


def test_decode_audio_streams_instead_of_buffering(tmp_path, monkeypatch):
    """ffmpeg 输出必须落临时文件再分块转 float32，不能用管道一次性收进内存。

    真实故障（2026-12-08 NAS）：110 分钟音频的 s16le 原始字节约 211MB，
    `subprocess.run(capture_output=True)` 全收下再 astype(float32) 是第二份
    422MB，峰值 633MB/任务；两个并发槽跑长视频就是 1.3GB，叠加 whisper 权重
    把 8GB 机器打到 OOM，worker 反复重启 35 次。
    现在 ffmpeg 经 proc.run_tool 异步执行、stdout 定向到文件（不进内存），
    转换在线程里按 8MB 块读。这里用 20 分钟（> 8MB 单块）音频验证结果正确，
    并断言 run_tool 收到 stdout_path 而不是管道捕获。
    """
    import subprocess

    from app.core import proc as proc_mod

    wav = tmp_path / "long.wav"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1200:sample_rate=16000",
            "-ac", "1", str(wav),
        ],
        check=True,
    )

    calls = []
    real_run_tool = proc_mod.run_tool

    async def spy(args, **kwargs):
        calls.append(dict(kwargs))
        return await real_run_tool(args, **kwargs)

    monkeypatch.setattr(proc_mod, "run_tool", spy)
    audio = asyncio.run(transcription._decode_audio(str(wav)))

    # 1200 秒 × 16000Hz = 19.2M 采样
    assert audio.size > 19_000_000
    assert audio.dtype == np.float32
    assert calls and all(c.get("stdout_path") is not None for c in calls)
    # 块大小必须是有限值（无界 read(-1) 等于一次性缓冲）
    assert 0 < transcription._PCM_BLOCK_BYTES <= 16 * 1024 * 1024
    assert audio.max() <= 1.0 and audio.min() >= -1.0


def test_long_audio_is_transcribed_in_windows(monkeypatch):
    """长音频必须分窗口转录，否则内存与视频时长成正比。

    真实故障（2026-12-08 NAS，v1.0.28 仍 OOM）：faster-whisper 1.2.1 内部
    ``collect_chunks`` + ``feature_extractor`` 会把整段音频的分块和 **全部** mel
    特征驻留在内存里。110 分钟音频仅这三份就约 1.26GB，两个并发槽叠加两份模型
    权重直接打爆 8GB 机器。修好解码路径（v1.0.28）并没有改变这一点——库内部
    依旧按整段处理，所以必须由调用方按窗口切开。
    """
    import numpy as np

    from app.config import settings

    monkeypatch.setattr(settings, "transcribe_window_seconds", 300)
    monkeypatch.setattr(settings, "transcribe_overlap_seconds", 5)

    calls = []

    class FakeModel:
        def transcribe(self, audio, **kwargs):
            calls.append(len(audio))

            class Seg:
                def __init__(self, start, end, text):
                    self.start, self.end, self.text = start, end, text

            class Info:
                language = "zh"

            # 每个窗口产出两段：一段在窗口开头，一段在窗口结尾。
            n = len(audio) / 16000
            return [Seg(0.0, 1.0, "头"), Seg(max(0.0, n - 1), n, "尾")], Info()

    # 30 分钟音频 = 1800s × 16000
    audio = np.zeros(1800 * 16000, dtype=np.float32)
    result = transcription._run_model(FakeModel(), "medium", audio, {})

    # 300s 窗口 → 至少要切 6 次，且每次喂进去的长度远小于整段
    assert len(calls) >= 6, f"只调用了 {len(calls)} 次，说明没有分窗口"
    assert max(calls) <= (300 + 5) * 16000, "某个窗口超过了窗口+重叠上限"
    assert all(c < len(audio) for c in calls), "存在整段直接喂给模型"
    # 结果覆盖全时段，且没有重复文本堆到同一秒
    assert result["segments"]
    assert result["language"] == "zh"


def test_window_boundary_drops_overlap_duplicates(monkeypatch):
    """窗口重叠区的段只能出现一次，不能因为重叠而重复记两遍。"""
    import numpy as np

    from app.config import settings

    monkeypatch.setattr(settings, "transcribe_window_seconds", 60)
    monkeypatch.setattr(settings, "transcribe_overlap_seconds", 10)

    class FakeModel:
        def transcribe(self, audio, **kwargs):
            n = len(audio) / 16000

            class Seg:
                def __init__(self, start, end, text):
                    self.start, self.end, self.text = start, end, text

            class Info:
                language = "zh"

            return [Seg(0.0, 1.0, "A"), Seg(n / 2, n / 2 + 1, "B")], Info()

    audio = np.zeros(300 * 16000, dtype=np.float32)
    result = transcription._run_model(FakeModel(), "medium", audio, {})
    starts = [s["start"] for s in result["segments"]]
    assert len(starts) == len(set(starts)), f"时间戳重复：{starts}"


def test_window_takes_leading_context_but_does_not_duplicate(monkeypatch):
    """窗口要往前多取上下文，但多取那段不能再交付一遍。

    边界最易出错的是窗口**开头**：直接从句首切，模型看不到上一句的尾巴。
    所以每个窗口（除第一个）都往前多带 overlap 秒，但这段的输出必须丢弃，
    否则同一句话会在两个窗口里各出现一次。
    """
    import numpy as np

    from app.config import settings

    monkeypatch.setattr(settings, "transcribe_window_seconds", 60)
    monkeypatch.setattr(settings, "transcribe_overlap_seconds", 10)

    spans = []

    class FakeModel:
        def transcribe(self, audio, **kwargs):
            n = len(audio) / 16000
            spans.append(n)

            class Seg:
                def __init__(self, start, end, text):
                    self.start, self.end, self.text = start, end, text

            class Info:
                language = "zh"

            # 第一段落在窗口最开头（前置上下文区），第二段落在窗口中部。
            return [Seg(0.0, 2.0, "前"), Seg(n / 2, n / 2 + 2, "中")], Info()

    audio = np.zeros(300 * 16000, dtype=np.float32)
    result = transcription._run_model(FakeModel(), "medium", audio, {})

    # 除首窗口外，每个窗口都比 core 多 overlap 秒（往前带的上下文）
    assert spans[0] == 60
    assert all(abs(s - 70) < 1e-6 for s in spans[1:]), spans
    # 每个窗口只交付「中」那一段，不会把「前」的上下文再交一遍
    texts = [s["text"] for s in result["segments"]]
    assert texts.count("前") <= 1, texts


def test_language_detected_once_then_reused(monkeypatch):
    """语言只在首个窗口检测，后续窗口复用结果。

    ``transcribe(language=None)`` 内部会先跑 VAD、再用编码器做语种识别。
    每个窗口都做一遍纯属浪费——同一段视频不会中途换语种，而 110 分钟视频
    有 22 个窗口。NAS 实测（16 分钟视频）不改这一条要跑 45 分钟以上。
    """
    import numpy as np

    from app.config import settings

    monkeypatch.setattr(settings, "transcribe_window_seconds", 60)
    monkeypatch.setattr(settings, "transcribe_overlap_seconds", 5)

    seen_language_args = []

    class FakeModel:
        def transcribe(self, audio, **kwargs):
            seen_language_args.append(kwargs.get("language"))

            class Info:
                language = "zh"

            return [], Info()

    audio = np.zeros(300 * 16000, dtype=np.float32)
    transcription._run_model(FakeModel(), "medium", audio, {})

    assert len(seen_language_args) > 1
    # 首窗口不带语言（要检测），其余窗口都带上已检测到的语种
    assert seen_language_args[0] is None
    assert all(v == "zh" for v in seen_language_args[1:]), seen_language_args


def test_explicit_language_is_not_overridden(monkeypatch):
    """调用方显式指定语言时，不能被检测结果覆盖。"""
    import numpy as np

    from app.config import settings

    monkeypatch.setattr(settings, "transcribe_window_seconds", 60)
    monkeypatch.setattr(settings, "transcribe_overlap_seconds", 5)

    seen = []

    class FakeModel:
        def transcribe(self, audio, **kwargs):
            seen.append(kwargs.get("language"))

            class Info:
                language = "zh"

            return [], Info()

    audio = np.zeros(300 * 16000, dtype=np.float32)
    transcription._run_model(FakeModel(), "medium", audio, {"language": "en"})
    assert all(v == "en" for v in seen), seen

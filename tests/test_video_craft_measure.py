"""视频轨确定性测量单测：纯函数解析、镜头统计、降级路径。"""

import sys

import pytest

from app.modules import video_craft_measure as m

_SCDET_CSV = (
    "Timecode List:,\n"
    "Scene Number,Start Frame,Start Timecode,Start Time (seconds),End Frame,End Timecode,End Time (seconds),Length (frames),Length (timecode),Length (seconds)\n"
    "1,1,00:00:00.000,0.000,120,00:00:04.000,4.000,120,00:00:04.000,4.000\n"
    "2,121,00:00:04.000,4.000,360,00:00:12.000,12.000,240,00:00:08.000,8.000\n"
)


def test_parse_scenedetect_csv_reads_seconds_columns():
    shots = m.parse_scenedetect_csv(_SCDET_CSV)
    assert len(shots) == 2
    assert shots[0] == {"start": 0.0, "end": 4.0, "duration": 4.0}
    assert shots[1] == {"start": 4.0, "end": 12.0, "duration": 8.0}


def test_parse_scenedetect_csv_handles_bad_input():
    assert m.parse_scenedetect_csv("") == []
    assert m.parse_scenedetect_csv(None) == []
    assert m.parse_scenedetect_csv("garbage,line\n1,2") == []
    # 单行表头也能解析；非法行跳过
    csv_text = (
        "Scene Number,Start Time (seconds),End Time (seconds)\n"
        "1,0.5,2.5\n"
        "2,bad,9\n"
        "3,5,3\n"
    )
    shots = m.parse_scenedetect_csv(csv_text)
    assert shots == [{"start": 0.5, "end": 2.5, "duration": 2.0}]


def test_compute_shot_stats_buckets_and_opening_counts():
    shots = [
        {"start": 0.0, "end": 0.5, "duration": 0.5},  # le_1s, opening
        {"start": 0.5, "end": 2.5, "duration": 2.0},  # 1_3s, opening
        {"start": 2.5, "end": 6.0, "duration": 3.5},  # 3_6s, opening (<3)
        {"start": 6.0, "end": 12.0, "duration": 6.0},  # 3_6s, opening5 (<5)? start=6 no
        {"start": 12.0, "end": 20.0, "duration": 8.0},  # gt_6s
    ]
    stats = m.compute_shot_stats(shots)
    assert stats["shot_count"] == 5
    assert stats["histogram"] == {"le_1s": 1, "1_3s": 1, "3_6s": 2, "gt_6s": 1}
    assert stats["opening_3s_shot_count"] == 3
    assert stats["opening_5s_shot_count"] == 3
    assert stats["cut_times"] == [0.5, 2.5, 6.0, 12.0]
    assert stats["longest_shot_sec"] == 8.0
    assert stats["shortest_shot_sec"] == 0.5
    assert stats["avg_shot_length_sec"] == 4.0
    assert stats["cuts_per_minute"] == 12.0


def test_compute_shot_stats_empty():
    stats = m.compute_shot_stats([])
    assert stats["shot_count"] == 0
    assert stats["avg_shot_length_sec"] is None
    assert stats["cut_times"] == []


def test_parse_ffprobe_json():
    text = (
        '{"format": {"duration": "12.5"}, "streams": ['
        '{"codec_type": "video", "width": 1080, "height": 1920, "avg_frame_rate": "30000/1001"},'
        '{"codec_type": "audio"}]}'
    )
    meta = m.parse_ffprobe_json(text)
    assert meta["duration_sec"] == 12.5
    assert meta["width"] == 1080
    assert meta["height"] == 1920
    assert meta["has_audio"] is True
    assert abs(meta["fps"] - 29.97) < 0.01

    # 非法 JSON / 空输入不抛
    assert m.parse_ffprobe_json("not json")["duration_sec"] is None
    assert m.parse_ffprobe_json("")["has_audio"] is False

    # 无 format.duration 时退回流时长
    text2 = '{"streams": [{"codec_type": "video", "duration": "7.5"}]}'
    assert m.parse_ffprobe_json(text2)["duration_sec"] == 7.5


def test_parse_beat_result_computes_cut_on_beat_ratio():
    out = m.parse_beat_result(bpm=120, beat_times=[0.5, 1.0, 1.5, 2.0], cut_times=[1.0, 2.05, 3.0])
    assert out["available"] is True
    assert out["bpm"] == 120.0
    assert out["beat_count"] == 4
    # 1.0 命中；2.05 离 2.0 差 0.05 命中；3.0 离最近 2.0 差 1.0 未命中
    assert out["cut_on_beat_ratio"] == pytest.approx(0.667, abs=0.001)

    # 没有节拍点但有切点 → 比例 0；无切点 → None
    assert m.parse_beat_result(bpm=None, beat_times=[], cut_times=[1.0])["cut_on_beat_ratio"] == 0.0
    assert m.parse_beat_result(bpm=100, beat_times=[1.0], cut_times=[])["cut_on_beat_ratio"] is None


def test_parse_beat_result_guards_missing_rhythm():
    # 有节拍点但节奏强度低（纯口播）→ 不给卡点比并写明原因
    low = m.parse_beat_result(
        bpm=100, beat_times=[0.6, 1.2, 1.8], cut_times=[1.2], tempo_strength=0.05
    )
    assert low["available"] is True
    assert low["cut_on_beat_ratio"] is None
    assert low["rhythm_detected"] is False
    assert "未检测到稳定节拍" in low["reason"]
    # 没有节拍点 → 同样不输出比例
    empty = m.parse_beat_result(bpm=0, beat_times=[], cut_times=[1.2], tempo_strength=0.0)
    assert empty["cut_on_beat_ratio"] is None
    assert empty["rhythm_detected"] is False
    assert empty["reason"] == "未检测到节拍"
    # 节奏强度达标 → 正常给比例
    strong = m.parse_beat_result(
        bpm=120, beat_times=[0.5, 1.0, 1.5], cut_times=[1.0, 2.0], tempo_strength=0.5
    )
    assert strong["cut_on_beat_ratio"] == 0.5
    assert strong["rhythm_detected"] is True
    assert strong["tempo_strength"] == 0.5
    assert "reason" not in strong


def test_tempo_strength_detects_periodicity():
    import numpy as np

    sr, hop = 100, 1  # 1 帧 = 0.01s；120 BPM → 周期 0.5s = 50 帧
    env = np.zeros(400)
    env[::50] = 1.0
    assert m._tempo_strength(env, sr=sr, bpm=120.0, hop_length=hop) > 0.5
    noise = np.random.default_rng(0).random(400)
    assert abs(m._tempo_strength(noise, sr=sr, bpm=120.0, hop_length=hop)) < 0.3
    assert m._tempo_strength(env, sr=sr, bpm=0, hop_length=hop) == 0.0
    assert m._tempo_strength(np.zeros(400), sr=sr, bpm=120.0, hop_length=hop) == 0.0


def test_shots_from_cuts_and_shot_ids():
    shots = m.shots_from_cuts([0.0, 5.0, 5.02, 10.0, 30.0], 20.0)
    # 切点 5.0 有效；5.02 太近被跳过；10 有效；30 越界丢弃
    assert [s["start"] for s in shots] == [0.0, 5.0, 10.0]
    assert shots[-1]["end"] == 20.0
    assert m.shots_from_cuts([], 10.0) == [{"start": 0.0, "end": 10.0, "duration": 10.0}]
    assert m.shots_from_cuts([1.0], 0) == []

    with_ids = m._assign_shot_ids(shots)
    assert [s["shot_id"] for s in with_ids] == ["s1", "s2", "s3"]


@pytest.mark.asyncio
async def test_collect_measurements_falls_back_when_tools_unavailable(monkeypatch, tmp_path):
    """Scenedetect 不可用 → 用 scdet 切点合成并标 scdet_fallback；无音轨 → beat 降级。"""
    from app.core.proc import ToolResult
    from app.modules import video_signals

    async def fake_ffprobe(video_path):
        return {
            "duration_sec": 10.0,
            "fps": 30.0,
            "width": 720,
            "height": 1280,
            "has_audio": False,
        }

    async def fake_scenedetect(video_path, work_dir):
        raise RuntimeError("scenedetect 未安装")

    class _Signals:
        duration = 10.0
        cut_times = [2.5, 7.0]
        loudness_curve = []
        motion_curve = []
        loud_peaks = []
        motion_peaks = []
        errors = []

    async def fake_collect_signals(video_path, duration=None):
        return _Signals()

    monkeypatch.setattr(m, "_run_ffprobe", fake_ffprobe)
    monkeypatch.setattr(m, "run_scenedetect", fake_scenedetect)
    monkeypatch.setattr(video_signals, "collect_signals", fake_collect_signals)

    out = await m.collect_measurements("/nonexistent/video.mp4", transcript_text="你好", work_dir=tmp_path)
    assert out["shot_source"] == "scdet_fallback"
    assert [s["shot_id"] for s in out["shots"]] == ["s1", "s2", "s3"]
    assert out["shots"][0]["start"] == 0.0 and out["shots"][0]["end"] == 2.5
    assert out["beat"]["available"] is False
    assert out["speech"]["chars"] == 2
    assert out["speech"]["chars_per_minute"] == 12.0
    assert any("scenedetect 失败" in e for e in out["errors"])

    # 工具结果结构在后续改动里保持可用
    assert ToolResult is not None


def test_scenedetect_executable_handles_venv_python_symlink(monkeypatch, tmp_path):
    """虚拟环境的 python 是符号链接时，不能 resolve 到 /usr/bin 丢掉 venv/bin。"""
    from app.modules import video_craft_measure as m

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "scenedetect"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    link = bin_dir / "python"
    link.symlink_to(sys.executable)
    monkeypatch.setattr(m.shutil, "which", lambda _name: None)
    monkeypatch.setattr(m.sys, "executable", str(link))
    assert m._scenedetect_executable() == str(exe)

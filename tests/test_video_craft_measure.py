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
    # 未检测到稳定节拍时不给实测 BPM，只保留 tempo 估计值
    assert low["bpm"] is None
    assert low["tempo_estimate"] == 100.0
    # 没有节拍点 → 同样不输出比例
    empty = m.parse_beat_result(bpm=0, beat_times=[], cut_times=[1.2], tempo_strength=0.0)
    assert empty["cut_on_beat_ratio"] is None
    assert empty["rhythm_detected"] is False
    assert empty["reason"] == "未检测到节拍"
    assert empty["bpm"] is None
    # 节奏强度达标 → 正常给比例
    strong = m.parse_beat_result(
        bpm=120, beat_times=[0.5, 1.0, 1.5], cut_times=[1.0, 2.0], tempo_strength=0.5
    )
    assert strong["cut_on_beat_ratio"] == 0.5
    assert strong["rhythm_detected"] is True
    assert strong["tempo_strength"] == 0.5
    assert strong["bpm"] == 120.0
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


# ============================================================
# P2：镜头取证合并 / 汇总 / 切片重算 / 提示词渲染
# ============================================================


def _forensics_shots():
    return {
        "version": "forensics-v1",
        "shots": [
            {
                "index": 1,
                "start": 0.0,
                "end": 4.0,
                "duration": 4.0,
                "transition_in": None,
                "base": {
                    "label": "code_render",
                    "label_zh": "代码/模板渲染",
                    "group": "rendered",
                    "confidence": 0.82,
                    "uncertain": False,
                    "measured": {"static_ratio": 0.1, "motion": 0.8},
                },
            },
            {
                "index": 2,
                "start": 4.0,
                "end": 8.0,
                "duration": 4.0,
                "transition_in": "cut",
                "base": {
                    "label": "live_action",
                    "label_zh": "实拍",
                    "group": "live",
                    "confidence": 0.71,
                    "uncertain": False,
                    "measured": {"static_ratio": 0.2, "motion": 4.2},
                },
            },
            {
                "index": 3,
                "start": 8.0,
                "end": 12.0,
                "duration": 4.0,
                "transition_in": "jump_cut",
                "base": {
                    "label": "live_action",
                    "label_zh": "实拍",
                    "group": "live",
                    "confidence": 0.55,
                    "uncertain": True,
                    "measured": {"static_ratio": 0.05, "motion": 9.5},
                },
            },
        ],
    }


def _craft_shots():
    return [
        {"shot_id": "s1", "start": 0.0, "end": 4.0, "duration": 4.0},
        {"shot_id": "s2", "start": 4.0, "end": 8.0, "duration": 4.0},
        {"shot_id": "s3", "start": 8.0, "end": 12.0, "duration": 4.0},
    ]


def test_grade_motion_and_map_transition():
    assert m.grade_motion(0.4) == "低"
    assert m.grade_motion(1.5) == "中"
    assert m.grade_motion(6.0) == "高"
    assert m.map_transition(None) == "首镜"
    assert m.map_transition("cut") == "硬切"
    assert m.map_transition("jump_cut") == "跳切"
    assert m.map_transition("fade") == "淡入淡出"
    assert m.map_transition("weird") == "未知"


def test_enrich_shots_with_forensics_maps_fields_and_keeps_unmatched():
    shots = _craft_shots() + [{"shot_id": "s4", "start": 30.0, "end": 34.0, "duration": 4.0}]
    out = m.enrich_shots_with_forensics(shots, _forensics_shots())
    # 不改入参
    assert "production" not in shots[0]
    s1, s2, s3, s4 = out
    assert s1["production"] == "代码/模板渲染"
    assert s1["production_group"] == "rendered"
    assert s1["production_confidence"] == 0.82
    assert s1["transition_in"] == "首镜"
    assert s1["motion_score"] == 0.8 and s1["motion_level"] == "低"
    assert s1["static_ratio"] == 0.1
    assert s2["production"] == "实拍"
    assert s2["transition_in"] == "硬切"
    assert s2["motion_level"] == "中"
    assert "production_uncertain" not in s2
    assert s3["production"] == "实拍"
    assert s3["production_uncertain"] is True
    assert s3["transition_in"] == "跳切"
    assert s3["motion_level"] == "高"
    # 匹配不上的镜头保持原样，不拿别的镜头冒充
    assert "production" not in s4


def test_enrich_shots_with_forensics_handles_bad_input():
    shots = _craft_shots()
    assert m.enrich_shots_with_forensics(shots, None) == shots
    assert m.enrich_shots_with_forensics(shots, {}) == shots
    assert m.enrich_shots_with_forensics(shots, {"shots": "bad"}) == shots
    out = m.enrich_shots_with_forensics(shots, {"shots": [{"start": "x", "end": 1}]})
    assert out == shots


def test_summarize_shot_forensics_and_slice_recompute():
    from app.core import video_craft_contract as c

    enriched = m.enrich_shots_with_forensics(_craft_shots(), _forensics_shots())
    summary = c.summarize_shot_forensics(enriched)
    share = summary["production_share"]
    assert share["实拍"] == {"shot_count": 2, "ratio": 0.667, "duration_share": 0.667}
    assert share["代码/模板渲染"] == {"shot_count": 1, "ratio": 0.333, "duration_share": 0.333}
    assert summary["transition_distribution"] == {"硬切": 1, "跳切": 1}
    assert summary["jump_cut_count"] == 1
    assert summary["motion_grade"] == {"低": 1, "中": 1, "高": 1, "avg_motion": 4.833}

    measurements = {
        "duration_sec": 12.0,
        "shots": enriched,
        "forensics": {"available": True, "version": "forensics-v1", **summary},
    }
    # 切片落在 s2（中点 6.0 在 [3, 8)）：汇总必须按本段镜头重算，不能沿用全片分布
    sliced = c.slice_measurements(measurements, chunk_start=3.0, chunk_end=8.0)
    assert [s["shot_id"] for s in sliced["shots"]] == ["s2"]
    fant = sliced["forensics"]
    assert fant["production_share"] == {"实拍": {"shot_count": 1, "ratio": 1.0, "duration_share": 1.0}}
    assert fant["transition_distribution"] == {"硬切": 1}
    assert fant["jump_cut_count"] == 0
    assert fant["motion_grade"] == {"低": 0, "中": 1, "高": 0, "avg_motion": 4.2}
    # 原测量对象不被就地修改
    assert measurements["forensics"]["production_share"]["实拍"]["shot_count"] == 2


def test_measurements_prompt_block_renders_forensics():
    from app.core import video_craft_contract as c

    enriched = m.enrich_shots_with_forensics(_craft_shots(), _forensics_shots())
    measurements = {
        "duration_sec": 12.0,
        "width": 1080,
        "height": 1920,
        "fps": 30.0,
        "has_audio": True,
        "shot_source": "scenedetect",
        "shots": enriched,
        "shot_stats": {},
        "loudness": {"available": True, "peak_count": 1, "peaks": []},
        "motion": {"available": True, "peak_count": 1, "peaks": []},
        "beat": {"available": True, "bpm": 120.0, "cut_on_beat_ratio": 0.5},
        "forensics": {
            "available": True,
            "version": "forensics-v1",
            "provenance": {
                "generator": ["剪映"],
                "editor": [],
                "camera": ["Apple", "iPhone"],
                "encoder": "Lavf",
                "aigc_label": None,
            },
            "packaging": {"available": False, "reason": "包装层尚未接入"},
            "rhythm": {"cut_density": 0.167, "avg_shot_s": 4.0, "bpm": 120.0},
            **c.summarize_shot_forensics(enriched),
        },
        "errors": [],
    }
    text = c.measurements_prompt_block(measurements)
    assert "制作方式初判" in text and "入镜转场" in text
    assert "代码/模板渲染(0.82)" in text
    assert "入镜首镜" in text and "入镜跳切" in text
    assert "容器线索：生成器 剪映；拍摄设备 Apple/iPhone；编码器 Lavf" in text
    assert "制作方式分布（本段）：实拍 67%（2 镜）、代码/模板渲染 33%（1 镜）" in text
    assert "入镜转场分布（本段）：硬切 1 次、跳切 1 次；跳切 1 次" in text
    assert "运动分级（本段）：低 1 镜 / 中 1 镜 / 高 1 镜；平均运动量 4.83" in text
    assert "包装层测量：不可用（包装层尚未接入）" in text
    assert "镜头节奏（全片）：切点密度 0.17 次/秒；平均镜长 4.00s；BPM 120.0" in text

    unavailable = {**measurements, "forensics": {"available": False, "reason": "镜头取证失败: boom"}}
    text2 = c.measurements_prompt_block(unavailable)
    assert "镜头取证：不可用（镜头取证失败: boom）" in text2


def test_measurements_prompt_block_no_rhythm_and_tag_sanitizing():
    from app.core import video_craft_contract as c

    measurements = {
        "duration_sec": 12.0,
        "shots": [],
        "shot_stats": {},
        "loudness": {},
        "motion": {},
        "beat": {
            "available": True,
            "bpm": None,
            "tempo_estimate": 95.0,
            "cut_on_beat_ratio": None,
            "rhythm_detected": False,
            "reason": "未检测到稳定节拍（节奏强度 0.05 < 0.2）",
        },
        "forensics": {
            "available": True,
            "version": "forensics-v2",
            "provenance": {
                "generator": [],
                "editor": [],
                "camera": [],
                "encoder": "Lavf\n换行注入",
                "aigc_label": "AIGC\n生成",
            },
            "packaging": {"available": False, "reason": "未接入"},
            "rhythm": {"cut_density": 0.167, "avg_shot_s": 4.0, "bpm": None},
        },
        "errors": [],
    }
    text = c.measurements_prompt_block(measurements)
    # 没检测到稳定节拍：不输出「BPM 0」，明确写未检测到并禁止引用 BPM/落拍比
    assert "节拍：未检测到稳定节拍（节奏强度 0.05 < 0.2）；不要引用 BPM 或落拍比例" in text
    assert "BPM 0" not in text
    # 容器元数据里的换行被压成单行
    assert "编码器 Lavf 换行注入" in text
    assert "容器 AIGC 标识 AIGC 生成" in text
    assert "\n换行注入" not in text



@pytest.mark.asyncio
async def test_collect_measurements_merges_forensics_and_craft_beat(monkeypatch, tmp_path):
    from app.modules import video_forensics, video_signals

    async def fake_ffprobe(video_path):
        return {"duration_sec": 12.0, "fps": 30.0, "width": 1080, "height": 1920, "has_audio": True}

    async def fake_scenedetect(video_path, work_dir):
        return [{"start": 0.0, "end": 4.0, "duration": 4.0}, {"start": 4.0, "end": 8.0, "duration": 4.0}]

    class _Signals:
        duration = 12.0
        cut_times = [4.0, 8.0]
        loudness_curve = []
        motion_curve = []
        loud_peaks = []
        motion_peaks = []
        errors = []

    async def fake_collect_signals(video_path, duration=None):
        return _Signals()

    async def fake_beat(video_path, work_dir, cut_times):
        return {"available": True, "bpm": 120.0, "cut_on_beat_ratio": 0.75}

    captured = {}

    async def fake_forensics(video_path, **kwargs):
        captured.update(kwargs)
        return {
            "version": "forensics-v1",
            "video_context": {"transcoded": False},
            "provenance": {"generator": ["剪映"], "editor": [], "camera": [], "encoder": "", "aigc_label": None},
            "packaging": {"available": False, "reason": "包装层尚未接入"},
            "audio": {"available": False},
            "rhythm": {"cut_count": 2, "avg_shot_s": 4.0, "cut_density": 0.167, "bpm": None,
                       "cut_on_beat_ratio": None, "key": None, "audio_available": False, "reason": ""},
            "errors": ["抽帧失败: x"],
            "shots": [
                {"index": 1, "start": 0.0, "end": 4.0, "transition_in": None,
                 "base": {"label": "code_render", "label_zh": "代码/模板渲染", "group": "rendered",
                          "confidence": 0.8, "uncertain": False,
                          "measured": {"static_ratio": 0.1, "motion": 0.5}}},
                {"index": 2, "start": 4.0, "end": 8.0, "transition_in": "cut",
                 "base": {"label": "live_action", "label_zh": "实拍", "group": "live",
                          "confidence": 0.7, "uncertain": False,
                          "measured": {"static_ratio": 0.2, "motion": 7.0}}},
            ],
        }

    monkeypatch.setattr(m, "_run_ffprobe", fake_ffprobe)
    monkeypatch.setattr(m, "run_scenedetect", fake_scenedetect)
    monkeypatch.setattr(m, "_detect_beat", fake_beat)
    monkeypatch.setattr(video_signals, "collect_signals", fake_collect_signals)
    monkeypatch.setattr(video_forensics, "collect_forensics", fake_forensics)

    out = await m.collect_measurements("/fake/v.mp4", transcript_text="你好", work_dir=tmp_path)
    assert captured["include_audio"] is False
    assert captured["shots"] == [{"start": 0.0, "end": 4.0}, {"start": 4.0, "end": 8.0}]
    assert out["shots"][0]["production"] == "代码/模板渲染" and out["shots"][0]["transition_in"] == "首镜"
    assert out["shots"][1]["production"] == "实拍" and out["shots"][1]["transition_in"] == "硬切"
    assert out["shots"][1]["motion_level"] == "高"
    fant = out["forensics"]
    assert fant["available"] is True
    assert fant["rhythm"]["bpm"] == 120.0
    assert fant["rhythm"]["cut_on_beat_ratio"] == 0.75
    assert fant["rhythm"]["audio_available"] is True
    assert fant["production_share"]["实拍"]["ratio"] == 0.5
    assert fant["transition_distribution"] == {"硬切": 1}
    assert any("镜头取证: 抽帧失败: x" in e for e in out["errors"])


@pytest.mark.asyncio
async def test_collect_measurements_forensics_failure_degrades(monkeypatch, tmp_path):
    from app.modules import video_forensics, video_signals

    async def fake_ffprobe(video_path):
        return {"duration_sec": 6.0, "fps": 30.0, "width": 720, "height": 1280, "has_audio": False}

    async def fake_scenedetect(video_path, work_dir):
        return [{"start": 0.0, "end": 6.0, "duration": 6.0}]

    class _Signals:
        duration = 6.0
        cut_times = []
        loudness_curve = []
        motion_curve = []
        loud_peaks = []
        motion_peaks = []
        errors = []

    async def fake_collect_signals(video_path, duration=None):
        return _Signals()

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(m, "_run_ffprobe", fake_ffprobe)
    monkeypatch.setattr(m, "run_scenedetect", fake_scenedetect)
    monkeypatch.setattr(video_signals, "collect_signals", fake_collect_signals)
    monkeypatch.setattr(video_forensics, "collect_forensics", boom)

    out = await m.collect_measurements("/fake/v.mp4", work_dir=tmp_path)
    assert out["forensics"]["available"] is False
    assert "boom" in out["forensics"]["reason"]
    assert out["shots"][0]["shot_id"] == "s1"
    assert "production" not in out["shots"][0]
    assert any("镜头取证失败" in e for e in out["errors"])


@pytest.mark.asyncio
async def test_collect_measurements_beat_reason_and_rhythm_detected_merge(monkeypatch, tmp_path):
    """节拍结果并进 rhythm：真实失败原因不被取证占位 reason 掩盖；未检测到节拍不带 BPM。"""
    from app.modules import video_forensics, video_signals

    async def fake_ffprobe(video_path):
        return {"duration_sec": 8.0, "fps": 30.0, "width": 720, "height": 1280, "has_audio": True}

    async def fake_scenedetect(video_path, work_dir):
        return [{"start": 0.0, "end": 4.0, "duration": 4.0}, {"start": 4.0, "end": 8.0, "duration": 4.0}]

    class _Signals:
        duration = 8.0
        cut_times = [4.0]
        loudness_curve = []
        motion_curve = []
        loud_peaks = []
        motion_peaks = []
        errors = []

    async def fake_collect_signals(video_path, duration=None):
        return _Signals()

    async def fake_forensics(video_path, **kwargs):
        return {
            "version": "forensics-v2",
            "video_context": {},
            "provenance": {},
            "packaging": {"available": False, "reason": "未接入"},
            "audio": {"available": False},
            "rhythm": {
                "cut_count": 1,
                "avg_shot_s": 4.0,
                "cut_density": 0.125,
                "bpm": None,
                "cut_on_beat_ratio": None,
                "audio_available": False,
                "reason": "未启用音频分析",
            },
            "errors": [],
            "shots": [],
        }

    beat_box = {"value": {"available": False, "reason": "无音轨"}}

    async def fake_beat(video_path, work_dir, cut_times):
        return beat_box["value"]

    monkeypatch.setattr(m, "_run_ffprobe", fake_ffprobe)
    monkeypatch.setattr(m, "run_scenedetect", fake_scenedetect)
    monkeypatch.setattr(m, "_detect_beat", fake_beat)
    monkeypatch.setattr(video_signals, "collect_signals", fake_collect_signals)
    monkeypatch.setattr(video_forensics, "collect_forensics", fake_forensics)

    out = await m.collect_measurements("/fake/v.mp4", work_dir=tmp_path)
    assert out["forensics"]["rhythm"]["reason"] == "无音轨"

    beat_box["value"] = {
        "available": True,
        "bpm": None,
        "tempo_estimate": 95.0,
        "cut_on_beat_ratio": None,
        "rhythm_detected": False,
        "reason": "未检测到稳定节拍（节奏强度 0.05 < 0.2）",
    }
    out2 = await m.collect_measurements("/fake/v.mp4", work_dir=tmp_path)
    rhythm = out2["forensics"]["rhythm"]
    assert rhythm["rhythm_detected"] is False
    assert rhythm["bpm"] is None
    assert rhythm["tempo_estimate"] == 95.0
    assert "未检测到稳定节拍" in rhythm["reason"]

"""视频工艺拆解服务单测：缓存指纹、单块/分块合并、修复一次、降级说明、错误语义。"""

import asyncio
import json
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.video_craft_contract import VIDEO_CRAFT_CONTRACT_VERSION
from app.core.workspace import JobWorkspace
from app.models import ContentItem, MediaAsset, Transcript, VideoCraftAnalysis
from app.services import video_craft_service as vcs
from app.services.model_access_service import ModelCallError, ModelConfigError

TEXT = "大家好，今天分享三个剪辑技巧。第一，先做钩子。第二，控制节奏。第三，留好结尾。"


# ------------------------------------------------------------------ 种子数据 / 夹具


def _seed_asset(db, tmp_path, *, text=TEXT, video_file="v.mp4", make_file=True):
    c = ContentItem(
        account_id=1,
        platform="douyin",
        external_id="vid1",
        content_type="video",
        title="视频",
        author_name="博主",
    )
    db.add(c)
    db.flush()
    a = MediaAsset(
        content_id=c.id,
        video_file=video_file,
        download_status="done",
        transcribe_status="done",
    )
    db.add(a)
    db.flush()
    db.add(Transcript(asset_id=a.id, full_text=text, model="whisper"))
    db.flush()
    if make_file and video_file:
        (tmp_path / video_file).write_bytes(b"0" * 100)
    return c, a


def _measurements(shots=None, duration=30.0, errors=None):
    if shots is None:
        shots = [
            {"shot_id": "s1", "start": 0.0, "end": 10.0, "duration": 10.0},
            {"shot_id": "s2", "start": 10.0, "end": 30.0, "duration": 20.0},
        ]
    return {
        "duration_sec": duration,
        "fps": 25.0,
        "width": 1080,
        "height": 1920,
        "has_audio": True,
        "shot_source": "scenedetect",
        "shots": shots,
        "shot_stats": {
            "shot_count": len(shots),
            "avg_shot_length_sec": 15.0,
            "cuts_per_minute": 2.0,
            "opening_3s_shot_count": 1,
        },
        "loudness": {"loud_peaks": [], "silent_ranges": []},
        "motion": {"motion_peaks": []},
        "beat": {"available": False, "reason": "librosa 未安装"},
        "speech": {},
        "errors": list(errors or []),
    }


def craft_payload(shot_ids, *, hears_audio=True, quote="大家好"):
    payload = {
        "shots": [
            {"shot_id": sid, "shot_size": "中景", "camera_angle": "平视", "camera_move": "固定"}
            for sid in shot_ids
        ],
        "transitions": [],
        "editing": {"techniques": []},
        "sound": {"model_hears_audio": hears_audio},
        "subtitles": {"present": True, "position": "底部"},
        "highlights": (
            [{"role": "钩子", "start": 0.0, "end": 2.0, "quote": quote, "why": "开场"}]
            if quote
            else []
        ),
        "confidence": 0.8,
        "uncertainties": [],
    }
    for a, b in zip(shot_ids, shot_ids[1:]):
        payload["transitions"].append(
            {"from_shot_id": a, "to_shot_id": b, "time": 10.0, "type": "硬切"}
        )
    return payload


def _result(payload, usage, model="fake-video-model"):
    return SimpleNamespace(
        data=payload,
        used_model_key=model,
        usage=usage,
        to_routing=lambda: {"stage": "test", "model": model},
    )


class FakeGateway:
    def __init__(self):
        self.video_payloads: list = []
        self.repair_payloads: list = []
        self.video_requests: list = []
        self.repair_requests: list = []
        self.video_error: Exception | None = None

    async def call_with_fallback(self, db, *, work_type, operation, request, parse_result, **kwargs):
        if operation == "video_craft":
            self.video_requests.append(request)
            if self.video_error is not None:
                raise self.video_error
            payload = self.video_payloads.pop(0)
            if callable(payload):
                payload = payload(request)
            text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
            return _result(parse_result(text), {"total_tokens": 100})
        if operation == "video_craft_repair":
            self.repair_requests.append(request)
            payload = self.repair_payloads.pop(0)
            if callable(payload):
                payload = payload(request)
            text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
            return _result(parse_result(text), {"total_tokens": 50}, model="fake-text-model")
        raise AssertionError(f"unexpected operation {operation}")


class Env:
    def __init__(self, gateway, workspaces):
        self.gateway = gateway
        self.workspaces = workspaces


@pytest.fixture()
def env(tmp_path, monkeypatch):
    gateway = FakeGateway()
    monkeypatch.setattr(vcs, "ModelAccessService", lambda: gateway)
    monkeypatch.setattr(vcs, "_provider_label", lambda db: "qwen")
    workspaces: list[JobWorkspace] = []

    def _ws_factory(job_id=None, asset_id=None, *, root=None, prefix=""):
        ws = JobWorkspace(job_id, asset_id, root=tmp_path / "ws", prefix=prefix)
        workspaces.append(ws)
        return ws

    monkeypatch.setattr(vcs, "JobWorkspace", _ws_factory)
    return Env(gateway, workspaces)


def _patch_measure(monkeypatch, measurements):
    async def fake_collect(video_path, *, transcript_text="", work_dir=None):
        return measurements

    monkeypatch.setattr(vcs.video_craft_measure, "collect_measurements", fake_collect)


def _patch_inline(monkeypatch):
    calls = []

    async def fake_inline(video_path, max_mb, work_dir, **kwargs):
        calls.append((video_path, max_mb))
        return video_path, {"compressed": False}

    monkeypatch.setattr(vcs.video_prepare, "ensure_inline", fake_inline)
    return calls


def _patch_cut(monkeypatch):
    calls = []

    async def fake_cut(video_path, chunk, work_dir, *, max_mb, **kwargs):
        os.makedirs(work_dir, exist_ok=True)
        out = os.path.join(work_dir, f"chunk_{chunk.index:02d}.mp4")
        with open(out, "wb") as f:
            f.write(b"0" * 20)
        calls.append((chunk, out))
        return out

    monkeypatch.setattr(vcs.video_prepare, "cut_chunk", fake_cut)
    return calls


def _call_error(cls="bad_request", message="调用失败"):
    return ModelCallError(
        message,
        attempt_group_id="",
        primary_model_id=None,
        primary_model_key="",
        fallback_model_id=None,
        fallback_model_key="",
        primary_error_class=cls,
        primary_error_message="x",
        fallback_error_class="",
        fallback_error_message="",
    )


def _config_error():
    return ModelConfigError(
        "模型未配置",
        attempt_group_id="",
        primary_model_id=None,
        primary_model_key="",
        fallback_model_id=None,
        fallback_model_key="",
        primary_error_class="config",
        primary_error_message="未配置",
        fallback_error_class="",
        fallback_error_message="",
    )


# ------------------------------------------------------------------ 缓存指纹


def test_source_hash_changes_with_inputs(tmp_path, monkeypatch):
    p = tmp_path / "v.mp4"
    p.write_bytes(b"0" * 100)
    asset = SimpleNamespace(id=1, content_id=1)
    h1 = vcs.source_hash(asset, "hello", video_path=str(p))
    assert h1 == vcs.source_hash(asset, "hello", video_path=str(p))
    # 转录变化
    assert vcs.source_hash(asset, "other", video_path=str(p)) != h1
    # 镜头检测配置变化
    monkeypatch.setattr(vcs.video_craft_measure, "SCENEDETECT_THRESHOLD", 40.0)
    h2 = vcs.source_hash(asset, "hello", video_path=str(p))
    assert h2 != h1
    # 文件内容/大小变化（阈值不变，仅文件变化）
    p.write_bytes(b"0" * 200)
    assert vcs.source_hash(asset, "hello", video_path=str(p)) != h2
    # 不传路径时指纹稳定（仅契约 + 转录 + 配置）
    assert vcs.source_hash(asset, "hello") == vcs.source_hash(asset, "hello")


def test_get_cached_requires_done_matching_hash_and_craft(session, tmp_path):
    c, asset = _seed_asset(session, tmp_path)
    row = VideoCraftAnalysis(
        asset_id=asset.id,
        content_id=c.id,
        contract_version="craft-v1",
        source_hash="h1",
        craft={"shots": []},
        status="done",
    )
    session.add(row)
    session.flush()
    assert vcs.get_cached(session, asset.id, "h1") is row
    assert vcs.get_cached(session, asset.id, "h2") is None
    row.status = "error"
    session.flush()
    assert vcs.get_cached(session, asset.id, "h1") is None
    row.status = "done"
    row.craft = {}
    session.flush()
    assert vcs.get_cached(session, asset.id, "h1") is None


def test_merge_usage_sums_numeric_fields():
    merged = vcs._merge_usage(
        [{"total_tokens": 100, "prompt_tokens": 60}, {"total_tokens": 50}, {"bad": "x"}, None]
    )
    assert merged == {"total_tokens": 150, "prompt_tokens": 60}


# ------------------------------------------------------------------ 单块拆解


def test_analyze_asset_success_and_cache(session, tmp_path, monkeypatch, env):
    c, asset = _seed_asset(session, tmp_path)
    video_path = str(tmp_path / "v.mp4")
    monkeypatch.setattr(vcs, "asset_video_path", lambda db, a: video_path)
    _patch_measure(monkeypatch, _measurements())
    inline_calls = _patch_inline(monkeypatch)
    gateway = env.gateway
    gateway.video_payloads = [craft_payload(["s1", "s2"])]

    row = asyncio.run(vcs.analyze_asset(session, asset))
    assert row.status == "done", row.error
    assert row.shot_count == 2
    assert row.duration_sec == 30.0
    assert row.contract_version == VIDEO_CRAFT_CONTRACT_VERSION
    assert row.model == "fake-video-model"
    assert row.usage == {"total_tokens": 100}
    assert row.routing["video_understanding"] == {"stage": "test", "model": "fake-video-model"}
    assert row.source_hash == vcs.source_hash(asset, TEXT, video_path=video_path)
    assert [s["shot_id"] for s in row.craft["shots"]] == ["s1", "s2"]
    assert len(gateway.video_requests) == 1
    assert len(inline_calls) == 1
    assert not env.workspaces[-1].path.exists()

    # 第二次：命中缓存，不再调模型
    row2 = asyncio.run(vcs.analyze_asset(session, asset))
    assert row2.id == row.id
    assert len(gateway.video_requests) == 1
    assert len(inline_calls) == 1


def test_analyze_asset_repairs_hard_issue_once(session, tmp_path, monkeypatch, env):
    c, asset = _seed_asset(session, tmp_path)
    monkeypatch.setattr(vcs, "asset_video_path", lambda db, a: str(tmp_path / "v.mp4"))
    _patch_measure(monkeypatch, _measurements())
    _patch_inline(monkeypatch)
    gateway = env.gateway
    gateway.video_payloads = [craft_payload(["s1"])]  # 缺 s2 → hard missing_shots
    gateway.repair_payloads = [craft_payload(["s1", "s2"])]

    row = asyncio.run(vcs.analyze_asset(session, asset))
    assert row.status == "done", row.error
    assert len(gateway.video_requests) == 1
    assert len(gateway.repair_requests) == 1
    repair_prompt = gateway.repair_requests[0]["messages"][0]["content"]
    assert "missing_shots" in repair_prompt
    assert row.usage == {"total_tokens": 150}
    assert row.model == "fake-video-model,fake-text-model"
    assert row.routing["text_analysis"] == {"stage": "test", "model": "fake-text-model"}


def test_analyze_asset_repair_invalid_returns_error_row(session, tmp_path, monkeypatch, env):
    c, asset = _seed_asset(session, tmp_path)
    monkeypatch.setattr(vcs, "asset_video_path", lambda db, a: str(tmp_path / "v.mp4"))
    _patch_measure(monkeypatch, _measurements())
    _patch_inline(monkeypatch)
    gateway = env.gateway
    gateway.video_payloads = [craft_payload(["s1"])]
    gateway.repair_payloads = ["not a json object"]

    row = asyncio.run(vcs.analyze_asset(session, asset))
    assert row.status == "error"
    assert "修复轮模型仍未返回合法 JSON 对象" in row.error
    assert row.craft == {}
    assert row.usage == {"total_tokens": 150}


def test_analyze_asset_degrades_uncertainties(session, tmp_path, monkeypatch, env):
    c, asset = _seed_asset(session, tmp_path)
    monkeypatch.setattr(vcs, "asset_video_path", lambda db, a: str(tmp_path / "v.mp4"))
    measurements = _measurements(errors=["scenedetect 不可用，已用 scdet 切点合成"])
    _patch_measure(monkeypatch, measurements)
    _patch_inline(monkeypatch)
    gateway = env.gateway
    gateway.video_payloads = [craft_payload(["s1", "s2"], hears_audio=False)]

    row = asyncio.run(vcs.analyze_asset(session, asset))
    assert row.status == "done"
    assert row.craft["sound"]["model_hears_audio"] is False
    unc = " ".join(row.craft["uncertainties"])
    assert "模型未能听到音频" in unc
    assert "确定性测量存在降级" in unc


# ------------------------------------------------------------------ 分块拆解 + 合并


def test_analyze_asset_chunks_and_merges_by_global_shot_id(session, tmp_path, monkeypatch, env):
    c, asset = _seed_asset(session, tmp_path)
    monkeypatch.setattr(vcs, "asset_video_path", lambda db, a: str(tmp_path / "v.mp4"))
    shots = [
        {"shot_id": "s1", "start": 0.0, "end": 200.0, "duration": 200.0},
        {"shot_id": "s2", "start": 200.0, "end": 400.0, "duration": 200.0},
        {"shot_id": "s3", "start": 400.0, "end": 600.0, "duration": 200.0},
        {"shot_id": "s4", "start": 600.0, "end": 700.0, "duration": 100.0},
    ]
    _patch_measure(monkeypatch, _measurements(shots=shots, duration=700.0))
    cut_calls = _patch_cut(monkeypatch)
    gateway = env.gateway
    gateway.video_payloads = [
        craft_payload(["s1"]),
        craft_payload(["s2", "s3"]),
        craft_payload(["s4"]),
    ]

    row = asyncio.run(vcs.analyze_asset(session, asset))
    assert row.status == "done", row.error
    assert len(cut_calls) == 3
    assert len(gateway.video_requests) == 3
    assert [s["shot_id"] for s in row.craft["shots"]] == ["s1", "s2", "s3", "s4"]
    assert any(
        tr["from_shot_id"] == "s2" and tr["to_shot_id"] == "s3"
        for tr in row.craft["transitions"]
    )
    assert row.usage == {"total_tokens": 300}
    assert row.shot_count == 4
    assert row.duration_sec == 700.0
    for req in gateway.video_requests:
        prompt = req["messages"][0]["content"]
        assert "【分段说明】" in prompt and "只为本段镜头表" in prompt
    # chunk 临时文件用完即删
    for _chunk, out in cut_calls:
        assert not os.path.exists(out)
    # 测量表保留全片 4 个镜头
    assert [s["shot_id"] for s in row.measurements["shots"]] == ["s1", "s2", "s3", "s4"]


def test_analyze_asset_empty_chunk_prompt_and_merge(session, tmp_path, monkeypatch, env):
    """超长单镜头跨块时，第 3 块按中点归属无镜头：提示词明确 shots/transitions 输出 []，合并不报错。"""
    c, asset = _seed_asset(session, tmp_path)
    monkeypatch.setattr(vcs, "asset_video_path", lambda db, a: str(tmp_path / "v.mp4"))
    shots = [
        {"shot_id": "s1", "start": 0.0, "end": 24.167, "duration": 24.167},
        {"shot_id": "s2", "start": 24.167, "end": 671.5, "duration": 647.333},
    ]
    _patch_measure(monkeypatch, _measurements(shots=shots, duration=671.567))
    cut_calls = _patch_cut(monkeypatch)
    gateway = env.gateway
    gateway.video_payloads = [
        craft_payload(["s1"]),
        craft_payload(["s2"]),
        craft_payload([]),
    ]

    row = asyncio.run(vcs.analyze_asset(session, asset))
    assert row.status == "done", row.error
    assert len(cut_calls) == 3
    assert len(gateway.video_requests) == 3
    third_prompt = gateway.video_requests[2]["messages"][0]["content"]
    assert "本段镜头表为空" in third_prompt
    assert "transitions 也必须输出空数组" in third_prompt
    assert [s["shot_id"] for s in row.craft["shots"]] == ["s1", "s2"]
    assert [s["shot_id"] for s in row.measurements["shots"]] == ["s1", "s2"]


def test_analyze_asset_chunk_hard_failure_records_error(session, tmp_path, monkeypatch, env):
    c, asset = _seed_asset(session, tmp_path)
    monkeypatch.setattr(vcs, "asset_video_path", lambda db, a: str(tmp_path / "v.mp4"))
    shots = [
        {"shot_id": "s1", "start": 0.0, "end": 200.0, "duration": 200.0},
        {"shot_id": "s2", "start": 200.0, "end": 400.0, "duration": 200.0},
        {"shot_id": "s3", "start": 400.0, "end": 600.0, "duration": 200.0},
        {"shot_id": "s4", "start": 600.0, "end": 700.0, "duration": 100.0},
    ]
    _patch_measure(monkeypatch, _measurements(shots=shots, duration=700.0))
    cut_calls = _patch_cut(monkeypatch)
    gateway = env.gateway
    # 第 2 块给出错误的镜头（重复输出 s1），修复轮仍给错 → 该块 hard 失败
    gateway.video_payloads = [craft_payload(["s1"]), craft_payload(["s1"]), craft_payload(["s1"])]
    gateway.repair_payloads = [craft_payload(["s1"])]

    row = asyncio.run(vcs.analyze_asset(session, asset))
    assert row.status == "error"
    assert row.craft == {}
    # 第 2 块失败即中止，第 3 块不切也不调模型
    assert len(cut_calls) == 2
    assert len(gateway.video_requests) == 2
    assert len(gateway.repair_requests) == 1
    assert not os.path.exists(cut_calls[0][1])
    assert not os.path.exists(cut_calls[1][1])


# ------------------------------------------------------------------ 错误语义


def test_analyze_asset_missing_or_deleted_asset_raises(session):
    with pytest.raises(ValueError):
        asyncio.run(vcs.analyze_asset(session, None))


def test_analyze_asset_no_video_file_saves_error(session, tmp_path, env):
    c, asset = _seed_asset(session, tmp_path, video_file="", make_file=False)
    row = asyncio.run(vcs.analyze_asset(session, asset))
    assert row.status == "error"
    assert "没有视频文件" in row.error
    assert row.source_hash == ""


def test_analyze_asset_missing_path_saves_error(session, tmp_path, monkeypatch, env):
    c, asset = _seed_asset(session, tmp_path)
    monkeypatch.setattr(vcs, "asset_video_path", lambda db, a: str(tmp_path / "missing.mp4"))
    row = asyncio.run(vcs.analyze_asset(session, asset))
    assert row.status == "error"
    assert "视频文件缺失" in row.error


def test_model_config_error_propagates(session, tmp_path, monkeypatch, env):
    c, asset = _seed_asset(session, tmp_path)
    monkeypatch.setattr(vcs, "asset_video_path", lambda db, a: str(tmp_path / "v.mp4"))
    _patch_measure(monkeypatch, _measurements())
    _patch_inline(monkeypatch)
    env.gateway.video_error = _config_error()
    with pytest.raises(ModelConfigError):
        asyncio.run(vcs.analyze_asset(session, asset))
    assert session.scalar(select(VideoCraftAnalysis)) is None


def test_retryable_model_call_error_propagates(session, tmp_path, monkeypatch, env):
    c, asset = _seed_asset(session, tmp_path)
    monkeypatch.setattr(vcs, "asset_video_path", lambda db, a: str(tmp_path / "v.mp4"))
    _patch_measure(monkeypatch, _measurements())
    _patch_inline(monkeypatch)
    env.gateway.video_error = _call_error("timeout")
    with pytest.raises(ModelCallError):
        asyncio.run(vcs.analyze_asset(session, asset))
    assert session.scalar(select(VideoCraftAnalysis)) is None


def test_non_retryable_model_call_error_saves_error_row(session, tmp_path, monkeypatch, env):
    c, asset = _seed_asset(session, tmp_path)
    monkeypatch.setattr(vcs, "asset_video_path", lambda db, a: str(tmp_path / "v.mp4"))
    _patch_measure(monkeypatch, _measurements())
    _patch_inline(monkeypatch)
    env.gateway.video_error = _call_error("bad_request", "模型不支持视频输入")
    row = asyncio.run(vcs.analyze_asset(session, asset))
    assert row.status == "error"
    assert "模型不支持视频输入" in row.error
    assert row.craft == {}

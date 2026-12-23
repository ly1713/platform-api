"""组合服务 understand_service：判类 → 选提示词 → vision → 写库（mock 判类/理解，不联网）。

覆盖：
- 正常链路：判类 commerce → 类型专属提示词 → 落 VideoUnderstanding + 回写 content/asset。
- force_category 跳过判类；classify 关闭跳过判类。
- 判类失败回退 other 且不阻断理解；未知类型归一 other。
- 提示词按类型区分（含类型 Focus 与类型专属维度）。
- 体积超限走压缩分支；视频缺失不硬拦。
"""

import asyncio
import os

import pytest

import app.services.understand_service as svc
from app.modules import video_signals


@pytest.fixture(autouse=True)
def _chdir_tmp(tmp_path, monkeypatch):
    """在 tmp_path 下提供显式默认存储根；生产代码禁止回退到 cwd。"""
    monkeypatch.chdir(tmp_path)
    import app.core.storage as storage_mod

    monkeypatch.setattr(storage_mod, "get_default_root", lambda _db: type("Root", (), {"path": str(tmp_path), "id": 1})())
    yield


def _seed(
    db,
    *,
    video_file: str = "",
    relative_path: str = "douyin/a/1",
    duration: int = 30,
    cover_url: str = "",
    transcript_text: str = "评论区扣1，下单送腰带",
    transcribe_status: str | None = None,
):
    from app.models import ContentItem, MediaAsset, SystemSetting, Transcript

    # 判类/理解链路需要 LLM 端点配置（DB 设置优先）；网络调用已被 mock，仅需非空。
    db.add(SystemSetting(key="llm_base_url", value="http://x/v1"))
    db.add(SystemSetting(key="llm_api_key", value="k"))
    c = ContentItem(
        account_id=1,
        platform="douyin",
        external_id="aw1",
        content_type="video",
        title="这条裙子我回购5次",
        author_name="小红",
        duration_sec=duration,
        cover_url=cover_url,
    )
    db.add(c)
    db.flush()
    a = MediaAsset(
        content_id=c.id,
        relative_path=relative_path,
        video_file=video_file,
        download_status="done",
        **({"transcribe_status": transcribe_status} if transcribe_status else {}),
    )
    db.add(a)
    db.flush()
    if transcript_text:
        db.add(Transcript(asset_id=a.id, full_text=transcript_text, language="zh", model="base"))
    db.commit()
    return c, a


def _fake_classify(result):
    async def fake(*a, **k):
        return result

    return fake


def _fake_understand(text):
    async def fake(*a, **k):
        return {"text": text, "usage": {"video_tokens": 10}, "model": "qwen3.8-flash", "provider": "qwen"}

    return fake


def test_run_understand_writes(monkeypatch, session):
    c, a = _seed(session)
    monkeypatch.setattr(
        svc,
        "classify",
        _fake_classify({"type": "commerce", "confidence": 0.9, "reason": "卖点+下单", "signals": ["链接"]}),
    )
    monkeypatch.setattr(
        svc.vision,
        "understand",
        _fake_understand('{"summary":"s","dimensions":{"product":"裙子"},"timeline":[{"t":1,"event":"展示"}]}'),
    )

    u = asyncio.run(svc.run_understand(session, a.id))

    assert u.category == "commerce"
    assert u.category_confidence == 0.9
    assert u.category_reason == "卖点+下单"
    assert u.summary == "s"
    assert u.dimensions == {"product": "裙子"}
    assert u.timeline == [{"t": 1, "event": "展示"}]
    assert u.prompt_version == "v2:commerce"
    assert u.status == "done"
    assert u.usage == {"video_tokens": 10}
    session.refresh(c)
    session.refresh(a)
    assert c.auto_category == "commerce"
    assert c.category_confidence == 0.9
    assert a.understand_status == "done"
    assert a.process_tier == "advanced"


def test_run_understand_passes_forensics_to_prompt_and_keeps_old_signals(monkeypatch, session):
    """P0：确定性镜头取证写进 signals["forensics"]，旧信号键保留，提示词附带取证段落。"""
    from app.modules import video_forensics

    c, a = _seed(session, duration=12)
    monkeypatch.setattr(svc, "classify", _fake_classify({"type": "commerce", "confidence": 0.9, "reason": "x", "signals": []}))
    captured: dict = {}

    async def fake_understand(_path, prompt, **_k):
        captured["prompt"] = prompt
        return {"text": '{"summary":"s","dimensions":{}}', "usage": {}, "model": "m", "provider": "qwen"}

    async def fake_signals(_path, duration=None):
        return video_signals.MediaSignals(duration=12.0, cut_times=[4.0], loud_peaks=[video_signals.TimeRange(3.0, 4.0, 0.5)])

    fake_forensics = {
        "version": video_forensics.FORENSICS_VERSION,
        "duration": 12.0,
        "video_context": {"transcoded": True, "platform": [], "fps": 30.0, "native30": None},
        "provenance": {"generator": [], "editor": [], "camera": [], "aigc_label": None, "encoder": "Lavf", "transcoded": True},
        "shots": [
            {"index": 1, "start": 0.0, "end": 4.0, "duration": 4.0, "transition_in": None,
             "base": {"label": "live_action", "label_zh": "实拍", "confidence": 0.8, "uncertain": None}},
            {"index": 2, "start": 4.0, "end": 12.0, "duration": 8.0, "transition_in": "cut",
             "base": {"label": "uncertain", "label_zh": "不确定", "confidence": 0.5, "uncertain": "证据接近"}},
        ],
        "rhythm": {"cut_count": 1, "avg_shot_s": 6.0, "cut_density": 0.083, "bpm": None, "cut_on_beat_ratio": None, "key": None, "reason": "无音轨"},
        "packaging": {"available": False, "reason": "尚未接入"},
        "audio": {"available": False, "has_voice": None, "has_bgm": None, "vocal_style": None, "reason": "未接入"},
        "errors": [],
    }

    async def fake_collect(_path, **kwargs):
        captured["forensics_kwargs"] = kwargs
        return fake_forensics

    monkeypatch.setattr(svc.vision, "understand", fake_understand)
    monkeypatch.setattr(video_signals, "collect_signals", fake_signals)
    monkeypatch.setattr(video_forensics, "collect_forensics", fake_collect)

    u = asyncio.run(svc.run_understand(session, a.id))

    assert "【系统镜头取证】" in captured["prompt"]
    # 制作方式初判准确率不达标（验收兜底）：只喂确定性测量，不把初判标签喂给模型
    assert "0.0-4.0s" in captured["prompt"] and "入镜转场" in captured["prompt"]
    assert "实拍" not in captured["prompt"]
    assert "制作方式分布" not in captured["prompt"]
    # 旧信号键保持兼容 + 新 forensics 子键
    assert u.signals["duration"] == 12.0
    assert u.signals["cut_times"] == [4.0]
    assert u.signals["forensics"]["version"] == video_forensics.FORENSICS_VERSION
    assert len(u.signals["forensics"]["shots"]) == 2
    # 取证复用了信号的切点（12s 片 4s 处切一刀 → 2 个镜头）
    passed_shots = captured["forensics_kwargs"]["shots"]
    assert [(s["start"], s["end"]) for s in passed_shots] == [(0.0, 4.0), (4.0, 12.0)]


def test_run_understand_forensics_failure_does_not_block(monkeypatch, session):
    """取证失败只记日志：理解照常完成，signals 里没有 forensics 键。"""
    from app.modules import video_forensics

    c, a = _seed(session)
    monkeypatch.setattr(svc, "classify", _fake_classify({"type": "commerce", "confidence": 0.9, "reason": "x", "signals": []}))
    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))

    async def boom(*_a, **_k):
        raise RuntimeError("取证炸了")

    monkeypatch.setattr(video_forensics, "collect_forensics", boom)

    u = asyncio.run(svc.run_understand(session, a.id))
    assert u.status == "done"
    assert u.summary == "s"
    assert not (u.signals or {}).get("forensics")


def test_run_understand_force_category_skips_classify(monkeypatch, session):
    c, a = _seed(session)
    called = {"classify": False}

    async def fake_classify(*a, **k):
        called["classify"] = True
        return {"type": "commerce", "confidence": 0.9, "reason": "x", "signals": []}

    monkeypatch.setattr(svc, "classify", fake_classify)
    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))

    u = asyncio.run(svc.run_understand(session, a.id, force_category="drama"))

    assert called["classify"] is False
    assert u.category == "drama"
    assert u.prompt_version == "v2:drama"


def test_run_understand_classify_failure_falls_back_to_other(monkeypatch, session):
    c, a = _seed(session)

    async def boom(*a, **k):
        raise RuntimeError("网络炸了")

    monkeypatch.setattr(svc, "classify", boom)
    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))

    u = asyncio.run(svc.run_understand(session, a.id))

    assert u.category == "other"
    assert u.category_confidence == 0.0
    assert "网络炸了" in u.category_reason
    assert u.status == "done"


def test_run_understand_does_not_swallow_unusable_classify_model_config_error(monkeypatch, session):
    """封面判类**已分配但不可用**时必须显式失败，不能降级成绿色 other。"""
    from app.services.model_access_service import ModelConfigError

    _c, a = _seed(session)

    async def missing(*a, **k):
        raise ModelConfigError(
            "封面判类没有可用模型",
            attempt_group_id="mg_test",
            primary_model_id=None,
            primary_model_key="",
            fallback_model_id=None,
            fallback_model_key="",
            primary_error_class="not_configured",
            primary_error_message="该工作尚未配置模型",
            fallback_error_class="",
            fallback_error_message="",
        )

    # 模拟「槽位配了模型但运行期不可用」：此时不能当作未配置静默降级。
    monkeypatch.setattr(
        "app.services.model_access_service.assignment_configured",
        lambda db, slot: True,
    )
    monkeypatch.setattr(
        "app.services.model_access_service.is_left_empty",
        lambda db, slot: False,
    )
    monkeypatch.setattr(svc, "classify", missing)
    try:
        asyncio.run(svc.run_understand(session, a.id))
    except ModelConfigError as exc:
        assert "没有可用模型" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("已分配但不可用的判类模型必须显式失败")


def test_run_understand_unconfigured_classify_degrades_to_other(monkeypatch, session):
    """判类是可选槽位：从未配置时退回通用模板，理解本身照常完成。"""
    _c, a = _seed(session)

    async def missing(*a, **k):
        from app.services.model_access_service import ModelConfigError

        raise ModelConfigError(
            "封面判类没有可用模型",
            attempt_group_id="mg_test",
            primary_model_id=None,
            primary_model_key="",
            fallback_model_id=None,
            fallback_model_key="",
            primary_error_class="not_configured",
            primary_error_message="该工作尚未配置模型",
            fallback_error_class="",
            fallback_error_message="",
        )

    monkeypatch.setattr(svc, "classify", missing)
    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))

    u = asyncio.run(svc.run_understand(session, a.id))

    assert u.category == "other"
    assert "未配置" in u.category_reason
    assert u.status == "done"


def test_run_understand_no_speech_empty_transcript_still_understands_video(monkeypatch, session):
    """无人声视频没有转录是内容事实：理解仍以画面/声音信号完成，且提示词明确说明。"""
    from app.core.evidence_class import NO_TRANSCRIPT_GUIDANCE

    _c, a = _seed(session, transcript_text="", transcribe_status="no_speech")
    captured: dict[str, str] = {}

    async def fake_understand(path, prompt, **kwargs):
        captured["prompt"] = prompt
        return {
            "text": '{"summary":"无台词但画面完整","dimensions":{"product":"裙子"},"timeline":[]}',
            "usage": {"video_tokens": 12},
            "model": "qwen3.8-flash",
            "provider": "qwen",
        }

    monkeypatch.setattr(
        svc,
        "classify",
        _fake_classify({"type": "commerce", "confidence": 0.9, "reason": "卖点", "signals": []}),
    )
    monkeypatch.setattr(svc.vision, "understand", fake_understand)

    u = asyncio.run(svc.run_understand(session, a.id))

    assert u.status == "done"
    assert u.summary == "无台词但画面完整"
    assert "无转录说明" in captured["prompt"]
    assert NO_TRANSCRIPT_GUIDANCE in captured["prompt"]


def test_run_understand_refuses_when_transcription_not_finished(monkeypatch, session):
    """转录尚未完成且无文本时仍必须报前置错误，不能当成「无人声」放行。"""
    from app.services.understand_service import UnderstandInputError

    _c, a = _seed(session, transcript_text="", transcribe_status="pending")
    monkeypatch.setattr(svc, "classify", _fake_classify({"type": "other"}))
    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))

    with pytest.raises(UnderstandInputError, match="前置未完成"):
        asyncio.run(svc.run_understand(session, a.id))


def test_run_understand_classify_disabled(monkeypatch, session):
    from app.models import SystemSetting

    c, a = _seed(session)
    session.add(SystemSetting(key="process_classify_enabled", value="0"))
    session.commit()
    called = {"classify": False}

    async def fake_classify(*a, **k):
        called["classify"] = True
        return {"type": "commerce", "confidence": 0.9, "reason": "x", "signals": []}

    monkeypatch.setattr(svc, "classify", fake_classify)
    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))

    u = asyncio.run(svc.run_understand(session, a.id))

    assert called["classify"] is False
    assert u.category == "other"


def test_run_understand_unknown_category_normalized_to_other(monkeypatch, session):
    c, a = _seed(session)
    monkeypatch.setattr(
        svc,
        "classify",
        _fake_classify({"type": "totally_new", "confidence": 0.5, "reason": "x", "signals": []}),
    )
    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))

    u = asyncio.run(svc.run_understand(session, a.id))
    assert u.category == "other"


def test_build_prompt_is_type_aware(session):
    from app.core.process_settings import get_common_dimensions, get_taxonomy, get_type_prompts

    tax = get_taxonomy(session)
    prompts = get_type_prompts(session)
    dims = get_common_dimensions(session) + prompts["commerce"]["dimensions"]
    prompt = svc.build_prompt("commerce", tax["commerce"], prompts["commerce"]["focus"], dims, "转录文本")

    assert "带货" in prompt
    assert prompts["commerce"]["focus"] in prompt
    assert "product" in prompt and "商品与卖点" in prompt
    assert "null" in prompt
    dims_k = get_common_dimensions(session) + prompts["knowledge"]["dimensions"]
    prompt_k = svc.build_prompt("knowledge", tax["knowledge"], prompts["knowledge"]["focus"], dims_k, "")
    assert "product" not in prompt_k


def test_run_understand_oversize_video_triggers_compress(monkeypatch, session, tmp_path):
    """体积超限走压缩分支：只验证压缩钩子被调用（不真压/不真调模型）。"""
    from app.models import SystemSetting

    session.add(SystemSetting(key="process_video_max_mb", value="0.0001"))
    session.commit()
    c, a = _seed(session, video_file="v.mp4", relative_path="")
    target = svc._asset_video_path(session, a)
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(target, "wb") as fh:
        fh.write(b"\x00" * 4096)

    seen = {}

    async def fake_compress(video_path, max_mb, work_dir):
        seen["called"] = True
        return video_path, {"compressed": False}

    monkeypatch.setattr(svc, "_ensure_inline", fake_compress)
    monkeypatch.setattr(svc, "classify", _fake_classify({"type": "commerce", "confidence": 0.9, "reason": "x", "signals": []}))
    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))

    asyncio.run(svc.run_understand(session, a.id))
    assert seen.get("called") is True


def test_run_understand_missing_video_does_not_hard_fail(monkeypatch, session):
    """视频缺失时不硬拦：真实运行时由 vision.understand 抛 FileNotFoundError。"""
    c, a = _seed(session, video_file="gone.mp4", relative_path="douyin/none")
    monkeypatch.setattr(svc, "classify", _fake_classify({"type": "commerce", "confidence": 0.9, "reason": "x", "signals": []}))
    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))

    u = asyncio.run(svc.run_understand(session, a.id))
    assert u.status == "done"


# --------------------------------------------------------------------------- 修复回归（Task 7 review）


class _FakeResp:
    def __init__(self, content: bytes, content_type: str = "image/jpeg"):
        self.content = content
        self.headers = {"content-type": content_type}

    def raise_for_status(self):
        return None


class _FakeClient:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url):
        return self._resp


def _patch_http(monkeypatch, resp):
    monkeypatch.setattr(svc.httpx, "AsyncClient", lambda *a, **k: _FakeClient(resp))


def patch_image_fetch(monkeypatch, content=b"", content_type="image/jpeg", *, error=None):
    """Patch the shared egress boundary, not an arbitrary inner HTTPS client."""
    from app.core import egress

    async def fake_fetch(url, *, purpose, platform, timeout, max_bytes):
        if error is not None:
            raise error()
        return egress.ImageResponse(url, 200, content_type, content)

    monkeypatch.setattr(egress, "fetch_image", fake_fetch)


def test_ensure_cover_downloads_and_writes(monkeypatch, session, tmp_path):
    """Important#1：封面真正落盘——_ensure_cover 下载后返回本地路径。"""
    c, a = _seed(session, cover_url="http://img.test/c.png")
    patch_image_fetch(monkeypatch, b"\x89PNG-fake", "image/png")

    work = str(tmp_path / "_cover")
    path = asyncio.run(svc._ensure_cover(c, work, 5))

    assert path is not None and path.endswith(".png")
    assert os.path.exists(path)
    with open(path, "rb") as fh:
        assert fh.read() == b"\x89PNG-fake"


def test_ensure_cover_no_url_returns_none(session, tmp_path):
    c, a = _seed(session, cover_url="")
    assert asyncio.run(svc._ensure_cover(c, str(tmp_path), 5)) is None


def test_ensure_cover_download_failure_falls_back(monkeypatch, session, tmp_path):
    """封面下载失败 → None（回退纯文本），不抛。"""
    c, a = _seed(session, cover_url="http://img.test/x.jpg")

    async def boom(*_a, **_k):
        raise OSError("网络炸了")

    patch_image_fetch(monkeypatch, error=boom)
    assert asyncio.run(svc._ensure_cover(c, str(tmp_path), 5)) is None


def test_ensure_cover_oversize_returns_none(monkeypatch, session, tmp_path):
    c, a = _seed(session, cover_url="http://img.test/big.jpg")
    patch_image_fetch(monkeypatch, b"x" * 4096, "image/jpeg")
    assert asyncio.run(svc._ensure_cover(c, str(tmp_path), 0.0001)) is None


def test_run_understand_use_cover_passes_downloaded_path(monkeypatch, session, tmp_path):
    """Important#1 端到端：use_cover=True 时 classify 收到真实封面路径（不再恒为 None）。"""
    c, a = _seed(session, cover_url="http://img.test/c.jpg")
    patch_image_fetch(monkeypatch, b"cover-bytes", "image/jpeg")

    seen = {}

    async def fake_classify(*args, **kwargs):
        seen["cover_path"] = kwargs.get("cover_path")
        seen["use_cover"] = kwargs.get("use_cover")
        return {"type": "commerce", "confidence": 0.9, "reason": "x", "signals": []}

    monkeypatch.setattr(svc, "classify", fake_classify)
    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))

    asyncio.run(svc.run_understand(session, a.id, use_cover=True))
    assert seen["use_cover"] is True
    assert seen["cover_path"] and seen["cover_path"].endswith(".jpg")


def test_run_understand_use_cover_off_passes_none(monkeypatch, session):
    c, a = _seed(session, cover_url="http://img.test/c.jpg")
    seen = {}

    async def fake_classify(*args, **kwargs):
        seen["cover_path"] = kwargs.get("cover_path")
        return {"type": "commerce", "confidence": 0.9, "reason": "x", "signals": []}

    monkeypatch.setattr(svc, "classify", fake_classify)
    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))

    asyncio.run(svc.run_understand(session, a.id, use_cover=False))
    assert seen["cover_path"] is None


def test_run_understand_marks_low_confidence(monkeypatch, session):
    """Minor#3（设计 §4）：置信度 < 阈值 → low_confidence=True。"""
    c, a = _seed(session)
    monkeypatch.setattr(
        svc, "classify", _fake_classify({"type": "commerce", "confidence": 0.5, "reason": "x", "signals": []})
    )
    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))

    u = asyncio.run(svc.run_understand(session, a.id))
    assert u.category_confidence == 0.5
    assert u.low_confidence is True


def test_run_understand_high_confidence_not_flagged(monkeypatch, session):
    c, a = _seed(session)
    monkeypatch.setattr(
        svc, "classify", _fake_classify({"type": "commerce", "confidence": 0.9, "reason": "x", "signals": []})
    )
    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))

    u = asyncio.run(svc.run_understand(session, a.id))
    assert u.low_confidence is False


def test_run_understand_force_category_not_low_confidence(monkeypatch, session):
    c, a = _seed(session)
    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))
    u = asyncio.run(svc.run_understand(session, a.id, force_category="drama"))
    assert u.low_confidence is False


def test_run_understand_missing_content_raises_input_error(monkeypatch, session):
    """Minor#4：孤儿资产显式报错（UnderstandInputError），不靠兜底 catch 变 other。"""
    from app.models import MediaAsset, SystemSetting

    session.add(SystemSetting(key="llm_base_url", value="http://x/v1"))
    session.add(MediaAsset(content_id=999999, relative_path="douyin/orphan", video_file=""))
    session.commit()
    a = session.query(MediaAsset).filter_by(relative_path="douyin/orphan").one()

    monkeypatch.setattr(svc.vision, "understand", _fake_understand('{"summary":"s","dimensions":{}}'))

    with pytest.raises(svc.UnderstandInputError):
        asyncio.run(svc.run_understand(session, a.id))
    session.refresh(a)
    assert a.understand_status == "error"


def _fake_ffmpeg(monkeypatch, svc, sizes, duration=30.0):
    """替身 ffmpeg：按调用序号产出指定体积的"压缩结果"。"""
    from app.core.proc import ToolResult

    calls = []

    async def fake_run_tool(args, **kwargs):
        calls.append(list(args))
        size = sizes[min(len(calls) - 1, len(sizes) - 1)]
        with open(args[-1], "wb") as fh:
            fh.write(b"\x00" * size)
        return ToolResult(returncode=0)

    async def fake_duration(_p):
        return duration

    async def fake_bitrate(_p):
        return 0

    monkeypatch.setattr(svc, "_ffprobe_duration", fake_duration)
    monkeypatch.setattr(svc, "_video_bitrate_kbps", fake_bitrate)
    monkeypatch.setattr(svc.proc, "run_tool", fake_run_tool)
    return calls


# 0.5MB 上限 + 30s 时长 → 约 126 kbps 总码率，高于 80kbps 的画质下限，
# 能正常走「反算码率」分支（而不是被下限保护直接放弃）。
_LIMIT_MB = 0.5
_OVER = 600_000  # > 0.5MB


def test_ensure_inline_second_pass_when_still_oversize(monkeypatch, session, tmp_path):
    """压一次仍超限 → 再降一档分辨率（三档），产出 <= 上限。"""
    src = tmp_path / "src.mp4"
    src.write_bytes(b"\x00" * _OVER)
    calls = _fake_ffmpeg(monkeypatch, svc, [_OVER, 10])

    out, info = asyncio.run(svc._ensure_inline(str(src), _LIMIT_MB, str(tmp_path / "_inline")))

    assert len(calls) == 2
    assert os.path.getsize(out) <= _LIMIT_MB * svc._MB
    assert info["compressed"] is True
    assert info["scale"] == 540  # 第二档短边


def test_ensure_inline_targets_bitrate_by_duration(monkeypatch, session, tmp_path):
    """体积上限 + 时长 → 反算码率。

    固定 CRF 是恒定质量，画面复杂时码率反而升高，18 分钟长视频永远压不进
    15MB（CFG-28）。命中体积目标只能靠反算 `-b:v`。
    """
    src = tmp_path / "src.mp4"
    src.write_bytes(b"\x00" * _OVER)
    calls = _fake_ffmpeg(monkeypatch, svc, [10], duration=30.0)

    asyncio.run(svc._ensure_inline(str(src), _LIMIT_MB, str(tmp_path / "_inline")))

    args = calls[0]
    total_kbps = int(_LIMIT_MB * svc._MB * 0.9 * 8 / 30.0 / 1000)
    audio_kbps = max(24, min(96, int(total_kbps * 0.25)))
    video_kbps = max(48, total_kbps - audio_kbps)
    assert args[args.index("-b:v") + 1] == f"{video_kbps}k"
    assert args[args.index("-b:a") + 1] == f"{audio_kbps}k"
    # 不再使用纯 CRF：CRF 无法钉住体积。
    assert "-crf" not in args


def test_ensure_inline_raises_video_too_large_when_floor_unreachable(monkeypatch, session, tmp_path):
    """三档都压不下 → VideoTooLarge（不可重试），而不是让 vision 抛裸 ValueError。"""
    src = tmp_path / "src.mp4"
    src.write_bytes(b"\x00" * _OVER)
    calls = _fake_ffmpeg(monkeypatch, svc, [_OVER])

    with pytest.raises(svc.VideoTooLarge) as err:
        asyncio.run(svc._ensure_inline(str(src), _LIMIT_MB, str(tmp_path / "_inline")))
    assert len(calls) == 3  # 720 / 540 / 480 都试过才放弃
    assert "分块" in str(err.value)


def test_ensure_inline_no_compression_under_limit(monkeypatch, session, tmp_path):
    """未超限时原样返回，不跑 ffmpeg。"""
    src = tmp_path / "src.mp4"
    src.write_bytes(b"\x00" * 1000)
    calls = _fake_ffmpeg(monkeypatch, svc, [10])

    out, info = asyncio.run(svc._ensure_inline(str(src), 15, str(tmp_path / "_inline")))
    assert out == str(src)
    assert info == {"compressed": False}
    assert calls == []


def test_ensure_inline_scales_by_short_side_for_portrait():
    """竖屏必须按短边缩放：只限高度会把 1080x1920 压成 406x720，画面文字全糊。

    实测同一段竖屏口播：按高度压到 720 模型只能读回 72% 的文字，
    按短边压到 720 能读回 100%，体积只差一倍。
    """
    portrait = svc._short_side_filter(720)
    landscape = svc._short_side_filter(720)
    # 同一套滤镜，靠 if(gte(iw,ih)) 在 ffmpeg 里按方向分流：
    # 横屏限高、竖屏限宽，短边都不超过 720。
    assert "gte(iw,ih)" in portrait
    assert "min(720,iw)" in portrait and "min(720,ih)" in portrait
    assert portrait == landscape


def test_ensure_inline_reports_compression_to_prompt(monkeypatch, session):
    """压缩信息必须进入理解提示词：模型不会自己知道小字已糊。"""
    prompt = svc.build_prompt(
        "other", "其他", "通用关注点", [], "转录内容",
        compression={"compressed": True, "scale": 480, "kbps": 210, "audio_kbps": 48},
    )
    assert "短边 480" in prompt
    assert "210 kbps" in prompt
    assert "画质限制" in prompt


def test_build_prompt_has_no_quality_note_when_not_compressed():
    prompt = svc.build_prompt("other", "其他", "关注点", [], "转录", compression=None)
    assert "画质说明" not in prompt

"""能力探测：文本 JSON、图片真看、视频真看、ffmpeg 跳过与手工覆盖。"""

import asyncio
import json

import pytest

from app.models import AiModel, AiProvider
from app.services import model_probe


def _seed(session):
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://api.example.com/v1",
        api_key_encrypted="x", config_revision=1,
    )
    session.add(provider)
    session.flush()
    model = AiModel(provider_id=provider.id, model_key="m", display_name="m", capabilities={})
    session.add(model)
    session.commit()
    return provider, model


def test_probe_text_image_video_success(monkeypatch, session, tmp_path):
    provider, model = _seed(session)
    monkeypatch.setattr(model_probe, "_decrypt_key", lambda _p: "k")
    monkeypatch.setattr(model_probe, "_red_image", lambda _color=None: b"PNG")
    monkeypatch.setattr(model_probe, "_choose_probe_color", lambda: "red")
    async def fake_sequence(*_a, **_k):
        return b"MP4"

    monkeypatch.setattr(model_probe, "_sequence_video", fake_sequence)
    monkeypatch.setattr(model_probe, "_probe_token", lambda: "KMX7")
    # 视频探测以 shutil.which("ffmpeg") 为门：无 ffmpeg 的机器上会走"跳过"分支而非探测。
    # 这里断言的是"探测成功"路径，故强制 ffmpeg 可用，避免依赖 CI 是否装了 ffmpeg。
    monkeypatch.setattr(model_probe.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    async def fake_chat(*args, **kwargs):
        body = kwargs["request"]
        text = json.dumps(body, ensure_ascii=False)
        if "color" in text.lower():
            return {"text": '{"has_image": true, "color": "red"}', "usage": {}, "model": "m"}
        return {"text": '{"ok": true, "echo": "workbench"}', "usage": {}, "model": "m"}

    monkeypatch.setattr(model_probe, "_chat", fake_chat)

    async def fake_video_chat(*args, **kwargs):
        return {
            "text": '{"colors": ["red", "blue", "green"], "text": "KMX7"}',
            "usage": {},
            "model": "m",
        }

    monkeypatch.setattr(model_probe, "_video_chat", fake_video_chat)
    out = asyncio.run(model_probe.probe_model(session, model.id))
    caps = out.capabilities
    assert caps["text"]["value"] is True
    assert caps["json"]["value"] is True
    assert caps["image"]["value"] is True
    assert caps["video"]["value"] is True
    assert caps["video"]["sequence_ok"] is True
    assert caps["video"]["text_ok"] is True
    assert out.probe_status == "passed"


def test_probe_video_falls_back_to_video_url_transport(monkeypatch, session):
    """image_url 承载 mp4 被网关 400 时，自动改试 video_url 形态并记下赢家。"""
    _provider, model = _seed(session)
    monkeypatch.setattr(model_probe, "_decrypt_key", lambda _p: "k")

    async def fake_sequence(*_a, **_k):
        return b"MP4"

    monkeypatch.setattr(model_probe, "_sequence_video", fake_sequence)
    monkeypatch.setattr(model_probe, "_probe_token", lambda: "KMX7")
    monkeypatch.setattr(model_probe.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    async def fake_chat(*args, **kwargs):
        return {"text": '{"ok": true, "echo": "workbench"}', "usage": {}, "model": "m"}

    monkeypatch.setattr(model_probe, "_chat", fake_chat)
    calls: list[str] = []

    async def fake_video_chat(*args, **kwargs):
        calls.append(kwargs["transport"])
        if kwargs["transport"] == "openai_video_url":
            raise RuntimeError(
                "上游 HTTP 400：[400] 图片无法读取或格式不符合要求，请检查图片地址、访问权限和文件格式。"
            )
        return {
            "text": '{"colors": ["red", "blue", "green"], "text": "KMX7"}',
            "usage": {},
            "model": "m",
        }

    monkeypatch.setattr(model_probe, "_video_chat", fake_video_chat)
    out = asyncio.run(
        model_probe.probe_model(session, model.id, text=False, image=False, video=True)
    )
    assert calls == ["openai_video_url", "openai_video_type"]
    video = out.capabilities["video"]
    assert video["value"] is True
    assert video["transport"] == "openai_video_type"
    assert video["auth_style"] == "bearer"
    assert video["sequence_ok"] is True
    assert video["text_ok"] is True
    assert [a["transport"] for a in video["attempts"]] == [
        "openai_video_url",
        "openai_video_type",
    ]
    assert [a["ok"] for a in video["attempts"]] == [False, True]


def test_probe_video_requires_temporal_order(monkeypatch, session):
    """只报对颜色、顺序错 → 不算读到了视频（防止只读首帧蒙过）。"""
    _provider, model = _seed(session)
    monkeypatch.setattr(model_probe, "_decrypt_key", lambda _p: "k")
    async def fake_sequence(*_a, **_k):
        return b"MP4"

    monkeypatch.setattr(model_probe, "_sequence_video", fake_sequence)
    monkeypatch.setattr(model_probe, "_probe_token", lambda: "KMX7")
    monkeypatch.setattr(model_probe.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    async def fake_chat(*args, **kwargs):
        return {"text": '{"ok": true, "echo": "workbench"}', "usage": {}, "model": "m"}

    async def fake_video_chat(*args, **kwargs):
        return {
            "text": '{"colors": ["red", "red", "red"], "text": "KMX7"}',
            "usage": {},
            "model": "m",
        }

    monkeypatch.setattr(model_probe, "_chat", fake_chat)
    monkeypatch.setattr(model_probe, "_video_chat", fake_video_chat)
    out = asyncio.run(
        model_probe.probe_model(session, model.id, text=False, image=False, video=True)
    )
    assert out.capabilities["video"]["value"] is False
    assert out.capabilities["video"]["sequence_ok"] is False
    assert "顺序" in out.capabilities["video"]["detail"]


def test_probe_video_requires_on_screen_text(monkeypatch, session):
    """顺序对、但读不到画面文字 → 判不通过（防「只转述字幕/低清抽帧」）。"""
    _provider, model = _seed(session)
    monkeypatch.setattr(model_probe, "_decrypt_key", lambda _p: "k")
    async def fake_sequence(*_a, **_k):
        return b"MP4"

    monkeypatch.setattr(model_probe, "_sequence_video", fake_sequence)
    monkeypatch.setattr(model_probe, "_probe_token", lambda: "KMX7")
    monkeypatch.setattr(model_probe.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    async def fake_chat(*args, **kwargs):
        return {"text": '{"ok": true, "echo": "workbench"}', "usage": {}, "model": "m"}

    async def fake_video_chat(*args, **kwargs):
        return {
            "text": '{"colors": ["red", "blue", "green"], "text": "看不清"}',
            "usage": {},
            "model": "m",
        }

    monkeypatch.setattr(model_probe, "_chat", fake_chat)
    monkeypatch.setattr(model_probe, "_video_chat", fake_video_chat)
    out = asyncio.run(
        model_probe.probe_model(session, model.id, text=False, image=False, video=True)
    )
    assert out.capabilities["video"]["value"] is False
    assert out.capabilities["video"]["sequence_ok"] is True
    assert out.capabilities["video"]["text_ok"] is False


@pytest.mark.parametrize("answer", ["红色", "红", "RED", "red"])
def test_probe_image_accepts_chinese_color_answers(monkeypatch, session, answer):
    provider, model = _seed(session)
    monkeypatch.setattr(model_probe, "_decrypt_key", lambda _p: "k")
    monkeypatch.setattr(model_probe, "_red_image", lambda _color=None: b"PNG")
    monkeypatch.setattr(model_probe, "_choose_probe_color", lambda: "red")

    async def fake_chat(*args, **kwargs):
        return {"text": json.dumps({"has_image": True, "color": answer}, ensure_ascii=False), "usage": {}, "model": "m"}

    monkeypatch.setattr(model_probe, "_chat", fake_chat)
    out = asyncio.run(model_probe.probe_model(session, model.id, text=False, image=True, video=False))
    assert out.capabilities["image"]["value"] is True


def test_probe_video_skipped_without_ffmpeg(monkeypatch, session):
    _provider, model = _seed(session)
    monkeypatch.setattr(model_probe, "_decrypt_key", lambda _p: "k")
    monkeypatch.setattr(model_probe.shutil, "which", lambda _name: None)

    async def fake_chat(*args, **kwargs):
        return {"text": '{"ok": true, "echo": "workbench"}', "usage": {}, "model": "m"}

    monkeypatch.setattr(model_probe, "_chat", fake_chat)
    out = asyncio.run(model_probe.probe_model(session, model.id, image=False, video=True))
    assert out.capabilities["video"]["value"] is False
    assert "ffmpeg" in out.capabilities["video"]["detail"]
    assert out.probe_status in ("partial", "failed")


def test_probe_without_key_marks_failed_not_testing(monkeypatch, session):
    _provider, model = _seed(session)
    model.probe_status = "testing"
    session.commit()
    monkeypatch.setattr(model_probe, "_decrypt_key", lambda _p: "")

    with pytest.raises(ValueError, match="访问密钥"):
        asyncio.run(model_probe.probe_model(session, model.id))

    session.refresh(model)
    assert model.probe_status == "failed"
    assert "访问密钥" in model.probe_error


def test_failed_probe_keeps_legacy_pending_validation(monkeypatch, session):
    from app.models import ModelAssignment

    _provider, model = _seed(session)
    session.add(ModelAssignment(work_type="text_analysis", primary_model_id=model.id, legacy_pending_validation=True))
    session.commit()
    monkeypatch.setattr(model_probe, "_decrypt_key", lambda _p: "k")
    monkeypatch.setattr(model_probe.shutil, "which", lambda _name: None)

    async def fail(*args, **kwargs):
        raise RuntimeError("upstream down")

    monkeypatch.setattr(model_probe, "_probe_json_mode_with", fail)
    asyncio.run(model_probe.probe_model(session, model.id, image=False, video=False))
    session.expire_all()
    assignment = session.query(ModelAssignment).one()
    assert assignment.legacy_pending_validation is True


def test_manual_video_capability(session):
    _provider, model = _seed(session)
    asyncio.run(
        model_probe.set_manual_video_capability(
            session, model.id, value=True, transport="openai_video_url", reason="自有网关实测"
        )
    )
    session.refresh(model)
    video = model.capabilities["video"]
    assert video["value"] is True
    assert video["source"] == "manual_override"
    assert video["transport"] == "openai_video_url"
    assert video["auth_style"] == "bearer"
    assert video["reason"] == "自有网关实测"


def _seed_model(session, *, provider_protocol="openai", model_protocol=None, source="inherit"):
    provider = AiProvider(
        name="p", preset_key="custom", protocol=provider_protocol,
        base_url="https://api.example.com/v1", api_key_encrypted="x", config_revision=1,
    )
    session.add(provider)
    session.flush()
    model = AiModel(
        provider_id=provider.id, model_key="m", display_name="m", capabilities={},
        protocol=model_protocol, protocol_source=source,
    )
    session.add(model)
    session.commit()
    return provider, model


def test_resolve_protocol_override_and_inherit(session):
    from app.modules import model_protocols

    provider, model = _seed_model(session, provider_protocol="openai")
    # 未设置覆盖 -> 继承供应商
    assert model_protocols.resolve_protocol(model, provider) == "openai"
    model.protocol = "gemini"
    assert model_protocols.resolve_protocol(model, provider) == "gemini"


def test_probe_auto_detects_protocol_when_inherited_fails(monkeypatch, session):
    """供应商声明 openai，但模型只在 Gemini 原生下能用：探测应自动落到 gemini。"""
    provider, model = _seed_model(session, provider_protocol="openai")
    monkeypatch.setattr(model_probe, "_decrypt_key", lambda _p: "k")
    monkeypatch.setattr(model_probe.shutil, "which", lambda _name: None)  # 跳过视频

    tried: list[str] = []

    async def fake_probe_with(prov, mdl, key, prompt, timeout, *, protocol):
        tried.append(protocol)
        if protocol == "gemini":
            return {"ok": True, "echo": "workbench"}, "json_mode"
        raise RuntimeError("bad_request: 端点在 openai 下不可用")

    monkeypatch.setattr(model_probe, "_probe_json_mode_with", fake_probe_with)

    out = asyncio.run(model_probe.probe_model(session, model.id, image=False, video=False))
    assert out.protocol == "gemini"
    assert out.protocol_source == "auto"
    # 候选顺序：先试继承协议，再按固定顺序试其余协议（anthropic 在 gemini 之前）。
    assert tried == ["openai", "anthropic", "gemini"]
    assert out.capabilities["text"]["value"] is True
    assert out.capabilities["text"]["protocol"] == "gemini"


def test_probe_keeps_inherit_when_inherited_works(monkeypatch, session):
    """继承协议可用时不 pin：保持 inherit，跟随供应商后续变化。"""
    provider, model = _seed_model(session, provider_protocol="openai")
    monkeypatch.setattr(model_probe, "_decrypt_key", lambda _p: "k")
    monkeypatch.setattr(model_probe.shutil, "which", lambda _name: None)

    tried: list[str] = []

    async def fake_probe_with(prov, mdl, key, prompt, timeout, *, protocol):
        tried.append(protocol)
        return {"ok": True, "echo": "workbench"}, "json_mode"

    monkeypatch.setattr(model_probe, "_probe_json_mode_with", fake_probe_with)

    out = asyncio.run(model_probe.probe_model(session, model.id, image=False, video=False))
    assert out.protocol is None
    assert out.protocol_source == "inherit"
    assert tried == ["openai"]  # 第一个就成，不再试其他


def test_probe_manual_protocol_not_overridden(monkeypatch, session):
    """用户手动指定的协议不被自动探测覆盖，也不试其他协议。"""
    provider, model = _seed_model(
        session, provider_protocol="openai", model_protocol="gemini", source="manual"
    )
    monkeypatch.setattr(model_probe, "_decrypt_key", lambda _p: "k")
    monkeypatch.setattr(model_probe.shutil, "which", lambda _name: None)

    tried: list[str] = []

    async def fake_probe_with(prov, mdl, key, prompt, timeout, *, protocol):
        tried.append(protocol)
        return {"ok": True, "echo": "workbench"}, "json_mode"

    monkeypatch.setattr(model_probe, "_probe_json_mode_with", fake_probe_with)

    out = asyncio.run(model_probe.probe_model(session, model.id, image=False, video=False))
    assert out.protocol == "gemini"
    assert out.protocol_source == "manual"
    assert tried == ["gemini"]


def test_probe_falls_back_to_inherit_when_all_protocols_fail(monkeypatch, session):
    provider, model = _seed_model(session, provider_protocol="openai")
    monkeypatch.setattr(model_probe, "_decrypt_key", lambda _p: "k")
    monkeypatch.setattr(model_probe.shutil, "which", lambda _name: None)

    async def fake_probe_with(prov, mdl, key, prompt, timeout, *, protocol):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(model_probe, "_probe_json_mode_with", fake_probe_with)

    out = asyncio.run(model_probe.probe_model(session, model.id, image=False, video=False))
    assert out.protocol is None
    assert out.protocol_source == "inherit"
    assert out.capabilities["text"]["value"] is False


# ---------------------------------------------------------------- 本轮真实缺陷的回归
def test_failure_detail_never_survives_as_an_empty_string():
    """回归：超时异常 str() 是空串，过去 detail 会写成 ""，页面什么都不显示。

    实测 gemini-4-argon 的 image 记录 detail 就是 ""，根因是
    ``str(httpx.ReadTimeout("")) == ""``。
    """
    import httpx

    empty = httpx.ReadTimeout("")
    assert str(empty) == ""  # 前提：httpx 自己就是这么构造的
    detail = model_probe._failure_detail(empty, "sk-secret")
    assert detail.strip() != ""
    assert "超时" in detail

    # 网络类同理
    assert model_probe._failure_detail(httpx.ConnectError(""), "k").strip() != ""

    # 有消息的异常原样保留，不被改写
    assert model_probe._failure_detail(ValueError("具体原因"), "k") == "具体原因"


def test_failure_detail_redacts_the_api_key():
    detail = model_probe._failure_detail(RuntimeError("bad key sk-live-abcdef123456"), "sk-live-abcdef123456")
    assert "sk-live-abcdef123456" not in detail
    assert "REDACTED" in detail


def test_chat_probe_drops_temperature_for_models_that_reject_it(monkeypatch, session):
    """回归：探测不再对 claude-fable-5-2 这类模型强塞 temperature。

    模型侧回 400 ``does not support non-default temperature``；能力表标
    ``temperature=False``，探测必须据此剔除该参数，否则可用模型被判失败。
    """
    import asyncio

    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai",
        base_url="https://api.example.com/v1", api_key_encrypted="c",
    )
    session.add(provider)
    session.commit()

    captured: dict = {}

    def fake_chat_request(prov, model, request, *, api_key, protocol=None, supports_temperature=None):
        captured["body"] = dict(request)
        captured["supports_temperature"] = supports_temperature
        from app.modules.model_protocols import ProtocolRequest

        return ProtocolRequest("https://api.example.com/v1/chat/completions", {}, dict(request))

    async def fake_send(request, *, timeout):
        return {"choices": [{"message": {"content": '{"ok": true}'}}]}

    monkeypatch.setattr(model_probe.model_protocols, "chat_request", fake_chat_request)
    monkeypatch.setattr(model_probe.model_protocols, "send_request", fake_send)

    asyncio.run(
        model_probe._chat(
            provider,
            "claude-fable-5-2",
            request={"messages": [{"role": "user", "content": "hi"}], "temperature": 0},
            api_key="k",
            timeout=5,
        )
    )
    # 能力表说这个型号不吃自定义 temperature → 传下去的是 False，由构建器剔除
    assert captured["supports_temperature"] is False


def test_probe_applies_catalog_temperature_for_known_models():
    """同时确认能力表查询本身：已知型号有结论，未知型号返回 None（照原样发）。"""
    import asyncio

    assert asyncio.run(model_probe._temperature_supported("claude-fable-5-2")) is False
    assert asyncio.run(model_probe._temperature_supported("gpt-6-sol")) is True
    assert asyncio.run(model_probe._temperature_supported("never-heard-of-it-9")) is None

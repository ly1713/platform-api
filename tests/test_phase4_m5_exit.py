"""Phase 4 退出验收：模型运行时与外部契约（M5 其余）。

对应审查发现：MOD3/MOD4/MOD7/MOD8/MOD9/MOD10/MOD12/FE11。
每个用例钉住一条真实会出错的路径：temperature 被发给不支持的模型、manual_override
被连接改动打回 stale、坏 sections 导致导出 500、外部回传缺字段/伪造 0、prefilter
统计被 routed 覆盖、非标准上游响应抛裸异常、timeout 泄漏到上游、留空意图未被校验。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models import (
    AiModel,
    AiProvider,
    ContentItem,
    MediaAsset,
    ModelAssignment,
    PipelineRun,
    PipelineStep,
    UnderstandingClaim,
    VideoUnderstanding,
)
from app.services.model_access_service import ModelAccessService


def _service_engine():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return engine


def _provider(db, *, protocol: str, base_url: str = "https://api.example.com/v1"):
    from app.core.crypto import encrypt_credential

    provider = AiProvider(
        name=f"p-{protocol}",
        preset_key="custom",
        protocol=protocol,
        base_url=base_url,
        api_key_encrypted=encrypt_credential({"api_key": "sk-test"}),
        enabled=True,
        config_revision=1,
    )
    db.add(provider)
    db.flush()
    return provider


def _assign(db, work_type: str, model: AiModel) -> None:
    db.add(ModelAssignment(work_type=work_type, primary_model_id=model.id))
    db.commit()


# ---------------------------------------------------------------------------
# MOD3 / MOD12：temperature 能力 + 请求体白名单（claude / gemini 类模型）
# ---------------------------------------------------------------------------


def test_anthropic_claude_chat_request_body_snapshot_has_no_temperature_or_private_keys(
    monkeypatch,
):
    """claude 类模型（目录 temperature=false）的真实网关调用体：不带 temperature、
    不带 timeout / video_b64 等平台私有键。"""
    engine = _service_engine()
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = Session()
    provider = _provider(db, protocol="anthropic", base_url="https://api.anthropic.com/v1")
    # 目录里 claude-fable-5-2 标 temperature=False；模型行不放能力，走目录解析。
    model = AiModel(provider_id=provider.id, model_key="claude-fable-5-2", capabilities={})
    db.add(model)
    db.flush()
    _assign(db, "text_analysis", model)

    captured: dict = {}

    async def fake_send(request, *, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return {
            "model": "claude-fable-5-2",
            "content": [{"type": "text", "text": '{"ok": true}'}],
            "usage": {"input_tokens": 3, "output_tokens": 2},
        }

    monkeypatch.setattr(
        "app.services.model_access_service.model_protocols.send_request", fake_send
    )
    svc = ModelAccessService(attempt_session_factory=Session)
    result = asyncio.run(
        svc.call_with_fallback(
            db,
            work_type="text_analysis",
            operation="analyze",
            request={
                "messages": [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "hi"},
                ],
                "temperature": 0.2,
                "timeout": 33,
                "video_b64": "AAAA",
                "transport": "gemini_inline",
                "unknown_private_key": "leak",
            },
            parse_result=json.loads,
        )
    )
    assert result.data == {"ok": True}
    body = captured["request"].body
    assert body == {
        "model": "claude-fable-5-2",
        "max_tokens": 4096,
        "messages": [{"role": "user", "content": "hi"}],
        "system": "sys",
    }
    assert "temperature" not in body
    assert "timeout" not in body and "video_b64" not in body
    assert "transport" not in body and "unknown_private_key" not in body
    # timeout 只用于平台侧 HTTP 超时，仍要生效。
    assert captured["timeout"] == 33
    db.close()
    engine.dispose()


def test_gemini_video_request_body_snapshot_has_no_temperature(monkeypatch):
    """gemini 类模型（temperature=false）的视频请求体：generationConfig 不带 temperature。"""
    engine = _service_engine()
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = Session()
    provider = _provider(
        db, protocol="gemini", base_url="https://generativelanguage.googleapis.com"
    )
    model = AiModel(provider_id=provider.id, model_key="gemini-4-carbon", capabilities={})
    db.add(model)
    db.flush()
    _assign(db, "video_understanding", model)

    captured: dict = {}

    async def fake_send(request, *, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return {
            "candidates": [
                {"content": {"parts": [{"text": '{"ok": true}'}]}}
            ],
            "usageMetadata": {"totalTokenCount": 9},
        }

    monkeypatch.setattr(
        "app.services.model_access_service.model_protocols.send_request", fake_send
    )
    svc = ModelAccessService(attempt_session_factory=Session)
    result = asyncio.run(
        svc.call_with_fallback(
            db,
            work_type="video_understanding",
            operation="understand_video",
            request={
                "messages": [{"role": "user", "content": "描述这段视频"}],
                "video_b64": "AAAA",
                "mime": "video/mp4",
                "transport": "gemini_inline",
                "temperature": 0.2,
                "timeout": 300,
            },
            parse_result=json.loads,
            video_request=True,
        )
    )
    assert result.data == {"ok": True}
    body = captured["request"].body
    assert body == {
        "contents": [
            {
                "parts": [
                    {"text": "描述这段视频"},
                    {"inlineData": {"mimeType": "video/mp4", "data": "AAAA"}},
                ]
            }
        ],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    assert "temperature" not in body["generationConfig"]
    assert "timeout" not in body and "video_b64" not in body and "transport" not in body
    assert captured["timeout"] == 300
    db.close()
    engine.dispose()


def test_temperature_is_kept_for_models_that_support_it():
    """支持自定义 temperature 的模型仍收到显式温度（没有误伤正常行为）。"""
    from app.modules import model_protocols

    provider = SimpleNamespace(
        protocol="gemini", base_url="https://generativelanguage.googleapis.com"
    )
    req = model_protocols.chat_request(
        provider,
        "gemini-3.0",
        {"messages": [{"role": "user", "content": "hi"}], "temperature": 0.3},
        api_key="k",
        supports_temperature=True,
    )
    assert req.body["generationConfig"]["temperature"] == 0.3
    video = model_protocols.video_request(
        provider,
        "qwen3.8-flash",
        "AAAA",
        "p",
        transport="openai_video_url",
        api_key="k",
        temperature=0.2,
        supports_temperature=True,
    )
    assert video.body["temperature"] == 0.2


# ---------------------------------------------------------------------------
# MOD4：manual_override 只受协议变化影响，且协议变化不销毁原设置
# ---------------------------------------------------------------------------


def test_manual_override_survives_revision_and_probe_upgrade_but_stales_on_protocol_change():
    from app.services.model_access_service import capabilities_of

    engine = _service_engine()
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = Session()
    provider = _provider(db, protocol="openai")
    raw_caps = {
        "video": {
            "value": True,
            "source": "manual_override",
            "config_revision": 1,
            "protocol": "openai",
            "probe_version": "v-old",
            "detail": "用户手工确认",
        }
    }
    model = AiModel(provider_id=provider.id, model_key="manual", capabilities=dict(raw_caps))
    db.add(model)
    db.commit()

    assert capabilities_of(model, provider)["video"]["value"] is True

    # 连接配置变化（revision 2）+ 探针升级，都不该把手工覆盖打回 stale。
    provider.config_revision = 2
    db.commit()
    still = capabilities_of(model, provider)["video"]
    assert still["value"] is True and still["source"] == "manual_override"

    # 模型生效协议变化：本次按不可用返回 stale，但库里原设置保留。
    provider.protocol = "anthropic"
    db.commit()
    stale = capabilities_of(model, provider)["video"]
    assert stale["value"] is False
    assert stale["source"] == "stale"
    assert stale["protocol_changed"] is True
    assert "协议" in stale["detail"]
    db.refresh(model)
    assert model.capabilities["video"]["value"] is True
    assert model.capabilities["video"]["source"] == "manual_override"
    assert model.capabilities["video"]["protocol"] == "openai"
    db.close()
    engine.dispose()


# ---------------------------------------------------------------------------
# MOD10：非标准上游响应抛协议异常；探测 JSON 解析不裸崩
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "protocol,data",
    [
        ("openai", []),
        ("openai", {"choices": "not-a-list"}),
        ("openai", {"choices": []}),
        ("openai", {"choices": ["not-an-object"]}),
        ("openai", {"choices": [{"message": "not-an-object"}]}),
        ("openai", {"choices": [{"message": {"content": None}}]}),
        ("anthropic", {"content": "not-a-list"}),
        ("anthropic", {"content": [{"type": "text", "text": None}]}),
        ("gemini", {"candidates": "not-a-list"}),
        ("gemini", {"candidates": []}),
        ("gemini", {"candidates": [42]}),
        ("gemini", {"candidates": [{"content": {"parts": "not-a-list"}}]}),
        ("gemini", {"candidates": [{"content": {"parts": [{"text": None}]}}]}),
    ],
)
def test_malformed_upstream_response_raises_protocol_error(protocol, data):
    from app.modules import model_protocols

    with pytest.raises(model_protocols.ModelProtocolError) as err:
        model_protocols.parse_model_response(protocol, data)
    assert err.value.error_class in ("schema_mismatch", "empty_response")


def test_malformed_response_details_are_actionable():
    """空内容要区分成因，不要一律「响应为空」。"""
    from app.modules import model_protocols

    with pytest.raises(model_protocols.EmptyResponseError) as err:
        model_protocols.parse_model_response(
            "openai",
            {"choices": [{"message": {"content": None}, "finish_reason": "length"}]},
        )
    assert "length" in str(err.value) and "截断" in str(err.value)

    with pytest.raises(model_protocols.EmptyResponseError) as err:
        model_protocols.parse_model_response(
            "openai",
            {
                "choices": [
                    {
                        "message": {"content": None, "tool_calls": [{"id": "1"}]},
                        "finish_reason": "tool_calls",
                    }
                ]
            },
        )
    assert "工具" in str(err.value)


def test_probe_parse_json_text_rejects_non_object_with_protocol_error():
    from app.modules import model_protocols
    from app.services.model_probe import _parse_json_text

    assert _parse_json_text('{"ok": true}') == {"ok": True}
    for bad in ("not json at all", "[1, 2]", "42"):
        with pytest.raises(model_protocols.SchemaMismatchError):
            _parse_json_text(bad)


# ---------------------------------------------------------------------------
# MOD7：坏 sections 数据导出不 500，且保留原文
# ---------------------------------------------------------------------------


def _seed_bad_breakdown(session):
    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id="phase4-bad-1",
        content_type="video",
        title="坏数据素材",
        author_name="作者",
        author_id="bad-author",
        url="https://example.test/v",
    )
    session.add(content)
    session.flush()
    asset = MediaAsset(
        content_id=content.id,
        relative_path=f"douyin/{content.id}",
        video_file="v.mp4",
        download_status="done",
    )
    session.add(asset)
    session.flush()
    from app.models import ViralBreakdown

    session.add(
        ViralBreakdown(
            asset_id=asset.id,
            status="done",
            score=77,
            verdict="结论还在",
            sections={
                "hook": "钩子是一段字符串",
                "structure": "结构不是数组",
                "pacing": [1, 2, 3],
                "script": 42,
                "psych_triggers": {"trigger": "字典"},
                "cta": "直接是 CTA 文本",
                "blueprint": "单步复刻",
                "replication_tips": "注意节奏",
                "hook_matches": "不是数组",
            },
            comment_insights="评论洞察不是对象",
            data_context=123,
            usage="用量不是对象",
        )
    )
    session.commit()
    return asset.id


def test_bad_sections_breakdown_endpoint_and_export_do_not_500(client, session):
    asset_id = _seed_bad_breakdown(session)

    r = client.get(f"/api/assets/{asset_id}/breakdown")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sections"]["hook"] == {"raw": "钩子是一段字符串"}
    assert body["sections"]["structure"] == [{"raw": "结构不是数组"}]
    assert body["sections"]["pacing"] == {"raw": [1, 2, 3]}
    assert body["sections"]["script"] == {"raw": 42}
    assert body["sections"]["cta"] == {"raw": "直接是 CTA 文本"}
    assert body["sections"]["psych_triggers"] == [{"trigger": "字典"}]
    assert body["sections"]["hook_matches"] == []
    assert body["comment_insights"] == {}
    assert body["data_context"] == {}
    assert body["usage"] == {}

    r = client.post(
        "/api/assets/export", json={"asset_ids": [asset_id], "format": "breakdown"}
    )
    assert r.status_code == 200, r.text
    content = r.json()["content"]
    for raw in (
        "结论还在",
        "钩子是一段字符串",
        "结构不是数组",
        "直接是 CTA 文本",
        "单步复刻",
        "注意节奏",
    ):
        assert raw in content


def test_render_breakdown_handles_wrong_top_level_types():
    from app.services.breakdown_doc import render_breakdown_markdown

    md = render_breakdown_markdown(
        title="标题",
        breakdown={
            "verdict": "结论",
            "sections": "不是一个对象",
            "comment_insights": ["不是对象"],
            "data_context": ["不是对象"],
            "usage": 3,
        },
        metrics={"play": 10},
        comments=[{"nickname": "a", "like_count": 1, "content": "好"}],
    )
    assert "结论" in md
    assert "不是一个对象" in md
    assert "不是对象" in md
    assert "1,0" not in md  # 不因坏数据崩溃或伪造数字


def test_export_md_and_json_tolerate_non_list_tags(client, session):
    from app.models import AnalysisResult

    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id="phase4-tags-1",
        content_type="video",
        title="标签坏数据",
        author_name="作者",
        author_id="tag-author",
        url="https://example.test/v",
    )
    session.add(content)
    session.flush()
    asset = MediaAsset(
        content_id=content.id,
        relative_path=f"douyin/{content.id}",
        video_file="v.mp4",
        download_status="done",
    )
    session.add(asset)
    session.flush()
    session.add(AnalysisResult(asset_id=asset.id, summary="摘要", tags="单个标签"))
    session.commit()

    md = client.post("/api/assets/export", json={"asset_ids": [asset.id], "format": "md"})
    assert md.status_code == 200, md.text
    assert "单个标签" in md.json()["content"]

    js = client.post("/api/assets/export", json={"asset_ids": [asset.id], "format": "json"})
    assert js.status_code == 200, js.text
    assert js.json()[0]["tags"] == ["单个标签"]


# ---------------------------------------------------------------------------
# MOD8：外部理解回传补齐字段（缺置信度为 None，不伪造 0）
# ---------------------------------------------------------------------------


def _external_understanding_asset(session, *, auto_category: str = "knowledge"):
    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id=f"p4-und-{auto_category}-{datetime.utcnow().timestamp()}",
        content_type="video",
        title="外部理解素材",
        author_name="作者",
        author_id="und-author",
        auto_category=auto_category,
    )
    session.add(content)
    session.flush()
    asset = MediaAsset(
        content_id=content.id,
        relative_path=f"douyin/{content.id}",
        video_file="v.mp4",
        download_status="done",
    )
    session.add(asset)
    session.flush()
    run = PipelineRun(asset_id=asset.id, status="running")
    session.add(run)
    session.flush()
    session.add(PipelineStep(run_id=run.id, step="understand_video", status="external"))
    session.add(
        UnderstandingClaim(
            asset_id=asset.id,
            agent_name="ext-agent",
            lease_token="tok-p4",
            lease_until=datetime.utcnow() + timedelta(minutes=30),
            attempts=1,
        )
    )
    session.commit()
    return asset, content


def test_external_understanding_report_fills_all_fields(session):
    from app.core.evidence_class import evidence_class_of
    from app.core.understand_contract import UNDERSTAND_CONTRACT_VERSION
    from app.services.understanding_claim import report_understanding

    asset, _content = _external_understanding_asset(session, auto_category="knowledge")
    row = report_understanding(
        session,
        asset.id,
        "tok-p4",
        {
            "summary": "外部看完了",
            "dimensions": {"画面": "特写"},
            "timeline": [{"t": 1.0, "event": "开场"}],
            "notes": "额外字段",
        },
        agent_name="ext-agent",
        reported_category="commerce",
        confidence=0.2,
        usage={"total_tokens": 321},
        model="ext-model-v1",
    )
    assert row.category == "commerce"
    assert row.evidence_class == evidence_class_of("commerce")
    assert row.understanding_confidence == 0.2
    assert row.low_confidence is True
    assert row.usage == {"total_tokens": 321}
    assert row.model == "ext-model-v1"
    assert row.produced_by == "ext-agent"
    assert row.contract_version == UNDERSTAND_CONTRACT_VERSION
    assert row.routing["external"]["reported_category"] == "commerce"
    assert row.routing["external"]["confidence"] == 0.2
    assert row.routing["external"]["extra"] == {"notes": "额外字段"}


def test_external_understanding_without_confidence_stores_none_and_prompt_does_not_inject_zero(
    session,
):
    from app.modules.breakdown import build_breakdown_prompt
    from app.services.understanding_claim import report_understanding

    asset, content = _external_understanding_asset(session, auto_category="knowledge")
    row = report_understanding(
        session,
        asset.id,
        "tok-p4",
        {
            "summary": "外部看完了",
            "dimensions": {"画面": "特写"},
            "timeline": [{"t": 1.0, "event": "开场"}],
        },
        agent_name="ext-agent",
    )
    assert row.category == "knowledge"
    assert row.evidence_class == "words"
    assert row.understanding_confidence is None
    assert row.low_confidence is False
    assert row.model == "ext-agent"

    _system, user = build_breakdown_prompt(
        {
            "title": content.title,
            "transcript": "转录",
            "understanding": {
                "summary": row.summary,
                "dimensions": row.dimensions,
                "timeline": row.timeline,
                "confidence": row.understanding_confidence,
            },
        }
    )
    assert "置信度仅 0.00" not in user


# ---------------------------------------------------------------------------
# MOD9：理解路由合并 routed + prefilter，不被 routed 整体覆盖
# ---------------------------------------------------------------------------


def test_run_understand_keeps_prefilter_stats_after_merging_routed(session, monkeypatch):
    from app.models import Transcript
    from app.services import understand_service

    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id="p4-routing-1",
        content_type="video",
        title="路由合并",
        author_id="route-author",
        duration_sec=30,
    )
    session.add(content)
    session.flush()
    asset = MediaAsset(
        content_id=content.id,
        relative_path=f"douyin/{content.id}",
        video_file="v.mp4",
        download_status="done",
    )
    session.add(asset)
    session.flush()
    session.add(
        Transcript(asset_id=asset.id, full_text="这是一段转录", language="zh", segments=[])
    )
    session.commit()

    funnel = {"enabled": True, "total_chars": 1000, "kept_chars": 300, "stages": [{"kept": 5}]}

    async def fake_prefiltered(db, asset_id, settings, call_model):
        return "这是一段转录", funnel

    class _FakeGatewayResult:
        data = {"summary": "理解完成", "dimensions": {"维度": "结论"}, "confidence": 0.8}
        usage = {"total_tokens": 5}

        def to_routing(self):
            return {"used_model_key": "fake-model", "fallback_used": False}

    async def fake_call_with_fallback(self, db, **kwargs):
        return _FakeGatewayResult()

    async def fake_understand_video(db, **kwargs):
        call_model = kwargs["call_model"]
        res = await call_model(
            request={"messages": [{"role": "user", "content": "x"}]},
            parse_result=lambda raw: {"summary": "ok"},
            stage="text_analysis",
        )
        return dict(res.data), [], dict(res.usage)

    monkeypatch.setattr(understand_service, "_prefiltered_transcript", fake_prefiltered)
    monkeypatch.setattr(understand_service, "_asset_video_path", lambda *a, **k: "/tmp/fake.mp4")
    monkeypatch.setattr(understand_service, "_understand_video", fake_understand_video)
    monkeypatch.setattr(
        "app.services.model_access_service.ModelAccessService.call_with_fallback",
        fake_call_with_fallback,
    )

    row = asyncio.run(
        understand_service.run_understand(
            session, asset.id, force_category="knowledge", use_cover=False, job_id=1
        )
    )
    assert row.status == "done"
    assert row.routing["prefilter"] == funnel
    assert row.routing["text_analysis"]["used_model_key"] == "fake-model"
    assert row.understanding_confidence == 0.8


# ---------------------------------------------------------------------------
# FE11：模型分配 left_empty 显式意图（旧客户端不传仍兼容）
# ---------------------------------------------------------------------------


def _seed_assignment_model(session) -> AiModel:
    from app.core.crypto import encrypt_credential
    from app.services.model_probe import _PROBE_VERSION

    provider = AiProvider(
        name="p-assign",
        preset_key="custom",
        protocol="openai",
        base_url="https://api.example.com/v1",
        api_key_encrypted=encrypt_credential({"api_key": "sk-x"}),
        enabled=True,
        config_revision=1,
    )
    session.add(provider)
    session.flush()
    cap = {
        "value": True,
        "source": "probe",
        "config_revision": 1,
        "protocol": "openai",
        "probe_version": _PROBE_VERSION,
    }
    model = AiModel(
        provider_id=provider.id,
        model_key="assign-model",
        capabilities={"text": dict(cap), "json": dict(cap)},
    )
    session.add(model)
    session.commit()
    return model


def test_assignment_left_empty_explicit_intent_and_legacy_fallback(client, session):
    model = _seed_assignment_model(session)
    url = "/api/model-access/assignments/text_analysis"

    # left_empty=true 同时指定模型：矛盾，422，且不落库。
    bad = client.put(
        url,
        json={"primary_model_id": model.id, "fallback_model_id": None, "left_empty": True},
    )
    assert bad.status_code == 422, bad.text
    assert "left_empty" in bad.json()["detail"]
    assert session.scalar(select(ModelAssignment).where(ModelAssignment.work_type == "text_analysis")) is None

    # left_empty=false 但两模型皆空：矛盾，422。
    bad2 = client.put(
        url,
        json={"primary_model_id": None, "fallback_model_id": None, "left_empty": False},
    )
    assert bad2.status_code == 422, bad2.text

    # 显式留空成功。
    ok = client.put(
        url,
        json={"primary_model_id": None, "fallback_model_id": None, "left_empty": True},
    )
    assert ok.status_code == 200, ok.text
    session.expire_all()
    row = session.scalar(select(ModelAssignment).where(ModelAssignment.work_type == "text_analysis"))
    assert row.left_empty is True and row.primary_model_id is None

    # 从留空切到指定模型（left_empty=false）成功。
    ok2 = client.put(
        url,
        json={"primary_model_id": model.id, "fallback_model_id": None, "left_empty": False},
    )
    assert ok2.status_code == 200, ok2.text
    session.expire_all()
    row = session.scalar(select(ModelAssignment).where(ModelAssignment.work_type == "text_analysis"))
    assert row.left_empty is False and row.primary_model_id == model.id

    # 旧客户端不传 left_empty：空=留空、有模型=非留空，保持兼容。
    ok3 = client.put(url, json={"primary_model_id": None, "fallback_model_id": None})
    assert ok3.status_code == 200, ok3.text
    session.expire_all()
    row = session.scalar(select(ModelAssignment).where(ModelAssignment.work_type == "text_analysis"))
    assert row.left_empty is True
    ok4 = client.put(url, json={"primary_model_id": model.id, "fallback_model_id": None})
    assert ok4.status_code == 200, ok4.text
    session.expire_all()
    row = session.scalar(select(ModelAssignment).where(ModelAssignment.work_type == "text_analysis"))
    assert row.left_empty is False

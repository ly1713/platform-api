"""能力表（app.services.model_catalog）与「能力表优先、探测可选」的接线。

这里的断言都是**回归**性质：每一条都对应一个真实发生过的误判或空结论。
"""

from __future__ import annotations

import pytest

from app.services import model_catalog


# ---------------------------------------------------------------- 内置表
def test_builtin_table_covers_every_model_in_use():
    """内置表必须覆盖本实例在用的型号，否则导入后还得靠远端目录。"""
    expected = {
        "claude-fable-5-2", "claude-opus-5", "claude-sonnet-5", "kimi-k3",
        "gemini-4-carbon", "gpt-6-sol", "qwen3-embedding-8b", "gpt-image-2",
        "seedance-2.0", "minimax-h3",
    }
    missing = expected - set(model_catalog.BUILTIN_ROWS)
    assert missing == set()


def test_anthropic_models_declare_no_custom_temperature():
    """真实事故：强塞 temperature=0 让 claude-fable-5-2 / claude-sonnet-5-5 回 400。

    模型本身可用，是请求不合规。能力表必须明确标出 temperature=False，
    探测路径据此剔除该参数。
    """
    for key in ("claude-fable-5-2", "claude-sonnet-5-5", "claude-opus-5"):
        row = model_catalog.BUILTIN_ROWS[key]
        assert row["temperature"] is False, key


def test_generation_and_embedding_models_are_not_chat():
    """这些型号不吃对话请求：判成「不适用」，不该是「检测失败 400」。"""
    for key, kind in (
        ("qwen3-embedding-8b", "embedding"),
        ("qwen3-reranker-8b", "reranking"),
        ("gpt-image-2", "image"),
        ("gemini-3.1-flash-image", "image"),
        ("seedance-2.0", "video"),
        ("minimax-h3", "video"),
    ):
        row = model_catalog.BUILTIN_ROWS[key]
        assert row["kind"] == kind, key
        assert row["text"] is False, key


def test_video_capable_models_are_declared():
    """目录明确声明视频输入的型号，能力表里要体现，否则永远分配不到视频任务。"""
    for key in ("gemini-4-carbon", "kimi-k3", "mimo-v2.6-pro"):
        assert model_catalog.BUILTIN_ROWS[key]["video"] is True, key


# ---------------------------------------------------------------- describe
def test_describe_explains_why_a_model_is_unusable():
    entry = model_catalog._from_row(
        model_catalog.BUILTIN_ROWS["gpt-image-2"], matched="builtin:gpt-image-2"
    )
    text = model_catalog.describe(entry)
    assert "图片生成" in text
    # 要说人话，不是把状态码丢给用户。
    assert "400" not in text


def test_describe_names_the_temperature_reason():
    entry = model_catalog._from_row(
        model_catalog.BUILTIN_ROWS["claude-fable-5-2"], matched="builtin:claude-fable-5-2"
    )
    assert "temperature" in model_catalog.describe(entry)


def test_describe_unknown_is_explicit():
    assert "未收录" in model_catalog.describe(None)


# ---------------------------------------------------------------- 远端目录
def _snapshot():
    """一份最小 models.dev 形状的快照，覆盖几种真实出现过的记录形态。"""
    return {
        "provider-a": {
            "models": {
                "vendor/vision-chat": {
                    "id": "vendor/vision-chat",
                    "name": "vision-chat",
                    "type": "chat",
                    "modalities": {"input": ["text", "image", "video"], "output": ["text"]},
                    "structured_output": True,
                    "temperature": True,
                },
                # 同一型号被另一个 provider 收录，但记录残缺（没有 modalities）。
                "vendor/vision-chat-copy": {
                    "id": "vendor/vision-chat-copy",
                    "name": "vision-chat",
                    "type": "chat",
                },
            }
        },
        "provider-b": {
            "models": {
                "vendor/embedder": {
                    "id": "vendor/embedder",
                    "type": "embedding",
                    "modalities": {"input": ["text"], "output": ["text"]},
                },
                "vendor/painter": {
                    "id": "vendor/painter",
                    "type": "image",
                    "modalities": {"input": ["text", "image"], "output": ["image"]},
                },
                "vendor/plain": {
                    "id": "vendor/plain",
                    "type": "chat",
                    "modalities": {"input": ["text"], "output": ["text"]},
                    "structured_output": False,
                    "temperature": False,
                },
            }
        },
    }


def test_index_accepts_both_full_and_short_names():
    index = model_catalog._index_catalog(_snapshot())
    for name in ("vendor/vision-chat", "vision-chat"):
        assert model_catalog._norm(name) in index


def test_incomplete_duplicate_record_does_not_erase_capabilities():
    """真实事故的单元版：同一型号多条记录时，取最完整的一条。

    早先按「交集」算，残缺记录会把 image/video 判成不支持，导致能力永远分配
    不到模型（实测 kimi-k3 的看图、gemini-4-carbon 的看视频就是这么被砍掉的）。
    """
    index = model_catalog._index_catalog(_snapshot())
    entry = model_catalog._entry_from_records(index[model_catalog._norm("vision-chat")])
    assert entry is not None
    assert entry.text is True
    assert entry.image is True
    assert entry.video is True


@pytest.mark.parametrize(
    "name,kind,text",
    [("embedder", "embedding", False), ("painter", "image", False), ("plain", "chat", True)],
)
def test_non_chat_types_are_detected_from_type_field(name, kind, text):
    index = model_catalog._index_catalog(_snapshot())
    entry = model_catalog._entry_from_records(index[model_catalog._norm(name)])
    assert entry is not None
    assert entry.kind == kind
    assert entry.text is text


def test_missing_model_returns_none_not_a_guess():
    """没收录就说没收录。绝不默认「能看图」，也绝不默认「不能」。"""
    index = model_catalog._index_catalog(_snapshot())
    assert model_catalog._entry_from_records(index.get("does-not-exist", [])) is None


# ---------------------------------------------------------------- 写入能力记录
def test_catalog_write_does_not_override_probe_or_manual(session):
    """能力表只能补空缺；实测（probe）与人工标记（manual_override）优先。"""
    from app.models import AiModel, AiProvider
    from app.services import model_probe

    provider = AiProvider(name="t", base_url="https://example.test/v1", protocol="openai")
    session.add(provider)
    session.flush()
    model = AiModel(
        provider_id=provider.id,
        model_key="claude-fable-5-2",
        display_name="claude-fable-5-2",
        capabilities={
            "image": {"value": False, "source": "manual_override", "config_revision": 1},
            "video": {"value": True, "source": "probe", "config_revision": 1,
                      "protocol": "openai", "probe_version": model_probe._PROBE_VERSION},
        },
    )
    session.add(model)
    session.commit()

    updated = model_probe.apply_catalog_capabilities_sync(session, model.id)

    caps = updated.capabilities
    # 人工/实测结论原样保留
    assert caps["image"]["source"] == "manual_override"
    assert caps["image"]["value"] is False
    assert caps["video"]["source"] == "probe"
    assert caps["video"]["value"] is True
    # 空缺项由能力表补上，并标 source=catalog
    assert caps["text"]["source"] == "catalog"
    assert caps["text"]["value"] is True
    assert updated.probe_status == "catalogued"


def test_non_chat_model_gets_not_applicable_not_failed(session):
    """向量模型导入后应该是「不适用」，不是「检测失败」。"""
    from app.models import AiModel, AiProvider
    from app.services import model_probe

    provider = AiProvider(name="t", base_url="https://example.test/v1", protocol="openai")
    session.add(provider)
    session.flush()
    model = AiModel(provider_id=provider.id, model_key="qwen3-embedding-8b", display_name="x")
    session.add(model)
    session.commit()

    updated = model_probe.apply_catalog_capabilities_sync(session, model.id)
    assert updated.probe_status == "not_applicable"
    assert updated.probe_error == ""
    assert updated.capabilities["text"]["value"] is False


def test_uncatalogued_model_stays_untested_and_says_nothing(session):
    from app.models import AiModel, AiProvider
    from app.services import model_probe

    provider = AiProvider(name="t", base_url="https://example.test/v1", protocol="openai")
    session.add(provider)
    session.flush()
    model = AiModel(provider_id=provider.id, model_key="totally-unknown-9", display_name="x")
    session.add(model)
    session.commit()

    updated = model_probe.apply_catalog_capabilities_sync(session, model.id)
    assert updated.probe_status == "untested"
    assert updated.probe_error == ""


def test_unknown_kind_is_untested_not_failed(session):
    """真实事故：聚合站的 ``omni`` 目录没给 type，被写成「检测失败」。

    能力表没说是哪类型号，只能说「不知道」，不能把空白说成故障。
    """
    from app.models import AiModel, AiProvider
    from app.services import model_probe

    provider = AiProvider(name="t", base_url="https://example.test/v1", protocol="openai")
    session.add(provider)
    session.flush()
    model = AiModel(provider_id=provider.id, model_key="omni", display_name="omni")
    session.add(model)
    session.commit()

    updated = model_probe.apply_catalog_capabilities_sync(session, model.id)
    assert updated.probe_status == "untested"
    assert updated.probe_error == ""

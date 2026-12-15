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


@pytest.mark.asyncio
async def test_load_catalog_failure_is_negatively_cached(monkeypatch):
    """上游失败后 TTL 内不再重复打上游（否则每次 lookup 都等一次超时）。"""
    from app.core import egress

    model_catalog.reset_catalog_cache()
    calls = []

    class FailingClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get(self, url):
            calls.append(url)
            raise RuntimeError("upstream down")

    monkeypatch.setattr(egress, "managed_client", lambda *a, **k: FailingClient())
    try:
        assert await model_catalog.load_catalog() is None
        assert await model_catalog.load_catalog() is None
        assert len(calls) == 1
        # 显式刷新应绕开负缓存，让用户能立刻重试。
        assert await model_catalog.load_catalog(force=True) is None
        assert len(calls) == 2
    finally:
        model_catalog.reset_catalog_cache()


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


def test_outdated_probe_yields_to_catalog_instead_of_all_broken(session):
    """真实事故：NAS 上 44 个模型的能力全由旧探针写成 ``source=probe``。

    v1.0.18 的探针发不存在的 ``video_url`` 类型、强塞 ``temperature: 0``，
    于是视频项全灭、claude 系全被判 400。新版修了探针，但旧结论按「实测优先」
    继续压过能力表——修复等于没生效。

    正确处理不是把能力一律置为不可用（那会让用户看到「所有模型都坏了」，
    比旧结论更糟），而是让能力表接管；实测仍是最高优先级，重新实测即覆盖。
    """
    from app.models import AiModel, AiProvider
    from app.services.model_access_service import capabilities_of

    provider = AiProvider(name="xsai", base_url="https://relay.test/v1", protocol="openai")
    session.add(provider)
    session.flush()
    stale_probe = {
        "value": False,
        "source": "probe",
        "config_revision": 1,
        "protocol": "openai",
        "probe_version": "v0-old",  # 旧探针写的
        "detail": "Client error '400 Bad Request'",
    }
    model = AiModel(
        provider_id=provider.id,
        model_key="claude-fable-5-2",
        probe_status="failed",
        capabilities={name: dict(stale_probe) for name in ("text", "json", "image", "video")},
    )
    session.add(model)
    session.commit()

    caps = capabilities_of(model, provider)

    # 文字与看图应当由能力表接回「支持」，而不是继续显示 400 不可用。
    assert caps["text"]["value"] is True
    assert caps["text"]["source"] == "catalog"
    assert caps["image"]["value"] is True
    # 视频能力表也说不支持，但理由来自能力表而不是上游报错。
    assert caps["video"]["value"] is False
    assert "400" not in caps["video"]["detail"]
    # 页面要知道这条是「从作废实测退回来的」。
    assert caps["text"]["replaced_probe"] is True


def test_private_model_with_old_probe_is_not_broken_by_upgrade(session):
    """能力表里没有的私有型号：缺 probe_version 时不能被打成不可用。

    宽松判定的原意是「别让升级把私有型号全判死」，这条要继续成立——
    只有能力表有依据的型号才让位。
    """
    from app.models import AiModel, AiProvider
    from app.services.model_access_service import capabilities_of

    provider = AiProvider(name="p", base_url="https://x.test/v1", protocol="openai")
    session.add(provider)
    session.flush()
    model = AiModel(
        provider_id=provider.id,
        model_key="my-private-model",
        capabilities={
            "text": {"value": True, "source": "probe", "config_revision": 1, "protocol": "openai"}
        },
    )
    session.add(model)
    session.commit()

    caps = capabilities_of(model, provider)
    assert caps["text"]["value"] is True
    assert caps["text"]["source"] == "probe"


def test_outdated_probe_that_proved_capable_is_not_downgraded(session):
    """作废旧实测不能把「已证明能用」改小。

    真实数据：``qwen3.8-27b-uncensored`` 旧探针实测 ``image=true``（真能看图），
    而 models.dev 没给这个变体声明 image。若一律采信能力表的否定，用户会白白
    失去一个可用能力——作废一条「能」的证据去换「不能」是倒退。
    """
    from app.models import AiModel, AiProvider
    from app.services.model_access_service import capabilities_of

    provider = AiProvider(name="p", base_url="https://x.test/v1", protocol="openai")
    session.add(provider)
    session.flush()
    model = AiModel(
        provider_id=provider.id,
        model_key="qwen3.8-27b-uncensored",
        capabilities={
            "image": {
                "value": True,
                "source": "probe",
                "config_revision": 1,
                "protocol": "openai",
                "probe_version": "v0-old",
                "detail": "通过图片探测",
            }
        },
    )
    session.add(model)
    session.commit()

    caps = capabilities_of(model, provider)
    # 能力表说 image=False，但旧实测证明过 True —— 保持可用。
    assert caps["image"]["value"] is True
    assert caps["image"]["source"] == "stale"
    assert caps["image"]["kept_by_probe"] is True
    # 不能让用户以为这是重新确认过的结论。
    assert "需复核" in caps["image"]["detail"]


def test_missing_new_capability_keys_are_backfilled_from_catalog(session):
    """升级前导入的模型行没有 embedding / rerank 键：读取时要按能力表补出来。

    真实场景：NAS 生产库 44 个模型是 v1.0.18 时导入的，``ai_model.capabilities``
    只有 text/json/image/video 四个键。新版本新增了 embedding / rerank 两维，
    但没人会为了这个重新导入 44 个模型——如果读取侧不补，``qwen3-embedding-8b``
    的工作分配下拉就是空的，用户配不了语义检索。
    """
    from app.models import AiModel, AiProvider
    from app.services.model_access_service import capabilities_of

    provider = AiProvider(name="xsai", base_url="https://relay.test/v1", protocol="openai")
    session.add(provider)
    session.flush()
    old_probe = {
        "value": False,
        "source": "probe",
        "config_revision": 1,
        "protocol": "openai",
        "probe_version": "v2",
        "detail": "400 Bad Request",
    }
    emb = AiModel(
        provider_id=provider.id,
        model_key="qwen3-embedding-8b",
        probe_status="failed",
        capabilities={k: dict(old_probe) for k in ("text", "json")},
    )
    rer = AiModel(
        provider_id=provider.id,
        model_key="qwen3-reranker-8b",
        probe_status="failed",
        capabilities={k: dict(old_probe) for k in ("text", "json")},
    )
    chat = AiModel(
        provider_id=provider.id,
        model_key="claude-sonnet-5",
        capabilities={k: dict(old_probe) for k in ("text", "json", "image")},
    )
    session.add_all([emb, rer, chat])
    session.commit()

    caps_emb = capabilities_of(emb, provider)
    assert caps_emb["embedding"]["value"] is True
    assert caps_emb["embedding"]["source"] == "catalog"
    assert caps_emb["rerank"]["value"] is False

    caps_rer = capabilities_of(rer, provider)
    assert caps_rer["rerank"]["value"] is True
    assert caps_rer["embedding"]["value"] is False

    # 对话模型补齐两个新维度且都是 False，不能误进检索槽位的候选。
    caps_chat = capabilities_of(chat, provider)
    assert caps_chat["embedding"]["value"] is False
    assert caps_chat["rerank"]["value"] is False

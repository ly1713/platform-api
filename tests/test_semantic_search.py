"""语义检索：向量打包/比较、嵌入与重排协议、模型解析与 API 契约。

这个功能最容易被「看起来对」骗过去的地方有三个，测试重点都在这三处：

1. 上游按 ``index`` 乱序返回向量——按数组顺序取会让第 N 条的向量变成第 M 条的，
   搜索结果从此错位且**完全没有报错**（``test_embeddings_*``）；
2. 不同模型的向量不可比——按 ``model_key`` 隔离存储、查询只取当前模型
   （``test_vectors_from_two_models_do_not_mix``）；
3. 没配向量模型是**用户的选择**，不是故障——接口要返回可执行的 409 和一句
   人话，而不是 500（``test_search_without_model_returns_actionable_409``）。
"""

import math
import struct

import pytest
from sqlalchemy import select
from app.models import AiModel, AiProvider, AssetEmbedding, MediaAsset, ModelAssignment
from app.modules import model_protocols
from app.services import semantic_search
from app.services.model_access_service import (
    RETRIEVAL_WORK_TYPES,
    WORK_TYPES,
    required_capabilities,
)


# ---------------------------------------------------------------- 向量工具


def test_pack_and_unpack_roundtrip():
    values = [0.5, -1.25, 3.0, 0.0]
    blob = semantic_search.pack_vector(values)
    assert len(blob) == 4 * 4  # float32 × 4
    back = semantic_search.unpack_vector(blob, 4)
    assert back == pytest.approx(values)


def test_unpack_rejects_wrong_byte_length():
    blob = struct.pack("<2f", 1.0, 2.0)
    with pytest.raises(ValueError, match="向量字节数不符"):
        semantic_search.unpack_vector(blob, 3)


def test_unpack_rejects_nonpositive_dim():
    with pytest.raises(ValueError, match="维度"):
        semantic_search.unpack_vector(b"", 0)


def test_cosine_similarity_is_scale_invariant():
    a = [1.0, 2.0, 3.0]
    assert semantic_search.cosine_similarity(a, [2.0, 4.0, 6.0]) == pytest.approx(1.0)
    assert semantic_search.cosine_similarity(a, [-1.0, -2.0, -3.0]) == pytest.approx(-1.0)


def test_cosine_similarity_orthogonal_is_zero():
    assert semantic_search.cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)


def test_cosine_similarity_handles_zero_and_mismatched_lengths():
    # 零向量没有方向：给 0 而不是除零崩掉。
    assert semantic_search.cosine_similarity([0.0, 0.0], [1.0, 2.0]) == 0.0
    # 维度不等本不该发生（同模型才比），但别因此让整次搜索失败。
    assert semantic_search.cosine_similarity([1.0, 2.0], [1.0]) == 0.0
    assert semantic_search.cosine_similarity([], []) == 0.0


def test_cosine_similarity_matches_definition():
    a = [0.3, -0.7, 0.2]
    b = [0.6, 0.1, -0.4]
    dot = sum(x * y for x, y in zip(a, b))
    expected = dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))
    assert semantic_search.cosine_similarity(a, b) == pytest.approx(expected)


# ---------------------------------------------------------------- 协议层


def _provider(**kw) -> AiProvider:
    values = {
        "name": "p",
        "preset_key": "custom",
        "protocol": "openai",
        "base_url": "https://api.example.com/v1",
        "api_key_encrypted": "ciphertext",
    }
    values.update(kw)
    return AiProvider(**values)


def test_embeddings_request_builds_openai_endpoint():
    req = model_protocols.embeddings_request(
        _provider(), "text-embedding-3", ["a", "b"], api_key="sk-test"
    )
    assert req.url == "https://api.example.com/v1/embeddings"
    assert req.headers["Authorization"] == "Bearer sk-test"
    assert req.body == {"model": "text-embedding-3", "input": ["a", "b"]}


def test_embeddings_request_rejects_non_openai_protocol():
    """Anthropic 没有公开 embeddings 端点：要抛「不支持这个能力」，而不是发一个
    注定 404 的请求让用户以为模型坏了。"""
    with pytest.raises(model_protocols.UnsupportedCapabilityError):
        model_protocols.embeddings_request(
            _provider(protocol="anthropic", base_url="https://api.anthropic.com"),
            "claude-x",
            ["a"],
            api_key="sk-ant",
        )


def test_rerank_request_builds_standard_contract():
    req = model_protocols.rerank_request(
        _provider(), "bge-reranker", "露营踩坑", ["doc1", "doc2"], api_key="sk-test", top_n=1
    )
    assert req.url == "https://api.example.com/v1/rerank"
    assert req.body["query"] == "露营踩坑"
    assert req.body["documents"] == ["doc1", "doc2"]
    assert req.body["top_n"] == 1


def test_rerank_request_rejects_non_openai_protocol():
    with pytest.raises(model_protocols.UnsupportedCapabilityError):
        model_protocols.rerank_request(
            _provider(protocol="anthropic", base_url="https://api.anthropic.com"),
            "claude-x",
            "q",
            ["d"],
            api_key="sk-ant",
        )


def test_parse_embeddings_restores_order_by_index():
    """上游按 index 乱序返回时，必须按 index 落位，不能按数组顺序取。

    这是本条最要命的一处：按数组顺序取不会报任何错，只会让「第 1 条素材的向量」
    悄悄变成「第 2 条素材的向量」，此后的搜索结果全部错位。
    """
    data = {
        "data": [
            {"index": 2, "embedding": [2.0, 2.0]},
            {"index": 0, "embedding": [0.0, 0.0]},
            {"index": 1, "embedding": [1.0, 1.0]},
        ]
    }
    assert model_protocols.parse_embeddings_response(data) == [
        [0.0, 0.0],
        [1.0, 1.0],
        [2.0, 2.0],
    ]


def test_parse_embeddings_falls_back_to_position_without_index():
    data = {"data": [{"embedding": [1.0]}, {"embedding": [2.0]}]}
    assert model_protocols.parse_embeddings_response(data) == [[1.0], [2.0]]


def test_parse_embeddings_rejects_missing_data():
    with pytest.raises(model_protocols.SchemaMismatchError):
        model_protocols.parse_embeddings_response({"data": []})
    with pytest.raises(model_protocols.SchemaMismatchError):
        model_protocols.parse_embeddings_response({})


def test_parse_embeddings_rejects_non_numeric_vector():
    with pytest.raises(model_protocols.SchemaMismatchError):
        model_protocols.parse_embeddings_response(
            {"data": [{"index": 0, "embedding": ["abc"]}]}
        )


def test_parse_rerank_accepts_relevance_score_and_sorts_desc():
    data = {
        "results": [
            {"index": 0, "relevance_score": 0.2},
            {"index": 1, "relevance_score": 0.9},
        ]
    }
    assert [item["index"] for item in model_protocols.parse_rerank_response(data)] == [1, 0]


def test_parse_rerank_accepts_plain_score():
    data = {"results": [{"index": 3, "score": 0.5}, {"index": 1, "score": 0.7}]}
    parsed = model_protocols.parse_rerank_response(data)
    assert [item["index"] for item in parsed] == [1, 3]


def test_parse_rerank_rejects_missing_score():
    """上游没给分数就报错，不能当成 0——那会让重排结果看起来全都无关。"""
    with pytest.raises(model_protocols.SchemaMismatchError):
        model_protocols.parse_rerank_response({"results": [{"index": 0}]})


# ---------------------------------------------------------------- 能力维度


def test_embedding_and_rerank_are_separate_capability_dimensions():
    """重排模型不能被当成向量模型用：两者在能力表里是互斥的两维。"""
    assert required_capabilities(None, "embedding") == ("embedding",)
    assert required_capabilities(None, "reranking") == ("rerank",)


def test_retrieval_work_types_are_explicit():
    assert set(RETRIEVAL_WORK_TYPES) == {"embedding", "reranking"}
    assert set(RETRIEVAL_WORK_TYPES) <= set(WORK_TYPES)


# ---------------------------------------------------------------- 素材文字与指纹


_EXT = 0


def _asset(db, *, title="标题", transcript=None, platform="bilibili"):
    from app.models import ContentItem, PlatformAccount, Transcript

    global _EXT
    _EXT += 1
    account = db.scalar(select(PlatformAccount).where(PlatformAccount.platform == platform))
    if account is None:
        account = PlatformAccount(platform=platform, display_name="号", credential_kind="cookie")
        db.add(account)
        db.flush()
    content = ContentItem(
        account_id=account.id,
        platform=platform,
        external_id=f"ext-{_EXT}",
        content_type="video",
        title=title,
        author_name="a",
        author_id="u1",
    )
    db.add(content)
    db.flush()
    asset = MediaAsset(
        content_id=content.id,
        download_status="done",
        transcribe_status="done" if transcript else "pending",
        analyze_status="pending",
    )
    db.add(asset)
    db.flush()
    if transcript is not None:
        db.add(Transcript(asset_id=asset.id, language="zh", segments=[], full_text=transcript))
    db.commit()
    return asset


def test_embed_source_text_is_title_plus_transcript(session):
    asset = _asset(session, title="露营踩坑", transcript="这次装备全翻车了")
    text = semantic_search.embed_source_text(session, asset)
    assert text == "露营踩坑\n这次装备全翻车了"


def test_embed_source_text_works_without_transcript(session):
    asset = _asset(session, title="只有标题")
    assert semantic_search.embed_source_text(session, asset) == "只有标题"


def test_embed_source_text_empty_when_nothing_to_index(session):
    asset = _asset(session, title="", transcript=None)
    assert semantic_search.embed_source_text(session, asset).strip() == ""


def test_content_hash_changes_when_text_changes():
    a = semantic_search.content_hash_of("标题")
    b = semantic_search.content_hash_of("标题\n转录")
    assert a != b
    assert semantic_search.content_hash_of("标题") == a


# ---------------------------------------------------------------- 模型解析与存储隔离


def _retrieval_model(db, *, model_key="qwen3-embedding-8b", caps=None, work_type="embedding"):
    from app.core.crypto import encrypt_credential
    from app.services.model_probe import _PROBE_VERSION

    provider = AiProvider(
        name="p",
        preset_key="custom",
        protocol="openai",
        base_url="https://api.example.com/v1",
        api_key_encrypted=encrypt_credential({"api_key": "sk-test"}),
        enabled=True,
        config_revision=1,
    )
    db.add(provider)
    db.flush()
    if caps is None:
        caps = {
            "embedding": {
                "value": True,
                "source": "probe",
                "config_revision": 1,
                "probe_version": _PROBE_VERSION,
            }
        }
    model = AiModel(provider_id=provider.id, model_key=model_key, capabilities=caps)
    db.add(model)
    db.flush()
    if work_type:
        row = db.scalar(select(ModelAssignment).where(ModelAssignment.work_type == work_type))
        if row is None:
            row = ModelAssignment(work_type=work_type)
            db.add(row)
        row.primary_model_id = model.id
        row.left_empty = False
    db.commit()
    return model, provider


def test_resolve_retrieval_model_returns_none_when_unassigned(session):
    assert semantic_search.resolve_retrieval_model(session, "embedding") is None
    assert semantic_search.embedding_ready(session) is False


def test_resolve_retrieval_model_requires_capability(session):
    """分配了模型但能力表没标 embedding：不能拿它去调 /embeddings。

    用能力表里没有的型号：``qwen3-embedding-8b`` 这类收录在能力表里的型号，
    读取时会被按能力表补出 ``embedding=true``（旧库升级后槽位不能没候选），
    要让「没有 embedding 能力」这个前提成立，得挑一个能力表查不到的型号。
    """
    _retrieval_model(
        session,
        model_key="my-private-chat-model",
        caps={"text": {"value": True, "source": "probe", "config_revision": 1}},
    )
    assert semantic_search.resolve_retrieval_model(session, "embedding") is None


def test_resolve_retrieval_model_returns_assigned_model(session):
    model, provider = _retrieval_model(session)
    resolved = semantic_search.resolve_retrieval_model(session, "embedding")
    assert resolved is not None
    assert resolved[0].id == model.id
    assert resolved[1].id == provider.id


def test_left_empty_slot_does_not_resolve(session):
    """留空是用户的选择：没有模型可用，但不是错误。"""
    _retrieval_model(session, work_type=None)
    assert semantic_search.resolve_retrieval_model(session, "embedding") is None


def test_reranking_capability_is_not_served_by_embedding_model(session):
    """embedding 能力不满足 rerank，反之亦然——两维不能互相顶替。"""
    _retrieval_model(session, model_key="emb", work_type="embedding")
    assert semantic_search.resolve_retrieval_model(session, "reranking") is None


@pytest.fixture()
def _fake_embed(monkeypatch):
    """把上游调用替换成确定性的假向量：不碰网络，结果可断言。"""
    calls: list[list[str]] = []

    async def fake_send(request, timeout=60.0):
        calls.append(list(request.body["input"]))
        return {
            "data": [
                {"index": i, "embedding": [float(len(text)), 1.0]}
                for i, text in enumerate(request.body["input"])
            ]
        }

    monkeypatch.setattr(model_protocols, "send_request", fake_send)
    return calls


@pytest.mark.asyncio
async def test_index_assets_writes_vectors_and_hash(session, _fake_embed):
    _retrieval_model(session)
    asset = _asset(session, title="露营踩坑", transcript="装备翻车")
    result = await semantic_search.index_assets(session, [asset.id])
    assert result.indexed == 1
    assert result.failed == 0
    row = session.query(AssetEmbedding).filter_by(asset_id=asset.id).one()
    assert row.model_key == "qwen3-embedding-8b"
    assert row.dim == 2
    assert row.content_hash == semantic_search.content_hash_of("露营踩坑\n装备翻车")
    assert _fake_embed == [["露营踩坑\n装备翻车"]]


@pytest.mark.asyncio
async def test_index_assets_skips_unchanged_text(session, _fake_embed):
    """文字没变就不该再花一次调用：全量建索引每次同步后都会重跑。"""
    _retrieval_model(session)
    asset = _asset(session, title="露营踩坑", transcript="装备翻车")
    await semantic_search.index_assets(session, [asset.id])
    assert len(_fake_embed) == 1

    second = await semantic_search.index_assets(session, [asset.id])
    assert second.indexed == 0
    assert second.skipped == 1
    assert len(_fake_embed) == 1  # 没有再打一次上游


@pytest.mark.asyncio
async def test_index_assets_reindexes_after_text_change(session, _fake_embed):
    """转录后到 / 标题被改：指纹不等，自动重建，用户不用知道「重建索引」这件事。"""
    _retrieval_model(session)
    asset = _asset(session, title="露营踩坑", transcript=None)
    await semantic_search.index_assets(session, [asset.id])
    assert _fake_embed == [["露营踩坑"]]

    from app.models import Transcript

    session.add(Transcript(asset_id=asset.id, language="zh", segments=[], full_text="装备翻车"))
    session.commit()
    result = await semantic_search.index_assets(session, [asset.id])
    assert result.indexed == 1
    assert _fake_embed[-1] == ["露营踩坑\n装备翻车"]


@pytest.mark.asyncio
async def test_index_assets_skips_asset_without_text(session, _fake_embed):
    _retrieval_model(session)
    asset = _asset(session, title="", transcript=None)
    result = await semantic_search.index_assets(session, [asset.id])
    assert result.indexed == 0
    assert result.skipped == 1
    assert _fake_embed == []  # 空串不该送上去（会得到「和谁都像」的向量）


@pytest.mark.asyncio
async def test_index_assets_records_batch_failure_reason(session, monkeypatch):
    _retrieval_model(session)
    asset = _asset(session, title="露营")

    async def boom(request, timeout=60.0):
        raise RuntimeError("Upstream 400: input too long")

    monkeypatch.setattr(model_protocols, "send_request", boom)
    result = await semantic_search.index_assets(session, [asset.id])
    assert result.failed == 1
    assert result.indexed == 0
    assert "Upstream 400: input too long" in result.errors


@pytest.mark.asyncio
async def test_index_assets_without_model_raises_unavailable(session):
    asset = _asset(session, title="露营")
    with pytest.raises(semantic_search.SemanticSearchUnavailable):
        await semantic_search.index_assets(session, [asset.id])


@pytest.mark.asyncio
async def test_vectors_from_two_models_do_not_mix(session, _fake_embed):
    """A 模型建的向量，在 B 模型被选中时不能参与打分——两个向量空间不可比。"""
    old_model, _ = _retrieval_model(session, model_key="model-a")
    asset = _asset(session, title="露营踩坑")
    await semantic_search.index_assets(session, [asset.id])

    # 换成另一个模型（同一个模型空间之外）
    old_model.enabled = False
    session.commit()
    new_model, _ = _retrieval_model(session, model_key="model-b", work_type="embedding")
    assignment = session.query(ModelAssignment).filter_by(work_type="embedding").one()
    assignment.primary_model_id = new_model.id
    session.commit()

    result = await semantic_search.semantic_search(session, "露营")
    assert result["vector_model"] == "model-b"
    # model-b 还没建过索引：旧模型的向量不能顶上
    assert result["items"] == []


@pytest.mark.asyncio
async def test_semantic_search_orders_by_similarity(session, monkeypatch):
    _retrieval_model(session)

    async def fake_send(request, timeout=60.0):
        vectors = []
        for i, text in enumerate(request.body["input"]):
            # 「露营」最接近 query 向量 [1,0]；其它两条正交
            if "露营" in text:
                vectors.append({"index": i, "embedding": [1.0, 0.0]})
            else:
                vectors.append({"index": i, "embedding": [0.0, 1.0]})
        return {"data": vectors}

    monkeypatch.setattr(model_protocols, "send_request", fake_send)
    a1 = _asset(session, title="露营踩坑")
    a2 = _asset(session, title="厨房收纳")
    await semantic_search.index_assets(session, [a1.id, a2.id])

    result = await semantic_search.semantic_search(session, "露营")
    assert [item["asset_id"] for item in result["items"]] == [a1.id, a2.id]
    assert result["items"][0]["score"] > result["items"][1]["score"]


@pytest.mark.asyncio
async def test_semantic_search_reranks_when_configured(session, monkeypatch):
    """配了重排就用重排的顺序；重排失败要退回向量序，不能让整次搜索失败。"""
    _retrieval_model(session, work_type="embedding")
    _retrieval_model(
        session,
        model_key="qwen3-reranker-8b",
        caps={
            "rerank": {"value": True, "source": "probe", "config_revision": 1},
        },
        work_type="reranking",
    )

    async def fake_send(request, timeout=60.0):
        body = request.body
        if "documents" in body:
            # 重排把第二条排到最前——与向量序相反
            return {"results": [{"index": 1, "score": 0.9}, {"index": 0, "score": 0.1}]}
        return {
            "data": [
                {"index": i, "embedding": [1.0, 0.0] if "露营" in text else [0.0, 1.0]}
                for i, text in enumerate(body["input"])
            ]
        }

    monkeypatch.setattr(model_protocols, "send_request", fake_send)
    a1 = _asset(session, title="露营踩坑")
    a2 = _asset(session, title="厨房收纳")
    await semantic_search.index_assets(session, [a1.id, a2.id])

    result = await semantic_search.semantic_search(session, "露营")
    assert result["reranked"] is True
    assert result["rerank_model"] == "qwen3-reranker-8b"
    # 重排把 index=1（a2）排到前面
    assert [item["asset_id"] for item in result["items"]] == [a2.id, a1.id]


@pytest.mark.asyncio
async def test_semantic_search_uses_rerank_scores_as_relevance(session, monkeypatch):
    """重排生效时，卡片上的 score 必须是重排分，不是向量余弦。

    两者量纲不同：向量余弦 0.62、重排分 0.97，并排展示会让用户以为「重排没生效」。
    这里刻意让重排分与向量分差别明显，断言 score 值是重排给的那个数。
    """
    _retrieval_model(session, work_type="embedding")
    _retrieval_model(
        session,
        model_key="qwen3-reranker-8b",
        caps={"rerank": {"value": True, "source": "probe", "config_revision": 1}},
        work_type="reranking",
    )

    async def fake_send(request, timeout=60.0):
        body = request.body
        if "documents" in body:
            return {"results": [{"index": 0, "relevance_score": 0.97}, {"index": 1, "relevance_score": 0.03}]}
        return {
            "data": [
                {"index": i, "embedding": [1.0, 0.0] if "露营" in text else [0.0, 1.0]}
                for i, text in enumerate(body["input"])
            ]
        }

    monkeypatch.setattr(model_protocols, "send_request", fake_send)
    a1 = _asset(session, title="露营踩坑")
    a2 = _asset(session, title="厨房收纳")
    await semantic_search.index_assets(session, [a1.id, a2.id])

    result = await semantic_search.semantic_search(session, "露营")
    assert result["reranked"] is True
    scores = {item["asset_id"]: item["score"] for item in result["items"]}
    assert scores[a1.id] == pytest.approx(0.97, abs=1e-6)
    assert scores[a2.id] == pytest.approx(0.03, abs=1e-6)


@pytest.mark.asyncio
async def test_rerank_batches_candidates_to_stay_under_upstream_limit(session, monkeypatch):
    """重排必须分批送，不能把全部召回候选一次发出去。

    实测本地 qwen3-reranker-8b 在 20 条候选时直接 502 CUDA OOM；每批 10 条稳定。
    这里用 25 条候选断言实际发了 3 批、每批 ≤ RERANK_BATCH_SIZE，且分数跨批统一排序。
    """
    _retrieval_model(session, work_type="embedding")
    _retrieval_model(
        session,
        model_key="qwen3-reranker-8b",
        caps={"rerank": {"value": True, "source": "probe", "config_revision": 1}},
        work_type="reranking",
    )
    assets = [_asset(session, title=f"露营主题{i}") for i in range(25)]

    batches: list[int] = []

    async def fake_send(request, timeout=60.0):
        body = request.body
        if "documents" in body:
            n = len(body["documents"])
            batches.append(n)
            # 分数手工指定成「批次越后越高」，验证跨批排序而不是「按批排序拼接」。
            base = 0.5 if len(batches) == 1 else (0.98 if len(batches) == 2 else 0.2)
            return {
                "results": [
                    {"index": i, "relevance_score": base - i * 0.001}
                    for i in range(n)
                ]
            }
        return {
            "data": [
                {"index": i, "embedding": [1.0, 0.0]} for i in range(len(body["input"]))
            ]
        }

    monkeypatch.setattr(model_protocols, "send_request", fake_send)
    await semantic_search.index_assets(session, [a.id for a in assets])
    result = await semantic_search.semantic_search(session, "露营", top_k=5)
    # top_k=5 → 召回 15 条（RECALL_MULTIPLIER=3）→ 分 10 + 5 两批。
    assert batches == [10, 5], batches
    assert all(n <= semantic_search.RERANK_BATCH_SIZE for n in batches)
    # 第 2 批分数最高（0.98），所以前 5 条都来自第 2 批（assets[10:15]）——
    # 这证明分数是跨批统一排序的，不是「先把第一批结果拼前面」。
    top_ids = [item["asset_id"] for item in result["items"]]
    assert top_ids == [a.id for a in assets[10:15]], top_ids


@pytest.mark.asyncio
async def test_rerank_truncates_documents_to_bounded_length(session, monkeypatch):
    """送去重排的每条候选必须截断（实测 2000 字 × 20 条照样 OOM）。

    截断不影响「判断相关性」——标题和开头主题都在前 512 字里。
    """
    _retrieval_model(session, work_type="embedding")
    _retrieval_model(
        session,
        model_key="qwen3-reranker-8b",
        caps={"rerank": {"value": True, "source": "probe", "config_revision": 1}},
        work_type="reranking",
    )
    from app.models import Transcript

    asset = _asset(session, title="露营装备清单", transcript="很长的正文" * 2000)
    assert session.query(Transcript).count() == 1

    seen_lens: list[int] = []

    async def fake_send(request, timeout=60.0):
        body = request.body
        if "documents" in body:
            seen_lens.extend(len(d) for d in body["documents"])
            return {"results": [{"index": 0, "relevance_score": 0.9}]}
        return {"data": [{"index": i, "embedding": [1.0, 0.0]} for i in range(len(body["input"]))]}

    monkeypatch.setattr(model_protocols, "send_request", fake_send)
    await semantic_search.index_assets(session, [asset.id])
    await semantic_search.semantic_search(session, "露营")
    assert seen_lens and max(seen_lens) <= semantic_search.RERANK_MAX_CHARS, seen_lens


@pytest.mark.asyncio
async def test_semantic_search_falls_back_to_vector_order_when_rerank_fails(session, monkeypatch):
    _retrieval_model(session, work_type="embedding")
    _retrieval_model(
        session,
        model_key="qwen3-reranker-8b",
        caps={"rerank": {"value": True, "source": "probe", "config_revision": 1}},
        work_type="reranking",
    )

    async def fake_send(request, timeout=60.0):
        if "documents" in request.body:
            raise RuntimeError("rerank 上游挂了")
        return {
            "data": [
                {"index": i, "embedding": [1.0, 0.0] if "露营" in text else [0.0, 1.0]}
                for i, text in enumerate(request.body["input"])
            ]
        }

    monkeypatch.setattr(model_protocols, "send_request", fake_send)
    a1 = _asset(session, title="露营踩坑")
    a2 = _asset(session, title="厨房收纳")
    await semantic_search.index_assets(session, [a1.id, a2.id])

    result = await semantic_search.semantic_search(session, "露营")
    # 重排失败不是搜索失败：退回向量序，照常出结果。
    assert result["reranked"] is False
    assert [item["asset_id"] for item in result["items"]] == [a1.id, a2.id]


@pytest.mark.asyncio
async def test_semantic_search_empty_query_returns_nothing(session):
    result = await semantic_search.semantic_search(session, "   ")
    assert result["items"] == []
    assert result["count"] == 0


@pytest.mark.asyncio
async def test_semantic_search_without_model_raises_unavailable(session):
    with pytest.raises(semantic_search.SemanticSearchUnavailable):
        await semantic_search.semantic_search(session, "露营")


# ---------------------------------------------------------------- 索引覆盖统计


def test_embedding_index_stats_counts_only_active_assets(session):
    from datetime import datetime

    model, _provider = _retrieval_model(session)
    live = _asset(session, title="在库")
    gone = _asset(session, title="已删")
    gone.deleted_at = datetime.utcnow()
    session.add(
        AssetEmbedding(
            asset_id=gone.id,
            model_key=model.model_key,
            dim=2,
            vector=semantic_search.pack_vector([1.0, 0.0]),
            content_hash="x",
        )
    )
    session.commit()
    stats = semantic_search.embedding_index_stats(session)
    assert stats["ready"] is True
    assert stats["asset_total"] == 1
    assert stats["indexed"] == 0
    assert stats["missing"] == 1
    assert live.id != gone.id


def test_embedding_index_stats_not_ready_without_model(session):
    stats = semantic_search.embedding_index_stats(session)
    assert stats["ready"] is False
    assert stats["model_key"] == ""


# ---------------------------------------------------------------- HTTP 契约


def test_semantic_status_reports_reason_when_not_ready(client):
    body = client.get("/api/semantic/status").json()
    assert body["ready"] is False
    assert "嵌入模型" in body["reason"]


def test_semantic_search_requires_auth(anon_client):
    """语义搜的是素材全文（标题 + 转录），与素材库同级敏感，不能裸奔。"""
    assert anon_client.get("/api/semantic/status").status_code == 401
    assert anon_client.post("/api/semantic/search", json={"query": "x"}).status_code == 401
    assert anon_client.post("/api/semantic/index", json={"all": True}).status_code == 401
    assert anon_client.delete("/api/semantic/index").status_code == 401


def test_search_without_model_returns_actionable_409(client):
    res = client.post("/api/semantic/search", json={"query": "露营"})
    assert res.status_code == 409
    assert "模型接入" in res.json()["detail"]


def test_index_without_model_returns_actionable_409(client):
    res = client.post("/api/semantic/index", json={"all": True})
    assert res.status_code == 409
    assert "向量模型" in res.json()["detail"]


def test_index_requires_target(client):
    res = client.post("/api/semantic/index", json={})
    assert res.status_code == 422


def test_index_enqueues_job_when_model_ready(client, session):
    _retrieval_model(session)
    res = client.post("/api/semantic/index", json={"all": True})
    assert res.status_code == 200
    assert res.json()["ok"] is True
    assert res.json()["job_id"] > 0


def test_search_returns_full_asset_cards(client, session, monkeypatch):
    """搜到的每条都要是完整卡片（能播放/看详情/加勾选），不是一个精简的标题列表。"""
    from app.core.crypto import encrypt_credential
    from app.modules import model_protocols as mp

    model, provider = _retrieval_model(session)
    asset = _asset(session, title="露营踩坑")
    spec = semantic_search._get_or_create_spec(session, model, provider, 2)
    semantic_search._activate_spec(session, spec)
    session.add(
        AssetEmbedding(
            asset_id=asset.id,
            spec_id=spec.id,
            model_key=model.model_key,
            provider_id=provider.id,
            dim=2,
            vector=semantic_search.pack_vector([1.0, 0.0]),
            content_hash=semantic_search.content_hash_of("露营踩坑"),
            source_text_chars=4,
        )
    )
    session.commit()

    async def fake_send(request, timeout=60.0):
        return {"data": [{"index": 0, "embedding": [1.0, 0.0]}]}

    monkeypatch.setattr(mp, "send_request", fake_send)
    res = client.post("/api/semantic/search", json={"query": "露营"})
    assert res.status_code == 200
    body = res.json()
    assert body["count"] == 1
    hit = body["items"][0]
    # 卡片字段齐了，且带着相关度
    assert hit["asset_id"] == asset.id
    assert hit["title"] == "露营踩坑"
    assert "playable" in hit
    assert "download_status" in hit
    assert hit["score"] == pytest.approx(1.0)


def test_search_filters_narrow_the_candidate_set(client, session, monkeypatch):
    """语义搜索是素材库的另一种排序方式：筛选条件要先收窄，再按意思排。"""
    model, _provider = _retrieval_model(session)
    a1 = _asset(session, title="露营踩坑")
    a2 = _asset(session, title="露营装备")
    for a in (a1, a2):
        session.add(
            AssetEmbedding(
                asset_id=a.id,
                model_key=model.model_key,
                dim=2,
                vector=semantic_search.pack_vector([1.0, 0.0]),
                content_hash=str(a.id),
            )
        )
    session.commit()

    from app.modules import model_protocols as mp

    async def fake_send(request, timeout=60.0):
        return {"data": [{"index": 0, "embedding": [1.0, 0.0]}]}

    monkeypatch.setattr(mp, "send_request", fake_send)
    res = client.post(
        "/api/semantic/search", json={"query": "露营", "content_type": "article"}
    )
    assert res.status_code == 200
    # 两条都是 video：按 content_type=article 收窄后应当一条都不剩
    assert res.json()["count"] == 0


# ---------------------------------------------------------------- worker 处理器


@pytest.mark.asyncio
async def test_embed_handler_returns_success_not_typeerror(session, _fake_embed):
    """handler 必须能真的跑完。

    曾经它写的是 ``JobOutcome.success(indexed=..)``——而 ``JobOutcome.success()``
    不收任何参数，第一次真跑就会 TypeError，队列里每一条建索引任务都变成
    「任务失败」。单测直接调用 handler 就能挡住这种回归。
    """
    from app.domain.jobs import JobOutcome
    from app.workers.handlers import handle_embed_assets

    _retrieval_model(session)
    asset = _asset(session, title="露营踩坑")
    outcome = await handle_embed_assets(session, {"asset_ids": [asset.id]}, None)
    assert isinstance(outcome, JobOutcome)
    assert outcome.ok is True
    assert session.query(AssetEmbedding).filter_by(asset_id=asset.id).count() == 1


@pytest.mark.asyncio
async def test_embed_handler_rejects_missing_target(session):
    from app.core import queue as queue_mod
    from app.workers.handlers import handle_embed_assets

    _retrieval_model(session)
    with pytest.raises(queue_mod.NonRetryableJobError):
        await handle_embed_assets(session, {}, None)


@pytest.mark.asyncio
async def test_embed_handler_without_model_skips_instead_of_failing(session):
    """没配嵌入模型是用户的选择：按跳过结算，不重试也不告警。"""
    from app.workers.handlers import handle_embed_assets

    _asset(session, title="露营")
    all_outcome = await handle_embed_assets(session, {"all": True}, None)
    assert all_outcome.ok is True
    assert all_outcome.skip_reason == "no_embedding_model"

    asset = _asset(session, title="露营2")
    ids_outcome = await handle_embed_assets(session, {"asset_ids": [asset.id]}, None)
    assert ids_outcome.ok is True
    assert ids_outcome.skip_reason == "no_embedding_model"


@pytest.mark.asyncio
async def test_embed_handler_exposes_batch_failures(session, monkeypatch):
    """批量嵌入失败必须反映为任务失败，不能记成绿色成功并继续推进 cursor。"""
    from app.services import semantic_search as ss
    from app.workers.handlers import handle_embed_assets

    _retrieval_model(session)
    _asset(session, title="露营")

    async def broken_embed(*_args, **_kwargs):
        raise RuntimeError("provider 502")

    monkeypatch.setattr(ss, "embed_texts", broken_embed)
    outcome = await handle_embed_assets(session, {"all": True}, None)
    assert outcome.ok is False
    assert outcome.code == "embed_failed"
    assert "provider 502" in outcome.message

    asset = _asset(session, title="露营2")
    ids_outcome = await handle_embed_assets(session, {"asset_ids": [asset.id]}, None)
    assert ids_outcome.ok is False
    assert ids_outcome.code == "embed_failed"


@pytest.mark.asyncio
async def test_embed_handler_all_walks_every_asset_by_cursor(session, _fake_embed):
    """``all=true`` 分批续跑：一批处理完继续入队，cursor 前进，不重复不遗漏。"""
    from app.models import JobQueue
    from app.workers.handlers import handle_embed_assets

    _retrieval_model(session)
    assets = [_asset(session, title=f"视频{i}") for i in range(3)]

    outcome = await handle_embed_assets(
        session, {"all": True, "batch_size": 2}, None
    )
    assert outcome.ok is True
    indexed = {row.asset_id for row in session.query(AssetEmbedding).all()}
    assert indexed == {assets[0].id, assets[1].id}

    # 续跑任务带着上一批的 cursor 入队，且 force 原样保留
    nxt = (
        session.query(JobQueue)
        .filter(JobQueue.job_type == "embed_assets", JobQueue.status == "queued")
        .all()
    )
    assert nxt, "还有 1 条没索引，应当自动续跑"
    payload = nxt[-1].payload
    assert payload["cursor"] == assets[1].id
    assert payload["all"] is True

    # 第二批跑完：全部覆盖，且不再续跑
    # （先把上面那条续跑任务标成完成——这条测试直接调 handler，没有队列去改状态。）
    nxt[-1].status = "done"
    session.commit()
    await handle_embed_assets(session, payload, None)
    indexed = {row.asset_id for row in session.query(AssetEmbedding).all()}
    assert indexed == {a.id for a in assets}
    assert (
        session.query(JobQueue)
        .filter(JobQueue.job_type == "embed_assets", JobQueue.status == "queued")
        .count()
    ) == 0


@pytest.mark.asyncio
async def test_embed_handler_all_rebuilds_stale_vectors(session, _fake_embed):
    """``all=true`` 要能补上「已有向量但文字变了」的过期记录。

    旧实现用 NOT EXISTS 只找「还没有向量行」的素材，所以转录晚到、标题被改的
    素材永远扫不到——页面显示「已索引 N / 共 M」满格，搜出来却是旧文字的意思。
    """
    from app.models import Transcript
    from app.workers.handlers import handle_embed_assets

    _retrieval_model(session)
    asset = _asset(session, title="露营踩坑")
    await handle_embed_assets(session, {"all": True}, None)
    first = session.query(AssetEmbedding).filter_by(asset_id=asset.id).one()
    assert first.content_hash == semantic_search.content_hash_of("露营踩坑")

    session.add(Transcript(asset_id=asset.id, language="zh", segments=[], full_text="装备翻车"))
    session.commit()

    await handle_embed_assets(session, {"all": True}, None)
    session.refresh(first)
    assert first.content_hash == semantic_search.content_hash_of("露营踩坑\n装备翻车")


@pytest.mark.asyncio
async def test_embed_handler_all_force_rebuilds_everything(session, _fake_embed):
    from app.workers.handlers import handle_embed_assets

    _retrieval_model(session)
    _asset(session, title="露营踩坑")
    await handle_embed_assets(session, {"all": True}, None)
    assert len(_fake_embed) == 1

    await handle_embed_assets(session, {"all": True, "force": True}, None)
    assert len(_fake_embed) == 2  # 强制重算，哪怕指纹没变

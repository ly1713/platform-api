"""语义检索：把素材的文字变成向量，按「意思」查找。

## 为什么要有这个模块

素材库原本只能按字面筛选（平台/分类/状态/排序）。用户想找「讲露营但踩坑了」
这类内容时，标题里没有这些字就搜不到。嵌入模型（embedding）能把一段文字压成
一个向量，两段话意思接近、向量就接近，于是「按意思找」变成「找最近的向量」。

重排（rerank）是第二步：向量召回给出 30 条候选，重排模型再把「查询 + 每条候选」
成对读一遍重新打分。它比向量准，但贵且慢，所以只在用户配了它的时候做二审。

## 两条硬约束

1. **不同模型的向量不可比。** 每个模型的向量空间是独立训练出来的，把 A 模型
   和 B 模型的向量放在一起算余弦，结果看起来有数、实际全是噪声——这比报错更
   糟。所以 ``asset_embedding`` 按 ``(asset_id, model_key)`` 唯一，查询只按当前
   选定的那一个模型取向量，绝不混用。

2. **文字变了，向量就过期。** 转录可能比标题后到，标题也可能在重新同步时被改。
   这里存 ``content_hash``（建索引时那份文字的指纹），查询前按当前文字重算一遍，
   不等就说明过期。用户不需要知道「重建索引」这个概念，它自己会修正。

## 为什么没有 pgvector

见 ``models.AssetEmbedding`` 的注释：双后端（PG + SQLite）没有共同的向量扩展。
在这个量级（实测 9266 条）下暴力算余弦是毫秒级，够用，而且桌面版不用另装东西。
"""  # noqa: D400

from __future__ import annotations

import hashlib
import json
import math
import struct
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models import (
    AiModel,
    AiProvider,
    AssetEmbedding,
    ContentItem,
    EmbeddingSpec,
    MediaAsset,
    SystemSetting,
    Transcript,
)
from app.services import queries


# 一次请求最多送几段文字。各家的上限不同（OpenAI 2048、多数国产 25 上下），
# 取 16 是保守值：再大容易在上游撞 400，而且单批失败会连累整批素材。
EMBED_BATCH_SIZE = 16
# 送进嵌入模型的正文上限。一条 18 分钟口播的转录是 2 万字，全送既慢又贵，
# 而且超长文本的向量会被"平均"到失焦——头 2000 字已经覆盖标题钩子和开头主题。
EMBED_MAX_CHARS = 2000
# 向量召回后默认返回多少条。
DEFAULT_TOP_K = 20
# 单次上游请求的超时。比对话用的 60 秒宽：嵌入/重排端点常常在「模型冷启动」
# 时首请求要拉权重（实测本地 qwen3-reranker-8b 首请求 58 秒，随后 0.8 秒），
# 掐在 60 秒会让重建索引的第一批直接失败、且看起来像「模型坏了」。
REQUEST_TIMEOUT_SECONDS = 120.0
# 召回阶段先粗取多少条候选再交给重排。比 top_k 大，否则重排没有可挑的余地。
RECALL_MULTIPLIER = 3
# 但召回上限不能跟着 top_k 无限放大：素材库页一次取一页 60 条，3 倍就是 180 条
# 候选、18 次重排请求。重排按候选计费也按 token 计费，120 条足够给出「重排二审」
# 的余地，又不会让一次搜索变成二十次上游调用。
RECALL_MAX = 120
# 重排一次最多送几条候选。**不能一次把 60 条全送上去**：重排模型把每条候选的
# 「查询+文档」展开成 token 序列，几十条一起送会把上游显存打满（实测本地
# qwen3-reranker-8b 在 12GB 卡上剩余 100MB 时，20 条就直接 502 CUDA OOM）。
# 分成每批 10 条 + 每条截断到 512 字，50 条稳定 7 秒、零失败。
RERANK_BATCH_SIZE = 10
# 送去重排的每条候选最多读多少字。重排模型的输入是「查询 + 文档」成对展开，
# 文档越长 token 越多、显存越紧；前 512 字已经覆盖标题与开头主题，足够判断相关。
RERANK_MAX_CHARS = 512
# 当前激活的嵌入规格（provider + model_key + dimensions）存在 SystemSetting。
ACTIVE_SPEC_KEY = "semantic.active_embedding_spec"


class SemanticSearchUnavailable(RuntimeError):
    """语义检索没有配置好的模型。调用方应据此返回可执行的提示，而不是 500。"""


@dataclass
class EmbeddingIndexResult:
    """一次建索引的结果，供接口/页面显示进度与原因。"""

    indexed: int = 0
    skipped: int = 0
    failed: int = 0
    # 失败原因按「一句话 → 条数」聚合：逐条上报会把页面刷成一片红，
    # 而真实原因通常只有一个（比如整批 400）。
    errors: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "indexed": self.indexed,
            "skipped": self.skipped,
            "failed": self.failed,
            "errors": dict(self.errors),
        }


def embed_source_text(db: Session, asset: MediaAsset, content: ContentItem | None = None) -> str:
    """一条素材用于向量化的文字：标题 + 转录（有的话）。

    为什么把标题拼在前面而不是只用转录：转录缺失时（没配转录、或素材是文章）
    标题是唯一的内容信号；转录存在时标题仍然重要——它是作者自己写的概括，
    比开头几句口头禅更能代表这条素材讲什么。
    """
    content = content or db.get(ContentItem, asset.content_id)
    title = (content.title or "").strip() if content is not None else ""
    transcript = db.scalar(select(Transcript).where(Transcript.asset_id == asset.id))
    body = (transcript.full_text or "").strip() if transcript is not None else ""
    parts = [part for part in (title, body) if part]
    return "\n".join(parts)


def content_hash_of(text: str) -> str:
    """文字指纹。用来判定「这条向量是不是该重建了」。"""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def pack_vector(values: list[float]) -> bytes:
    """float32 小端序打包。定长、可零拷贝还原，比 JSON 数组省一个数量级。"""
    return struct.pack(f"<{len(values)}f", *values)


def unpack_vector(blob: bytes, dim: int) -> list[float]:
    """还原向量；长度对不上就抛错，而不是悄悄截断。"""
    if dim <= 0:
        raise ValueError("向量维度必须是正数")
    expected = dim * 4
    if len(blob) != expected:
        raise ValueError(f"向量字节数不符：期望 {expected}，实际 {len(blob)}")
    return list(struct.unpack(f"<{dim}f", blob))


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """余弦相似度。维度不等返回 0（调用方本不该混维度，但别因此崩掉）。

    不用 numpy：这个函数的调用点在「遍历候选集合」的内层，纯 Python 版在
    9k 条 × 1024 维下约 0.4 秒——慢但可接受，而 numpy 只在 transcribe 这个
    可选依赖里。真到了需要它的时候（素材量翻十倍），换成一次矩阵乘法即可，
    这里的接口不用变。
    """
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b):
        dot += x * y
        norm_a += x * x
        norm_b += y * y
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


def resolve_retrieval_model(db: Session, work_type: str) -> tuple[AiModel, AiProvider] | None:
    """取当前分配给 ``embedding`` / ``reranking`` 的可用模型。

    与 ``ModelAccessService`` 的解析共用同一份分配表，但**不走** ``call_with_fallback``
    ——那条路径是为「对话请求 + 解析 choices」设计的，而这里的请求体与响应结构
    完全不同（见 ``model_protocols.embeddings_request``）。复用它的分配语义，
    不复用它的传输语义。
    """
    from app.services.model_access_service import capabilities_of, resolve_assignment

    assignment = resolve_assignment(db, work_type)
    if assignment is None:
        return None
    needed = "embedding" if work_type == "embedding" else "rerank"
    for model_id in (assignment.primary_model_id, assignment.fallback_model_id):
        if model_id is None:
            continue
        model = db.get(AiModel, model_id)
        if model is None or not model.enabled:
            continue
        provider = db.get(AiProvider, model.provider_id)
        if provider is None or not provider.enabled:
            continue
        caps = capabilities_of(model, provider)
        if bool((caps.get(needed) or {}).get("value")):
            return model, provider
    return None


def embedding_ready(db: Session) -> bool:
    """语义检索此刻能不能用：有可用的向量模型分配。"""
    return resolve_retrieval_model(db, "embedding") is not None


async def embed_texts(
    db: Session,
    texts: list[str],
    *,
    model: AiModel | None = None,
    provider: AiProvider | None = None,
) -> list[list[float]]:
    """把若干段文字变成向量。未配置时抛 ``SemanticSearchUnavailable``。

    分批发送（``EMBED_BATCH_SIZE``）：一次送十几条比一条一发省掉绝大部分往返
    开销，又不至于大到撞上游单请求上限。
    """
    from app.core.crypto import decrypt_credential
    from app.modules import model_protocols

    if model is None or provider is None:
        resolved = resolve_retrieval_model(db, "embedding")
        if resolved is None:
            raise SemanticSearchUnavailable(
                "没有可用的向量模型：请到「模型接入 → 工作分配」给「语义检索」指定一个嵌入模型"
            )
        model, provider = resolved

    api_key = ""
    if provider.api_key_encrypted:
        api_key = str(decrypt_credential(provider.api_key_encrypted).get("api_key") or "")
    protocol = model_protocols.resolve_protocol(model, provider)

    vectors: list[list[float]] = []
    for start in range(0, len(texts), EMBED_BATCH_SIZE):
        batch = texts[start : start + EMBED_BATCH_SIZE]
        request = model_protocols.embeddings_request(
            provider, model.model_key, batch, api_key=api_key, protocol=protocol
        )
        raw = await model_protocols.send_request(request, timeout=REQUEST_TIMEOUT_SECONDS)
        chunk = model_protocols.parse_embeddings_response(raw)
        if len(chunk) != len(batch):
            raise model_protocols.SchemaMismatchError(
                f"向量条数不符：送了 {len(batch)} 段，回来 {len(chunk)} 条"
            )
        vectors.extend(chunk)
    return vectors


def _spec_for_model(
    db: Session, model: AiModel, provider: AiProvider
) -> EmbeddingSpec | None:
    return db.scalar(
        select(EmbeddingSpec)
        .where(
            EmbeddingSpec.provider_id == provider.id,
            EmbeddingSpec.model_key == model.model_key,
        )
        .order_by(EmbeddingSpec.id.desc())
        .limit(1)
    )


def get_active_spec(
    db: Session, model: AiModel, provider: AiProvider
) -> EmbeddingSpec | None:
    """当前激活的嵌入规格；缺失或指向别的模型时退回该模型最新规格。

    设置里的 spec 与当前解析出的模型不一致（用户刚换了模型）时**不能**继续
    用旧 spec 的向量：它们属于另一个向量空间，返回 None/新模型的 spec 才是
    「还没有索引」的诚实表达。
    """
    setting = db.get(SystemSetting, ACTIVE_SPEC_KEY)
    if setting is not None and setting.value:
        try:
            spec_id = int(json.loads(setting.value).get("spec_id"))
        except (ValueError, TypeError, AttributeError, json.JSONDecodeError):
            spec_id = None
        if spec_id is not None:
            spec = db.get(EmbeddingSpec, spec_id)
            if (
                spec is not None
                and spec.provider_id == provider.id
                and spec.model_key == model.model_key
            ):
                return spec
    return _spec_for_model(db, model, provider)


def _get_or_create_spec(
    db: Session, model: AiModel, provider: AiProvider, dimensions: int
) -> EmbeddingSpec:
    existing = db.scalar(
        select(EmbeddingSpec).where(
            EmbeddingSpec.provider_id == provider.id,
            EmbeddingSpec.model_key == model.model_key,
            EmbeddingSpec.dimensions == dimensions,
        )
    )
    if existing is not None:
        return existing
    from app.core import db_ops

    db_ops.upsert(
        db,
        EmbeddingSpec,
        {
            "provider_id": provider.id,
            "model_key": model.model_key,
            "dimensions": dimensions,
            "created_at": datetime.utcnow(),
        },
        conflict_on=["provider_id", "model_key", "dimensions"],
        update=None,
    )
    spec = db.scalar(
        select(EmbeddingSpec).where(
            EmbeddingSpec.provider_id == provider.id,
            EmbeddingSpec.model_key == model.model_key,
            EmbeddingSpec.dimensions == dimensions,
        )
    )
    if spec is None:
        raise RuntimeError("无法创建嵌入规格")
    return spec


def _activate_spec(db: Session, spec: EmbeddingSpec) -> None:
    from app.core import db_ops

    db_ops.upsert(
        db,
        SystemSetting,
        {
            "key": ACTIVE_SPEC_KEY,
            "value": json.dumps({"spec_id": spec.id}),
            "updated_at": datetime.utcnow(),
        },
        conflict_on=["key"],
        update=["value", "updated_at"],
    )


def enqueue_full_reindex(db: Session) -> bool:
    """排一个全量重建索引任务（未提交；队列去重吸收重复触发）。"""
    if resolve_retrieval_model(db, "embedding") is None:
        return False
    from app.core import queue as queue_mod

    queue_mod.enqueue(
        db,
        "embed_assets",
        {"all": True, "force": False},
        priority=200,
        commit=False,
    )
    return True


async def index_assets(
    db: Session,
    asset_ids: list[int],
    *,
    force: bool = False,
) -> EmbeddingIndexResult:
    """为指定素材建立/刷新向量。

    ``force=False`` 时跳过「同一规格下文字没变」的素材。跳过条件必须同时满足
    ``spec_id == 当前激活规格`` 且 ``dim == 规格维度`` 且 ``content_hash`` 相等；
    旧规格的向量永远不算已索引。
    """
    result = EmbeddingIndexResult()
    ids = [int(aid) for aid in dict.fromkeys(asset_ids or [])]
    if not ids:
        return result

    resolved = resolve_retrieval_model(db, "embedding")
    if resolved is None:
        raise SemanticSearchUnavailable(
            "没有可用的向量模型：请到「模型接入 → 工作分配」给「语义检索」指定一个嵌入模型"
        )
    model, provider = resolved

    bundle = queries.load_assets_bundle(db, ids, include_deleted=True)
    active = get_active_spec(db, model, provider)
    existing: dict[int, AssetEmbedding] = {}
    if active is not None:
        existing = {
            row.asset_id: row
            for row in db.scalars(
                select(AssetEmbedding).where(
                    AssetEmbedding.asset_id.in_(ids),
                    AssetEmbedding.spec_id == active.id,
                    AssetEmbedding.dim == active.dimensions,
                )
            ).all()
        }

    pending: list[tuple[MediaAsset, str, str]] = []
    for asset_id in ids:
        item = bundle.get(asset_id)
        if item is None or item.asset.deleted_at is not None:
            result.skipped += 1
            continue
        text = item.source_text
        if not text.strip():
            # 没有标题也没有转录：没东西可向量化。
            result.skipped += 1
            continue
        digest = content_hash_of(text)
        current = existing.get(asset_id)
        if not force and current is not None and current.content_hash == digest:
            result.skipped += 1
            continue
        pending.append((item.asset, text, digest))

    for start in range(0, len(pending), EMBED_BATCH_SIZE):
        batch = pending[start : start + EMBED_BATCH_SIZE]
        texts = [text[:EMBED_MAX_CHARS] for _asset, text, _digest in batch]
        try:
            vectors = await embed_texts(db, texts, model=model, provider=provider)
        except Exception as exc:  # noqa: BLE001 整批失败要如实归因
            reason = str(exc)[:200] or type(exc).__name__
            result.failed += len(batch)
            result.errors[reason] = result.errors.get(reason, 0) + len(batch)
            continue
        if (
            not vectors
            or any(not isinstance(v, (list, tuple)) or not v for v in vectors)
            or len({len(v) for v in vectors}) != 1
        ):
            reason = "向量维度异常：同批向量为空或维度不一致"
            result.failed += len(batch)
            result.errors[reason] = result.errors.get(reason, 0) + len(batch)
            continue
        dim = len(vectors[0])
        spec = _get_or_create_spec(db, model, provider, dim)
        _activate_spec(db, spec)
        for (asset, text, digest), vector in zip(batch, vectors):
            _upsert_embedding(
                db,
                asset_id=asset.id,
                spec=spec,
                model=model,
                provider=provider,
                vector=vector,
                digest=digest,
                text_chars=min(len(text), EMBED_MAX_CHARS),
            )
            result.indexed += 1
        db.commit()
    return result


def _upsert_embedding(
    db: Session,
    *,
    asset_id: int,
    spec: EmbeddingSpec,
    model: AiModel,
    provider: AiProvider,
    vector: list[float],
    digest: str,
    text_chars: int,
) -> None:
    """写入或更新一条向量。按 ``(asset_id, spec_id)`` 原生 upsert，消除先查后插竞态。"""
    from app.core import db_ops

    now = datetime.utcnow()
    db_ops.upsert(
        db,
        AssetEmbedding,
        {
            "asset_id": asset_id,
            "spec_id": spec.id,
            "model_key": model.model_key,
            "provider_id": provider.id,
            "dim": len(vector),
            "vector": pack_vector(vector),
            "content_hash": digest,
            "source_text_chars": text_chars,
            "created_at": now,
            "updated_at": now,
        },
        conflict_on=["asset_id", "spec_id"],
        update=[
            "model_key",
            "provider_id",
            "dim",
            "vector",
            "content_hash",
            "source_text_chars",
            "updated_at",
        ],
    )


async def semantic_search(
    db: Session,
    query: str,
    *,
    top_k: int = DEFAULT_TOP_K,
    candidates: list[int] | None = None,
) -> dict:
    """按意思搜索素材（同规格向量召回 → 可选重排）。

    查询前先解析当前激活规格并用 query 向量的维度校验：维度对不上或没有规格时
    直接返回空结果并标 ``needs_rebuild``，再排一次全量重建——绝不把不同维度的
    向量按 0 分混排展示。命中前还会比对当前文字指纹，过期向量不入结果并排队重建。
    """
    query = (query or "").strip()
    if not query:
        return {
            "items": [],
            "count": 0,
            "reranked": False,
            "vector_model": "",
            "rerank_model": "",
            "needs_rebuild": False,
        }

    resolved = resolve_retrieval_model(db, "embedding")
    if resolved is None:
        raise SemanticSearchUnavailable(
            "没有可用的向量模型：请到「模型接入 → 工作分配」给「语义检索」指定一个嵌入模型"
        )
    model, provider = resolved
    query_vector = (await embed_texts(db, [query], model=model, provider=provider))[0]
    query_dim = len(query_vector) if isinstance(query_vector, (list, tuple)) else 0

    active = get_active_spec(db, model, provider)
    if query_dim <= 0 or active is None or active.dimensions != query_dim:
        # 模型换了供应商/维度，或还没有任何规格：按实际维度建立/激活规格，
        # 旧规格的行自然失效；有素材时自动排队重建，用户不需要手动清库。
        if query_dim > 0:
            spec = _get_or_create_spec(db, model, provider, query_dim)
            _activate_spec(db, spec)
        has_assets = bool(
            db.scalar(
                select(func.count())
                .select_from(MediaAsset)
                .where(MediaAsset.deleted_at.is_(None))
            )
            or 0
        )
        if has_assets:
            enqueue_full_reindex(db)
        db.commit()
        return {
            "items": [],
            "count": 0,
            "reranked": False,
            "vector_model": model.model_key,
            "rerank_model": "",
            "needs_rebuild": True,
        }

    stmt = (
        select(AssetEmbedding)
        .join(MediaAsset, MediaAsset.id == AssetEmbedding.asset_id)
        .where(
            AssetEmbedding.spec_id == active.id,
            AssetEmbedding.dim == active.dimensions,
            MediaAsset.deleted_at.is_(None),
        )
    )
    if candidates is not None:
        stmt = stmt.where(AssetEmbedding.asset_id.in_(candidates))
    rows = list(db.scalars(stmt).all())

    bundles = queries.load_assets_bundle(db, [row.asset_id for row in rows])
    fresh: list[AssetEmbedding] = []
    texts: dict[int, str] = {}
    stale_ids: list[int] = []
    for row in rows:
        item = bundles.get(row.asset_id)
        if item is None:
            continue
        text = item.source_text
        if not text.strip():
            continue
        if row.content_hash != content_hash_of(text):
            stale_ids.append(row.asset_id)
            continue
        texts[row.asset_id] = text
        fresh.append(row)

    scored: list[tuple[float, AssetEmbedding]] = []
    for row in fresh:
        try:
            vector = unpack_vector(row.vector, row.dim)
        except ValueError:
            continue
        if len(vector) != query_dim:
            continue
        scored.append((cosine_similarity(query_vector, vector), row))
    scored.sort(key=lambda pair: pair[0], reverse=True)

    recall = min(max(top_k * RECALL_MULTIPLIER, top_k), RECALL_MAX)
    recalled = scored[:recall]

    reranked = False
    rerank_model_key = ""
    rerank_resolved = resolve_retrieval_model(db, "reranking")
    if rerank_resolved is not None and recalled:
        rerank_model, rerank_provider = rerank_resolved
        rerank_model_key = rerank_model.model_key
        try:
            ranked = await _rerank(
                db, query, recalled, rerank_model, rerank_provider, texts=texts
            )
        except Exception:  # noqa: BLE001 重排失败要退回向量序
            ranked = None
        if ranked:
            by_id = {row.asset_id: (score, row) for score, row in recalled}
            recalled = [
                (rerank_score, by_id[asset_id][1])
                for asset_id, rerank_score in ranked
                if asset_id in by_id
            ]
            reranked = True

    items = []
    for score, row in recalled[:top_k]:
        item = bundles.get(row.asset_id)
        if item is None:
            continue
        items.append(
            {
                "asset_id": item.asset.id,
                "content_id": item.asset.content_id,
                "title": item.content.title or "",
                "platform": item.content.platform or "",
                "score": round(float(score), 6),
                "source_text_chars": row.source_text_chars,
            }
        )

    if stale_ids and enqueue_asset_index(db, stale_ids):
        db.commit()
    return {
        "items": items,
        "count": len(items),
        "reranked": reranked,
        "vector_model": model.model_key,
        "rerank_model": rerank_model_key,
        "needs_rebuild": False,
    }


async def _rerank(
    db: Session,
    query: str,
    recalled: list[tuple[float, AssetEmbedding]],
    model: AiModel,
    provider: AiProvider,
    *,
    texts: dict[int, str] | None = None,
) -> list[tuple[int, float]] | None:
    """把候选交给重排模型重新排序，返回 ``[(asset_id, 重排分), ...]`` 按分数降序。

    送去重排的「文档」是每条候选的原始文字（标题 + 转录前 ``RERANK_MAX_CHARS``
    字，截断是为了不把上游显存打满），不是向量——重排模型读的是内容本身。
    """
    from app.core.crypto import decrypt_credential
    from app.modules import model_protocols

    documents: list[str] = []
    asset_ids: list[int] = []
    for _score, row in recalled:
        if texts is not None and row.asset_id in texts:
            documents.append(texts[row.asset_id][:RERANK_MAX_CHARS])
            asset_ids.append(row.asset_id)
            continue
        asset = db.get(MediaAsset, row.asset_id)
        if asset is None:
            continue
        documents.append(embed_source_text(db, asset)[:RERANK_MAX_CHARS])
        asset_ids.append(asset.id)
    if not documents:
        return None

    api_key = ""
    if provider.api_key_encrypted:
        api_key = str(decrypt_credential(provider.api_key_encrypted).get("api_key") or "")
    protocol = model_protocols.resolve_protocol(model, provider)

    # 分批送：每批各自打分，再按分数统一排序。不能一次全送——见 RERANK_BATCH_SIZE
    # 的注释（上游会 502 CUDA OOM）。用「分数」跨批比较，所以每批的 top_n 要给满
    # 这一批的条数，否则被截掉的候选会和「没被打分」混在一起。
    scored: list[tuple[float, int]] = []
    for start in range(0, len(documents), RERANK_BATCH_SIZE):
        batch_docs = documents[start : start + RERANK_BATCH_SIZE]
        batch_ids = asset_ids[start : start + RERANK_BATCH_SIZE]
        request = model_protocols.rerank_request(
            provider,
            model.model_key,
            query,
            batch_docs,
            api_key=api_key,
            protocol=protocol,
            top_n=len(batch_docs),
        )
        raw = await model_protocols.send_request(request, timeout=REQUEST_TIMEOUT_SECONDS)
        for item in model_protocols.parse_rerank_response(raw):
            index = item["index"]
            if 0 <= index < len(batch_ids):
                scored.append((item["score"], batch_ids[index]))
    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [(asset_id, score) for score, asset_id in scored]


def embedding_index_stats(db: Session) -> dict:
    """索引覆盖情况（只统计当前激活规格 + 维度匹配的 live 素材）。"""
    resolved = resolve_retrieval_model(db, "embedding")
    model_key = resolved[0].model_key if resolved else ""
    asset_total = (
        db.scalar(
            select(func.count())
            .select_from(MediaAsset)
            .where(MediaAsset.deleted_at.is_(None))
        )
        or 0
    )
    indexed = 0
    active: EmbeddingSpec | None = None
    if resolved is not None:
        active = get_active_spec(db, resolved[0], resolved[1])
        if active is not None:
            indexed = (
                db.scalar(
                    select(func.count())
                    .select_from(AssetEmbedding)
                    .join(MediaAsset, MediaAsset.id == AssetEmbedding.asset_id)
                    .where(
                        AssetEmbedding.spec_id == active.id,
                        AssetEmbedding.dim == active.dimensions,
                        MediaAsset.deleted_at.is_(None),
                    )
                )
                or 0
            )
    return {
        "model_key": model_key,
        "ready": bool(model_key),
        "asset_total": int(asset_total),
        "indexed": int(indexed),
        "missing": max(int(asset_total) - int(indexed), 0),
        "spec_id": int(active.id) if active is not None else None,
        "dimensions": int(active.dimensions) if active is not None else 0,
        "needs_rebuild": bool(resolved is not None and active is None),
    }


def clear_index(db: Session, model_key: str | None = None) -> int:
    """清掉向量索引（换模型或想彻底重建时用）。返回删除条数。"""
    stmt = delete(AssetEmbedding)
    if model_key:
        stmt = stmt.where(AssetEmbedding.model_key == model_key)
    result = db.execute(stmt)
    db.commit()
    return int(result.rowcount or 0)


def candidate_asset_ids(
    db: Session,
    *,
    platform: str | None = None,
    account_id: int | None = None,
    category: str | None = None,
    content_type: str | None = None,
    transcribe_status: str | None = None,
) -> list[int] | None:
    """把素材库的筛选条件翻译成 asset_id 子集；没有任何筛选时返回 None。

    返回 None 而不是「全部 id」是刻意的：把 9k 个 id 塞进 SQL 的 IN 子句既慢
    又会被数据库的参数上限卡住。没有筛选就是「全库」，直接不加以限制。

    放在 service 而不是路由里，是因为 HTTP（``/api/semantic``）和 MCP
    （``/api/skills/semantic-search``）两条通道都要用同一套筛选语义——两处各写
    一份，迟早一条通道的「只看文章」会变成另一条通道的「什么都返回」。
    """
    if not any(
        (platform, account_id is not None, category, content_type, transcribe_status)
    ):
        return None
    stmt = (
        select(MediaAsset.id)
        .join(ContentItem, MediaAsset.content_id == ContentItem.id)
        .where(MediaAsset.deleted_at.is_(None))
    )
    if platform:
        stmt = stmt.where(ContentItem.platform == platform)
    if account_id is not None:
        stmt = stmt.where(ContentItem.account_id == account_id)
    if category:
        stmt = stmt.where(ContentItem.auto_category == category)
    if content_type:
        stmt = stmt.where(ContentItem.content_type == content_type)
    if transcribe_status:
        stmt = stmt.where(MediaAsset.transcribe_status == transcribe_status)
    return [int(x) for x in db.scalars(stmt).all()]


def enqueue_asset_index(db: Session, asset_ids: list[int], *, force: bool = False) -> bool:
    """素材内容变了之后顺手排队重建向量。返回「有没有排」。

    返回 False 是「没配嵌入模型」而不是失败：留空是用户的明确选择，没配检索
    就该安安静静什么都不发生。判断「有没有配」只该有一份实现——散到各调用点
    必然有人漏判，worker 就会为每条素材排一个注定跳过的任务。

    不在这里 commit：调用方通常正处在更大的事务里（例如转录刚写完状态），
    任务行随它自己的提交一起落库。
    """
    if not asset_ids:
        return False
    if resolve_retrieval_model(db, "embedding") is None:
        return False
    from app.core import queue as queue_mod

    queue_mod.enqueue(
        db,
        "embed_assets",
        {"asset_ids": list(asset_ids), "force": force},
        priority=200,
        commit=False,
    )
    return True

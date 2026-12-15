"""Phase 5（M6 数据层）退出验收回归。

覆盖：
- 嵌入规格切换/维度变化：旧向量绝不以 0 分混排，自动排队全量重建后可搜；
- 过期向量按 content_hash 排除并排队重建；
- 共享查询层 latest_snapshots 的 rn==1 与批量查询计数；
- 语义搜索（含重排）、素材 bundle、拆解导出的 N+1 查询计数；
- 并发导入不 500、软删素材不复用、导入登记下游任务；
- 入队失败不残留 pending；下载入队与 pending 状态顺序；
- 存储缓存单飞、封面缓存目录单建、孤儿扫描复用缓存；
- 删除任务清理所有 payload 形状 + 删除向量子行；
- 向量 upsert 幂等；pipeline_step.job_id 与 sync_run 活动唯一约束。
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import IntegrityError

from app.core import storage
from app.models import (
    AiModel,
    AiProvider,
    AnalysisResult,
    AssetEmbedding,
    Comment,
    ContentItem,
    ContentMetricSnapshot,
    DeletionAudit,
    EmbeddingSpec,
    JobQueue,
    MediaAsset,
    ModelAssignment,
    PipelineRun,
    PipelineStep,
    PlatformAccount,
    StorageRoot,
    Subscription,
    SyncRun,
    Transcript,
    VideoUnderstanding,
    ViralBreakdown,
)
from app.services import (
    asset_service,
    content_service,
    import_service,
    queries,
    semantic_search,
    storage_lifecycle,
)

_EXT = 0


def _asset(
    db,
    *,
    title="标题",
    transcript=None,
    platform="bilibili",
    download_status="done",
    deleted_at=None,
):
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
        external_id=f"p5-ext-{_EXT}",
        content_type="video",
        title=title,
        author_name="a",
        author_id="u1",
    )
    db.add(content)
    db.flush()
    asset = MediaAsset(
        content_id=content.id,
        download_status=download_status,
        transcribe_status="done" if transcript else "pending",
        analyze_status="pending",
        deleted_at=deleted_at,
    )
    db.add(asset)
    db.flush()
    if transcript is not None:
        db.add(Transcript(asset_id=asset.id, language="zh", segments=[], full_text=transcript))
    db.commit()
    return asset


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


def _weighted_embed(monkeypatch, *, dim=2, calls=None, rerank_order=None):
    """确定性假向量 + 可选假重排；不碰网络。"""
    from app.modules import model_protocols

    async def fake_send(request, timeout=60.0):
        body = request.body
        if rerank_order is not None and "documents" in body:
            return {
                "results": [
                    {"index": idx, "score": 100.0 - pos}
                    for pos, idx in enumerate(rerank_order)
                ]
            }
        inputs = body.get("input", [])
        if calls is not None:
            calls.append(list(inputs))
        data = []
        for i, text in enumerate(inputs):
            if dim == 2:
                vec = [1.0, 0.0] if "露营" in text else [0.0, 1.0]
            else:
                vec = [1.0, 0.0, 0.0] if "露营" in text else [0.0, 1.0, 0.0]
            data.append({"index": i, "embedding": vec})
        return {"data": data}

    monkeypatch.setattr(model_protocols, "send_request", fake_send)


@contextmanager
def _count_queries(db):
    engine = db.get_bind()
    seen: list[str] = []

    def before(_conn, _cursor, statement, _parameters, _context, _executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", before)


# ---------------------------------------------------------------- 嵌入规格与重建


@pytest.mark.asyncio
async def test_dimension_change_marks_needs_rebuild_and_search_correct_after_rebuild(
    session, monkeypatch
):
    model, provider = _retrieval_model(session)
    state = {"dim": 2}

    from app.modules import model_protocols

    async def fake_send(request, timeout=60.0):
        inputs = request.body["input"]
        dim = state["dim"]
        data = []
        for i, text in enumerate(inputs):
            if dim == 2:
                vec = [1.0, 0.0] if "露营" in text else [0.0, 1.0]
            else:
                vec = [1.0, 0.0, 0.0] if "露营" in text else [0.0, 1.0, 0.0]
            data.append({"index": i, "embedding": vec})
        return {"data": data}

    monkeypatch.setattr(model_protocols, "send_request", fake_send)

    a1 = _asset(session, title="露营踩坑")
    a2 = _asset(session, title="厨房收纳")
    first = await semantic_search.index_assets(session, [a1.id, a2.id])
    assert first.indexed == 2
    old_spec = semantic_search.get_active_spec(session, model, provider)
    assert old_spec is not None and old_spec.dimensions == 2

    first_search = await semantic_search.semantic_search(session, "露营")
    assert first_search["items"][0]["asset_id"] == a1.id
    assert first_search["items"][0]["score"] > 0.9

    # 同一型号返回的向量维度变了：旧向量绝不能再参与打分。
    state["dim"] = 3
    switched = await semantic_search.semantic_search(session, "露营")
    assert switched["needs_rebuild"] is True
    assert switched["items"] == []
    assert switched["count"] == 0

    new_spec = semantic_search.get_active_spec(session, model, provider)
    assert new_spec is not None
    assert new_spec.id != old_spec.id
    assert new_spec.dimensions == 3

    # 旧规格的行还在（可追溯），但不再被当前规格统计/查询。
    assert session.scalar(
        select(func.count()).select_from(AssetEmbedding).where(AssetEmbedding.spec_id == old_spec.id)
    ) == 2
    stats = semantic_search.embedding_index_stats(session)
    assert stats["indexed"] == 0
    assert stats["missing"] == 2
    assert stats["dimensions"] == 3
    assert stats["needs_rebuild"] is False

    jobs = session.scalars(
        select(JobQueue).where(JobQueue.job_type == "embed_assets")
    ).all()
    assert any((j.payload or {}).get("all") is True for j in jobs), "维度变化应自动排全量重建"

    rebuilt = await semantic_search.index_assets(session, [a1.id, a2.id])
    assert rebuilt.indexed == 2
    after = await semantic_search.semantic_search(session, "露营")
    assert after["needs_rebuild"] is False
    assert after["items"][0]["asset_id"] == a1.id
    assert after["items"][0]["score"] > 0.9
    assert session.scalar(
        select(func.count()).select_from(AssetEmbedding).where(AssetEmbedding.spec_id == old_spec.id)
    ) == 2
    assert session.scalar(
        select(func.count()).select_from(AssetEmbedding).where(AssetEmbedding.spec_id == new_spec.id)
    ) == 2


@pytest.mark.asyncio
async def test_search_excludes_stale_hash_and_queues_reindex(session, monkeypatch):
    _retrieval_model(session)
    _weighted_embed(monkeypatch, dim=2)
    asset = _asset(session, title="旧标题")
    await semantic_search.index_assets(session, [asset.id])

    content = session.get(ContentItem, asset.content_id)
    content.title = "新标题"
    session.commit()

    stale = await semantic_search.semantic_search(session, "旧标题")
    assert stale["items"] == []
    jobs = session.scalars(
        select(JobQueue).where(JobQueue.job_type == "embed_assets")
    ).all()
    assert any(
        asset.id in ((j.payload or {}).get("asset_ids") or []) for j in jobs
    ), "过期向量命中时必须排队重建"
    row = session.scalar(select(AssetEmbedding).where(AssetEmbedding.asset_id == asset.id))
    assert row is not None and row.content_hash == semantic_search.content_hash_of("旧标题")

    await semantic_search.index_assets(session, [asset.id])
    session.expire_all()
    row = session.scalar(select(AssetEmbedding).where(AssetEmbedding.asset_id == asset.id))
    assert row is not None and row.content_hash == semantic_search.content_hash_of("新标题")
    fresh = await semantic_search.semantic_search(session, "旧标题")
    assert [item["asset_id"] for item in fresh["items"]] == [asset.id]


# ---------------------------------------------------------------- 共享查询层 rn==1 / N+1


def test_latest_snapshots_uses_rn1_by_captured_at_then_id(session):
    asset = _asset(session, title="快照")
    content_id = asset.content_id
    t1 = datetime(2026, 1, 1, 12, 0, 0)
    t2 = t1 + timedelta(days=1)
    session.add_all(
        [
            ContentMetricSnapshot(content_id=content_id, captured_at=t1, play=None, like=1),
            ContentMetricSnapshot(content_id=content_id, captured_at=t2, play=20, like=2),
            # 更晚插入但 captured_at 更早：不能仅凭 id 最大抢走「最新」。
            ContentMetricSnapshot(content_id=content_id, captured_at=t1, play=30, like=3),
        ]
    )
    other = _asset(session, title="另一条")
    session.add(
        ContentMetricSnapshot(content_id=other.content_id, captured_at=t2, play=99, like=9)
    )
    session.commit()

    with _count_queries(session) as sql:
        got = queries.latest_snapshots(session, [content_id, other.content_id])

    assert len(sql) == 1, f"latest_snapshots 应固定 1 条 SQL，实际 {len(sql)}"
    assert got[content_id].captured_at == t2
    assert got[content_id].play == 20
    assert got[other.content_id].play == 99
    # 旧 NULL 快照不会反复占住窗口：rn==1 只有逐 content 一条。
    rows = session.execute(
        select(queries.latest_snapshot_subquery().c.content_id)
    ).all()
    assert len(rows) == 2


def test_load_assets_bundle_is_bounded_by_constant_sql(session):
    assets = []
    for i in range(8):
        a = _asset(session, title=f"bundle-{i}", transcript=f"正文{i}")
        session.add(AnalysisResult(asset_id=a.id, summary=f"s{i}"))
        session.add(VideoUnderstanding(asset_id=a.id, summary=f"u{i}"))
        session.add(ViralBreakdown(asset_id=a.id, verdict=f"v{i}"))
        assets.append(a)
    session.commit()

    with _count_queries(session) as sql:
        bundles = queries.load_assets_bundle(session, [a.id for a in assets])

    assert len(bundles) == 8
    assert len(sql) <= 5, f"bundle 加载应最多 5 条 SQL，实际 {len(sql)}"
    assert all(b.transcript is not None and b.analysis is not None for b in bundles.values())
    assert bundles[assets[0].id].source_text == "bundle-0\n正文0"


@pytest.mark.asyncio
async def test_semantic_search_with_rerank_query_count_does_not_grow_with_rows(
    session, monkeypatch
):
    model, provider = _retrieval_model(session, work_type="embedding")
    _retrieval_model(
        session,
        model_key="qwen3-reranker-8b",
        caps={"rerank": {"value": True, "source": "probe", "config_revision": 1}},
        work_type="reranking",
    )
    spec = semantic_search._get_or_create_spec(session, model, provider, 2)
    semantic_search._activate_spec(session, spec)
    session.commit()

    def add_indexed(n: int):
        ids = []
        for i in range(n):
            a = _asset(session, title=f"露营 {i}")
            session.add(
                AssetEmbedding(
                    asset_id=a.id,
                    spec_id=spec.id,
                    model_key=model.model_key,
                    provider_id=provider.id,
                    dim=2,
                    vector=semantic_search.pack_vector([1.0, float(i % 2)]),
                    content_hash=semantic_search.content_hash_of(f"露营 {i}"),
                    source_text_chars=4,
                )
            )
            ids.append(a.id)
        session.commit()
        return ids

    add_indexed(2)
    _weighted_embed(monkeypatch, dim=2, rerank_order=[1, 0])
    with _count_queries(session) as small_q:
        small = await semantic_search.semantic_search(session, "露营")
    assert small["reranked"] is True

    add_indexed(10)
    with _count_queries(session) as large_q:
        large = await semantic_search.semantic_search(session, "露营")
    assert large["reranked"] is True

    assert len(large_q) == len(small_q), (
        f"语义搜索+重排查询数随素材数增长: {len(small_q)} -> {len(large_q)}\n"
        + "\n".join(large_q)
    )


def test_breakdown_export_query_count_does_not_grow_with_rows(session):
    from app.api import assets as assets_api

    def add_assets(n: int, offset: int) -> list[int]:
        ids = []
        for i in range(n):
            a = _asset(session, title=f"拆解 {offset + i}")
            session.add(ViralBreakdown(asset_id=a.id, status="done", verdict="v"))
            for j in range(2):
                session.add(
                    Comment(
                        content_id=a.content_id,
                        platform="bilibili",
                        comment_id=f"c-{a.id}-{j}",
                        nickname="n",
                        content="评",
                        like_count=j,
                    )
                )
            ids.append(a.id)
        session.commit()
        return ids

    small_ids = add_assets(2, 0)
    body_small = assets_api.ExportRequest(asset_ids=small_ids, format="breakdown")
    with _count_queries(session) as small_q:
        small = assets_api._export_breakdown_docs(body_small, session)
    assert len(json.loads(small.body)["exported"]) == 2

    large_ids = add_assets(10, 100)
    body_large = assets_api.ExportRequest(asset_ids=large_ids, format="breakdown")
    with _count_queries(session) as large_q:
        large = assets_api._export_breakdown_docs(body_large, session)
    assert len(json.loads(large.body)["exported"]) == 10

    assert len(large_q) == len(small_q), (
        f"拆解导出查询数随素材数增长: {len(small_q)} -> {len(large_q)}\n"
        + "\n".join(large_q)
    )


# ---------------------------------------------------------------- 统一入库 / 并发 / 下游


def _article_fetch_monkeypatch(monkeypatch):
    from app.modules.article_import import parse_article_html

    fixture = Path(__file__).parent / "data" / "wechat_article.html"
    if not fixture.exists():
        fixture = Path(__file__).parent / "fixtures" / "wechat_article.html"
    html = fixture.read_text(encoding="utf-8")
    url = "https://mp.weixin.qq.com/s/AbCdEf123456"

    async def fake_fetch(url_arg, cookie=""):
        return parse_article_html(html, url_arg)

    monkeypatch.setattr("app.services.import_service.article_import.fetch_article", fake_fetch)
    return url, parse_article_html(html, url)


def test_concurrent_import_race_returns_200_and_no_duplicate_content(
    client, session, monkeypatch
):
    url, parsed = _article_fetch_monkeypatch(monkeypatch)
    owner = import_service._system_owner(session, "wechat_mp")
    existing, created = content_service.ingest(
        session,
        platform="wechat_mp",
        external_id=parsed["external_id"],
        account_id=owner.id,
        source_kind="import",
        item={**parsed, "content_type": "article", "extra": {"html": parsed["html"]}},
    )
    assert created is True
    session.commit()

    real_find = content_service._find_content
    calls = {"n": 0}

    def racing_find(db, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return None  # 模拟并发对手在查完之后、插入之前抢先把行写入了
        return real_find(db, **kwargs)

    monkeypatch.setattr(content_service, "_find_content", racing_find)

    response = client.post("/api/imports/wechat-article", json={"url": url})
    assert response.status_code == 200, response.text
    assert calls["n"] >= 2, "应触发保存点回滚后的二次查询"

    session.expire_all()
    assert session.scalar(select(func.count()).select_from(ContentItem)) == 1
    asset = session.get(MediaAsset, response.json()["asset_id"])
    assert asset is not None and asset.content_id == existing.id


def test_import_does_not_reuse_soft_deleted_asset(client, session, monkeypatch):
    url, _parsed = _article_fetch_monkeypatch(monkeypatch)
    first = client.post("/api/imports/wechat-article", json={"url": url})
    assert first.status_code == 200, first.text
    asset_id = first.json()["asset_id"]
    asset = session.get(MediaAsset, asset_id)
    asset.deleted_at = datetime.utcnow()
    session.commit()

    second = client.post("/api/imports/wechat-article", json={"url": url})
    assert second.status_code == 200, second.text
    assert second.json()["already_existed"] is False
    assert second.json()["asset_id"] != asset_id

    session.expire_all()
    assert session.scalar(select(func.count()).select_from(ContentItem)) == 1
    assert session.scalar(select(func.count()).select_from(MediaAsset)) == 2
    assert session.get(MediaAsset, asset_id).deleted_at is not None


def test_import_registers_downstream_analyze_and_embedding(client, session, monkeypatch):
    from conftest import seed_usable_models

    url, _parsed = _article_fetch_monkeypatch(monkeypatch)
    seed_usable_models(session, work_types=("text_analysis",))
    _retrieval_model(session)

    response = client.post("/api/imports/wechat-article", json={"url": url})
    assert response.status_code == 200, response.text
    asset_id = response.json()["asset_id"]
    session.expire_all()
    asset = session.get(MediaAsset, asset_id)
    assert asset is not None
    assert asset.analyze_status == "pending", "导入就绪后必须真的登记分析任务"

    session.expire_all()
    steps = session.scalars(select(PipelineStep)).all()
    assert any(step.step == "analyze" and step.status in ("queued", "ready") for step in steps)
    jobs = session.scalars(
        select(JobQueue).where(JobQueue.job_type == "embed_assets")
    ).all()
    assert any(
        asset_id in ((job.payload or {}).get("asset_ids") or []) for job in jobs
    ), "导入就绪后必须登记向量索引"


def test_import_without_analyze_model_marks_skipped_not_pending(client, session, monkeypatch):
    url, _parsed = _article_fetch_monkeypatch(monkeypatch)
    response = client.post("/api/imports/wechat-article", json={"url": url})
    assert response.status_code == 200, response.text
    session.expire_all()
    asset = session.get(MediaAsset, response.json()["asset_id"])
    assert asset.analyze_status == "skipped"
    jobs = session.scalars(
        select(JobQueue).where(JobQueue.job_type == "embed_assets")
    ).all()
    assert jobs == [], "没配嵌入模型时不应排注定跳过的索引任务"


def test_analyze_enqueue_409_leaves_no_pending_residue(client, session):
    asset = _asset(session, title="未下载", download_status="pending")
    asset.analyze_status = ""
    session.commit()

    response = client.post(f"/api/assets/{asset.id}/analyze")
    assert response.status_code == 409
    session.expire_all()
    refreshed = session.get(MediaAsset, asset.id)
    assert refreshed.analyze_status == ""
    assert session.scalar(select(func.count()).select_from(PipelineRun)) == 0
    assert session.scalar(
        select(func.count()).select_from(JobQueue).where(JobQueue.job_type == "analyze")
    ) == 0


def test_ensure_download_enqueues_then_marks_pending_and_preserves_done(session):
    account = PlatformAccount(platform="douyin", display_name="a")
    session.add(account)
    session.flush()
    content = ContentItem(
        account_id=account.id,
        platform="douyin",
        external_id="dl-1",
        title="下载",
        url="https://example.test/v/1",
    )
    session.add(content)
    session.commit()

    asset, created = content_service.ensure_download(session, content, quality="720p")
    session.commit()
    assert created is True
    session.expire_all()
    refreshed = session.get(MediaAsset, asset.id)
    assert refreshed.download_status == "pending"
    job = session.scalar(
        select(JobQueue).where(JobQueue.job_type == "download").order_by(JobQueue.id.desc())
    )
    assert job is not None
    assert job.payload["asset_id"] == asset.id
    assert job.payload["quality"] == "720p"

    refreshed.download_status = "done"
    session.commit()
    content_service.ensure_download(session, content, quality="720p")
    session.commit()
    session.expire_all()
    assert session.get(MediaAsset, asset.id).download_status == "done", (
        "已下载完成的素材不应被排队逻辑覆盖回 pending"
    )


def test_retire_misclassified_ignores_soft_deleted_asset(session):
    asset = _asset(
        session,
        title="已删",
        download_status="done",
        deleted_at=datetime.utcnow(),
    )
    content = session.get(ContentItem, asset.content_id)
    content_service.retire_misclassified_asset(session, content, "article")
    assert asset.download_status == "done"


def test_has_result_matches_existing_stage_outputs(session):
    asset = _asset(session, title="结果", transcript="正文")
    assert asset_service.has_result(session, asset.id, "transcribe") is True
    assert asset_service.has_result(session, asset.id, "analyze") is False
    session.add(AnalysisResult(asset_id=asset.id, summary="已分析"))
    session.commit()
    assert asset_service.has_result(session, asset.id, "analyze") is True


# ---------------------------------------------------------------- 存储缓存 / 孤儿扫描 / 删除


def test_cached_root_file_sizes_cold_load_is_single_flight(tmp_path, monkeypatch):
    storage._reset_storage_caches()
    path = str(tmp_path)
    started = threading.Event()
    release = threading.Event()
    state = {"calls": 0, "lock": threading.Lock()}

    def fake_root_file_sizes(_path):
        with state["lock"]:
            state["calls"] += 1
        started.set()
        release.wait(timeout=5)
        return {"a.mp4": 3}

    monkeypatch.setattr(storage, "root_file_sizes", fake_root_file_sizes)
    monkeypatch.setattr(storage, "_load_index_from_disk", lambda _path: None)
    monkeypatch.setattr(storage, "_save_index_to_disk", lambda _path, _idx: None)

    results: list[dict] = []
    errors: list[BaseException] = []

    def worker():
        try:
            results.append(storage.cached_root_file_sizes(path))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    try:
        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        assert started.wait(timeout=5), "冷加载未启动"
        time.sleep(0.15)
        release.set()
        for t in threads:
            t.join(timeout=5)
        assert not errors, errors
        assert state["calls"] == 1, f"并发冷加载应只遍历一次，实际 {state['calls']} 次"
        assert all(result == {"a.mp4": 3} for result in results)
    finally:
        storage._reset_storage_caches()


def test_cached_dir_size_expired_refresh_is_single_flight(tmp_path, monkeypatch):
    storage._reset_storage_caches()
    path = str(tmp_path)
    storage._dir_size_cache[path] = (time.time() - 10_000, 10)
    state = {"calls": 0, "lock": threading.Lock()}

    def fake_dir_size(_path):
        with state["lock"]:
            state["calls"] += 1
        time.sleep(0.1)
        return 300

    monkeypatch.setattr(storage, "dir_size", fake_dir_size)
    try:
        results: list[int] = []
        threads = [
            threading.Thread(target=lambda: results.append(storage.cached_dir_size(path)))
            for _ in range(10)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        deadline = time.time() + 5
        while time.time() < deadline:
            with storage._cache_lock:
                if ("dir-size", path) not in storage._cache_inflight:
                    break
            time.sleep(0.02)
        assert state["calls"] == 1, f"过期刷新应单飞，实际 {state['calls']} 次"
        assert all(value in (10, 300) for value in results)
        assert storage._dir_size_cache[path][1] == 300
    finally:
        storage._reset_storage_caches()


def test_cover_cache_directory_is_created_once(tmp_path, monkeypatch):
    from app.api import assets as assets_api
    from app.core import workspace

    cache_dir = tmp_path / "covers"

    class _Paths:
        cover_cache = cache_dir

    monkeypatch.setattr(workspace.StoragePaths, "current", classmethod(lambda cls: _Paths()))
    monkeypatch.setattr(assets_api, "_cover_cache_ready", set())
    calls: list[Path] = []
    original_mkdir = Path.mkdir

    def counting_mkdir(self, *args, **kwargs):
        calls.append(Path(self))
        return original_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", counting_mkdir)
    for _ in range(5):
        assert assets_api._cover_cache_dir() == cache_dir
    assert len(calls) == 1, f"封面缓存目录只应 mkdir 一次，实际 {len(calls)} 次"
    assert cache_dir.is_dir()


def test_orphan_scan_reuses_cached_file_index(session, tmp_path, monkeypatch):
    storage._reset_storage_caches()
    root = StorageRoot(name="orphan-cache", path=str(tmp_path), is_default=True)
    session.add(root)
    session.flush()
    account = PlatformAccount(platform="douyin", display_name="a")
    session.add(account)
    session.flush()
    content = ContentItem(
        account_id=account.id, platform="douyin", external_id="orphan-1", title="t"
    )
    session.add(content)
    session.flush()
    relative = "douyin/a/x"
    target = tmp_path / relative
    target.mkdir(parents=True, exist_ok=True)
    (target / "v.mp4").write_bytes(b"video")
    orphan = tmp_path / "douyin" / "orphan.bin"
    orphan.write_bytes(b"leftover")
    asset = MediaAsset(
        content_id=content.id,
        storage_root_id=root.id,
        relative_path=relative,
        video_file="v.mp4",
    )
    session.add(asset)
    session.commit()

    try:
        monkeypatch.setattr(storage, "_load_index_from_disk", lambda _p: None)
        monkeypatch.setattr(storage, "_save_index_to_disk", lambda _p, _i: None)
        cached = storage.cached_root_file_sizes(str(tmp_path))
        assert "douyin/orphan.bin" in cached

        def fail_walk(_path):
            raise AssertionError("孤儿扫描不应重新遍历目录")

        monkeypatch.setattr(storage, "root_file_sizes", fail_walk)
        report = storage_lifecycle.scan_orphan_files(session, root_id=root.id)
        assert report["orphan_count"] == 1
        assert report["orphans"] == ["douyin/orphan.bin"]
    finally:
        storage._reset_storage_caches()


def test_asset_deletion_cleans_all_payload_shapes_and_embeddings(session, tmp_path):
    root = StorageRoot(name="del-root", path=str(tmp_path), is_default=True)
    session.add(root)
    session.flush()
    account = PlatformAccount(platform="douyin", display_name="a")
    session.add(account)
    session.flush()
    content = ContentItem(
        account_id=account.id, platform="douyin", external_id="del-1", title="t"
    )
    session.add(content)
    session.flush()
    relative = "douyin/a/del"
    target = tmp_path / relative
    target.mkdir(parents=True, exist_ok=True)
    (target / "v.mp4").write_bytes(b"video")
    asset = MediaAsset(
        content_id=content.id,
        storage_root_id=root.id,
        relative_path=relative,
        video_file="v.mp4",
    )
    session.add(asset)
    session.flush()
    session.add(
        AssetEmbedding(
            asset_id=asset.id,
            model_key="m",
            dim=2,
            vector=semantic_search.pack_vector([1.0, 0.0]),
            content_hash="h",
            source_text_chars=1,
        )
    )
    other_asset = _asset(session, title="保留")
    session.add_all(
        [
            JobQueue(
                job_type="embed_assets",
                payload={"asset_ids": [asset.id, 999999]},
                status="queued",
            ),
            JobQueue(
                job_type="embed_assets",
                payload={"asset_ids": [other_asset.id]},
                status="queued",
            ),
            JobQueue(
                job_type="refresh_metrics",
                payload={"content_id": content.id},
                status="queued",
            ),
            JobQueue(
                job_type="download",
                payload={"asset_id": asset.id},
                status="queued",
            ),
            JobQueue(
                job_type="transcribe",
                payload={"asset_id": asset.id},
                status="running",
            ),
        ]
    )
    session.commit()

    _asset_row, audit, job = storage_lifecycle.request_asset_deletion(
        session, asset.id, actor="tester", reason="清理"
    )
    session.expire_all()
    queued = session.scalars(select(JobQueue).where(JobQueue.status == "queued")).all()
    remaining_payloads = [job_row.payload for job_row in queued if job_row.job_type != "delete_asset"]
    assert any((p or {}).get("asset_ids") == [other_asset.id] for p in remaining_payloads)
    assert not any(
        asset.id in ((p or {}).get("asset_ids") or []) for p in remaining_payloads
    )
    assert not any((p or {}).get("content_id") == content.id for p in remaining_payloads)
    assert not any((p or {}).get("asset_id") == asset.id for p in remaining_payloads)
    assert session.scalar(
        select(func.count()).select_from(JobQueue).where(JobQueue.status == "running")
    ) == 1

    storage_lifecycle.complete_asset_deletion(session, job.payload)
    session.expire_all()
    assert session.get(MediaAsset, asset.id) is None
    assert not target.exists()
    assert session.scalar(
        select(func.count()).select_from(AssetEmbedding).where(AssetEmbedding.asset_id == asset.id)
    ) == 0
    audit_row = session.get(DeletionAudit, audit.id)
    assert audit_row is not None and audit_row.status == "completed"


# ---------------------------------------------------------------- 向量/DB 唯一约束


def test_vector_upsert_is_idempotent_and_spec_scoped(session):
    model, provider = _retrieval_model(session)
    asset = _asset(session, title="upsert")
    spec2 = semantic_search._get_or_create_spec(session, model, provider, 2)
    semantic_search._upsert_embedding(
        session,
        asset_id=asset.id,
        spec=spec2,
        model=model,
        provider=provider,
        vector=[1.0, 0.0],
        digest="a",
        text_chars=1,
    )
    session.commit()
    semantic_search._upsert_embedding(
        session,
        asset_id=asset.id,
        spec=spec2,
        model=model,
        provider=provider,
        vector=[0.0, 1.0],
        digest="b",
        text_chars=2,
    )
    session.commit()

    rows = session.scalars(select(AssetEmbedding).where(AssetEmbedding.asset_id == asset.id)).all()
    assert len(rows) == 1
    assert rows[0].content_hash == "b"
    assert semantic_search.unpack_vector(rows[0].vector, rows[0].dim) == [0.0, 1.0]

    spec3 = semantic_search._get_or_create_spec(session, model, provider, 3)
    semantic_search._upsert_embedding(
        session,
        asset_id=asset.id,
        spec=spec3,
        model=model,
        provider=provider,
        vector=[1.0, 0.0, 0.0],
        digest="c",
        text_chars=3,
    )
    session.commit()
    rows = session.scalars(select(AssetEmbedding).where(AssetEmbedding.asset_id == asset.id)).all()
    assert {row.spec_id for row in rows} == {spec2.id, spec3.id}


def test_pipeline_step_job_id_is_unique_when_not_null(session):
    asset = _asset(session, title="step")
    job = JobQueue(job_type="download", payload={"asset_id": asset.id}, status="queued")
    run = PipelineRun(asset_id=asset.id, kind="content_processing", status="waiting")
    session.add_all([job, run])
    session.commit()
    session.add(PipelineStep(run_id=run.id, step="transcribe", job_id=job.id))
    session.commit()

    session.add(PipelineStep(run_id=run.id, step="analyze", job_id=job.id))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()

    run2 = PipelineRun(asset_id=asset.id, kind="content_processing", status="done")
    session.add(run2)
    session.flush()
    session.add_all(
        [
            PipelineStep(run_id=run2.id, step="transcribe", job_id=None),
            PipelineStep(run_id=run2.id, step="analyze", job_id=None),
        ]
    )
    session.commit()
    assert session.scalar(
        select(func.count()).select_from(PipelineStep).where(PipelineStep.job_id.is_(None))
    ) == 2


def test_sync_run_only_one_running_per_subscription(session):
    account = PlatformAccount(platform="douyin", display_name="a")
    session.add(account)
    session.flush()
    sub = Subscription(
        account_id=account.id,
        platform="douyin",
        source_type="creator",
        remote_id="r1",
    )
    other_sub = Subscription(
        account_id=account.id,
        platform="douyin",
        source_type="creator",
        remote_id="r2",
    )
    session.add_all([sub, other_sub])
    session.commit()

    session.add(SyncRun(subscription_id=sub.id, status="running"))
    session.commit()
    session.add(SyncRun(subscription_id=sub.id, status="running"))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()

    # 已完成/失败的运行不受唯一约束限制；其他订阅可同时运行。
    session.add_all(
        [
            SyncRun(subscription_id=sub.id, status="error"),
            SyncRun(subscription_id=other_sub.id, status="running"),
        ]
    )
    session.commit()
    assert session.scalar(
        select(func.count()).select_from(SyncRun).where(SyncRun.status == "running")
    ) == 2

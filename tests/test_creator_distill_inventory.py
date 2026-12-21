"""博主蒸馏语料盘点 / 预览 / 选选项 / 作者聚合单测（不改模型配置时走真实路径）。"""

from datetime import datetime, timedelta

import pytest
from conftest import seed_usable_models

from app.models import (
    ContentItem,
    ContentMetricSnapshot,
    CreatorDistillRun,
    JobQueue,
    MediaAsset,
    PlatformAccount,
    Transcript,
    VideoCraftAnalysis,
    VideoUnderstanding,
)
from app.services import article_distill_service, creator_distill_service as cd, video_distill_service


# ------------------------------------------------------------------ 造数据


def _account(db):
    acc = PlatformAccount(platform="bilibili", display_name="测试账号")
    db.add(acc)
    db.flush()
    return acc


def _video_content(
    db,
    acc,
    *,
    ext: str,
    author_id: str = "A1",
    author_name: str = "博主甲",
    title: str = "视频",
    published_at: datetime | None = None,
    duration_sec: int = 60,
    content_type: str = "video",
    auto_category: str = "",
    platform: str | None = None,
):
    item = ContentItem(
        account_id=acc.id,
        platform=platform or acc.platform,
        external_id=ext,
        content_type=content_type,
        title=title,
        author_id=author_id,
        author_name=author_name,
        published_at=published_at,
        duration_sec=duration_sec,
        auto_category=auto_category,
    )
    db.add(item)
    db.flush()
    return item


def _asset(
    db,
    content,
    *,
    download_status: str = "done",
    transcribe_status: str = "done",
    video_file: str = "video.mp4",
    error: str = "",
):
    asset = MediaAsset(
        content_id=content.id,
        download_status=download_status,
        transcribe_status=transcribe_status,
        video_file=video_file,
        error=error,
    )
    db.add(asset)
    db.flush()
    return asset


def _transcript(db, asset, text: str = "这是一段转录文本"):
    tr = Transcript(asset_id=asset.id, full_text=text, model="test")
    db.add(tr)
    db.flush()
    return tr


def _article(db, acc, *, ext: str, author_id: str = "W1", author_name: str = "公众号甲", title: str, published_at, text: str = "文章正文内容。"):
    item = ContentItem(
        account_id=acc.id,
        platform="wechat_mp",
        external_id=ext,
        content_type="article",
        title=title,
        author_id=author_id,
        author_name=author_name,
        published_at=published_at,
    )
    db.add(item)
    db.flush()
    asset = MediaAsset(content_id=item.id, download_status="done", transcribe_status="done")
    db.add(asset)
    db.flush()
    if text is not None:
        db.add(Transcript(asset_id=asset.id, full_text=text, model="wechat_article"))
        db.flush()
    return item


# ------------------------------------------------------------------ 视频轨盘点


def test_video_inventory_dedupes_and_excludes_non_video(session):
    acc = _account(session)
    base = datetime(2026, 1, 1, 12, 0, 0)
    v1 = _video_content(session, acc, ext="e1", title="视频一", published_at=base)
    a1 = _asset(session, v1)
    _transcript(session, a1)
    # 同平台同 external_id 的第二条 → 去重
    v1_dup = ContentItem(
        account_id=acc.id,
        platform=acc.platform,
        external_id="e1",
        content_type="video",
        title="视频一重复",
        author_id="A1",
        author_name="博主甲",
        published_at=base,
    )
    # 绕过唯一约束：换 account_id 但同 platform/external_id? 唯一约束含 account_id，所以用另一账号
    acc2 = PlatformAccount(platform="bilibili", display_name="账号2")
    session.add(acc2)
    session.flush()
    v1_dup.account_id = acc2.id
    session.add(v1_dup)
    session.flush()
    _video_content(
        session, acc, ext="e-img", title="图文", content_type="image", published_at=base
    )
    _video_content(
        session, acc, ext="e-art", title="文章", content_type="article", published_at=base
    )
    session.commit()

    corpus = video_distill_service.resolve_corpus(
        session,
        platform="bilibili",
        author_id="A1",
        author_name="博主甲",
        options={"max_works": 5},
    )
    counts = corpus["counts"]
    assert counts["total"] == 4
    assert counts["deduped"] == 1
    assert counts["excluded"] == 3
    assert counts["selected"] == 1
    assert [w["content_id"] for w in corpus["works"]] == [v1.id]
    reasons = {r["content_id"]: r["reason"] for r in corpus["excluded_reasons"]}
    assert "重复" in reasons[v1_dup.id]
    assert "视频" in reasons[next(i.id for i in session.query(ContentItem).filter_by(external_id="e-img"))]


def test_video_inventory_missing_media_default_excluded_and_auto_download_opt_in(session):
    acc = _account(session)
    base = datetime(2026, 1, 1, 12, 0, 0)
    # 已下载缺转录
    need_tr = _video_content(session, acc, ext="nt", title="缺转录", published_at=base)
    a_nt = _asset(session, need_tr, transcribe_status="pending")
    # 未下载但有素材行
    no_dl_row = _video_content(session, acc, ext="nd1", title="未下载有素材", published_at=base + timedelta(days=1))
    a_nd = _asset(session, no_dl_row, download_status="pending", video_file="")
    # 未下载且无素材行
    no_dl_no_row = _video_content(session, acc, ext="nd2", title="未下载无素材", published_at=base + timedelta(days=2))
    session.commit()

    default_corpus = video_distill_service.resolve_corpus(
        session, platform="bilibili", author_id="A1", options={"max_works": 5}
    )
    selected_ids = [w["content_id"] for w in default_corpus["works"]]
    assert selected_ids == [need_tr.id]
    assert default_corpus["works"][0]["status"] == "need_transcribe"
    assert default_corpus["counts"]["missing_media"] == 2
    reasons = {r["content_id"]: r["reason"] for r in default_corpus["excluded_reasons"]}
    assert "未勾选自动下载" in reasons[no_dl_row.id]
    assert "无素材记录" in reasons[no_dl_no_row.id]

    opt_in = video_distill_service.resolve_corpus(
        session,
        platform="bilibili",
        author_id="A1",
        options={"max_works": 5, "auto_download_missing": True},
    )
    opt_ids = [w["content_id"] for w in opt_in["works"]]
    # 新→旧：无素材行的排前面但被排除；有素材行的纳入
    assert opt_ids == [no_dl_row.id, need_tr.id]
    assert opt_in["counts"]["eligible"] == 2
    reasons2 = {r["content_id"]: r["reason"] for r in opt_in["excluded_reasons"]}
    assert "无素材记录" in reasons2[no_dl_no_row.id]


def test_video_inventory_ready_detection_and_flags(session):
    acc = _account(session)
    base = datetime(2026, 1, 1, 12, 0, 0)
    c = _video_content(session, acc, ext="r1", title="就绪", published_at=base, auto_category="美食")
    a = _asset(session, c)
    _transcript(session, a)
    session.add(VideoUnderstanding(asset_id=a.id, status="done", category="美食"))
    session.add(VideoCraftAnalysis(asset_id=a.id, content_id=c.id, status="done"))
    # 无转录但 transcribe_status=no_speech 也算就绪
    c2 = _video_content(session, acc, ext="r2", title="无语音", published_at=base - timedelta(days=1))
    _asset(session, c2, transcribe_status="no_speech")
    session.commit()

    corpus = video_distill_service.resolve_corpus(
        session, platform="bilibili", author_id="A1", options={"max_works": 5}
    )
    works = {w["content_id"]: w for w in corpus["works"]}
    assert works[c.id]["status"] == "ready"
    assert works[c.id]["has_transcript"] is True
    assert works[c.id]["has_understanding"] is True
    assert works[c.id]["has_craft"] is True
    assert works[c.id]["auto_category"] == "美食"
    assert works[c2.id]["status"] == "ready"
    assert works[c2.id]["has_transcript"] is False
    assert corpus["counts"]["ready"] == 2


def test_video_inventory_selection_recent_top_mixed_and_hash_stability(session):
    acc = _account(session)
    base = datetime(2026, 1, 1, 12, 0, 0)
    items = []
    for i in range(4):
        c = _video_content(
            session, acc, ext=f"s{i}", title=f"视频{i}", published_at=base + timedelta(days=i)
        )
        a = _asset(session, c)
        _transcript(session, a)
        session.add(
            ContentMetricSnapshot(
                content_id=c.id,
                captured_at=base,
                play=[100, 5000, 200, 3000][i],
                like=0,
            )
        )
        items.append(c)
    session.commit()

    opts = {"max_works": 5}
    recent = video_distill_service.resolve_corpus(
        session, platform="bilibili", author_id="A1", options=opts
    )
    assert [w["content_id"] for w in recent["works"]] == [c.id for c in reversed(items)]

    top = video_distill_service.resolve_corpus(
        session, platform="bilibili", author_id="A1", options={**opts, "selection": "top"}
    )
    assert [w["content_id"] for w in top["works"]] == [items[1].id, items[3].id, items[2].id, items[0].id]

    mixed = video_distill_service.resolve_corpus(
        session, platform="bilibili", author_id="A1", options={**opts, "selection": "mixed"}
    )
    assert len(mixed["works"]) == 4
    assert mixed["works"][0]["content_id"] == items[3].id  # 最新开始

    # 指纹稳定：同输入两次一致；选项不影响指纹（works 相同）
    again = video_distill_service.resolve_corpus(
        session, platform="bilibili", author_id="A1", options=opts
    )
    assert again["corpus_hash"] == recent["corpus_hash"]
    assert len(recent["corpus_hash"]) == 64
    assert recent["window"]["start"] == base.isoformat()
    assert recent["window"]["end"] == (base + timedelta(days=3)).isoformat()


def test_video_inventory_max_works_and_not_sampled(session):
    acc = _account(session)
    base = datetime(2026, 1, 1, 12, 0, 0)
    for i in range(8):
        c = _video_content(session, acc, ext=f"m{i}", title=f"视频{i}", published_at=base + timedelta(days=i))
        a = _asset(session, c)
        _transcript(session, a)
    session.commit()
    corpus = video_distill_service.resolve_corpus(
        session, platform="bilibili", author_id="A1", options={"max_works": 5}
    )
    assert corpus["counts"]["selected"] == 5
    assert corpus["counts"]["not_sampled"] == 3
    assert len(corpus["works"]) == 5


# ------------------------------------------------------------------ 文章轨盘点与作者聚合


def test_article_inventory_and_author_fallback_key(session):
    acc = _account(session)
    base = datetime(2026, 1, 1, 8, 0, 0)
    a1 = _article(session, acc, ext="w1", author_id="W1", author_name="号甲", title="文章一", published_at=base, text="正文一")
    a2 = _article(session, acc, ext="w2", author_id="W1", author_name="号甲", title="文章二", published_at=base + timedelta(days=1), text="正文二")
    # 空 author_id → 按昵称兜底分组
    a3 = _article(session, acc, ext="w3", author_id="", author_name="号乙", title="文章三", published_at=base + timedelta(days=2), text="正文三")
    # 无正文 → 排除
    a_notext = _article(session, acc, ext="w4", author_id="W1", author_name="号甲", title="无正文", published_at=base - timedelta(days=2), text="   ")
    # 无素材行 → 排除
    orphan = ContentItem(
        account_id=acc.id,
        platform="wechat_mp",
        external_id="w5",
        content_type="article",
        title="无素材",
        author_id="W1",
        author_name="号甲",
        published_at=base - timedelta(days=1),
    )
    session.add(orphan)
    session.commit()

    authors = cd.article_authors(session)
    assert authors[0]["author_name"] == "号乙"
    assert authors[0]["author_id_fallback"] is True
    assert authors[0]["author_key"] == "name:号乙"
    assert authors[0]["article_count"] == 1
    alpha = next(a for a in authors if a["author_name"] == "号甲")
    assert alpha["author_id"] == "W1"
    assert alpha["author_id_fallback"] is False
    assert alpha["article_count"] == 4
    assert alpha["latest_title"] == "文章二"

    # 搜索过滤
    found = cd.article_authors(session, q="号乙")
    assert [a["author_name"] for a in found] == ["号乙"]

    corpus = article_distill_service.resolve_corpus(
        session, platform="wechat_mp", author_id="W1", options={"max_works": 5}
    )
    assert [w["content_id"] for w in corpus["works"]] == [a2.id, a1.id]
    assert corpus["works"][0]["status"] == "ready"
    assert corpus["works"][0]["chars"] == len("正文二")
    assert corpus["counts"]["total"] == 4
    assert corpus["counts"]["excluded"] == 2
    reasons = {r["content_id"]: r["reason"] for r in corpus["excluded_reasons"]}
    assert "正文缺失" in reasons[a_notext.id]
    assert "缺素材记录" in reasons[orphan.id]

    # 用 name: 键回查同样能定位
    corpus_name = article_distill_service.resolve_corpus(
        session, platform="wechat_mp", author_id="name:号乙", options={"max_works": 5}
    )
    assert [w["content_id"] for w in corpus_name["works"]] == [a3.id]
    assert corpus_name["author_id"] == "name:号乙"


# ------------------------------------------------------------------ 选项与预览


def test_normalize_options_validation():
    assert cd.normalize_options("video", None) == {
        "selection": "recent",
        "max_works": 15,
        "auto_transcribe": True,
        "auto_download_missing": False,
    }
    assert cd.normalize_options("article", None)["max_works"] == 20
    with pytest.raises(cd.DistillInputError):
        cd.normalize_options("video", {"max_works": 4})
    with pytest.raises(cd.DistillInputError):
        cd.normalize_options("video", {"max_works": 31})
    with pytest.raises(cd.DistillInputError):
        cd.normalize_options("article", {"max_works": 41})
    with pytest.raises(cd.DistillInputError):
        cd.normalize_options("video", {"selection": "random"})
    with pytest.raises(cd.DistillInputError):
        cd.normalize_options("article", {"selection": "top"})
    with pytest.raises(cd.DistillInputError):
        cd.normalize_track("podcast")
    with pytest.raises(cd.DistillInputError):
        cd._resolve_author_key("bilibili", "", "")


def test_preview_blockers_and_estimate(session):
    acc = _account(session)
    base = datetime(2026, 1, 1, 12, 0, 0)
    c = _video_content(session, acc, ext="p1", title="视频", published_at=base, duration_sec=650)
    a = _asset(session, c)
    _transcript(session, a)
    session.commit()

    # 没配模型 → model_not_configured；有 1 条语料 → can_start False
    p = cd.preview(session, platform="bilibili", author_id="A1", track="video")
    assert "model_not_configured" in p["blockers"]
    assert p["can_start"] is False
    assert p["models"]["ready"] is False
    assert p["estimate"] == {"video_calls": 3, "text_calls": 1 + 3 + 3, "works": 1}
    assert p["author_id"] == "A1"
    assert p["active_run"] is None

    seed_usable_models(session, work_types=("video_understanding", "text_analysis"))
    p2 = cd.preview(session, platform="bilibili", author_id="A1", track="video")
    assert p2["models"]["ready"] is True
    assert p2["can_start"] is True
    assert p2["blockers"] == []

    # 已有活动 run → active_run 阻断
    run = CreatorDistillRun(
        platform="bilibili",
        author_id="A1",
        author_name="博主甲",
        track="video",
        status="queued",
        stage="craft",
        corpus={},
    )
    session.add(run)
    session.commit()
    p3 = cd.preview(session, platform="bilibili", author_id="A1", track="video")
    assert p3["blockers"] == ["active_run"]
    assert p3["active_run"]["id"] == run.id
    assert p3["can_start"] is False

    # 空语料 → empty_corpus 阻断（换一个没内容的作者）
    p4 = cd.preview(session, platform="bilibili", author_id="NOBODY", track="video")
    assert p4["blockers"] == ["empty_corpus"]
    assert p4["can_start"] is False


# ------------------------------------------------------------------ 启动 / 取消（服务层）


def test_start_run_article_enqueues_card_job(session):
    acc = _account(session)
    base = datetime(2026, 1, 1, 8, 0, 0)
    _article(session, acc, ext="a1", author_id="W1", author_name="号甲", title="文章一", published_at=base, text="正文一")
    seed_usable_models(session, work_types=("text_analysis",))
    session.commit()

    run = cd.start_run(
        session, platform="wechat_mp", author_id="W1", author_name="号甲", track="article"
    )
    assert run.id is not None
    assert run.status == "queued"
    assert run.stage == "card"
    job = session.query(JobQueue).filter_by(job_type="creator_distill_article").one()
    assert job.payload["run_id"] == run.id
    assert job.payload["phase"] == "card"
    assert job.payload["cursor"] == "0"
    assert job.priority == cd.DISTILL_JOB_PRIORITY

    # 同作者再启动 → active_run 409
    with pytest.raises(cd.DistillConflictError) as exc:
        cd.start_run(session, platform="wechat_mp", author_id="W1", track="article")
    assert exc.value.code == "active_run"
    assert exc.value.run_id == run.id

    # 取消后可重新启动，且 parent_run_id 指向上次 done（此处无 done，故为 None）
    cancelled = cd.cancel_run(session, run)
    assert cancelled.status == "cancelled"
    assert cancelled.finished_at is not None
    run2 = cd.start_run(session, platform="wechat_mp", author_id="W1", track="article")
    assert run2.id != run.id
    with pytest.raises(cd.DistillConflictError) as exc2:
        cd.cancel_run(session, run)
    assert exc2.value.code == "not_active"


def test_start_run_video_without_supplement_enqueues_craft(session):
    acc = _account(session)
    c = _video_content(session, acc, ext="v1", title="视频", published_at=datetime(2026, 1, 1), duration_sec=30)
    a = _asset(session, c)
    _transcript(session, a)
    seed_usable_models(session, work_types=("video_understanding", "text_analysis"))
    session.commit()

    run = cd.start_run(session, platform="bilibili", author_id="A1", track="video")
    assert run.stage == "craft"
    assert run.status == "queued"
    job = session.query(JobQueue).filter_by(job_type="creator_distill_video").one()
    assert job.payload == {"run_id": run.id, "phase": "craft", "cursor": "0"}


def test_start_run_requires_models(session):
    acc = _account(session)
    c = _video_content(session, acc, ext="v1", title="视频", published_at=datetime(2026, 1, 1))
    _asset(session, c)
    session.commit()
    with pytest.raises(cd.DistillConflictError) as exc:
        cd.start_run(session, platform="bilibili", author_id="A1", track="video")
    assert exc.value.code == "model_not_configured"

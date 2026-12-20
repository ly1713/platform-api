"""非视频内容（文章 / 图文 / 回答）的边界守卫。

文章导入把正文写进 ``Transcript``，同时把 ``download_status`` /
``transcribe_status`` 置为 ``done``。这两个状态是「内容事实」，不是某个任务
跑完的副作用：手动重新下载 / 重新转录、迟到的历史任务、或者强制重跑 workflow
都不能把它们改写成 ``skipped``，否则阅读页的正文会看起来被清掉。

本文件守三件事：

1. 非视频素材的入队接口直接回答 ``skipped/not_video``，不建任务、不重置状态；
   历史误标成 skipped 但实际有正文的行会顺手修回 done；
2. worker 的迟到任务也只补标 skipped，不降级已经 done 的状态；
3. 读取接口（详情 / 视频理解 / 爆款拆解）在还没有 workflow 运行时也按内容
   类型回答「不适用」，而不是让前端一直等一个永远不会来的 pending。
"""

import asyncio

from sqlalchemy import select

from app.models import (
    ContentItem,
    JobQueue,
    MediaAsset,
    PipelineRun,
    PipelineStep,
    Transcript,
)


def _seed_non_video(
    session,
    *,
    content_type="article",
    external_id="art-1",
    download_status="done",
    transcribe_status="done",
    text="文章正文",
):
    content = ContentItem(
        account_id=1,
        platform="wechat_mp" if content_type == "article" else "douyin",
        external_id=external_id,
        content_type=content_type,
        title="示例文章",
        author_name="作者",
        author_id="a1",
        url="https://mp.weixin.qq.com/s/x",
    )
    session.add(content)
    session.flush()
    asset = MediaAsset(
        content_id=content.id,
        relative_path=f"wechat_mp/{external_id}",
        download_status=download_status,
        transcribe_status=transcribe_status,
    )
    session.add(asset)
    session.flush()
    if text is not None:
        session.add(
            Transcript(
                asset_id=asset.id,
                language="zh",
                model="wechat_article",
                segments=[],
                full_text=text,
            )
        )
    session.commit()
    return content, asset


def test_asset_detail_exposes_content_type(client, session):
    _content, asset = _seed_non_video(session)
    body = client.get(f"/api/assets/{asset.id}").json()
    assert body["content"]["content_type"] == "article"


def test_article_retranscribe_preserves_done_and_creates_no_job(client, session):
    _content, asset = _seed_non_video(session)

    resp = client.post(f"/api/assets/{asset.id}/transcribe")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["job_id"] is None
    assert body["run_id"] is None
    assert body["skipped"] == "not_video"
    assert body["hint"]
    session.expire_all()
    row = session.get(MediaAsset, asset.id)
    assert row.transcribe_status == "done"
    assert session.query(JobQueue).filter_by(job_type="transcribe").count() == 0
    assert session.query(PipelineRun).count() == 0


def test_article_process_basic_preserves_done_and_tier(client, session):
    _content, asset = _seed_non_video(session)

    resp = client.post(
        f"/api/assets/{asset.id}/process", json={"tier": "basic"}
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["skipped"] == "not_video"
    assert body["tier"] == "basic"
    session.expire_all()
    row = session.get(MediaAsset, asset.id)
    assert row.transcribe_status == "done"
    assert (row.process_tier or "") == ""
    assert session.query(JobQueue).count() == 0


def test_article_download_preserves_done(client, session):
    _content, asset = _seed_non_video(session)

    resp = client.post(f"/api/assets/{asset.id}/download")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["job_id"] is None
    assert body["skipped"] == "not_video"
    session.expire_all()
    row = session.get(MediaAsset, asset.id)
    assert row.download_status == "done"
    assert session.query(JobQueue).filter_by(job_type="download").count() == 0


def test_article_retranscribe_heals_legacy_skipped_status_with_text(client, session):
    _content, asset = _seed_non_video(
        session, transcribe_status="skipped", text="历史文章正文"
    )

    resp = client.post(f"/api/assets/{asset.id}/transcribe")

    assert resp.status_code == 200, resp.text
    assert resp.json()["skipped"] == "not_video"
    session.expire_all()
    row = session.get(MediaAsset, asset.id)
    assert row.transcribe_status == "done"


def test_non_video_without_text_is_marked_skipped_not_left_pending(client, session):
    _content, asset = _seed_non_video(
        session,
        content_type="image",
        external_id="img-1",
        download_status="pending",
        transcribe_status="pending",
        text=None,
    )

    transcribe = client.post(f"/api/assets/{asset.id}/transcribe")
    download = client.post(f"/api/assets/{asset.id}/download")

    assert transcribe.status_code == 200 and transcribe.json()["skipped"] == "not_video"
    assert download.status_code == 200 and download.json()["skipped"] == "not_video"
    session.expire_all()
    row = session.get(MediaAsset, asset.id)
    assert row.transcribe_status == "skipped"
    assert row.download_status == "skipped"
    assert session.query(JobQueue).count() == 0


def test_reading_endpoints_report_not_video_without_any_run(client, session):
    _content, asset = _seed_non_video(session)

    understanding = client.get(f"/api/assets/{asset.id}/understanding").json()
    breakdown = client.get(f"/api/assets/{asset.id}/breakdown").json()

    assert understanding["status"] == "skipped"
    assert understanding["skip_reason"] == "not_video"
    assert breakdown["status"] == "skipped"
    assert breakdown["skip_reason"] == "not_video"


def test_late_worker_jobs_do_not_downgrade_done_article(session):
    from app.workers import handlers

    _content, done_asset = _seed_non_video(session)
    _content2, pending_asset = _seed_non_video(
        session,
        external_id="art-2",
        download_status="pending",
        transcribe_status="pending",
        text=None,
    )

    done_t = asyncio.run(
        handlers.handle_transcribe(session, {"asset_id": done_asset.id})
    )
    done_d = asyncio.run(handlers.handle_download(session, {"asset_id": done_asset.id}))
    pending_t = asyncio.run(
        handlers.handle_transcribe(session, {"asset_id": pending_asset.id})
    )
    pending_d = asyncio.run(
        handlers.handle_download(session, {"asset_id": pending_asset.id})
    )

    assert done_t.ok and done_t.skip_reason == ""
    assert done_d.ok and done_d.skip_reason == ""
    assert pending_t.ok and pending_t.skip_reason == "not_video"
    assert pending_d.ok and pending_d.skip_reason == "not_video"
    session.expire_all()
    assert session.get(MediaAsset, done_asset.id).transcribe_status == "done"
    assert session.get(MediaAsset, done_asset.id).download_status == "done"
    assert session.get(MediaAsset, pending_asset.id).transcribe_status == "skipped"
    assert session.get(MediaAsset, pending_asset.id).download_status == "skipped"


def test_force_transcribe_workflow_never_resets_article_done_step(session):
    from app.services.workflow_engine import register_workflow

    _content, asset = _seed_non_video(session)
    old_run = PipelineRun(asset_id=asset.id, status="done")
    session.add(old_run)
    session.flush()
    session.add(
        PipelineStep(
            run_id=old_run.id,
            step="transcribe",
            status="done",
            job_id=999999,
        )
    )
    session.commit()

    result = register_workflow(
        session, asset.id, ["transcribe"], force=["transcribe"], commit=True
    )

    run = session.scalar(
        select(PipelineRun)
        .where(PipelineRun.asset_id == asset.id)
        .order_by(PipelineRun.id.desc())
        .limit(1)
    )
    step = session.scalar(
        select(PipelineStep).where(
            PipelineStep.run_id == run.id, PipelineStep.step == "transcribe"
        )
    )
    assert step is not None and step.status == "done"
    assert result.queued_jobs == ()
    assert session.query(JobQueue).filter_by(job_type="transcribe").count() == 0
    session.refresh(asset)
    assert asset.transcribe_status == "done"


def test_enqueue_analyze_heals_legacy_non_video_asset_status(client, session):
    """文章历史被误标成 skipped（有正文）时，点「速览」顺带把状态列收正。"""
    from conftest import seed_usable_models

    seed_usable_models(session)
    _content, asset = _seed_non_video(
        session,
        download_status="skipped",
        transcribe_status="skipped",
        text="文章正文还在",
    )

    resp = client.post(f"/api/assets/{asset.id}/analyze")

    assert resp.status_code == 200, resp.text
    assert resp.json()["job_id"] is not None
    session.expire_all()
    row = session.get(MediaAsset, asset.id)
    assert row.transcribe_status == "done"
    assert row.download_status == "done"


def test_non_video_without_text_analyze_is_skipped_without_job(client, session):
    """没有正文的非视频（纯图片）点速览：返回 empty_transcript，不 409 不建任务。"""
    _content, asset = _seed_non_video(
        session,
        content_type="image",
        external_id="img-2",
        download_status="skipped",
        transcribe_status="skipped",
        text=None,
    )

    resp = client.post(f"/api/assets/{asset.id}/analyze")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["job_id"] is None
    assert body["skipped"] == "empty_transcript"
    session.expire_all()
    assert session.get(MediaAsset, asset.id).analyze_status == "skipped"
    assert session.query(JobQueue).count() == 0
    assert session.query(PipelineRun).count() == 0

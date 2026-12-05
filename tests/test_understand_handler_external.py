"""外派模式下内部处理器不得偷偷跑模型。

这条闸的理由是钱：用户在外派模式下以为平台不调模型，若处理器照常跑，平台就悄悄
花了一次大模型调用，而两边都不知道对方做了什么。测试直接调 handler 本体（不走
队列），验证它只把步骤退回 external 而完全不碰模型访问层。
"""

from sqlalchemy import select


def _asset(db, root_path):
    import os

    from app.models import (
        ContentItem,
        MediaAsset,
        PipelineRun,
        PipelineStep,
        StorageRoot,
        SystemSetting,
        Transcript,
    )
    from app.services.workflow_engine import register_workflow

    for key, value in (("understand_executor", "external"),):
        row = db.scalar(select(SystemSetting).where(SystemSetting.key == key))
        if row is None:
            db.add(SystemSetting(key=key, value=value))
        else:
            row.value = value
    db.add(StorageRoot(name="h-root", path=str(root_path), is_default=True))
    db.commit()

    content = ContentItem(account_id=1, platform="douyin", external_id="h1", content_type="video", title="t")
    db.add(content)
    db.flush()
    asset = MediaAsset(
        content_id=content.id,
        relative_path="douyin/h/1",
        video_file="v.mp4",
        download_status="done",
        transcribe_status="done",
    )
    db.add(asset)
    db.flush()
    db.add(Transcript(asset_id=asset.id, full_text="转录", language="zh", model="base"))
    db.commit()

    from app.core import storage

    directory = storage.resolve_asset_dir(db, asset)
    if directory:
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, "v.mp4"), "wb") as fh:
            fh.write(b"\x00" * 16)

    register_workflow(db, asset.id, ["breakdown"], commit=True)
    run = db.scalar(select(PipelineRun).where(PipelineRun.asset_id == asset.id))
    step = db.scalar(
        select(PipelineStep).where(PipelineStep.run_id == run.id, PipelineStep.step == "understand_video")
    )
    return asset, run, step


def _force_internal_state(db, step):
    """模拟「改造前遗留的 job 落到 handler」：步骤被改成 queued 并挂了 job_id。"""
    step.status = "queued"
    step.job_id = 999
    db.commit()


def test_handler_does_not_call_model_when_external(session, tmp_path, monkeypatch):
    import asyncio

    from app.workers import handlers

    asset, _run, step = _asset(session, tmp_path)
    _force_internal_state(session, step)

    called: list[int] = []

    async def _boom(db_, asset_id, **kwargs):
        called.append(asset_id)
        raise AssertionError("外派模式下不该调用内部理解")

    monkeypatch.setattr("app.services.understand_service.run_understand", _boom)
    asyncio.run(handlers.handle_understand_video(session, {"asset_id": asset.id}))

    assert called == []
    session.refresh(step)
    assert step.status == "external"
    assert step.job_id is None, "残留 job_id 会让 job 收尾时把 external 覆盖成 done"


def test_handler_runs_when_fallback_marker_present(session, tmp_path, monkeypatch):
    """兜底那一次必须真的跑：标记存在时闸门让路，否则兜底永远不生效。"""
    import asyncio

    from app.services.workflow_engine import FALLBACK_ERROR_PREFIX
    from app.workers import handlers

    asset, _run, step = _asset(session, tmp_path)
    _force_internal_state(session, step)
    step.error = f"{FALLBACK_ERROR_PREFIX}外部 agent 3 次均未回传"
    session.commit()

    called: list[int] = []

    async def _fake(db_, asset_id, **kwargs):
        called.append(asset_id)

    monkeypatch.setattr("app.services.understand_service.run_understand", _fake)
    asyncio.run(handlers.handle_understand_video(session, {"asset_id": asset.id}))
    assert called == [asset.id]

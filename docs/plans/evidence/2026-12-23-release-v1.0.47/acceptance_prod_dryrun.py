#!/usr/bin/env python3
"""生产库只读演练：确认已安装 NAS 的默认额度 + 补下载额度上限（全程回滚，不落库）。

在 NAS 的 API 容器内执行（用容器默认的生产库连接，但只做一个事务并在结束时
``db.rollback()``；``_backfill_downloads`` / ``ensure_download`` / ``enqueue`` 都不 commit，
所以不会写入任何内容）。

用订阅 201（增量订阅，生产库里有 62 条「已入库但无素材」的视频）作为真实数据样本，
把 ``_backfill_downloads(..., limit=batch)`` 实际跑一遍：本轮最多只排 batch 条。
"""

from sqlalchemy import func, select

from app.core.sync_settings import get_sync_settings, pick_batch_size
from app.db import SessionLocal
from app.models import JobQueue, MediaAsset, Subscription
from app.services import sync_service


def main() -> int:
    db = SessionLocal()
    try:
        settings = get_sync_settings(db)
        print("resolved_sync_settings:", settings)
        picks = [pick_batch_size(settings) for _ in range(1000)]
        print(f"pick_batch_size x1000: min={min(picks)} max={max(picks)}")

        def count_jobs() -> int:
            return db.scalar(
                select(func.count()).select_from(JobQueue).where(JobQueue.job_type == "download")
            )

        def count_assets() -> int:
            return db.scalar(select(func.count()).select_from(MediaAsset))

        sub = db.get(Subscription, 201)
        if sub is None:
            print("subscription 201 not found")
            return 2

        jobs_before = count_jobs()
        assets_before = count_assets()
        batch = pick_batch_size(settings)
        queued, failed = sync_service._backfill_downloads(db, sub, limit=batch)
        jobs_mid = count_jobs()
        assets_mid = count_assets()
        db.rollback()
        jobs_after = count_jobs()
        assets_after = count_assets()

        print(
            "dry_run_subscription=201",
            f"batch={batch}",
            f"queued={queued}",
            f"failed={failed}",
            f"jobs_before={jobs_before}",
            f"jobs_mid={jobs_mid}",
            f"jobs_after_rollback={jobs_after}",
            f"assets_before={assets_before}",
            f"assets_mid={assets_mid}",
            f"assets_after_rollback={assets_after}",
        )

        ok = (
            queued <= batch
            and jobs_mid - jobs_before == queued
            and jobs_after == jobs_before
            and assets_after == assets_before
            and 10 <= batch <= 18
        )
        print("DRY_RUN_OK" if ok else "DRY_RUN_FAILED")
        return 0 if ok else 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())

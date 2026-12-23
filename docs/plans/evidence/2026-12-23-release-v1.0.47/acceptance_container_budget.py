#!/usr/bin/env python3
"""部署镜像内验证：全量同步每轮最多按「每次同步数量」排下载（独立临时 SQLite，不碰生产库）。

跑法（在 NAS 上管道进 API 容器，镜像内没有 pytest，故不依赖测试夹具）::

    ssh fnos "docker exec -i platform-api-platform-api-1 python -" < acceptance_container_budget.py
"""

import asyncio
import base64
import json
import os
import tempfile

# 必须在 import app.* 之前改掉数据库地址/数据目录，确保绝不连生产 PG、不碰 /data。
_TMP = tempfile.mkdtemp(prefix="acc-sync-budget-")
os.environ["PLATFORM_DATABASE_URL"] = "sqlite:///" + os.path.join(_TMP, "acc.db")
os.environ["PLATFORM_DATA_DIR"] = _TMP
os.environ["PLATFORM_SERVE_FRONTEND"] = "false"
_KEY = base64.b64encode(os.urandom(32)).decode()
os.environ["PLATFORM_CREDENTIAL_ENC_KEY"] = _KEY

from sqlalchemy import create_engine, func, select  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import app.config as config  # noqa: E402
import app.models  # noqa: E402, F401 注册全部模型
from app.core.crypto import encrypt_credential  # noqa: E402
from app.db import Base  # noqa: E402
from app.models import (  # noqa: E402
    AccountCredential,
    JobQueue,
    MediaAsset,
    PlatformAccount,
    Subscription,
    SystemSetting,
)
from app.services import sync_service  # noqa: E402

config.settings.credential_enc_key = _KEY
import app.core.crypto as crypto  # noqa: E402

crypto._key = None

_ITEMS: list[dict] = []


def _item(ext: str) -> dict:
    return {
        "external_id": ext,
        "content_type": "video",
        "title": f"t-{ext}",
        "author_name": "验收UP主",
        "url": f"https://example.com/{ext}",
    }


async def _fake_fetch(self, credential, source_type, remote_id, limit, *, full=False):
    return list(_ITEMS)


def _new_session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    return engine, Session()


def _seed(db, *, only_new: bool = False):
    acc = PlatformAccount(
        platform="bilibili", display_name="验收号", credential_kind="cookie", status="active"
    )
    db.add(acc)
    db.flush()
    acc.credential = AccountCredential(ciphertext=encrypt_credential({"sessdata": "x"}))
    sub = Subscription(
        account_id=acc.id,
        platform="bilibili",
        source_type="favorite",
        remote_id="acc-fav",
        title="验收收藏",
        enabled=True,
        auto_download=True,
        only_new=only_new,
    )
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return sub


def _set_batch(db, lo: int, hi: int) -> None:
    for key, value in (("sync_batch_min", lo), ("sync_batch_max", hi)):
        db.add(SystemSetting(key=key, value=str(value)))
    db.commit()


def _jobs(db):
    return db.scalars(select(JobQueue).where(JobQueue.job_type == "download")).all()


def _finish_downloads(db) -> None:
    for job in _jobs(db):
        db.delete(job)
    for asset in db.scalars(select(MediaAsset)).all():
        if asset.download_status == "pending":
            asset.download_status = "done"
            asset.video_file = f"videos/{asset.id}.mp4"
    db.commit()


def _install_fake_fetch() -> None:
    from app.modules.bilibili import BilibiliAdapter

    BilibiliAdapter.fetch_source = _fake_fetch


def scenario_defaults() -> dict:
    engine, db = _new_session()
    try:
        _install_fake_fetch()
        sub = _seed(db)
        globals()["_ITEMS"] = [_item(f"d{i}") for i in range(25)]
        run = asyncio.run(sync_service.run_subscription_sync(db, sub))
        jobs = len(_jobs(db))
        result = {
            "scenario": "defaults_no_saved_settings",
            "items": 25,
            "added": run.added,
            "download_jobs": jobs,
            "expected_batch_range": [10, 18],
            "ok": run.added == 25 and 10 <= jobs <= 18,
        }
        print(json.dumps(result, ensure_ascii=False))
        return result
    finally:
        db.close()
        engine.dispose()


def scenario_batch_two() -> dict:
    engine, db = _new_session()
    try:
        _install_fake_fetch()
        sub = _seed(db)
        _set_batch(db, 2, 2)
        globals()["_ITEMS"] = [_item(f"v{i}") for i in range(5)]

        run1 = asyncio.run(sync_service.run_subscription_sync(db, sub))
        jobs1 = len(_jobs(db))
        _finish_downloads(db)

        globals()["_ITEMS"] = []
        run2 = asyncio.run(sync_service.run_subscription_sync(db, sub))
        jobs2 = len(_jobs(db))
        _finish_downloads(db)

        run3 = asyncio.run(sync_service.run_subscription_sync(db, sub))
        jobs3 = len(_jobs(db))
        assets = db.scalar(select(func.count()).select_from(MediaAsset))
        result = {
            "scenario": "configured_batch_2",
            "round1": {"added": run1.added, "download_jobs": jobs1},
            "round2": {"queued": run2.queued, "download_jobs": jobs2},
            "round3": {"queued": run3.queued, "download_jobs": jobs3},
            "assets_total": assets,
            "ok": (
                run1.added == 5
                and jobs1 == 2
                and run2.queued == 2
                and jobs2 == 2
                and run3.queued == 1
                and jobs3 == 1
                and assets == 5
            ),
        }
        print(json.dumps(result, ensure_ascii=False))
        return result
    finally:
        db.close()
        engine.dispose()


def main() -> int:
    results = [scenario_defaults(), scenario_batch_two()]
    ok = all(r["ok"] for r in results)
    print("ALL_OK" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

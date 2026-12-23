"""「全量下载 / 增量下载」两档的真值测试。

用户的定义很直接：

- **增量** = 从现在开始的新视频下载（默认）；
- **全量** = 这个来源名下的所有视频都下载。

这一档语义在代码里就是 ``Subscription.only_new``（True=增量、False=全量）。
本文件守三件在过去会悄悄不成立的事：

1. 全量会把**已入库但没下来**的视频（历史孤儿、下载失败、文件丢了）重新排进下载
   队列，并把这个数字记在 ``sync_run.queued`` —— 否则「全量同步完成：新增 0 条」
   看起来像什么都没做；
2. 全量抓取不会被增量那 10~18 条的随机批量卡住，也不会被 ``max_items``（单次入库
   上限，增量节流阀）截断；但**每轮真正排进下载队列的条数**必须受「每次同步数量」
   约束（新内容 + 历史补下载共用同一份额度），剩下的等下一轮继续补，不能一轮灌爆；
3. 增量档绝不碰历史内容：不刷新字段、不补下载，保持"从现在开始"的字面语义。
"""

import asyncio

from sqlalchemy import select

from app.models import (
    AccountCredential,
    ContentItem,
    ContentSource,
    JobQueue,
    MediaAsset,
    PlatformAccount,
    Subscription,
)
from app.services import sync_service


def _seed(session, *, platform="bilibili", **sub_kwargs):
    from app.core.crypto import encrypt_credential

    acc = PlatformAccount(
        platform=platform, display_name="主号", credential_kind="cookie", status="active"
    )
    session.add(acc)
    session.flush()
    acc.credential = AccountCredential(ciphertext=encrypt_credential({"sessdata": "x"}))
    kwargs = dict(
        account_id=acc.id,
        platform=platform,
        source_type="favorite",
        remote_id="fav-all",
        title="全部收藏",
        enabled=True,
        auto_download=True,
    )
    kwargs.update(sub_kwargs)
    sub = Subscription(**kwargs)
    session.add(sub)
    session.commit()
    session.refresh(sub)
    return acc, sub


def _patch_fetch(monkeypatch, platform, items, *, seen=None):
    """装一个会记录被要求拉多少条的假适配器。"""

    async def fake_fetch(self, credential, source_type, remote_id, limit, *, full=False):
        if seen is not None:
            seen.append({"limit": limit, "full": full})
        return list(items)

    target = f"app.modules.{platform}.{platform.capitalize()}Adapter.fetch_source"
    monkeypatch.setattr(target, fake_fetch, raising=False)


def _item(ext, **over):
    base = {
        "external_id": ext,
        "content_type": "video",
        "title": f"t-{ext}",
        "author_name": "UP主",
        "url": f"https://example.com/{ext}",
    }
    base.update(over)
    return base


def _download_jobs(session):
    return session.scalars(
        select(JobQueue).where(JobQueue.job_type == "download")
    ).all()


def _set_batch(session, lo, hi):
    """写入「每次同步数量」区间（模拟用户在设置页保存过 / 老库里的值）。"""
    from app.models import SystemSetting

    for key, value in (("sync_batch_min", lo), ("sync_batch_max", hi)):
        row = session.get(SystemSetting, key)
        if row is None:
            row = SystemSetting(key=key, value=str(value))
            session.add(row)
        else:
            row.value = str(value)
    session.commit()


def _finish_downloads(session):
    """把当前已排队的下载都模拟成「已下完」：删任务、素材置 done 并写文件名。"""
    for job in _download_jobs(session):
        session.delete(job)
    for asset in session.scalars(select(MediaAsset)).all():
        if asset.download_status == "pending":
            asset.download_status = "done"
            asset.video_file = f"videos/{asset.id}.mp4"
    session.commit()


# ------------------------------------------------------- 全量：补下载历史视频


def test_full_sync_queues_download_for_already_imported_content(session, monkeypatch):
    """全量必须把**本次没抓到**的历史内容也补进下载队列。

    场景：先增量同步进来两条，其中一条没有 media_asset（历史孤儿内容：只写了
    content_item）。之后再跑一次全量，只抓到其中一条 —— 另一条也必须被排进下载，
    因为全量的承诺是"这个来源名下所有视频都下载"，而不是"这次抓到的那几条"。
    """
    _, sub = _seed(session, only_new=False)
    _patch_fetch(monkeypatch, "bilibili", [_item("v1"), _item("v2")])
    asyncio.run(sync_service.run_subscription_sync(session, sub))

    # 制造孤儿：删掉 v2 的素材行，模拟"内容登记了但素材库里没有"。
    # v1 的下载任务留着不动 —— 它本来就还在队列里等着下，全量不该重复投递。
    v2 = session.scalar(select(ContentItem).where(ContentItem.external_id == "v2"))
    asset = session.scalar(select(MediaAsset).where(MediaAsset.content_id == v2.id))
    session.delete(asset)
    session.commit()
    assert len(_download_jobs(session)) == 2  # 首轮：v1、v2 各一个

    # 这次只抓到 v1（老视频不在最新一页里）
    _patch_fetch(monkeypatch, "bilibili", [_item("v1")])
    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert run.status == "success"
    assert run.added == 0
    assert run.queued == 1, "全量必须把没下来的历史视频补进队列，且只补缺的那一条"
    assert session.scalar(select(MediaAsset).where(MediaAsset.content_id == v2.id)) is not None
    assert len(_download_jobs(session)) == 2


def test_full_sync_requeues_failed_downloads(session, monkeypatch):
    """下载失败过的视频，全量要重新排队并把状态退回 pending。"""
    _, sub = _seed(session, only_new=False)
    _patch_fetch(monkeypatch, "bilibili", [_item("v1")])
    asyncio.run(sync_service.run_subscription_sync(session, sub))

    asset = session.scalar(select(MediaAsset))
    asset.download_status = "error"
    asset.error = "上次 403"
    session.commit()
    for job in _download_jobs(session):
        session.delete(job)
    session.commit()

    _patch_fetch(monkeypatch, "bilibili", [_item("v1")])
    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert run.queued == 1
    session.refresh(asset)
    assert asset.download_status == "pending", "重排后不能还挂着上一次的红色失败"
    assert asset.error == ""


def test_full_sync_requeues_done_asset_without_file(session, monkeypatch):
    """状态写着 done 但视频文件名为空的，等于没下，全量要补。"""
    _, sub = _seed(session, only_new=False)
    _patch_fetch(monkeypatch, "bilibili", [_item("v1")])
    asyncio.run(sync_service.run_subscription_sync(session, sub))

    asset = session.scalar(select(MediaAsset))
    asset.download_status = "done"
    asset.video_file = ""
    session.commit()
    for job in _download_jobs(session):
        session.delete(job)
    session.commit()

    _patch_fetch(monkeypatch, "bilibili", [_item("v1")])
    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert run.queued == 1


def test_full_sync_does_not_double_queue_an_already_pending_download(session, monkeypatch):
    """已经在队列里等着下的，不能重复投递，也不该算进这一轮的 queued。"""
    _, sub = _seed(session, only_new=False)
    _patch_fetch(monkeypatch, "bilibili", [_item("v1")])
    asyncio.run(sync_service.run_subscription_sync(session, sub))
    queued_before = len(_download_jobs(session))
    assert queued_before == 1

    _patch_fetch(monkeypatch, "bilibili", [_item("v1")])
    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert run.queued == 0
    assert len(_download_jobs(session)) == queued_before


def test_full_sync_skips_content_of_other_subscriptions(session, monkeypatch):
    """补下载只针对**本订阅名下**的内容，不能把别的订阅的素材也拉进来。"""
    acc, sub = _seed(session, only_new=False)
    other = Subscription(
        account_id=acc.id,
        platform="bilibili",
        source_type="favorite",
        remote_id="fav-other",
        title="另一个收藏夹",
        enabled=True,
        auto_download=True,
        only_new=False,
    )
    session.add(other)
    session.commit()

    _patch_fetch(monkeypatch, "bilibili", [_item("other1")])
    asyncio.run(sync_service.run_subscription_sync(session, other))
    for job in _download_jobs(session):
        session.delete(job)
    for asset in session.scalars(select(MediaAsset)).all():
        session.delete(asset)
    session.commit()

    _patch_fetch(monkeypatch, "bilibili", [_item("mine1")])
    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert run.queued == 0, "别的订阅的孤儿内容不属于本次全量的范围"


def test_full_sync_without_auto_download_does_not_queue(session, monkeypatch):
    """没开下载的订阅，全量也不该偷偷排下载任务。"""
    _, sub = _seed(session, only_new=False, auto_download=False)
    _patch_fetch(monkeypatch, "bilibili", [_item("v1")])
    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert run.queued == 0
    assert _download_jobs(session) == []


# ----------------------------------------------------- 全量：抓取范围真的变大


def test_full_sync_asks_adapter_for_full_range(session, monkeypatch):
    """全量要把"深翻"这个档位传给适配器，并且不受 max_items 截断。"""
    seen: list[dict] = []
    _, sub = _seed(session, only_new=False, max_items=2)
    items = [_item(f"v{i}") for i in range(5)]
    _patch_fetch(monkeypatch, "bilibili", items, seen=seen)

    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert seen and seen[0]["full"] is True
    assert seen[0]["limit"] == sync_service._FULL_FETCH_CEIL
    assert run.added == 5, "全量不能被 max_items（增量节流阀）截断"


def test_incremental_sync_is_default_and_stays_shallow(session, monkeypatch):
    """默认档就是增量：不深翻、不补下载、按批量区间取条数。"""
    seen: list[dict] = []
    _, sub = _seed(session)  # only_new 默认 True
    _patch_fetch(monkeypatch, "bilibili", [_item("v1")], seen=seen)

    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert seen and seen[0]["full"] is False
    assert seen[0]["limit"] <= sync_service._SYNC_FETCH_LIMIT
    assert run.queued == 0


def test_incremental_sync_does_not_backfill_or_refresh(session, monkeypatch):
    """增量档不碰历史：老内容既不被刷新字段，也不会被补下载。"""
    _, sub = _seed(session)  # 增量
    _patch_fetch(monkeypatch, "bilibili", [_item("v1", title="旧标题")])
    asyncio.run(sync_service.run_subscription_sync(session, sub))

    v1 = session.scalar(select(ContentItem).where(ContentItem.external_id == "v1"))
    asset = session.scalar(select(MediaAsset).where(MediaAsset.content_id == v1.id))
    session.delete(asset)
    session.commit()
    for job in _download_jobs(session):
        session.delete(job)
    session.commit()

    _patch_fetch(monkeypatch, "bilibili", [_item("v1", title="新标题")])
    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert run.updated == 0
    assert run.queued == 0
    session.refresh(v1)
    assert v1.title == "旧标题"


def test_full_sync_caps_downloads_per_run_and_drains_over_rounds(session, monkeypatch):
    """一轮全量最多按「每次同步数量」排下载；剩下的历史内容分轮补完。

    复现 NAS 的爆发场景：首次全量抓到 5 条、配置每次 2 条 —— 内容可以 5 条都入库，
    但这一轮只能排 2 条下载；之后每轮再补 2 条，直到 5 条全部下完。
    这就是抖小云「BatchCount 满了等下一轮」的均匀节奏。
    """
    _, sub = _seed(session, only_new=False)
    _set_batch(session, 2, 2)
    _patch_fetch(monkeypatch, "bilibili", [_item(f"v{i}") for i in range(5)])

    run1 = asyncio.run(sync_service.run_subscription_sync(session, sub))
    assert run1.status == "success"
    assert run1.added == 5, "内容照常全部入库，只是下载分轮"
    assert len(_download_jobs(session)) == 2, "首轮新内容最多只能排 2 条下载"

    _finish_downloads(session)
    _patch_fetch(monkeypatch, "bilibili", [])
    run2 = asyncio.run(sync_service.run_subscription_sync(session, sub))
    assert run2.queued == 2, "第二轮从历史积压里再补 2 条"
    assert len(_download_jobs(session)) == 2

    _finish_downloads(session)
    run3 = asyncio.run(sync_service.run_subscription_sync(session, sub))
    assert run3.queued == 1, "第三轮补完最后 1 条"
    assert len(_download_jobs(session)) == 1
    assert len(session.scalars(select(MediaAsset)).all()) == 5


def test_new_items_and_backfill_share_one_batch_budget(session, monkeypatch):
    """本轮新内容排掉的下载额度，要从全量补下载里扣掉，不能各算一份。"""
    _, sub = _seed(session, only_new=False, auto_download=False)
    _set_batch(session, 3, 3)
    # 先入库两条「老内容」但不下载（模拟已安装用户历史积压）。
    _patch_fetch(monkeypatch, "bilibili", [_item("old1"), _item("old2")])
    asyncio.run(sync_service.run_subscription_sync(session, sub))
    assert _download_jobs(session) == []

    sub.auto_download = True
    session.commit()
    _patch_fetch(monkeypatch, "bilibili", [_item("new1"), _item("new2")])
    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert run.added == 2
    assert run.queued == 1, "新内容占 2 条额度，补下载只能再补 1 条"
    assert len(_download_jobs(session)) == 3


def test_full_sync_without_saved_settings_uses_safe_default_batch(session, monkeypatch):
    """已安装但没保存过同步设置的用户：走内置默认 10~18 条/轮，不会一次全排。"""
    _, sub = _seed(session, only_new=False)
    _patch_fetch(monkeypatch, "bilibili", [_item(f"v{i}") for i in range(25)])

    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert run.added == 25
    jobs = _download_jobs(session)
    assert 10 <= len(jobs) <= 18, "默认每轮 10~18 条，不能把 25 条一次全排进队列"


def test_stored_over_ceiling_batch_is_clamped_for_existing_installs(session, monkeypatch):
    """老库里存了超上限的每次同步数量（如 99）：读取时钳到 30，已安装用户同样受保护。"""
    _, sub = _seed(session, only_new=False)
    _set_batch(session, 25, 99)
    _patch_fetch(monkeypatch, "bilibili", [_item(f"v{i}") for i in range(40)])

    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert run.added == 40
    assert 25 <= len(_download_jobs(session)) <= 30


def test_adapter_without_full_keyword_still_works(session, monkeypatch):
    """老签名的适配器（四参数）不能被这个档位弄挂。"""

    async def legacy_fetch(self, credential, source_type, remote_id, limit):
        return [_item("v1")]

    monkeypatch.setattr(
        "app.modules.bilibili.BilibiliAdapter.fetch_source", legacy_fetch, raising=False
    )
    _, sub = _seed(session, only_new=False)

    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert run.status == "success"
    assert run.added == 1


# ------------------------------------------------------------ 归属关系正确性


def test_backfill_only_counts_active_sources(session, monkeypatch):
    """已停用的来源关系不再算在这个订阅名下（取消订阅后不该继续补下载）。"""
    _, sub = _seed(session, only_new=False)
    _patch_fetch(monkeypatch, "bilibili", [_item("v1")])
    asyncio.run(sync_service.run_subscription_sync(session, sub))

    source = session.scalar(select(ContentSource))
    source.active = False
    session.commit()
    for job in _download_jobs(session):
        session.delete(job)
    for asset in session.scalars(select(MediaAsset)).all():
        session.delete(asset)
    session.commit()

    _patch_fetch(monkeypatch, "bilibili", [])
    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert run.queued == 0


def test_backfill_single_failure_does_not_abort_whole_sync(session, monkeypatch):
    """补下载里一条入队失败：其余条目照常入队，失败写进 run.error，坏条目回滚。"""
    _, sub = _seed(session, only_new=False)
    _patch_fetch(monkeypatch, "bilibili", [_item("v1"), _item("v2")])
    asyncio.run(sync_service.run_subscription_sync(session, sub))

    contents = {
        row.external_id: row for row in session.scalars(select(ContentItem)).all()
    }
    assets = {
        row.content_id: row for row in session.scalars(select(MediaAsset)).all()
    }
    v1_asset = assets[contents["v1"].id]
    v2_asset = assets[contents["v2"].id]
    for asset in (v1_asset, v2_asset):
        asset.download_status = "error"
        asset.error = "上次失败"
    for job in _download_jobs(session):
        session.delete(job)
    session.commit()

    original = sync_service._ensure_download

    def flaky_enqueue(db, content, quality="best"):
        if content.external_id == "v2":
            raise RuntimeError("queue boom")
        return original(db, content, quality=quality)

    monkeypatch.setattr(sync_service, "_ensure_download", flaky_enqueue)
    _patch_fetch(monkeypatch, "bilibili", [_item("v1")])
    run = asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert run.status == "success"
    assert run.queued == 1
    assert "补下载有 1 条失败" in run.error
    session.expire_all()
    v1_row = session.get(MediaAsset, v1_asset.id)
    v2_row = session.get(MediaAsset, v2_asset.id)
    assert v1_row.download_status == "pending" and v1_row.error == ""
    assert v2_row.download_status == "error" and v2_row.error == "上次失败"
    jobs = _download_jobs(session)
    assert len(jobs) == 1
    assert jobs[0].payload["asset_id"] == v1_row.id

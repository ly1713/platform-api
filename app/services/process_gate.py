"""素材加工分档门控：从一批作品里决定各自加工档位（basic 转录 / advanced 视频理解）。

动态优先、绝不写死（沿用 `comment_gate.py` 范式，阈值来自 `process_settings`）：
  score = w_like*like + w_comment*comment + w_play*play   # 热度分
  下限：like < min_likes_floor → 不高于 basic                # 绝对不够格
  档位：score >= min_heat → advanced；否则 basic
  分位：按 score 降序，只有前 top_pct 份额可升到 advanced     # 随批自适应
  预算：advanced 受 budget 约束，超出的从最低分起降回 basic
  在途：入队前再按「在途 job + 本次待入队」计一次，超 budget 不建 job（全局上限）
  不降级：已 advanced 的候选保持 advanced，分数/分位/预算都不降

职责划分（对应设计 §6.1「动态门控决定是否升级」）：
- `select_tier`：纯函数，只做档位决策（不碰 DB）。
- `select_targets` / `enqueue_process_jobs`：把决策接到采集/同步/下载链路上——取最新指标快照
  作为候选，只有 advanced 档自动入队 `understand_video`，并去重、跳过已加工者。
  basic（转录）是既有独立管线，不在本门控范围。仅对**已下载视频**的素材入队：视频理解要读本地
  视频，未下载就入队只会失败重试。
- `replenish_process_jobs`：存量回扫（worker 周期调用）。事件触发时预算满被挡下的候选不会再被
  任何事件碰到，这里按同一套 `select_tier` / 预算 / workflow 登记给存量候选续命：预算一空出来，
  就继续按热度从高到低定档入队，不再依赖“下次再被同步 touch 到”。

预算语义（I1 修正）：`select_tier` 的 `top_pct`（分位）与 `budget`（预算）都是**批内相对量**，
单条调用（`handle_download` 每次只传当前这一条）必然令二者退化。因此在**入队层**增加一道
**在途预算**（全局）：把「当前 queued/running 的 advanced job」计入已用预算，只在剩余额度内入队。
这样无论调用方是批量（crawl/sync）还是单条（下载完成），`budget` 都能真正约束在途 job 上限；
`top_pct` 仍是批内相对量，仅批量路径有语义（见设置页「单批预算 / 热门分位」说明）。
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session, load_only

from app.models import ContentItem, JobQueue, MediaAsset

# 档位从低到高；"" 表示尚未加工。
_RANK = {"": 0, "basic": 1, "advanced": 2}

# 档位 -> 落地 job 类型。只有 advanced（视频理解，一次视频模型调用）需要自动入队；
# basic（转录）走既有独立管线，不在本门控范围。
_TIER_JOB = {"advanced": "understand_video"}
# 分档加工优先级：低于核心管线（download/transcribe/analyze=100），高于评论富集(150)。
_PROCESS_PRIORITY = 120


def _score(c: dict, s: dict) -> float:
    """热度分：加权求和（缺失指标按 0）。"""
    return (
        float(s["weight_like"]) * float(c.get("like") or 0)
        + float(s["weight_comment"]) * float(c.get("comment") or 0)
        + float(s["weight_play"]) * float(c.get("play") or 0)
    )


def _percentile_take(n: int, top_pct: float) -> int:
    """前 top_pct 份额可升到 advanced 的名额（整数分位，避免浮点 off-by-one）。

    `round(0.2*5)` 之类的浮点误差会多放行一条；这里以万分位整数做 ceil，
    并至少放行 1 条——分位是「上界」而非「门槛」，最优者够格仍应可升级。
    """
    if n <= 0:
        return 0
    pct = float(top_pct)
    if pct >= 1.0:
        return n
    if pct <= 0.0:
        return 1
    num = int(round(pct * 10000))
    return max(1, -(-(n * num) // 10000))  # ceil(n*num/10000)


def select_tier(candidates: list[dict], s: dict) -> list[dict]:
    """为每个候选决定加工档位，返回等长结果（含 score / reason）。

    输入候选：`{"content_id", "like", "comment", "play", "existing_tier"}`。
    输出：`{"content_id", "tier", "score", "reason"}`，顺序与输入一致。
    """
    n = len(candidates)
    if n == 0:
        return []

    floor = float(s["min_likes_floor"])
    take = _percentile_take(n, s.get("top_pct", 1.0))
    budget = int(s["budget"])

    scored = [_score(c, s) for c in candidates]
    order = sorted(range(n), key=lambda i: scored[i], reverse=True)
    rank = {idx: r for r, idx in enumerate(order)}

    entries: list[dict] = []
    for i, c in enumerate(candidates):
        like = float(c.get("like") or 0)
        existing = str(c.get("existing_tier") or "")
        locked = existing == "advanced"  # 已 advanced 不降级

        if locked:
            tier = "advanced"
            reason = "已高级（不降级）"
        else:
            min_heat = float(s["min_heat"])
            if like < floor:
                tier = "basic"
                reason = f"点赞 {like:g} < 下限 {floor:g}"
            elif rank[i] >= take:
                tier = "basic"
                reason = f"未入前 {float(s.get('top_pct', 1.0)):.0%} 热度分位"
            elif scored[i] >= min_heat:
                tier = "advanced"
                reason = f"热度 {scored[i]:g} ≥ 高级阈值 {min_heat:g}"
            else:
                tier = "basic"
                reason = f"热度 {scored[i]:g} 不足高级阈值 {min_heat:g}"

        entries.append(
            {
                "content_id": c.get("content_id"),
                "tier": tier,
                "score": scored[i],
                "reason": reason,
                "_locked": locked,
            }
        )

    # 预算：advanced 超过 budget 时，从最低分起降回 basic（已 advanced 的不动）。
    active = [e for e in entries if e["tier"] == "advanced"]
    if len(active) > budget:
        demotable = sorted(
            (e for e in active if not e["_locked"]), key=lambda e: e["score"]
        )
        for e in demotable[: len(active) - budget]:
            e["tier"] = "basic"
            e["reason"] = f"超出预算 {budget}，按分数降回普通"

    return [
        {"content_id": e["content_id"], "tier": e["tier"], "score": e["score"], "reason": e["reason"]}
        for e in entries
    ]


def _ready_assets(db: Session, content_ids: list[int]) -> dict[int, MediaAsset]:
    """批量取每个内容**已下载完成**的素材（同内容多条取最早一条）；固定 1 条 SQL。

    视频理解要读本地视频，故只对 `download_status == "done"` 的素材入队，
    否则 worker 只会因“素材尚未下载”反复失败重试。批量版避免存量回扫时
    每条内容各查一次（1 万条素材就是 1 万次 SQL）。
    """
    ids = [int(cid) for cid in dict.fromkeys(content_ids or [])]
    if not ids:
        return {}
    rows = db.scalars(
        select(MediaAsset)
        .where(
            MediaAsset.content_id.in_(ids),
            MediaAsset.download_status == "done",
            MediaAsset.deleted_at.is_(None),
        )
        .order_by(MediaAsset.id)
    ).all()
    out: dict[int, MediaAsset] = {}
    for asset in rows:
        out.setdefault(asset.content_id, asset)
    return out


def _existing_tier(asset: MediaAsset) -> str:
    return str(asset.process_tier or "")


def _pending_understand_assets(db: Session) -> set[int]:
    """队列里 queued/running 的 understand_video job 对应的素材集合。

    同一 asset 若有多条重复 job（理论上 dedup 会拦，DB 层面仍可能残留），
    集合去重只计一条，避免重复扣预算。
    """
    rows = db.scalars(
        select(JobQueue).where(
            JobQueue.job_type.in_(tuple(_TIER_JOB.values())),
            JobQueue.status.in_(("queued", "running")),
        )
    ).all()
    pending: set[int] = set()
    for job in rows:
        aid = (job.payload or {}).get("asset_id")
        if aid is not None:
            pending.add(int(aid))
    return pending


def _inflight_assets(db: Session) -> set[int]:
    """当前占用全局高级档预算的素材集合。

    同时看两处：队列里 queued/running 的 understand_video job，以及工作流里已经
    登记、尚未走完的 understand_video 步骤（含 waiting_prerequisite / external）。
    两者都代表“这个素材迟早要跑一次理解”，只算其中一处都会让预算漏计。
    """
    from app.services.workflow_engine import active_understand_reservations

    return _pending_understand_assets(db) | active_understand_reservations(db)


def select_targets(
    db: Session, contents: list[ContentItem], *, settings: dict
) -> list[tuple[MediaAsset, str, str]]:
    """选出需自动加工的内容，返回 `[(asset, tier, reason), ...]`（tier == "advanced"）。

    候选来源：传入内容中 **`content_type == "video"` 且已下载完成**的素材（视频理解只对
    视频有意义）。指标取最新快照；无快照的候选不参与（`select_tier` 会把缺失记 0 分）。
    只有 advanced 档产出目标（basic 是既有的独立转录管线，无 job）。同一批按热度分位/预算
    决定，已 advanced 的不降级由 `select_tier` 保证。
    """
    from app.services import queries

    video_contents = [c for c in contents if c.content_type == "video"]
    if not video_contents:
        return []
    content_ids = [c.id for c in video_contents]
    assets = _ready_assets(db, content_ids)
    metrics = queries.latest_snapshots(db, content_ids)
    candidates: list[dict] = []
    by_id: dict[object, tuple[ContentItem, MediaAsset]] = {}
    for c in video_contents:
        asset = assets.get(c.id)
        if asset is None:
            continue
        m = metrics.get(c.id)
        if m is None:
            continue
        candidates.append(
            {
                "content_id": c.id,
                "like": m.like,
                "comment": m.comment,
                # The heat scorer treats None as unknown rather than a measured 0.
                "play": m.play,
                "existing_tier": _existing_tier(asset),
            }
        )
        by_id[c.id] = (c, asset)

    decisions = select_tier(candidates, settings)
    out: list[tuple[MediaAsset, str, str]] = []
    for d in decisions:
        if d["tier"] not in _TIER_JOB:
            continue  # basic：转录走既有独立管线，不在本分支自动范围
        c, asset = by_id[d["content_id"]]
        # 已加工到位的不重复入队（幂等，避免每次同步都重跑）：
        # 档位由 run_understand 落库，已达目标档即跳过；
        # 处理中途失败时档位未升，故仍会重试（配合队列 dedup 吸收重复）。
        if _RANK.get(_existing_tier(asset), 0) >= _RANK[d["tier"]]:
            continue
        out.append((asset, d["tier"], d["reason"]))
    return out


def enqueue_process_jobs(
    db: Session, contents: list[ContentItem], *, settings: dict
) -> int:
    """按动态门控为内容自动入队分档加工任务，返回**本次新建**的 job 条数。

    与 `comment_gate.enqueue_comment_jobs` 同构：只计算、只入队，不执行加工（worker 负责）。
    调用方需保证指标快照与素材状态已落库/提交，门控才读得到。
    `enqueue(dedup=True)` 会命中已有 queued/running 同类 job，这里先记录它们，
    才能把返回值如实报成「本次新建条数」。

    在途预算（I1）：先统计队列中已有的 advanced 在途 job，只在 `budget` 剩余额度内建新 job。
    这使下载完成路径（每次 batch=1）也受 `budget` 约束，而非「够热就无限升档」。
    """
    targets = select_targets(db, contents, settings=settings)
    if not targets:
        return 0
    from app.services.workflow_engine import (
        WorkflowInputError,
        active_understand_reservations,
        register_workflow,
    )

    inflight = _inflight_assets(db)
    # budget<=0 → 不新建（writer 侧已校验 budget>=0；这里对 0 也保持「无额度」语义）。
    remaining = max(0, int(settings["budget"]) - len(inflight))
    if remaining == 0:
        return 0

    created = 0
    for asset, _tier, _reason in targets:
        if asset.id in inflight:
            continue
        if created >= remaining:
            break  # 在途预算已用尽：够热也不再新建（超出部分由周期回扫续上）
        try:
            result = register_workflow(db, asset.id, ["understand_video"])
        except WorkflowInputError:
            continue
        # 只有「这一步真的被工作流接住了」才占预算。不能只看 created_steps：
        # 恢复一条之前 skipped 的步骤时它早就存在，created_steps 里没有它，
        # 但重新过闸门后确实会入队；也不能把被闸门 skip 掉的算进来，否则
        # 缺模型时会白白吃掉额度。
        if asset.id in active_understand_reservations(db):
            inflight.add(asset.id)
            created += 1
        from app.services import asset_service

        if result.queued_jobs:
            # 入队即置状态，前端轮询能立刻看到（与手动 API 行为一致）。
            asset_service.mark_pending(db, asset, stage="understand", commit=False)
        elif "understand_video" in result.skipped_steps:
            # 平台明确跳过时不写 pending：写了就是「显示排队中但队列里什么都没有」，
            # 用户会一直等一个永远不会开始的加工。写 ``skipped`` 而不是留空：留空在
            # 界面上读作「还没开始」，用户看不出是自己关的还是缺配置。
            asset_service.mark_skipped(db, asset, stage="understand", commit=False)
    db.commit()
    return created


def _backlog_contents(db: Session) -> list[ContentItem]:
    """取「存量里还可能被自动升到高级档」的视频内容，固定 1 条 SQL。

    条件与 `select_targets` 的入口过滤一致：视频、素材已下载完成且未删除、
    还没有判类结果、也还不是 advanced。只取 id / content_type 两列，避免把
    上万条内容的整行（含 JSON extra）都拉进内存。

    已以 ``error`` 收尾的转录/理解不参与回扫：失败需要人工重试，周期任务若
    自动重跑会在模型故障时每轮重复失败、重复计费。因缺模型被 ``skipped`` 的
    不在此列——配置恢复后应当自动续上（见 ``replenish_process_jobs``）。
    """
    from app.services import queries

    latest = queries.latest_snapshot_subquery()
    stmt = (
        select(ContentItem)
        .options(load_only(ContentItem.id, ContentItem.content_type))
        .join(MediaAsset, MediaAsset.content_id == ContentItem.id)
        .join(latest, latest.c.content_id == ContentItem.id)
        .where(
            ContentItem.content_type == "video",
            MediaAsset.download_status == "done",
            MediaAsset.deleted_at.is_(None),
            func.coalesce(MediaAsset.process_tier, "") != "advanced",
            func.coalesce(ContentItem.auto_category, "") == "",
            func.coalesce(MediaAsset.transcribe_status, "") != "error",
            func.coalesce(MediaAsset.understand_status, "") != "error",
        )
        .distinct()
    )
    return list(db.scalars(stmt).all())


def replenish_process_jobs(db: Session, *, settings: dict | None = None) -> int:
    """存量回扫：预算空出来后继续给未定档的合格视频定档入队，返回新建条数。

    过去门控只在下载完成 / 采集结束 / 同步结束三个事件上评估「本次碰到的内容」，
    预算满时够热的候选被直接丢弃（旧注释写「留待后续运行再定档」，但系统里并没有
    这个后续运行）。本函数就是那个后续运行：worker 周期调用，把库里尚未判类的
    已下载视频交给同一个 `enqueue_process_jobs`，沿用同一份 `select_tier`、同一套
    在途预算与 workflow 登记——不复制门控规则，也不直接建 job。

    两种空转保护：
    - 平台侧判定为 SKIP（执行器关闭 / 留空 / 缺模型 / 模型不可用）时直接返回 0，
      否则每轮都会把同一批候选的 skipped 步骤重开再跳过；
    - 在途预算已满时直接返回 0，不查全量候选。
    """
    from app.core.process_settings import get_process_settings
    from app.services.understand_dispatch import SKIP, decide_configuration

    if settings is None:
        settings = get_process_settings(db)
    budget = int(settings.get("budget", 0))
    if budget <= 0:
        return 0
    if decide_configuration(db).kind == SKIP:
        return 0
    if len(_inflight_assets(db)) >= budget:
        return 0
    contents = _backlog_contents(db)
    if not contents:
        return 0
    return enqueue_process_jobs(db, contents, settings=settings)

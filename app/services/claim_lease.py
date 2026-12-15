"""认领租约的通用算法：谁在做、做到什么时候、试过几次。

拆解（``breakdown_claim``）与视频理解（``understanding_claim``）要的是**同一套**
租约语义。两边各写一份的后果不是代码重复，而是**行为分叉**：修好一边的「同一 agent
重复认领要幂等」，另一边还是每次换 token；调了一边的过期回收，另一边把素材锁死。
用户看到的是两个功能对「外部 agent 失联」的反应不一样，却没有任何文档解释为什么。

所以这里只放**与业务无关的算法**：

- 租期怎么算、什么时候算过期；
- 认领时幂等/冲突/用尽三种判定，以及 ``attempts`` 的计数口径；
- 回传前 token 校验、释放、过期清点。

不放进来的（每个业务自己留着）：认领后产物状态怎么变、事件怎么发、过期后是兜底还是
报错。这些是**业务决策**，共用一个实现才是错的。

``ClaimStore`` 让业务侧用一张小适配器接入，而不是让本模块 import 各业务的模型——
否则两个业务会通过本模块互相 import，先绕成一圈再没人敢改。
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol


class ClaimConflict(Exception):
    """认领/回传的时机冲突（已被他人持有、租约过期、token 不匹配等）。

    由 API 层翻译成 409：格式没错，是时机不对，外部据此重新认领而不是改报告。
    """


class ClaimExhausted(ClaimConflict):
    """该素材的认领次数已用尽，不再外放。"""


class ClaimRetry(Exception):
    """存储层在提交认领时撞上唯一约束/写冲突（并发认领同一素材）。

    由 :class:`ClaimStore` 的实现抛出（抛之前必须先回滚自己的事务）。通用算法收到
    它后重读一行重判：此时能看到对方刚写进去的租约，返回 409，而不是把 IntegrityError
    漏成 500，也不会「两个 agent 都以为自己抢到了」（MOD6）。
    """


def now_utc() -> datetime:
    return datetime.utcnow()


def lease_deadline(minutes: int, now: datetime | None = None) -> datetime:
    """租约到期时间。至少 1 分钟，防止误配成 0 导致「刚认领就失联」。"""
    return (now or now_utc()) + timedelta(minutes=max(1, int(minutes)))


def is_live(claim: Any, now: datetime | None = None) -> bool:
    """租约是否仍然有效（有人正在做，别人不该抢）。

    ``lease_until`` 为 ``None`` 时按「无效」处理：那说明行写坏了，把它当成有效租约
    会让素材永久锁死，而按无效处理最坏只是被重复认领。
    """
    if claim is None or not claim.lease_token or claim.lease_until is None:
        return False
    return claim.lease_until > (now or now_utc())


@dataclass(frozen=True)
class ClaimOutcome:
    """认领结果。``renewed`` 表示「同一 agent 在租约内重复认领」。"""

    claim: Any
    renewed: bool


class ClaimStore(Protocol):
    """一个业务接入租约所需的最小接口。

    认领是「读-判-写」三步，必须在**同一个事务、同一把行锁**里完成，否则两个并发
    认领会同时读到「没人认领」然后都写 token，两个都以为自己抢到了（MOD6）。所以
    存储适配器除了取/建行与业务钩子，还要提供事务边界：

    - ``lock``：事务内锁住该素材的认领行（PostgreSQL 用 ``SELECT ... FOR UPDATE``，
      SQLite 退化为普通 SELECT——SQLite 的写本身串行，冲突由唯一约束兜底）；
    - ``commit`` / ``rollback``：提交或回滚这次认领；提交撞唯一约束时抛
      :class:`ClaimRetry`（先回滚再抛），通用算法收到后重读一行重判；
    - ``on_claimed`` / ``on_renewed``：**只改状态、不提交**（提交统一由 ``commit``）。
    """

    label: str
    """用于错误文案（"素材 12 已被 …" 里的主语）。"""

    def get(self, asset_id: int) -> Any | None: ...
    def lock(self, asset_id: int) -> Any | None: ...
    def new(self, asset_id: int) -> Any: ...
    def on_claimed(self, claim: Any, agent_name: str) -> None: ...
    def on_renewed(self, claim: Any, agent_name: str) -> None: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...


def claim(
    store: ClaimStore,
    asset_id: int,
    *,
    agent_name: str,
    lease_minutes: int,
    max_attempts: int,
    now: datetime | None = None,
) -> ClaimOutcome:
    """认领一条素材（原子：行锁 + 单事务提交，并发时只有一个赢家）。

    语义（设计 §3.2 / §6）：

    - 无人认领或租约已过期 → 建/续租约，``attempts += 1``，换**新** token。
    - **同一 agent** 在有效租约内重复认领 → 返回**同一** token（幂等，重试不丢租约）。
    - **别的 agent** 在有效租约内认领 → ``ClaimConflict``（附剩余分钟数）。
    - ``attempts`` 已达上限 → ``ClaimExhausted``。

    ``attempts`` 每次「拿到新租约」才 +1，幂等重复认领不 +1：它是「平台把这条素材
    交给外部的次数」，不是「agent 重试了几次」。
    """
    current = now or now_utc()
    name = (agent_name or "").strip()[:120] or "unknown"

    # 最多两轮：第一轮抢插新行时若撞上并发插入（ClaimRetry），第二轮一定能读到一个
    # 已提交/已存在的行，据此给出幂等续租或 409，而不是把 IntegrityError 漏成 500。
    for _ in range(2):
        existing = store.lock(asset_id)

        if existing is not None and is_live(existing, current):
            if existing.agent_name == name:
                # 幂等：同一 agent 在租约内重复认领，续租但不换 token。
                # 换 token 会让它上一次调用拿到的 token 立刻失效，这是纯粹的坑。
                existing.lease_until = lease_deadline(lease_minutes, current)
                try:
                    store.on_renewed(existing, name)
                    store.commit()
                except ClaimRetry:
                    continue
                return ClaimOutcome(existing, True)
            remaining = max(0, int((existing.lease_until - current).total_seconds() // 60))
            store.rollback()
            raise ClaimConflict(
                f"{store.label} {asset_id} 已被 {existing.agent_name} 认领，租约剩余约 {remaining} 分钟"
            )

        if existing is not None and (existing.attempts or 0) >= max_attempts:
            store.rollback()
            raise ClaimExhausted(
                f"{store.label} {asset_id} 已被认领 {existing.attempts} 次仍无人回传，不再外放"
            )

        row = existing if existing is not None else store.new(asset_id)
        row.agent_name = name
        row.lease_token = secrets.token_hex(16)
        row.claimed_at = current
        row.lease_until = lease_deadline(lease_minutes, current)
        row.attempts = (row.attempts or 0) + 1
        try:
            store.on_claimed(row, name)
            store.commit()
        except ClaimRetry:
            continue
        return ClaimOutcome(row, False)

    raise ClaimConflict(f"{store.label} {asset_id} 认领并发冲突，请重试")


def verify(store: ClaimStore, asset_id: int, lease_token: str, *, now: datetime | None = None) -> Any:
    """回传/释放前的租约校验：token 必须匹配且未过期。

    读取时锁行（与 claim 同口径）：校验通过后调用方在同一事务里写回传结果，
    锁一直持有到提交，避免「校验通过后被别人接管」的窗口。
    """
    row = store.get(asset_id) if not hasattr(store, "lock") else store.lock(asset_id)
    if row is None or not row.lease_token:
        raise ClaimConflict(f"{store.label} {asset_id} 当前无人认领，不接受回传")
    if not lease_token or not secrets.compare_digest(row.lease_token, lease_token):
        raise ClaimConflict(f"{store.label} {asset_id} 的租约凭据不匹配（可能已被他人接管，请重新认领）")
    if not is_live(row, now):
        raise ClaimConflict(f"{store.label} {asset_id} 的租约已过期（{row.lease_until.isoformat()}），请重新认领")
    return row


def clear(row: Any, *, now: datetime | None = None, keep_agent: bool = False) -> None:
    """清空租约（主动放弃 / 回传成功 / 过期回收都用它）。

    ``attempts`` 保留：它记的是「交给外部几次」，是历史事实，不是当前租约的状态。
    """
    row.lease_token = ""
    if not keep_agent:
        row.agent_name = ""
    row.lease_until = now or now_utc()

"""订阅查询与创建的单一入口：单例源收敛、幂等创建与冲突映射。

为什么要单独一个模块：订阅表有唯一约束 ``(account_id, source_type, remote_id)``，
但「收藏/稍后再看」是账号级单例源（同一账号同一类型最多一条），「关注列表」则是
一人一条。两套语义在多个接口里各写一份先查后写，结果就是：

- 同一个单例源出现两行时，开关读到软删行并把它复活（ACC12）；
- 并发创建撞唯一约束，IntegrityError 漏成 500（ACC8）。

统一到这里：``get_singleton`` 负责「活跃优先、按 id 排序、多行收敛」，
``get_or_create_singleton`` 负责「并发撞约束时回读复用」，``create_subscription``
路径统一把重复/归档翻译成可操作的 409。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import case, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.db_ops import ConflictError
from app.models import Subscription


def find_exact(
    db: Session, account_id: int, source_type: str, remote_id: str
) -> Subscription | None:
    """按唯一键 ``(account_id, source_type, remote_id)`` 查一行（含归档行）。"""
    return db.scalar(
        select(Subscription).where(
            Subscription.account_id == account_id,
            Subscription.source_type == source_type,
            Subscription.remote_id == remote_id,
        )
    )


def duplicate_message(sub: Subscription) -> str:
    """重复订阅的 409 文案：活跃与归档给出不同的下一步。"""
    if sub.deleted_at is not None:
        return (
            f"订阅 #{sub.id} 已归档，不能重复创建；"
            f"请先恢复它（POST /api/subscriptions/{sub.id}/restore）"
        )
    return f"订阅已存在（#{sub.id}），无需重复创建；如需修改请编辑该订阅"


def get_singleton(db: Session, account_id: int, source_type: str) -> Subscription | None:
    """取该账号下某个「单例源」订阅（收藏/稍后再看各最多一条）。

    规则（ACC12）：
    - 活跃行（``deleted_at IS NULL``）优先，按 id 升序取最早一条；
    - 没有活跃行时返回最早的一条归档行（调用方决定是否复活）；
    - 历史上若已经出现多条活跃行，保留最早那条，其余归档并停用，把数据收敛回
      「单例」语义，避免开关读写到软删行并把它复活。
    """
    rows = list(
        db.scalars(
            select(Subscription)
            .where(
                Subscription.account_id == account_id,
                Subscription.source_type == source_type,
            )
            .order_by(
                case((Subscription.deleted_at.is_(None), 0), else_=1),
                Subscription.id,
            )
        ).all()
    )
    if not rows:
        return None
    active = [row for row in rows if row.deleted_at is None]
    if not active:
        return rows[0]
    keep = active[0]
    converged = False
    for extra in active[1:]:
        extra.deleted_at = datetime.utcnow()
        extra.enabled = False
        converged = True
    if converged:
        db.commit()
    return keep


def get_or_create_singleton(
    db: Session,
    *,
    account_id: int,
    platform: str,
    source_type: str,
    remote_id: str,
    title: str = "",
) -> Subscription:
    """取或创建（复活）该账号的单例源订阅；并发撞唯一约束时回读复用而不是 500。

    调用方拿到的行可能已经 ``flush``，随后改 enabled / 意图字段并自己提交。
    """
    sub = get_singleton(db, account_id, source_type)
    if sub is None:
        sub = Subscription(
            account_id=account_id,
            platform=platform,
            source_type=source_type,
            remote_id=remote_id,
            title=title or source_type,
            enabled=False,
        )
        db.add(sub)
    else:
        if sub.deleted_at is not None:
            sub.deleted_at = None
        if remote_id and sub.remote_id != remote_id:
            sub.remote_id = remote_id
        if title and not sub.title:
            sub.title = title
    try:
        db.flush()
    except IntegrityError as exc:
        # 并发：另一个请求刚插入了同 (account_id, source_type, remote_id)。
        # 回滚后回读那一行并复用，让两个请求都成功（幂等）。
        db.rollback()
        reused = find_exact(db, account_id, source_type, remote_id) or get_singleton(
            db, account_id, source_type
        )
        if reused is None:
            raise ConflictError("订阅冲突，请刷新后重试") from exc
        if reused.deleted_at is not None:
            reused.deleted_at = None
        return reused
    return sub

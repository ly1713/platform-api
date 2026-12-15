"""状态迁移的唯一入口。

任务、工作流步骤、扫码会话、模型探测等有状态字段的推进都通过
:func:`transition` 完成：当前状态不在允许的起始状态集合里时抛
:class:`InvalidTransition`（继承 :class:`ConflictError`，HTTP 层映射为 409），
避免各模块各自 ``row.status = "done"`` 导致终态被覆盖、或非法跳转静默成功。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from app.core.db_ops import ConflictError


class InvalidTransition(ConflictError):
    """当前状态不允许转移到目标状态。"""

    def __init__(self, entity: str, current: Any, target: Any) -> None:
        self.entity = entity
        self.current = current
        self.target = target
        super().__init__(f"{entity} 状态不允许从 {current!r} 变更为 {target!r}")


def can_transition(obj: Any, field: str, target: str, allowed: Iterable[str]) -> bool:
    """只做判断，不修改对象：当前状态是否允许转移到 ``target``。"""
    return getattr(obj, field) in frozenset(allowed)


def transition(
    obj: Any,
    field: str,
    target: str,
    allowed: Iterable[str],
    *,
    timestamp_field: str | None = None,
    now: datetime | None = None,
    entity: str | None = None,
):
    """把 ``obj.<field>`` 从允许的起始状态迁移到 ``target``。

    ``allowed`` 是**允许的起始状态**集合；``current in allowed`` 才放行。
    可选写时间戳字段（``timestamp_field``），未传 ``now`` 时用 UTC 当前时间。
    """
    current = getattr(obj, field)
    if current not in frozenset(allowed):
        raise InvalidTransition(entity or type(obj).__name__, current, target)
    setattr(obj, field, target)
    if timestamp_field:
        setattr(obj, timestamp_field, now or datetime.utcnow())
    return obj

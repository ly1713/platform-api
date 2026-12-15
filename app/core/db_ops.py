"""数据库写入公共操作：原生 upsert 与唯一约束冲突归一。

所有「先查后写」的并发点统一走这里：

- :func:`upsert` 用数据库原生 ``INSERT ... ON CONFLICT``（PostgreSQL 与 SQLite
  同一套语义），把「查不到再插入」的竞态下沉到数据库约束，避免两个请求同时
  通过检查后一个 500。
- :func:`commit_or_conflict` / :func:`flush_or_conflict` 把意料之中的唯一约束
  冲突统一转成 :class:`ConflictError`；``app/main.py`` 的全局异常处理器把它和
  漏网的 ``IntegrityError`` 一起映射为 HTTP 409，而不是 500。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy.exc import IntegrityError


class ConflictError(Exception):
    """可预期的唯一约束/并发冲突；HTTP 层统一映射为 409。"""

    def __init__(self, message: str = "资源冲突，请刷新后重试") -> None:
        super().__init__(message)
        self.message = message


def _dialect_insert(db, model: Any):
    bind = db.get_bind()
    dialect = bind.dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        return pg_insert(model)
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        return sqlite_insert(model)
    raise RuntimeError(f"upsert 不支持的数据库方言：{dialect}")


def upsert(
    db,
    model: Any,
    values: dict[str, Any],
    *,
    conflict_on: Sequence[str],
    update: Sequence[str] | None = None,
    index_where: Any = None,
):
    """执行一条原生 ``INSERT ... ON CONFLICT`` 并返回执行结果（未提交）。

    - ``conflict_on``：唯一约束/唯一索引的列名列表。
    - ``update``：冲突时要用 ``excluded`` 覆盖的列；``None`` 表示冲突时什么也不做
      （``DO NOTHING``）。
    - ``index_where``：部分唯一索引的 ``WHERE`` 条件（与模型 ``Index`` 的
      ``dialect_options[dialect]["where"]`` 同形）。

    调用方负责 ``db.commit()``（或使用 :func:`commit_or_conflict`）。结果对象的
    ``rowcount`` 为 0 表示冲突且走了 ``DO NOTHING``。
    """
    stmt = _dialect_insert(db, model).values(**values)
    target = list(conflict_on)
    if update:
        stmt = stmt.on_conflict_do_update(
            index_elements=target,
            index_where=index_where,
            set_={column: stmt.excluded[column] for column in update},
        )
    else:
        stmt = stmt.on_conflict_do_nothing(
            index_elements=target,
            index_where=index_where,
        )
    return db.execute(stmt)


def commit_or_conflict(db, message: str = "资源冲突，请刷新后重试") -> None:
    """提交事务；撞唯一约束时回滚并抛 :class:`ConflictError`。"""
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ConflictError(message) from exc


def flush_or_conflict(db, message: str = "资源冲突，请刷新后重试") -> None:
    """flush 事务（不提交）；撞唯一约束时回滚并抛 :class:`ConflictError`。"""
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ConflictError(message) from exc

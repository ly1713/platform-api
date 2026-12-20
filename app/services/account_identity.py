"""账号身份（external_id）的单一事实入口：查询、冲突判定、绑定与解析。

``external_id`` 是「同一个平台上的同一个人」的唯一凭据，QR 重扫、手动录入、
体检回填三条路径都会写它。过去每条路径各自先查后写，且几乎都没过滤已停用
（``status == "deleted"``）的账号，于是出现三类反复发生的错误：

- 已停用账号仍占着 ``(platform, external_id)`` 的部分唯一索引，新建同身份账号
  撞约束变 500，用户没有任何恢复入口；
- 并发下两个请求都查不到冲突，后提交者撞唯一索引 500；
- 重扫时先把 ``external_id`` 改掉再检查，冲突后账号留在脏状态。

这里把「查谁占着、能不能绑、冲突了怎么向用户交代」收成一处：

- :class:`AccountRepository` 默认排除系统账号与已停用账号，``include_deleted=True``
  时才返回停用行（恢复入口与列表页显式传参）。
- :meth:`AccountRepository.ensure_identity_free` / :meth:`bind_identity` 统一抛出
  :class:`IdentityConflict`（继承 ``ConflictError``，HTTP 层映射 409），并在占用者
  是停用账号时给出恢复地址。
- :func:`resolve_external_id` 统一从凭证里解析平台身份（抖音走 self profile 并
  回填凭证），手动 Cookie 录入与体检回填共用同一套，不再各写一份字段猜测。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.db_ops import ConflictError
from app.models import PlatformAccount

DELETED_STATUS = "deleted"

# 各平台凭证里可当身份键的字段（按优先级）。与适配器的凭证结构一一对应。
CREDENTIAL_ID_FIELDS: dict[str, tuple[str, ...]] = {
    "bilibili": ("dedeuserid",),
    "douyin": ("sec_user_id", "my_user_id"),
    "xhs": ("user_id",),
    "wechat_mp": ("user_id",),
    "x": ("external_id",),
    "reddit": ("username",),
}
# 所有平台通用的兜底字段名（手动录入/外部接口可能直接给 external_id）。
GENERIC_ID_FIELDS: tuple[str, ...] = (
    "external_id",
    "user_id",
    "dedeuserid",
    "uid",
    "mid",
)


class IdentityConflict(ConflictError):
    """账号身份已被占用（活跃账号或已停用账号）。

    ``account_id`` 指向占用者；``deleted=True`` 表示占用者是停用账号，可通过
    ``POST /api/accounts/{id}/restore`` 恢复后重新使用该身份。
    """

    def __init__(
        self,
        message: str,
        *,
        account_id: int | None = None,
        deleted: bool = False,
    ) -> None:
        super().__init__(message)
        self.account_id = account_id
        self.deleted = deleted


def _platform_label(platform: str) -> str:
    try:
        from app.modules import REGISTRY

        adapter = REGISTRY.get(platform)
        if adapter is not None:
            return adapter.label
    except Exception:  # noqa: BLE001 仅用于文案，失败退回平台代码
        pass
    return platform


def _display(account: PlatformAccount) -> str:
    return account.display_name or f"#{account.id}"


def active_conflict_message(account: PlatformAccount) -> str:
    return (
        f"该身份已绑定账号 #{account.id}（{_display(account)}），不能重复绑定；"
        "如需更新该账号请使用「重新扫码」或「更新凭证」"
    )


def deleted_conflict_message(account: PlatformAccount) -> str:
    return (
        f"该身份属于已停用账号 #{account.id}（{_display(account)}）。"
        f"请先恢复该账号（POST /api/accounts/{account.id}/restore）后再登录，或改用其他账号"
    )


class AccountRepository:
    """账号查询统一入口：默认排除系统账号与已停用账号。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    def _stmt(
        self,
        platform: str | None = None,
        *,
        include_deleted: bool = False,
        include_system: bool = False,
    ):
        stmt = select(PlatformAccount)
        if not include_system:
            stmt = stmt.where(PlatformAccount.is_system.is_(False))
        if platform:
            stmt = stmt.where(PlatformAccount.platform == platform)
        if not include_deleted:
            stmt = stmt.where(PlatformAccount.status != DELETED_STATUS)
        return stmt

    def list(
        self,
        platform: str | None = None,
        *,
        include_deleted: bool = False,
    ) -> list[PlatformAccount]:
        return list(
            self.db.scalars(
                self._stmt(platform, include_deleted=include_deleted).order_by(PlatformAccount.id)
            ).all()
        )

    def get(self, account_id: int, *, include_deleted: bool = False) -> PlatformAccount | None:
        account = self.db.get(PlatformAccount, account_id)
        if account is None or account.is_system:
            return None
        if not include_deleted and account.status == DELETED_STATUS:
            return None
        return account

    def has_live(self, platform: str) -> bool:
        """该平台是否已有至少一个未停用的真实账号。"""
        return (
            self.db.scalar(
                self._stmt(platform).with_only_columns(PlatformAccount.id).limit(1)
            )
            is not None
        )

    def live_conflict(
        self,
        platform: str,
        external_id: str,
        *,
        exclude_id: int | None = None,
    ) -> PlatformAccount | None:
        if not external_id:
            return None
        stmt = self._stmt(platform).where(PlatformAccount.external_id == external_id)
        if exclude_id is not None:
            stmt = stmt.where(PlatformAccount.id != exclude_id)
        return self.db.scalars(stmt.order_by(PlatformAccount.id)).first()

    def deleted_conflict(
        self,
        platform: str,
        external_id: str,
        *,
        exclude_id: int | None = None,
    ) -> PlatformAccount | None:
        if not external_id:
            return None
        stmt = self._stmt(platform, include_deleted=True).where(
            PlatformAccount.status == DELETED_STATUS,
            PlatformAccount.external_id == external_id,
        )
        if exclude_id is not None:
            stmt = stmt.where(PlatformAccount.id != exclude_id)
        return self.db.scalars(stmt.order_by(PlatformAccount.id)).first()

    def find_by_identity(
        self,
        platform: str,
        external_id: str,
        *,
        include_deleted: bool = False,
    ) -> PlatformAccount | None:
        """按身份查账号（默认只看未停用行）。"""
        if not external_id:
            return None
        return self.db.scalars(
            self._stmt(platform, include_deleted=include_deleted)
            .where(PlatformAccount.external_id == external_id)
            .order_by(PlatformAccount.id)
        ).first()

    def ensure_identity_free(
        self,
        platform: str,
        external_id: str,
        *,
        exclude_id: int | None = None,
    ) -> None:
        """确认该身份没被别的账号占用；被占用抛 :class:`IdentityConflict`。"""
        external_id = (external_id or "").strip()
        if not external_id:
            return
        live = self.live_conflict(platform, external_id, exclude_id=exclude_id)
        if live is not None:
            raise IdentityConflict(
                active_conflict_message(live), account_id=live.id, deleted=False
            )
        deleted = self.deleted_conflict(platform, external_id, exclude_id=exclude_id)
        if deleted is not None:
            raise IdentityConflict(
                deleted_conflict_message(deleted), account_id=deleted.id, deleted=True
            )

    def bind_identity(self, account: PlatformAccount, external_id: str) -> bool:
        """把身份绑定到账号；返回是否真的写入了新值。

        身份一经写入不可被另一账号悄悄覆盖：冲突抛 :class:`IdentityConflict`。
        同值或空值是 no-op（空值表示「平台没给出身份」，不能擦掉已有身份）。
        """
        target = (external_id or "").strip()
        current = (account.external_id or "").strip()
        if not target or target == current:
            return False
        self.ensure_identity_free(account.platform, target, exclude_id=account.id)
        account.external_id = target
        return True


async def resolve_external_id(
    platform: str,
    credential: dict,
    *,
    allow_network: bool = True,
) -> str:
    """从凭证里解析平台侧身份，并尽量回填到 ``credential``（原地修改）。

    返回解析到的身份串（截断到 128，与列宽一致）；解析不到返回 ``""``。
    抖音手动粘 Cookie 常常没有 ``sec_user_id``：走平台 self profile 解析并回填，
    这样同一份 Cookie 重复保存不会每次都新建一个重复账号（ACC7）。
    """
    if not isinstance(credential, dict):
        return ""
    fields = CREDENTIAL_ID_FIELDS.get(platform, ()) + GENERIC_ID_FIELDS
    for key in fields:
        value = str(credential.get(key) or "").strip()
        if value:
            return value[:128]
    if platform == "douyin" and allow_network:
        cookie = str(credential.get("cookie") or "").strip()
        if cookie:
            from app.modules.douyin import fetch_self_identity

            identity = await fetch_self_identity(cookie)
            sec_uid = str(identity.get("sec_uid") or "").strip()
            uid = str(identity.get("uid") or "").strip()
            if sec_uid:
                credential["sec_user_id"] = sec_uid
            if uid:
                credential["my_user_id"] = uid
            resolved = sec_uid or uid
            if resolved:
                return resolved[:128]
    return ""


__all__ = [
    "AccountRepository",
    "CREDENTIAL_ID_FIELDS",
    "DELETED_STATUS",
    "IdentityConflict",
    "active_conflict_message",
    "deleted_conflict_message",
    "resolve_external_id",
]

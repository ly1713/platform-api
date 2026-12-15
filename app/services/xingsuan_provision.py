"""星算账号一站式接入：登录一次，把供应商、密钥、模型和工作分配一次配好。

编排分两段，中间的界线是「能力必须以实测为准」：

1. **同步段**（一次 HTTP 请求内完成）：登录 → 取分组密钥 → 建/更新供应商（密钥
   AES-GCM 加密入库）→ 按账号可见的模型清单覆盖式导入 → 为每个模型入队能力探测。
2. **异步段**（worker 执行 ``probe_model`` 之后）：探测结果落库，再由
   ``assign_after_probe`` 把三个核心工作槽位自动填上。

为什么不能在第一段里直接分配：``update_assignment`` 与 ``recommend_assignments``
都要求模型的能力已经实测通过，而刚导入的模型 ``capabilities`` 是空的。硬塞等于
自己绕过能力闸门，也和「星算也不能跳过实测」的设计一致。所以分配必须等探测
跑完——由 worker 在探测结束时触发，而不是靠前端多轮询几次碰运气。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import crypto
from app.core.db_ops import ConflictError
from app.models import AiModel, AiProvider, ModelAssignment
from app.modules import xingsuan_account
from app.services.model_access_service import (
    auto_assign_work_types,
    model_can_serve,
    required_capabilities,
)

logger = logging.getLogger("platform.xingsuan")

XINGSUAN_PRESET_KEY = "xingsuan"
DEFAULT_SITE = "https://xsai5.xyz"
DEFAULT_OPENAI_BASE = "https://api.xsai5.xyz/v1"


@dataclass
class ProvisionResult:
    provider_id: int = 0
    provider_name: str = ""
    base_url: str = ""
    group_id: str = ""
    group_name: str = ""
    key_id: str = ""
    key_created: bool = False
    models: list[str] = field(default_factory=list)
    probe_requested: dict = field(default_factory=dict)
    removed: list[str] = field(default_factory=list)
    kept_in_use: list[str] = field(default_factory=list)
    to_dict_extra: dict = field(default_factory=dict)


def _base_url_of(catalog: dict) -> str:
    """取该账号应该用的 OpenAI 兼容请求地址。

    优先用目录接口下发的 ``request_base_urls.openai``：星算的选路可能在服务端配置里
    改（历史上换过入口域名），写死一个常量迟早对不上。目录缺失时才退回默认值。
    """
    urls = catalog.get("request_base_urls") if isinstance(catalog.get("request_base_urls"), dict) else {}
    candidate = str((urls or {}).get("openai") or "").strip().rstrip("/")
    if candidate.startswith(("http://", "https://")):
        return candidate
    relay = str(catalog.get("relay_base_url") or "").strip().rstrip("/")
    if relay.startswith(("http://", "https://")):
        return f"{relay}/v1"
    return DEFAULT_OPENAI_BASE


def _pick_bucket(catalog: dict) -> dict:
    """选一个可用的「密钥 + 分组」。优先默认分组（自动聚合），否则取第一个。"""
    buckets = catalog.get("buckets") if isinstance(catalog.get("buckets"), list) else []
    usable = [row for row in buckets if isinstance(row, dict) and row.get("group_id") and row.get("key_id")]
    if not usable:
        return {}
    groups = catalog.get("groups") if isinstance(catalog.get("groups"), list) else []
    default_ids = {
        str((group or {}).get("group_id") or "")
        for group in groups
        if isinstance(group, dict) and str((group or {}).get("group_code") or "") == "auto-aggregate"
    }
    for bucket in usable:
        if str(bucket.get("group_id") or "") in default_ids:
            return bucket
    return usable[0]


def _stored_api_key(provider: AiProvider) -> str:
    """读出已存密钥；读不出来就当空值，让调用方重新写入。"""
    try:
        return str(crypto.decrypt_credential(provider.api_key_encrypted or "").get("api_key") or "")
    except Exception:  # noqa: BLE001 密文不可解 = 等价于没配密钥
        return ""


def _upsert_provider(
    db: Session,
    *,
    name: str,
    base_url: str,
    api_key: str,
    external_account_id: str = "",
) -> tuple[AiProvider, bool]:
    """按「星算账号身份」认领已有供应商，没有才新建。返回 ``(provider, created)``。

    不再按 base_url 兜底认领任意供应商（ACC10）：用户自己建的 custom 供应商恰好
    用了同一个中转地址时会被接管——密钥被覆盖、模型被删。匹配规则：

    1. ``preset_key='xingsuan' AND external_account_id=登录邮箱`` → 同一星算账号；
    2. 没有命中时，若库里恰好只有一条「历史星算行」（identity 为空）就沿用它并回填
       identity（迁移前建的供应商，用户不该在登录后看到两个星算供应商）；
    3. 其它情况一律新建（多星算账号各自一行）。

    调用方没传 identity（旧调用/测试）时退化到只匹配同 base_url 的**星算**供应商。
    """
    identity = (external_account_id or "").strip().lower()
    provider: AiProvider | None = None
    if identity:
        provider = db.scalar(
            select(AiProvider).where(
                AiProvider.preset_key == XINGSUAN_PRESET_KEY,
                AiProvider.external_account_id == identity,
            )
        )
        if provider is None:
            legacy = db.scalars(
                select(AiProvider)
                .where(
                    AiProvider.preset_key == XINGSUAN_PRESET_KEY,
                    AiProvider.external_account_id == "",
                )
                .order_by(AiProvider.id)
            ).all()
            if len(legacy) == 1:
                provider = legacy[0]
    else:
        provider = db.scalar(
            select(AiProvider).where(
                AiProvider.base_url == base_url,
                AiProvider.preset_key == XINGSUAN_PRESET_KEY,
            )
        )
    created = provider is None
    if created:
        provider = AiProvider(
            name=name,
            preset_key=XINGSUAN_PRESET_KEY,
            external_account_id=identity,
            protocol="openai",
            base_url=base_url,
            credential_source="api_key",
            api_key_encrypted=crypto.encrypt_credential({"api_key": api_key}),
            config_revision=1,
            enabled=True,
        )
        db.add(provider)
        try:
            db.flush()
        except IntegrityError as exc:
            # 并发登录同一星算账号：另一个请求先插了同 identity 的行，回读认领它。
            db.rollback()
            raced = db.scalar(
                select(AiProvider).where(
                    AiProvider.preset_key == XINGSUAN_PRESET_KEY,
                    AiProvider.external_account_id == identity,
                )
            )
            if raced is None:
                raise ConflictError("星算供应商身份冲突，请刷新后重试") from exc
            return raced, False
        return provider, True

    changed = False
    if identity and provider.external_account_id != identity:
        provider.external_account_id = identity
        changed = True
    if base_url and provider.base_url != base_url:
        provider.base_url = base_url
        changed = True
    if name and provider.name != name:
        provider.name = name
        changed = True
    if provider.preset_key != XINGSUAN_PRESET_KEY:
        provider.preset_key = XINGSUAN_PRESET_KEY
        changed = True
    if provider.protocol != "openai":
        provider.protocol = "openai"
        changed = True
    if not provider.enabled:
        provider.enabled = True
        changed = True
    # 密钥每次登录都刷新：用户在星算重置过密钥时，平台这边必须跟着换，
    # 否则旧密文会一直拿 401 而界面显示「已配置」。
    # 旧密文读不出来（换过密钥、从别的实例拷过库）也必须能覆盖——那种情况下
    # 已有的密文本来就用不了，重新加密才是修复；在这里抛异常等于把整条登录流程
    # 卡死在一个只有重新登录才解得了的状态里。
    if _stored_api_key(provider) != api_key:
        provider.api_key_encrypted = crypto.encrypt_credential({"api_key": api_key})
        changed = True
    if changed:
        provider.config_revision = int(provider.config_revision or 1) + 1
    db.flush()
    return provider, False


def _replace_models(db: Session, provider: AiProvider, names: list[str]) -> tuple[list[AiModel], list[str], list[str]]:
    """按本次清单覆盖该供应商的模型（与 ``/models/import`` 同一套语义）。

    覆盖而不是只增不减：账号里已经看不到的模型必须下线，否则它还会留在工作分配里，
    等真正调用时才失败。仍被分配引用的不删，改为停用。
    """
    wanted: list[str] = []
    for name in names:
        key = (name or "").strip()
        if key and key not in wanted:
            wanted.append(key)
    wanted_set = set(wanted)

    existing = list(
        db.scalars(select(AiModel).where(AiModel.provider_id == provider.id)).all()
    )
    if not wanted:
        # 目录这次没有给出任何模型（上游目录异常/账号暂时不可见）：宁可保留现有
        # 模型不动，也不要按空清单把整个供应商的模型删光（ACC10 连带风险）。
        logger.warning("星算返回的模型清单为空，保留供应商 %s 现有模型", provider.id)
        return existing, [], []
    by_key = {row.model_key: row for row in existing}
    removed = [row for row in existing if row.model_key not in wanted_set]

    removed_ids = [row.id for row in removed]
    referenced: set[int] = set()
    if removed_ids:
        referenced = set(
            db.scalars(
                select(ModelAssignment.primary_model_id).where(
                    ModelAssignment.primary_model_id.in_(removed_ids)
                )
            ).all()
        ) | set(
            db.scalars(
                select(ModelAssignment.fallback_model_id).where(
                    ModelAssignment.fallback_model_id.in_(removed_ids)
                )
            ).all()
        )
        referenced.discard(None)

    rows: list[AiModel] = []
    for key in wanted:
        row = by_key.get(key)
        if row is not None:
            if not row.enabled:
                row.enabled = True
            rows.append(row)
            continue
        row = AiModel(
            provider_id=provider.id,
            model_key=key,
            display_name=key,
            import_source="discovered",
            capabilities={},
        )
        db.add(row)
        rows.append(row)
    db.flush()

    kept_in_use: list[str] = []
    for row in removed:
        if row.id in referenced:
            row.enabled = False
            kept_in_use.append(row.model_key)
        else:
            db.delete(row)
    db.flush()
    return rows, [row.model_key for row in removed if row.id not in referenced], kept_in_use


def probe_spec_for(capabilities: set[str] | None) -> dict:
    """按账号声明的能力决定探什么，省掉必然失败的探测费用。

    没有声明信息时三项全测（宁可多花一次，也不能默认某个模型不会看图）。
    视频探测最贵，只有声明了 ``video_input`` 才测；图片同理看 ``vision``。
    """
    if not capabilities:
        return {"text": True, "image": True, "video": True}
    return {
        "text": True,
        "image": bool(capabilities & {"vision", "image"}),
        "video": bool(capabilities & {"video_input"}),
    }


def provision_account(
    db: Session,
    *,
    catalog: dict,
    api_key: str,
    account_label: str = "",
    external_account_id: str = "",
    balance_yuan: float | None = None,
) -> ProvisionResult:
    """把一次成功登录的结果落成「供应商 + 密钥 + 模型 + 待探测」。

    调用方负责登录与取密钥；这里只写库，不发起任何网络请求，便于单测。

    ``balance_yuan`` 是登录接口顺带下发的权威余额。给了就当场落库并标好时间，
    用户一进页面就能看到真实数字，不用先点一次刷新。
    """
    bucket = _pick_bucket(catalog)
    base_url = _base_url_of(catalog)
    group_name = str(bucket.get("group_name") or bucket.get("group_code") or bucket.get("group_id") or "")
    name = f"星算AI · {group_name}" if group_name else "星算AI"
    if account_label:
        name = f"{name}（{account_label}）"

    provider, created = _upsert_provider(
        db,
        name=name,
        base_url=base_url,
        api_key=api_key,
        external_account_id=external_account_id,
    )
    if balance_yuan is not None:
        provider.balance_amount = float(balance_yuan)
        provider.balance_error = ""
        provider.balance_updated_at = datetime.utcnow()
    declared = xingsuan_account.model_capabilities_of(bucket)
    rows, removed, kept_in_use = _replace_models(db, provider, list(declared))

    # 探测项按模型各自声明；不声明的一律三项全测。
    spec_by_model: dict[int, dict] = {}
    for row in rows:
        spec = probe_spec_for(declared.get(row.model_key))
        spec_by_model[row.id] = spec
        row.probe_status = "testing"
        row.probe_error = ""

    return ProvisionResult(
        provider_id=provider.id,
        provider_name=provider.name,
        base_url=base_url,
        group_id=str(bucket.get("group_id") or ""),
        group_name=group_name,
        key_id=str(bucket.get("key_id") or ""),
        key_created=False,
        models=list(declared),
        # 回填真正会排队的探测项（与 probe_specs 一致），不再写死三项全测。
        probe_requested={
            key: any(bool(spec.get(key)) for spec in spec_by_model.values())
            for key in ("text", "image", "video")
        },
        removed=removed,
        kept_in_use=kept_in_use,
        to_dict_extra={"provider_created": created, "probe_specs": spec_by_model},
    )


def assign_after_probe(db: Session) -> list[str]:
    """探测结束后补齐空缺的工作槽位；已有主模型的槽位不动。

    与 ``/assignments/recommend`` 用同一个判定函数（``model_can_serve``），所以
    封面判类在开启「用封面分类」时会自动要求图片能力，不会挑到纯文本模型。

    只填空槽位是刻意的：用户手工选过的模型不能被后台任务改掉。
    """
    models = db.scalars(select(AiModel).where(AiModel.enabled.is_(True)).order_by(AiModel.id)).all()
    if not models:
        return []
    filled: list[str] = []
    # 只补纯文本的两个槽位。视频理解与初筛刻意不自动填：前者贵且可外派，后者要的是
    # 便宜的本地小模型——替用户填上等于在他没开口时开始计费。
    for work_type in auto_assign_work_types():
        assignment = db.scalar(select(ModelAssignment).where(ModelAssignment.work_type == work_type))
        if assignment is not None and assignment.primary_model_id is not None:
            continue
        # 用户点过「留空」就别填回去：那是一个明确的选择，不是疏漏。
        if assignment is not None and assignment.left_empty:
            continue
        required = required_capabilities(db, work_type)
        chosen = None
        for model in models:
            provider = db.get(AiProvider, model.provider_id)
            if model_can_serve(db, model, provider, work_type, required=required):
                chosen = model
                break
        if chosen is None:
            continue
        if assignment is None:
            assignment = ModelAssignment(work_type=work_type)
            db.add(assignment)
        assignment.primary_model_id = chosen.id
        assignment.auto_configured = True
        filled.append(work_type)
    if filled:
        db.commit()
    return filled

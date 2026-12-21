"""统一模型调用网关：工作分配解析、能力校验、主备切换与调用审计。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, TypedDict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.crypto import decrypt_credential, redact_text
from app.db import SessionLocal
from app.models import AiModel, AiProvider, ModelAssignment, ModelCallAttempt
from app.modules import model_protocols


def normalize_base_url(url: str) -> str:
    """规范化供应商地址：去空白与末尾斜杠，用于判断「是不是同一个地址」。"""
    return (url or "").strip().rstrip("/")


def key_fingerprint(api_key: str) -> str:
    """密钥指纹：只用于绑定比较，不用于任何传输或展示。"""
    return hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class ProviderBinding:
    """一把访问密钥与它被保存时绑定的供应商地址。

    安全不变量：**一把已存密钥只允许发往它保存时的 base_url（规范化后精确相等）**。
    换地址就等于换密钥——调用方必须同时提交新的 api_key，不能「保留密钥只换地址」。
    """

    provider_id: int | None
    base_url: str
    key_fingerprint: str

    @classmethod
    def build(cls, provider_id: int | None, base_url: str, api_key: str) -> "ProviderBinding":
        return cls(
            provider_id=provider_id,
            base_url=normalize_base_url(base_url),
            key_fingerprint=key_fingerprint(api_key),
        )

    @classmethod
    def for_provider(cls, provider, api_key: str) -> "ProviderBinding":
        return cls.build(getattr(provider, "id", None), getattr(provider, "base_url", ""), api_key)

    def allows_base_url(self, base_url: str) -> bool:
        return bool(self.base_url) and self.base_url == normalize_base_url(base_url)

    def matches_key(self, api_key: str) -> bool:
        return bool(api_key) and self.key_fingerprint == key_fingerprint(api_key)


WORK_TYPES = (
    "text_analysis",
    "cover_classify",
    "video_understanding",
    "prefilter",
    "embedding",
    "reranking",
)
# **所有槽位都可以留空**，留空永远是用户的选择，与执行方、与任何开关都无关。
# 每个槽位留空的含义都是「这一步不运行」，而不是「配置坏了」：
# - 初筛（prefilter）本来就是省钱手段，不配就把全文交给主模型；
# - 视频理解可以不做：不想花这个钱，或者想自己通过 MCP / 外部 Agent 去做；
# - 文字分析 + 封面判类是「分析 / 拆解 / 理解判类」的必经之路，留空等于那两个
#   功能整体不工作——但这仍然是一个**合法选择**（只用平台的同步与素材库）；
# - 语义检索（embedding）不配 = 素材库只有字面筛选，没有人会因此报错；
# - 重排（reranking）只是二审，不配就用向量相似度的原序，功能照常可用。
#
# 关键约束：留空必须表现为「跳过」（``workflow_engine`` 把步骤标成 skipped），
# 绝不能落到「调用时找不到模型 → 抛 ModelConfigError → 记成一条失败任务」。
# 后者会把一次「我没要这个功能」放大成三条重试 + 三条告警，正是本项要消灭的东西。
OPTIONAL_WORK_TYPES = frozenset(WORK_TYPES)
# 静态下限：现在没有任何槽位是「不管配置怎样都必须配齐」的。保留这个常量是因为
# 调用方（自动推荐、星算自动配置）需要一个明确的「必配清单」概念——它为空的语义
# 是「什么都不要自动填」，而不是「可以乱填」。真正驱动 ``ready`` 判断的仍是
# ``required_work_types()``。
REQUIRED_WORK_TYPES: tuple[str, ...] = tuple(w for w in WORK_TYPES if w not in OPTIONAL_WORK_TYPES)
# 语义检索的两个槽位与其余四个**不是同一类工作**，这一点必须显式表达，否则
# 「工作分配」会把它们画成和「文字分析」一样的卡片，用户会以为不配就没素材了。
#
# 区别在于：那四个槽位是「加工链路上的一步」——素材进来后按顺序跑，产出写回
# 素材字段；这两个是「素材库的一个检索能力」——素材不动，只在用户主动搜索时
# 被调用。所以：
# - 它们不参与 ``ready`` / ``skipped_work_types`` 判定（不配不影响任何加工步骤）；
# - 星算登录后的自动配置**不**碰它们（登录不该悄悄开始按次计费地给 9266 条
#   素材建索引）；
# - 界面上单独成组，标题说的是「能搜到什么」而不是「会跑什么」。
RETRIEVAL_WORK_TYPES: tuple[str, ...] = ("embedding", "reranking")
_WORK_TYPE_LABELS = {
    "text_analysis": "文字分析",
    "cover_classify": "封面判类",
    "video_understanding": "视频理解",
    "prefilter": "初筛（本地小模型）",
    "embedding": "语义检索（向量）",
    "reranking": "搜索结果重排",
}
_CAPABILITY_REQUIREMENTS = {
    "text_analysis": ("text", "json"),
    "cover_classify": ("text", "json"),
    "video_understanding": ("json", "video"),
    # 初筛只读文本、只要 JSON，用小模型即可（本地 Ollama / llama.cpp 都行）。
    "prefilter": ("text", "json"),
    # 向量模型不吃对话请求，只吃 /v1/embeddings：要求的能力维度只有一个。
    "embedding": ("embedding",),
    # 重排模型同样不吃对话，但它自己也没有独立的能力维度可测——判据是型号
    # 类别。能力表把它写成 ``rerank`` 这一维，候选列表据此过滤。
    "reranking": ("rerank",),
}


def platform_runs_video_understanding(db: Session) -> bool:
    """平台当前是否会真的调用模型做视频理解（执行方是不是「平台自己跑」）。

    **不**用它回答「能不能留空」——留空永远可以。它只回答「留空之后会不会有步骤被
    跳过」，也就是界面要不要提示「这一步会不跑」。

    ``external`` 时平台默认不调模型，但打开 ``internal_fallback`` 后会在外部认领次数
    用尽时自己补跑一次；那种情况下模型仍然会被调用，所以算「会跑」。
    """
    from app.core.understand_settings import (
        EXECUTOR_EXTERNAL,
        EXECUTOR_INTERNAL,
        get_understand_settings,
    )

    settings = get_understand_settings(db)
    executor = settings.get("executor")
    if executor == EXECUTOR_INTERNAL:
        return True
    if executor == EXECUTOR_EXTERNAL:
        return bool(settings.get("internal_fallback"))
    return False


def prefilter_enabled(db: Session) -> bool:
    """两级漏斗（初筛）是否开启。默认关闭，所以它没配模型是常态。"""
    from app.core.process_settings import get_process_settings

    return bool(get_process_settings(db).get("prefilter_enabled", False))


def can_leave_empty(work_type: str) -> bool:
    """这个槽位**允不允许**留空（静态判断，与任何设置无关）。

    留空 = 用户选择「这一步不运行」。它和「还没配」在库里长得一样，但语义相反：
    前者不该被自动推荐覆盖、不该被画成红色告警、也不该催着去配。
    """
    return work_type in OPTIONAL_WORK_TYPES


def optional_work_types() -> frozenset[str]:
    """留空即不运行、且**不算缺配**的槽位。

    刻意不看当前设置：留空能不能做，与执行方是哪一档、漏斗开没开都无关。设置带来的
    差别只影响「留空之后会不会真有步骤被跳过」，那由 ``skipped_work_types`` 单独回答
    ——把它混进这里会让「选项在不在」随设置漂移，用户会以为功能时有时无。

    不含语义检索那两个槽位：它们不是「加工链路上的一步」，「留空」这个说法对它们
    讲不通（留空不会跳过任何步骤，只是素材库少一个搜索入口）。把它们混进来会让
    setup state 里凭空多出两个「可留空槽位」，而那份清单是给「哪些加工步骤会跳过」
    用的，多出来的两位没有后果可言。
    """
    return OPTIONAL_WORK_TYPES - frozenset(RETRIEVAL_WORK_TYPES)


def required_work_types() -> tuple[str, ...]:
    """`ready` 状态要求配齐的槽位。

    现在**为空**：四个槽位全部允许留空，留空即那一步不运行，且不会记成失败。
    为空的语义是「没有任何槽位是『不配就算未就绪』的」，不是「随便填」。
    """
    return REQUIRED_WORK_TYPES


# 自动配置默认填充的槽位（星算登录探测完、或用户点「自动推荐」时）。
# 与 ``required_work_types()`` 是**两个维度**，刻意分开：
# - ``required_*`` 回答「不配算不算没就绪」→ 现在为空，所以四个都能留空；
# - ``auto_assign_*`` 回答「登录后默认替用户填哪些」→ 只填纯文本的这两个。
#
# 为什么不含 ``video_understanding`` / ``prefilter``：它们贵且有明确替代路径
# （外派 Agent / 本地小模型）。自动填上一个视频模型等于在用户没开口的情况下
# 开始按次计费；留空则什么都不发生，用户想要时自己去勾。
AUTO_ASSIGN_WORK_TYPES: tuple[str, ...] = ("text_analysis", "cover_classify")


def auto_assign_work_types() -> tuple[str, ...]:
    """自动配置时默认要填的槽位（自动推荐 / 星算登录后补齐）。

    调用方还必须跳过 ``is_left_empty`` 的槽位：用户点过留空就别再填回去，
    否则后台任务会把他的选择悄悄推翻。
    """
    return AUTO_ASSIGN_WORK_TYPES


def work_type_switched_on(db: Session, work_type: str) -> bool:
    """这个「能留空」的槽位对应的功能此刻是不是开着。

    开着又没配模型 = 留空会真的让步骤跳过去，得提示；没开着又没配 = 什么都没发生。
    """
    if work_type in RETRIEVAL_WORK_TYPES:
        # 检索槽位没有「步骤」可跳过：素材加工完全不经过它们，它们只在用户主动
        # 搜索时被调用。没配 = 素材库少一个搜索入口，没有任何步骤会因此消失。
        # 返回 True 会让每条素材都算「有步骤被跳过」，状态条永远卡在「有些步骤会跳过」。
        return False
    if work_type == "video_understanding":
        return platform_runs_video_understanding(db)
    if work_type == "prefilter":
        return prefilter_enabled(db)
    if work_type == "cover_classify":
        from app.core.process_settings import get_process_settings

        # 判类关掉后，理解链路统一记 other 走通用模板，这个槽位与本次调用无关。
        return bool(get_process_settings(db).get("classify_enabled", True))
    # 文字分析没有独立开关：只要用户点过「分析速览」或「爆款拆解」，它就会被调用。
    # 因此它永远算「开着」——留空时界面必须说清这两个功能会因此不产出。
    return True


def mark_left_empty(db: Session, work_type: str, *, left_empty: bool) -> ModelAssignment:
    """记录/撤销「用户显式留空」这份选择本身。

    只写标记，不碰模型分配：调用方（PUT /assignments/{work_type}）负责在留空时
    清空主备模型、在指定模型时清掉标记。分开写是为了让「留空」与「填了什么」
    各自只有一处真相。
    """
    if work_type not in WORK_TYPES:
        raise ValueError(f"未知工作类型: {work_type}")
    row = db.scalar(select(ModelAssignment).where(ModelAssignment.work_type == work_type))
    if row is None:
        row = ModelAssignment(work_type=work_type)
        db.add(row)
    row.left_empty = bool(left_empty)
    return row


def is_left_empty(db: Session, work_type: str) -> bool:
    """用户是否显式把这一步设成了「留空」。默认 False（= 只是还没配）。"""
    row = db.scalar(select(ModelAssignment).where(ModelAssignment.work_type == work_type))
    return bool(row is not None and row.left_empty)


def skipped_work_types(db: Session) -> list[str]:
    """留空了、而且会因此真的跳过步骤的槽位。

    不是错误（跳过是设计好的行为，不会记成失败），但状态条不能因此报「全部就绪」：
    用户会以为视频理解在跑，实际那些步骤一直是「已跳过」。
    """
    out: list[str] = []
    for work_type in WORK_TYPES:
        if not can_leave_empty(work_type):
            continue
        if assignment_configured(db, work_type):
            continue
        if work_type_switched_on(db, work_type):
            out.append(work_type)
    return out



def required_capabilities(db: Session, work_type: str) -> tuple[str, ...]:
    """Capabilities a work type needs under the current processing settings.

    Cover classification uses image input only when the global "classify with
    cover" setting is enabled. Reading that setting here keeps setup state,
    assignment validation and the UI candidate filter aligned with runtime.
    """
    needed = list(_CAPABILITY_REQUIREMENTS.get(work_type, ()))
    if work_type == "cover_classify":
        from app.core.process_settings import get_process_settings

        settings = get_process_settings(db)
        if settings.get("classify_enabled", True) and settings.get("use_cover", False):
            if "image" not in needed:
                needed.append("image")
    return tuple(needed)

class RoutingStage(TypedDict):
    used_model_id: int | None
    used_model_key: str
    used_role: str
    fallback_used: bool
    primary_model_id: int | None
    primary_model_key: str
    fallback_model_id: int | None
    fallback_model_key: str
    primary_error_class: str
    primary_error_summary: str
    fallback_error_class: str
    fallback_error_summary: str
    attempt_group_id: str


@dataclass
class ModelCallResult:
    data: dict | str
    used_model_id: int
    used_model_key: str
    used_role: str
    fallback_used: bool
    primary_model_id: int | None
    primary_model_key: str
    fallback_model_id: int | None
    fallback_model_key: str
    primary_error_class: str
    primary_error_message: str
    fallback_error_class: str
    fallback_error_message: str
    attempt_group_id: str
    usage: dict

    def to_routing(self) -> RoutingStage:
        return RoutingStage(
            used_model_id=self.used_model_id,
            used_model_key=self.used_model_key,
            used_role=self.used_role,
            fallback_used=self.fallback_used,
            primary_model_id=self.primary_model_id,
            primary_model_key=self.primary_model_key,
            fallback_model_id=self.fallback_model_id,
            fallback_model_key=self.fallback_model_key,
            primary_error_class=self.primary_error_class,
            primary_error_summary=_summary(self.primary_error_message),
            fallback_error_class=self.fallback_error_class,
            fallback_error_summary=_summary(self.fallback_error_message),
            attempt_group_id=self.attempt_group_id,
        )


#: 自动重试有意义的瞬时错误类别；其余（鉴权/参数/格式/禁用/能力不满足等）重试
#: 只会把同一个确定性失败放大成多次调用与多条告警。
_RETRYABLE_MODEL_ERROR_CLASSES = frozenset({"timeout", "network", "rate_limit", "server", "unknown"})


class ModelCallError(Exception):
    """主备都拿不到合格结果时的结构化错误。"""

    def __init__(
        self,
        message: str,
        *,
        attempt_group_id: str,
        primary_model_id: int | None,
        primary_model_key: str,
        fallback_model_id: int | None,
        fallback_model_key: str,
        primary_error_class: str,
        primary_error_message: str,
        fallback_error_class: str,
        fallback_error_message: str,
    ):
        super().__init__(message)
        self.attempt_group_id = attempt_group_id
        self.primary_model_id = primary_model_id
        self.primary_model_key = primary_model_key
        self.fallback_model_id = fallback_model_id
        self.fallback_model_key = fallback_model_key
        self.primary_error_class = primary_error_class
        self.primary_error_message = primary_error_message
        self.fallback_error_class = fallback_error_class
        self.fallback_error_message = fallback_error_message

    @property
    def retryable(self) -> bool:
        """这次模型调用失败是否值得自动重试。

        主备任一失败类别属于瞬时故障就允许重试：重试时同一网关会按同样的主备顺序
        再试一次，瞬时故障可能恢复；若两路都是确定性失败（鉴权、参数、格式、能力
        等）则不再重试。
        """
        classes = {
            cls for cls in (self.primary_error_class, self.fallback_error_class) if cls
        }
        if not classes:
            return True
        return bool(classes & _RETRYABLE_MODEL_ERROR_CLASSES)

    def to_routing(self) -> RoutingStage:
        return RoutingStage(
            used_model_id=None,
            used_model_key="",
            used_role="",
            fallback_used=False,
            primary_model_id=self.primary_model_id,
            primary_model_key=self.primary_model_key,
            fallback_model_id=self.fallback_model_id,
            fallback_model_key=self.fallback_model_key,
            primary_error_class=self.primary_error_class,
            primary_error_summary=_summary(self.primary_error_message),
            fallback_error_class=self.fallback_error_class,
            fallback_error_summary=_summary(self.fallback_error_message),
            attempt_group_id=self.attempt_group_id,
        )


class ModelConfigError(ModelCallError):
    """The selected assignment cannot run until the user changes configuration."""

    @property
    def retryable(self) -> bool:
        return False


def _summary(message: str, limit: int = 512) -> str:
    raw = redact_text(message or "")
    if len(raw) <= limit:
        return raw
    return raw[:limit]


def _provider_api_key(provider: AiProvider | None) -> str:
    if provider is None or not provider.api_key_encrypted:
        return ""
    try:
        return str(decrypt_credential(provider.api_key_encrypted).get("api_key") or "")
    except Exception:  # noqa: BLE001 旧密文不可读时仍按通用规则脱敏
        return ""


def provider_credential_available(provider: AiProvider | None) -> bool:
    """Whether the provider has a decryptable, non-empty API key.

    A saved ciphertext is not enough: rotations and copied databases can leave
    an undecryptable value. Setup state must not show ready when every actual
    model call would fail before reaching the network.
    """
    return bool(provider and _provider_api_key(provider).strip())


def _redact_secrets(text: str, *, secret: str = "") -> str:
    return redact_text(text or "", extra_secrets=(secret,) if secret else ())


def _catalog_fallback(model: AiModel, name: str, item: dict | None = None) -> dict | None:
    """过期实测的兜底：同一型号在能力表里有结论时，用它顶上。

    真实事故：NAS 上 44 个模型的能力全由 v1.0.18 的旧探针写成（``source=probe``），
    那版探针既发不存在的 ``video_url`` 类型、又强塞 ``temperature: 0``，于是视频项
    全灭、claude 系全被判 400 不可用。新版本修了探针，但旧结论按「实测优先」继续
    压过能力表——修复等于没生效。

    版本号能作废一批结论，却作废不了「结论本身是错的」这件事：把能力直接置为不可用，
    用户看到的是「所有模型都不能用」，比旧结论更糟。能力表是同一型号的公开依据，
    让它接管才是对的；实测仍然是最高优先级，只要重新实测就会覆盖回来。

    一个例外：旧实测如果**证明过 capable**（``value=True``），能力表说没有也不算数。
    能力表是公开目录，可能漏报特定变体——实测 `qwen3.8-27b-uncensored` 能看图，而
    目录没声明 image。作废一条「能」的证据去换「不能」，是把用户的可用能力改小，
    属于倒退。这类结论保留原值，只是标成待重测。
    """
    from app.services import model_catalog

    row = model_catalog.BUILTIN_ROWS.get(model.model_key)
    if row is None:
        return None
    value = row.get(name)
    if value is None:
        return None
    if item is not None and item.get("value") is True and not value:
        # 旧实测证明过能用，能力表说不能：不采信能力表这条否定。
        kept = dict(item)
        kept["source"] = "stale"
        kept["detail"] = (
            f"先前实测可用，但依据不足需复核（能力表未声明该能力）；当前按可用处理。"
            f"如需确认请重新实测"
        )
        kept["replaced_probe"] = False
        kept["kept_by_probe"] = True
        return kept
    entry = model_catalog._from_row(row, matched=f"builtin:{model.model_key}")
    return {
        "value": bool(value),
        "source": "catalog",
        "detail": model_catalog.describe(entry),
        "catalog_model": entry.matched,
        "catalog_kind": entry.kind,
        "catalog_temperature": entry.temperature,
        "capability": name,
        # 供页面区分：这条能力是从作废的实测退回来的，不是用户主动选择的。
        "replaced_probe": True,
    }


def capabilities_of(model: AiModel, provider: AiProvider | None = None) -> dict:
    """按 config_revision、生效协议与探针版本判定能力是否有效；stale/缺版本一律视为不可用。

    协议也是能力的前提：模型级协议被改动后，旧探测结论不再成立，必须重新检测。
    ``legacy`` 表示旧版 llm_* 配置已被认领但尚未实测：它可以让存量实例继续运行，
    但在供应商连接或协议变化后必须转为 stale，绝不能用旧结论静默继续调用。

    探针版本同理：探针本身判定得更严（例如视频探针从「红蓝两色」升级到「三色顺序
    + 画面文字」）时，同一个 ``probe_version`` 必须失效，否则旧模型的绿灯会一直
    沿用下去，等于新探针白做。手工覆盖（``manual_override``）是用户的明确判断，
    不受版本影响。
    """
    from app.services.model_probe import _PROBE_VERSION

    if model is None or provider is None:
        return {}
    revision = int(provider.config_revision or 1)
    protocol = model_protocols.resolve_protocol(model, provider)
    raw = model.capabilities if isinstance(model.capabilities, dict) else {}
    out: dict[str, dict] = {}
    # catalog：来自开源能力表（app.services.model_catalog），不是实测也不是人工确认，
    # 但它有可追溯的依据（目录记录），按「可信但可被实测覆盖」处理。
    trusted_sources = ("probe", "manual_override", "legacy", "catalog")
    for name, value in raw.items():
        if not isinstance(value, dict):
            continue
        item = dict(value)
        source = str(item.get("source") or "")
        same_revision = int(item.get("config_revision") or 0) == revision
        # 旧记录可能没写 protocol：缺省视为与当前协议一致，避免升级即全量失效。
        same_protocol = str(item.get("protocol") or protocol) == protocol
        if source == "probe":
            # 缺 probe_version 的老记录：能力表里有这个型号的依据时才判过期——
            # 有依据才谈得上「用能力表接管」。能力表里没有的型号保持原有宽松判定，
            # 否则升级会把一批只能靠实测的私有型号一起打成不可用。
            written = str(item.get("probe_version") or "")
            same_probe = written == _PROBE_VERSION or (
                not written and _catalog_fallback(model, name) is None
            )
        else:
            same_probe = True
        if source == "manual_override":
            # 手工覆盖是用户的明确判断，只受「生效协议变了」影响：连接配置
            # （config_revision）或探针升级、重新检测都不该把手工结论打回 stale（MOD4）。
            # 协议变了不销毁设置，只是本次按不可用返回；原记录仍留在库里，
            # 协议改回去后自动恢复。
            if same_protocol:
                out[name] = item
            else:
                stale = dict(item)
                stale["value"] = False
                stale["source"] = "stale"
                stale["protocol_changed"] = True
                stale["detail"] = "模型协议已变更，需重新检测"
                out[name] = stale
            continue
        if source not in trusted_sources or not (same_revision and same_protocol and same_probe):
            # 过期的实测结论：能力表有依据就用它顶上，别把「探针自己判错了」显示成
            # 「这个模型不能用」。人工标记不受版本影响，走不到这里。
            fallback = (
                _catalog_fallback(model, name, item)
                if source in ("probe", "legacy")
                else None
            )
            if fallback is not None:
                item = fallback
            else:
                item["value"] = False
                item["source"] = "stale" if source in trusted_sources else source
                if source in trusted_sources:
                    if not same_probe:
                        item["detail"] = "检测方法已升级，需重新检测"
                    else:
                        item["detail"] = (
                            "模型协议已变更，需重新检测"
                            if same_revision and not same_protocol
                            else "供应商连接配置已变更，需重新检测"
                        )
        out[name] = item
    # 能力维度会随版本新增（例如 ``embedding`` / ``rerank``）。升级前导入的
    # 模型行里只有旧的四个键，新增维度根本不在 ``raw`` 里，上面那句循环就永远
    # 补不出来——结果就是旧库升级后向量 / 重排槽位「一个候选都没有」，用户
    # 明明导入过 qwen3-embedding-8b 也配不了。所以缺的维度按能力表补一条：
    # 有能力表依据（内置表里有这个型号）才补，没依据的型号保持原样，不猜。
    from app.services import model_catalog

    for name in model_catalog.CAPABILITY_KEYS:
        if name in out:
            continue
        fallback = _catalog_fallback(model, name)
        if fallback is not None:
            out[name] = fallback
    return out


def effective_capabilities(model: AiModel, provider: AiProvider | None = None) -> dict:
    """运行时唯一的能力解析入口（MOD4）。

    在 ``capabilities_of`` 的基础上补齐请求序列化真正需要的 ``temperature``：
    优先用模型行里显式记录的维度，其次查能力表（内置表 / 已缓存目录，不联网）。
    """
    caps = capabilities_of(model, provider)
    if "temperature" in caps:
        return caps
    raw = model.capabilities if isinstance(model.capabilities, dict) else {}
    item = raw.get("temperature")
    if isinstance(item, dict) and isinstance(item.get("value"), bool):
        caps["temperature"] = dict(item)
        return caps
    from app.services import model_catalog

    supported = model_catalog.temperature_of_sync(getattr(model, "model_key", ""))
    if supported is not None:
        caps["temperature"] = {
            "value": bool(supported),
            "source": "catalog",
            "detail": "能力表结论："
            + ("支持自定义 temperature" if supported else "不接受自定义 temperature，请求将剔除该参数"),
        }
    return caps


def temperature_support(model: AiModel, provider: AiProvider | None = None) -> bool | None:
    """返回 ``True``/``False``/``None``（未知，照原样发送）。"""
    item = effective_capabilities(model, provider).get("temperature")
    if isinstance(item, dict) and isinstance(item.get("value"), bool):
        return bool(item["value"])
    return None


def _model_usable(
    model: AiModel | None,
    provider: AiProvider | None,
    work_type: str,
    *,
    image_required: bool = False,
    required: tuple[str, ...] | None = None,
) -> bool:
    if (
        model is None
        or provider is None
        or not model.enabled
        or not provider.enabled
        or not provider_credential_available(provider)
    ):
        return False
    caps = capabilities_of(model, provider)
    needed = list(required if required is not None else _CAPABILITY_REQUIREMENTS.get(work_type, ()))
    if image_required and "image" not in needed:
        needed.append("image")
    return all(bool((caps.get(name) or {}).get("value")) for name in needed)


def model_can_serve(
    db: Session,
    model: AiModel | None,
    provider: AiProvider | None,
    work_type: str,
    *,
    required: tuple[str, ...] | None = None,
) -> bool:
    """Single runtime/UI predicate for "this model can do this work now".

    Automatic recommendation used to keep its own capability tuple, which made
    cover classification select a text-only model as soon as the operator
    enabled image-based classification.  Keeping the decision here makes the
    assignment form, setup state, recommendation and worker routing obey the
    same requirements.
    """
    if work_type not in WORK_TYPES:
        return False
    needed = required if required is not None else required_capabilities(db, work_type)
    return _model_usable(model, provider, work_type, required=needed)


def resolve_assignment(db: Session, work_type: str) -> ModelAssignment | None:
    if work_type not in WORK_TYPES:
        raise ValueError(f"未知工作类型: {work_type}")
    return db.scalar(select(ModelAssignment).where(ModelAssignment.work_type == work_type))


def assignment_configured(db: Session, work_type: str) -> bool:
    """该工作是否已有主模型或备用模型分配（不判断模型当前是否可用）。"""
    row = resolve_assignment(db, work_type)
    return bool(row and (row.primary_model_id is not None or row.fallback_model_id is not None))



def _assignment_usable(db: Session, work_type: str) -> bool:
    """Whether at least one assigned model can serve this work right now."""
    row = resolve_assignment(db, work_type)
    if row is None:
        return False
    required = required_capabilities(db, work_type)
    for model_id in (row.primary_model_id, row.fallback_model_id):
        if model_id is None:
            continue
        model = db.get(AiModel, model_id)
        provider = db.get(AiProvider, model.provider_id) if model is not None else None
        if _model_usable(model, provider, work_type, required=required):
            return True
    return False


def model_access_setup_state(db: Session) -> dict:
    """A provider-agnostic next-step state shared by API, tests and the UI.

    Configuration is not a single global boolean.  A user can assign text
    analysis while video understanding still has no usable model; treating that
    as ``ready`` hides the only actionable next step and lets queued video jobs
    fail behind a green banner.  ``ready`` therefore means every work type has
    an assignment whose model is currently usable.
    """
    providers = list(db.scalars(select(AiProvider).order_by(AiProvider.id)).all())
    enabled_providers = [row for row in providers if row.enabled]
    models = list(db.scalars(select(AiModel).order_by(AiModel.id)).all())
    providers_by_id = {row.id: row for row in providers}
    enabled_models = [
        row
        for row in models
        if row.enabled
        and providers_by_id.get(row.provider_id) is not None
        and providers_by_id[row.provider_id].enabled
        and provider_credential_available(providers_by_id[row.provider_id])
    ]
    required = required_work_types()
    optional = optional_work_types()
    # 「该管」的槽位 = 必配的 + 用户确实配了的。第二项是关键：一个可以留空的槽位，
    # 用户主动指定了模型、而那个模型后来不可用了，那是真的坏了，必须报出来；反过来，
    # 没指定就完全不该出现在缺失列表里——那只是他选择不做。
    relevant = tuple(work for work in WORK_TYPES if work in required or assignment_configured(db, work))
    # 用户确实配了模型的槽位（不含「显式留空」与「还没配」）。用它判断「有没有开始配」：
    # 必配清单现在是空的，若仍按 ``required`` 统计，任何人配好模型后状态都会卡在
    # ``no_assignment``——那会把「已配置」误报成「还没分配」。
    assigned_work = [work for work in WORK_TYPES if assignment_configured(db, work)]
    configured_work = [work for work in relevant if _assignment_usable(db, work)]
    # 已经留空、但会留下后果的槽位：功能开着却没配模型，步骤会被跳过。
    # 不是错误，但状态条不能报「全部就绪」。
    skipped_work = skipped_work_types(db)
    left_empty_work = [work for work in WORK_TYPES if is_left_empty(db, work)]
    missing_work = [work for work in relevant if work not in configured_work]
    unverified_work: list[str] = []
    for work in relevant:
        row = resolve_assignment(db, work)
        if row is None or not row.legacy_pending_validation:
            continue
        model_id = row.primary_model_id or row.fallback_model_id
        model = db.get(AiModel, model_id) if model_id else None
        if model is None:
            continue
        caps = capabilities_of(model, db.get(AiProvider, model.provider_id))
        if any(
            isinstance(item, dict) and item.get("source") == "legacy" and item.get("value") is True
            for item in caps.values()
        ):
            unverified_work.append(work)

    # 用户把所有槽位都留空了：这是一份完整的配置选择，不是空配置。
    #
    # 判据是「一个槽位都没配模型」＋「至少点过一个留空」，**不是**「四个槽位都有
    # 留空行」。后者在真实库上不成立：只在界面上点过三个槽位的人，第四个
    # （``prefilter``）根本没有 ``model_assignment`` 行，``is_left_empty`` 自然是
    # False，于是「全留空」永远判不成立、页面继续催他去「分配工作模型」——正是他
    # 明确拒绝的那件事。2026-12-06 在 NAS 上实测算出来的 stage 是 ``no_assignment``。
    #
    # 仍要求「至少有一个留空标记」，否则刚装好、什么都没做的新用户（零行）会被算成
    # 「全留空」而跳过引导。
    any_left_empty = any(is_left_empty(db, work) for work in WORK_TYPES)
    everything_left_empty = any_left_empty and not assigned_work

    if everything_left_empty:
        # 纯做同步/素材库的用户不该看到红色告警：他明确说了不要任何加工模型。
        stage, action, title = "ready_with_skips", "assign_work", "已配置，所有加工步骤都留空"
    elif not providers:
        stage, action, title = "no_provider", "add_provider", "添加模型供应商"
    elif not enabled_providers:
        stage, action, title = "provider_disabled", "enable_provider", "启用模型供应商"
    elif not enabled_models:
        stage, action, title = "no_models", "import_models", "导入并检测模型"
    elif not assigned_work:
        # 有模型可用，但一个槽位都还没配（也没留空）：这才是「分配工作模型」。
        stage, action, title = "no_assignment", "assign_work", "分配工作模型"
    elif not all(assignment_configured(db, work) for work in required):
        stage, action, title = "assignment_incomplete", "assign_work", "补齐工作模型分配"
    elif missing_work:
        stage, action, title = "assignment_invalid", "assign_work", "修复不可用的工作分配"
    elif skipped_work:
        # 什么都没坏，但有功能开着却没配模型——那些步骤会被静默跳过。
        # 不能报「已配置」让用户以为一切在跑。
        stage, action, title = "ready_with_skips", "assign_work", "已配置，但有些步骤会跳过"
    else:
        stage, action, title = "ready", "verify", "模型接入已配置"
    if stage in ("ready", "ready_with_skips") and unverified_work:
        # Legacy credentials remain usable for continuity, but a green state must
        # not hide that no real probe has proven these capabilities yet.
        stage, action, title = "verify_recommended", "verify", "模型可用，建议完成检测"

    return {
        "stage": stage,
        "action": action,
        "title": title,
        "ready": stage == "ready",
        "provider_count": len(providers),
        "enabled_provider_count": len(enabled_providers),
        "model_count": len(models),
        "enabled_model_count": len(enabled_models),
        "assigned_work_types": assigned_work,
        "configured_work_types": configured_work,
        "missing_work_types": missing_work,
        "unverified_work_types": unverified_work,
        # **允许**留空的槽位（静态）。前端据此永远给出「指定模型 / 留空」两个选项，
        # 而不是等执行方变成外派才把选项放出来。
        "leave_empty_work_types": sorted(optional),
        # 已经留空、且会因此真的跳过步骤的槽位（视频理解在执行方=平台自己跑时）。
        # 不是错误，但状态条不能报「全部就绪」。
        "skipped_work_types": skipped_work,
        # 用户点过「留空」的槽位。与 ``skipped_work_types`` 的区别：这一份是**选择**
        # （哪怕那一步此刻不会跑），上面那份是**后果**（此刻真的会跳过什么）。
        "left_empty_work_types": left_empty_work,
    }


def _recorded_video_transport(caps: dict) -> str:
    """从生效能力里读模型实测/人工确认过的视频 transport；没有就返回空串。"""
    item = caps.get("video") if isinstance(caps, dict) else None
    if not isinstance(item, dict):
        return ""
    raw = item.get("transport")
    if model_protocols.is_video_transport(raw):
        return str(raw).strip().lower()
    return ""


def _transport_fits_protocol(transport: str, protocol: str) -> bool:
    """transport 与生效协议是否兼容（防协议切换后沿用旧字段形态）。"""
    if protocol == "gemini":
        return transport == "gemini_inline"
    return transport != "gemini_inline"


def _pick_video_transport(
    protocol: str, caps: dict, *, requested: str | None = None
) -> str:
    recorded = _recorded_video_transport(caps)
    if recorded and _transport_fits_protocol(recorded, protocol):
        return recorded
    return model_protocols.normalize_transport(protocol, requested)


def resolve_video_transport(
    model: AiModel, provider: AiProvider | None, *, requested: str | None = None
) -> str:
    """决定一次视频请求用哪个 transport。

    优先级：能力记录里的 transport（探针实测 / 人工确认）> 调用方兼容标签 >
    协议默认值。启元与 NAS 两个网关对 content 字段的要求相反，只有能力记录
    知道这台网关上哪个形态真的通。
    """
    protocol = model_protocols.resolve_protocol(model, provider) if provider is not None else "openai"
    caps = effective_capabilities(model, provider)
    return _pick_video_transport(protocol, caps, requested=requested)


def resolved_transport(db: Session, work_type: str) -> str:
    """返回当前分配的默认视频传输方式，供调用方明确记录来源。

    真正的请求构造仍由 ``ModelAccessService._invoke`` 按生效协议决定；这里只用于
    视频理解入参中的兼容标签，避免再从 ``process_provider`` 猜供应商。
    """
    row = resolve_assignment(db, work_type)
    model_id = (row.primary_model_id or row.fallback_model_id) if row else None
    model = db.get(AiModel, model_id) if model_id else None
    provider = db.get(AiProvider, model.provider_id) if model is not None else None
    if model is None or provider is None:
        return "openai_video_url"
    return resolve_video_transport(model, provider)


class ModelAccessService:
    """模型网关。attempt 审计永远使用独立 session，不参与业务事务提交边界。"""

    def __init__(self, *, attempt_session_factory: Callable[[], Session] | None = None):
        self._attempt_session_factory = attempt_session_factory or SessionLocal

    async def call_with_fallback(
        self,
        db: Session,
        *,
        work_type: str,
        operation: str,
        request: dict,
        parse_result: Callable[[dict | str], dict | str],
        validate_result: Callable[[dict | str], None] | None = None,
        asset_id: int | None = None,
        job_id: int | None = None,
        image_required: bool = False,
        video_request: bool = False,
    ) -> ModelCallResult:
        if work_type not in WORK_TYPES:
            raise ValueError(f"未知工作类型: {work_type}")
        assignment = resolve_assignment(db, work_type)
        primary = db.get(AiModel, assignment.primary_model_id) if assignment and assignment.primary_model_id else None
        fallback = db.get(AiModel, assignment.fallback_model_id) if assignment and assignment.fallback_model_id else None
        group_id = f"mg_{uuid.uuid4().hex[:20]}"

        primary_provider = db.get(AiProvider, primary.provider_id) if primary else None
        fallback_provider = db.get(AiProvider, fallback.provider_id) if fallback else None
        required = required_capabilities(db, work_type)
        primary_ok = _model_usable(
            primary, primary_provider, work_type, image_required=image_required, required=required
        )
        fallback_ok = _model_usable(
            fallback, fallback_provider, work_type, image_required=image_required, required=required
        )

        primary_class = ""
        primary_message = ""
        if primary is not None and not primary.enabled:
            primary_class, primary_message = "disabled", "主模型已停用"
        elif primary_provider is not None and not primary_provider.enabled:
            primary_class, primary_message = "disabled", "主模型供应商已停用"
        elif primary is not None and not primary_ok:
            primary_class, primary_message = "unsupported_capability", "主模型能力不满足当前工作"
        fallback_class = ""
        fallback_message = ""
        if fallback is not None and not fallback.enabled:
            fallback_class, fallback_message = "disabled", "备用模型已停用"
        elif fallback_provider is not None and not fallback_provider.enabled:
            fallback_class, fallback_message = "disabled", "备用模型供应商已停用"
        elif fallback is not None and not fallback_ok:
            fallback_class, fallback_message = "unsupported_capability", "备用模型能力不满足当前工作"

        if not primary_ok and not fallback_ok:
            if primary is None and fallback is None:
                raise ModelConfigError(
                    f"{_WORK_TYPE_LABELS.get(work_type, work_type)}没有配置可用模型",
                    attempt_group_id=group_id,
                    primary_model_id=None,
                    primary_model_key="",
                    fallback_model_id=None,
                    fallback_model_key="",
                    primary_error_class="not_configured",
                    primary_error_message="该工作尚未配置模型",
                    fallback_error_class="",
                    fallback_error_message="",
                )
            raise ModelConfigError(
                f"{_WORK_TYPE_LABELS.get(work_type, work_type)}没有可用模型",
                attempt_group_id=group_id,
                primary_model_id=primary.id if primary else None,
                primary_model_key=primary.model_key if primary else "",
                fallback_model_id=fallback.id if fallback else None,
                fallback_model_key=fallback.model_key if fallback else "",
                primary_error_class=primary_class or "unsupported_capability",
                primary_error_message=primary_message or "主模型不可用",
                fallback_error_class=fallback_class,
                fallback_error_message=fallback_message,
            )

        first_model, first_provider, first_role = (
            (primary, primary_provider, "primary") if primary_ok else (fallback, fallback_provider, "fallback")
        )
        if first_role == "fallback" and primary is None:
            primary_class = primary_class or "unsupported_capability"
            primary_message = primary_message or "主模型未配置或已删除"
        second_model, second_provider = (
            (fallback, fallback_provider)
            if first_role == "primary" and fallback_ok
            else (None, None)
        )

        first_attempt_id = self._start_attempt(
            group_id=group_id,
            work_type=work_type,
            operation=operation,
            role=first_role,
            model=first_model,
            provider=first_provider,
            asset_id=asset_id,
            job_id=job_id,
        )
        try:
            async with self._attempt(first_attempt_id, first_provider):
                parsed, usage = await self._invoke(
                    first_provider,
                    first_model,
                    request,
                    parse_result,
                    validate_result,
                    video_request=video_request,
                )
            self._finish_attempt(first_attempt_id, status="ok", usage=usage)
            return ModelCallResult(
                data=parsed,
                used_model_id=first_model.id,
                used_model_key=first_model.model_key,
                used_role=first_role,
                fallback_used=first_role == "fallback",
                primary_model_id=primary.id if primary else None,
                primary_model_key=primary.model_key if primary else "",
                fallback_model_id=fallback.id if fallback else None,
                fallback_model_key=fallback.model_key if fallback else "",
                primary_error_class=primary_class,
                primary_error_message=primary_message,
                fallback_error_class="",
                fallback_error_message="",
                attempt_group_id=group_id,
                usage=usage,
            )
        except Exception as first_error:  # noqa: BLE001 任何拿不到合格结果的失败都切一次
            first_class = model_protocols.classify_error(first_error)
            first_message = _redact_secrets(
                str(first_error), secret=_provider_api_key(first_provider)
            )[:8000]
            self._finish_attempt(
                first_attempt_id,
                status="error",
                error_class=first_class,
                error_message=first_message,
                http_status=model_protocols.http_status_of(first_error),
            )
            if first_role == "primary":
                primary_class, primary_message = first_class, first_message
            else:
                fallback_class, fallback_message = first_class, first_message

        if second_model is None or second_provider is None:
            raise ModelCallError(
                f"{_WORK_TYPE_LABELS.get(work_type, work_type)}调用失败，且没有可用备用模型",
                attempt_group_id=group_id,
                primary_model_id=primary.id if primary else None,
                primary_model_key=primary.model_key if primary else "",
                fallback_model_id=fallback.id if fallback else None,
                fallback_model_key=fallback.model_key if fallback else "",
                primary_error_class=primary_class,
                primary_error_message=primary_message,
                fallback_error_class=fallback_class,
                fallback_error_message=fallback_message,
            )

        second_attempt_id = self._start_attempt(
            group_id=group_id,
            work_type=work_type,
            operation=operation,
            role="fallback",
            model=second_model,
            provider=second_provider,
            asset_id=asset_id,
            job_id=job_id,
        )
        try:
            async with self._attempt(second_attempt_id, second_provider):
                parsed, usage = await self._invoke(
                    second_provider,
                    second_model,
                    request,
                    parse_result,
                    validate_result,
                    video_request=video_request,
                )
            self._finish_attempt(second_attempt_id, status="ok", usage=usage)
            return ModelCallResult(
                data=parsed,
                used_model_id=second_model.id,
                used_model_key=second_model.model_key,
                used_role="fallback",
                fallback_used=True,
                primary_model_id=primary.id if primary else None,
                primary_model_key=primary.model_key if primary else "",
                fallback_model_id=fallback.id if fallback else None,
                fallback_model_key=fallback.model_key if fallback else "",
                primary_error_class=primary_class,
                primary_error_message=primary_message,
                fallback_error_class="",
                fallback_error_message="",
                attempt_group_id=group_id,
                usage=usage,
            )
        except Exception as second_error:  # noqa: BLE001
            fallback_class = model_protocols.classify_error(second_error)
            fallback_message = _redact_secrets(
                str(second_error), secret=_provider_api_key(second_provider)
            )[:8000]
            self._finish_attempt(
                second_attempt_id,
                status="error",
                error_class=fallback_class,
                error_message=fallback_message,
                http_status=model_protocols.http_status_of(second_error),
            )
            raise ModelCallError(
                f"{_WORK_TYPE_LABELS.get(work_type, work_type)}主模型和备用模型都失败",
                attempt_group_id=group_id,
                primary_model_id=primary.id if primary else None,
                primary_model_key=primary.model_key if primary else "",
                fallback_model_id=fallback.id if fallback else None,
                fallback_model_key=fallback.model_key if fallback else "",
                primary_error_class=primary_class,
                primary_error_message=primary_message,
                fallback_error_class=fallback_class,
                fallback_error_message=fallback_message,
            ) from second_error

    @contextlib.asynccontextmanager
    async def _attempt(self, attempt_id: int, provider: AiProvider):
        """Close an audit row even when the coroutine is cancelled or a bare
        ``BaseException`` escapes.  ``except Exception`` in the caller covers
        normal failures; this guard closes the crash/cancel gap before the
        periodic reconciler has to infer it from age.
        """
        try:
            yield
        except BaseException as exc:
            if isinstance(exc, Exception):
                # Ordinary failures are finished by the caller with the same
                # classification after fallback bookkeeping; doing it here too
                # would be harmless but hides which path ran.
                raise
            message = _redact_secrets(str(exc), secret=_provider_api_key(provider))[:8000]
            self._finish_attempt(
                attempt_id,
                status="error",
                error_class="cancelled" if isinstance(exc, asyncio.CancelledError) else "interrupted",
                error_message=message or f"调用被中断：{type(exc).__name__}",
            )
            raise

    async def _invoke(
        self,
        provider: AiProvider,
        model: AiModel,
        request: dict,
        parse_result: Callable[[dict | str], dict | str],
        validate_result: Callable[[dict | str], None] | None,
        *,
        video_request: bool = False,
    ) -> tuple[dict | str, dict]:
        api_key = ""
        if provider.api_key_encrypted:
            api_key = str(decrypt_credential(provider.api_key_encrypted).get("api_key") or "")
        # 生效协议：模型级覆盖优先，未设置则继承供应商。
        effective_protocol = model_protocols.resolve_protocol(model, provider)
        # 唯一入口：所有调用方（理解/拆解/分类/视觉/探测）都先把请求归一成
        # ModelRequest，再按能力解析结果序列化；timeout 等平台键只在本层消费。
        req = model_protocols.ModelRequest.coerce(request)
        caps = effective_capabilities(model, provider)
        temp_cap = caps.get("temperature") if isinstance(caps, dict) else None
        supports_temperature = (
            bool(temp_cap.get("value"))
            if isinstance(temp_cap, dict) and isinstance(temp_cap.get("value"), bool)
            else None
        )
        if video_request:
            transport = _pick_video_transport(
                effective_protocol, caps, requested=req.transport
            )
            built = model_protocols.video_request(
                provider,
                model.model_key,
                req.video_b64,
                req.messages[-1].get("content", "") if req.messages else "",
                transport=transport,
                api_key=api_key,
                mime=req.mime,
                protocol=effective_protocol,
                request=req,
                supports_temperature=supports_temperature,
            )
        else:
            transport = ""
            built = model_protocols.chat_request(
                provider,
                model.model_key,
                req,
                api_key=api_key,
                protocol=effective_protocol,
                supports_temperature=supports_temperature,
            )
        raw = await model_protocols.send_request(built, timeout=req.timeout)
        response_protocol = (
            "gemini"
            if video_request and transport == "gemini_inline"
            else effective_protocol
        )
        parsed_response = model_protocols.parse_model_response(response_protocol, raw)
        candidate = parse_result(parsed_response.text)
        if validate_result is not None:
            validate_result(candidate)
        return candidate, parsed_response.usage

    def _start_attempt(
        self,
        *,
        group_id: str,
        work_type: str,
        operation: str,
        role: str,
        model: AiModel,
        provider: AiProvider,
        asset_id: int | None,
        job_id: int | None,
    ) -> int:
        session = self._attempt_session_factory()
        try:
            row = ModelCallAttempt(
                attempt_group_id=group_id,
                work_type=work_type,
                operation=operation,
                asset_id=asset_id,
                job_id=job_id,
                role=role,
                provider_id=provider.id,
                provider_name=provider.name,
                model_id=model.id,
                model_key=model.model_key,
                status="running",
                request_meta={
                    "protocol": model_protocols.resolve_protocol(model, provider),
                    "role": role,
                },
            )
            session.add(row)
            session.commit()
            return int(row.id)
        finally:
            session.close()

    def _finish_attempt(
        self,
        attempt_id: int,
        *,
        status: str,
        error_class: str = "",
        error_message: str = "",
        http_status: int | None = None,
        usage: dict | None = None,
    ) -> None:
        session = self._attempt_session_factory()
        try:
            row = session.get(ModelCallAttempt, attempt_id)
            if row is None:
                return
            row.status = status
            row.error_class = error_class
            row.error_message = _redact_secrets(error_message)[:8000]
            row.http_status = http_status
            row.usage = usage or {}
            row.finished_at = datetime.utcnow()
            session.commit()
        finally:
            session.close()

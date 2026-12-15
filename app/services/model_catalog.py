"""模型能力表：用开源目录对照，而不是逐条自动探测。

为什么换掉自动探测：探测要真的打上游，成本高、慢（44 个模型 × 4 项），而且
很多模型按名字就能判断（向量模型、图片生成模型、视频生成模型根本不吃对话
请求）。真正需要「实测」的只有「这个网关到底通不通、协议对不对」，那属于手动
检测。

目录来源 <https://models.dev/api.json>（MIT，9k+ 模型、326 个 provider），字段
``modalities.input`` / ``type`` / ``structured_output`` / ``temperature`` 足够覆盖
本仓库做拆解要用的能力维度，而且它自己就标注了 ``temperature=False``——本轮实测
到的 ``claude-fable-5-2`` 400 正是因为它不接受自定义 temperature。

对照策略：

1. **写死一张表**（``BUILTIN_ROWS``）：本实例真正在用、且能人工核对的型号。上游
   网关下线某个型号时，表格不会跟着变，能力结论仍然可追溯。
2. **远端目录兜底**：表里没有的型号再去 models.dev 里按名字找（多个 provider
   重复收录同一型号时取交集，避免某个 provider 的残缺记录把能力判没了）。
3. **都没有**：返回 ``None``，由调用方回落到「未知」，绝不猜。

表里只声明**上游目录能证明的事实**，不替代实测：``source="catalog"`` 与
``source="probe"``/``"manual_override"`` 在 ``capabilities_of`` 里是分开判定的。
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Iterable

logger = logging.getLogger("platform.model_catalog")

CATALOG_URL = "https://models.dev/api.json"
# 目录是全量快照（约 6.7MB），没必要每小时拉。12 小时足够跟上一个模型的发布节奏。
CATALOG_TTL_SECONDS = 12 * 3600
CATALOG_TIMEOUT = 30.0
# 拉取失败后的负缓存：短暂记住「刚失败过」，避免每次查型号都卡 30s 超时重试
# （一次导入几十个型号 = 几十次超时）。短 TTL 保证恢复后能尽快重新拉到（MOD11）。
CATALOG_FAILURE_TTL_SECONDS = 60.0


def _catalog_url() -> str:
    """地址与 TTL 允许部署侧覆盖（内网镜像）；缺配置时用上面的默认值。"""
    from app.config import settings

    return str(getattr(settings, "model_catalog_url", "") or CATALOG_URL)


def _catalog_ttl() -> float:
    from app.config import settings

    try:
        return float(getattr(settings, "model_catalog_ttl_seconds", CATALOG_TTL_SECONDS))
    except (TypeError, ValueError):
        return float(CATALOG_TTL_SECONDS)

# 本仓库的能力维度，与 ai_model.capabilities 的键一致。
#
# ``embedding`` 是第五个维度，语义与其他四个不同：它表示「能把文字变成向量」，
# 走的是 ``/v1/embeddings`` 而不是对话接口。对话模型的 embedding 维度恒为
# ``False``（不是「不知道」），向量模型的前四个维度同理恒为 ``False``。
# 两者互斥，这正是不该把它们塞进同一个工作槽位的原因。
CAPABILITY_KEYS = ("text", "json", "image", "video", "embedding", "rerank")


@dataclass(frozen=True)
class CatalogEntry:
    """一个型号的能力结论。``None`` 表示该维度没有依据，不是「不支持」。"""

    text: bool | None = None
    json: bool | None = None
    image: bool | None = None
    video: bool | None = None
    # 能不能把文字变成向量（走 /v1/embeddings，不吃对话请求）。
    embedding: bool | None = None
    # 能不能给候选结果重新打分（走 /v1/rerank）。与 embedding 互斥：
    # 重排吃成对输入、输出分数，不产出向量，两者不能互相顶替。
    rerank: bool | None = None
    # 目录里的型号类别：chat/embedding/image/video/reranking/transcription/...
    kind: str = "chat"
    temperature: bool | None = None
    source: str = "catalog"
    # 命中的目录记录，便于页面/排障时说明依据来自哪一条。
    matched: str = ""
    extra: dict = field(default_factory=dict)

    def as_capabilities(self) -> dict[str, bool | None]:
        return {key: getattr(self, key) for key in CAPABILITY_KEYS}

    @property
    def is_chat(self) -> bool:
        """只有对话类型号才可能承担拆解工作。向量/生成类一律不能。"""
        return self.kind in ("chat", "unknown")


# ---------------------------------------------------------------------------
# 内置表：本实例实际在用的型号。
#
# 每一行都来自 models.dev 的原始记录（``type`` + ``modalities`` +
# ``structured_output``），并在 NAS 上人工核对过。改这里时请一并写清依据。
# ---------------------------------------------------------------------------
def _chat(*, image: bool, video: bool = False, json: bool = True, temperature: bool = True) -> dict:
    # 对话模型一律不是向量/重排模型：这两个 False 是**结论**，不是「没依据」。
    return {
        "text": True,
        "json": json,
        "image": image,
        "video": video,
        "embedding": False,
        "rerank": False,
        "kind": "chat",
        "temperature": temperature,
    }


def _kind_only(kind: str, *, embedding: bool = False) -> dict:
    """非对话型号：连 text 都不成立（它们不接受对话请求）。"""
    return {
        "text": False,
        "json": False,
        "image": False,
        "video": False,
        "embedding": embedding,
        "rerank": kind == "reranking",
        "kind": kind,
        "temperature": False,
    }


BUILTIN_ROWS: dict[str, dict] = {
    # --- Anthropic 系：目录统一标 temperature=False，本轮实测 400 的根因 ---
    "claude-fable-5-2": _chat(image=True, json=True, temperature=False),
    "claude-opus-5": _chat(image=True, json=True, temperature=False),
    "claude-opus-5-5": _chat(image=True, json=True, temperature=False),
    "claude-sonnet-5": _chat(image=True, json=True, temperature=False),
    "claude-sonnet-5-5": _chat(image=True, json=True, temperature=False),
    "claude-haiku-5-5": _chat(image=True, json=True, temperature=False),
    # --- OpenAI 系 ---
    "gpt-6-astra": _chat(image=True, json=True, temperature=False),
    "gpt-6-sol": _chat(image=True, json=True, temperature=True),
    "gpt-6.1-sol": _chat(image=True, json=True, temperature=False),
    "gpt-6.1-terra": _chat(image=True, json=True, temperature=True),
    "gpt-6.2-astra": _chat(image=True, json=True, temperature=False),
    "gpt-6.2-sol": _chat(image=True, json=True, temperature=False),
    # --- Google 系：目录声明视频输入 ---
    "gemini-4-argon": _chat(image=True, video=True, json=True, temperature=False),
    "gemini-4-carbon": _chat(image=True, video=True, json=True, temperature=False),
    "gemini-4-hydrogen": _chat(image=True, video=True, json=True, temperature=False),
    "gemini-4-neon": _chat(image=True, video=True, json=True, temperature=False),
    # --- 国内对话系 ---
    "MiniMax-M3": _chat(image=True, video=True, json=False, temperature=True),
    "deepseek-v4.1-flash": _chat(image=True, json=True, temperature=True),
    "deepseek-v4.1-flash-free": _chat(image=True, json=True, temperature=True),
    "glm-5.3": _chat(image=False, json=False, temperature=True),
    "glm-5.3-flash": _chat(image=True, video=True, json=True, temperature=True),
    "grok-4.6": _chat(image=True, json=True, temperature=True),
    "grok-4.7": _chat(image=True, json=True, temperature=True),
    "kimi-k3": _chat(image=True, video=True, json=True, temperature=False),
    "mimo-v2.6-flash": _chat(image=True, video=True, json=True, temperature=True),
    "mimo-v2.6-pro": _chat(image=True, video=True, json=True, temperature=True),
    "qwen3.8-27b-uncensored": _chat(image=False, json=True, temperature=True),
    "qwen3.8-flash": _chat(image=True, video=True, json=True, temperature=True),
    "qwen3.8-max": _chat(image=True, video=True, json=True, temperature=True),
    # --- 非对话型号：按名字就能判死，不需要探测，也不该报「400 Bad Request」 ---
    # 注意 embedding 与 reranking 的区别：只有 embedding 类能「把文字变向量」，
    # 重排模型吃的是 (查询, 候选) 成对输入，输出是分数而不是向量，所以这里
    # embedding=False。把它当成向量模型去建索引会拿到 400。
    "qwen3-embedding-8b": _kind_only("embedding", embedding=True),
    "qwen3-reranker-8b": _kind_only("reranking"),
    "gpt-image-2": _kind_only("image"),
    "gpt-image-2.5": _kind_only("image"),
    "gpt-image-2.6": _kind_only("image"),
    "qwen-image-2.1": _kind_only("image"),
    "gemini-3.1-flash-image": _kind_only("image"),
    "minimax-h3": _kind_only("video"),
    "seedance-2.0": _kind_only("video"),
    "seedance-2.0-fast": _kind_only("video"),
    "seedance-2.0-mini": _kind_only("video"),
    "seedance-2.0-noface": _kind_only("video"),
    "seedance2.5": _kind_only("video"),
    "seedance2.5-noface": _kind_only("video"),
    "omni": _kind_only("unknown"),
}

# 非对话 type → 面向用户的说明。写在这里而不是拼字符串，是为了让页面和日志
# 说同一句话。
KIND_LABELS = {
    "embedding": "向量模型，把文字变成向量（走 /v1/embeddings），不做对话",
    "reranking": "重排模型，给候选结果重新打分排序，不做对话、也不产出向量",
    "image": "图片生成模型，不做对话（应走 /v1/images/generations）",
    "video": "视频生成模型，不做对话",
    "transcription": "转写模型，不做对话",
    "speech": "语音合成模型，不做对话",
    "realtime": "实时语音模型，不做对话",
}


def _norm(name: str) -> str:
    """型号名归一：大小写、下划线/点号都算同一种写法。"""
    return (name or "").strip().lower().replace("_", "-").replace(".", "-")


def _from_row(row: dict, *, matched: str) -> CatalogEntry:
    return CatalogEntry(
        text=row.get("text"),
        json=row.get("json"),
        image=row.get("image"),
        video=row.get("video"),
        embedding=row.get("embedding"),
        rerank=row.get("rerank"),
        kind=str(row.get("kind") or "chat"),
        temperature=row.get("temperature"),
        matched=matched,
    )


# ---------------------------------------------------------------------------
# 远端目录
# ---------------------------------------------------------------------------
_cache: dict = {"at": 0.0, "index": None, "failed_at": 0.0}


def _index_catalog(raw: dict) -> dict[str, list[dict]]:
    """models.dev 快照 → ``{归一型号名: [记录, ...]}``，同名多 provider 都留着。"""
    index: dict[str, list[dict]] = {}
    for provider_id, provider in (raw or {}).items():
        models = (provider or {}).get("models") if isinstance(provider, dict) else None
        if not isinstance(models, dict):
            continue
        for model_id, record in models.items():
            if not isinstance(record, dict):
                continue
            names = {
                model_id,
                str(model_id).split("/")[-1],
                str(record.get("name") or ""),
                str((record.get("canonical_model_id") or "")).split("/")[-1],
            }
            for name in names:
                key = _norm(name)
                if key:
                    index.setdefault(key, []).append({"provider": provider_id, **record})
    return index


async def load_catalog(*, force: bool = False) -> dict[str, list[dict]] | None:
    """拉取并缓存目录；失败返回 ``None``（调用方按「未知」处理，不阻断导入）。"""
    now = time.time()
    if not force and _cache["index"] is not None and now - _cache["at"] < _catalog_ttl():
        return _cache["index"]
    if (
        not force
        and _cache["index"] is None
        and _cache["failed_at"]
        and now - _cache["failed_at"] < CATALOG_FAILURE_TTL_SECONDS
    ):
        # 负缓存：刚失败过就别再打上游（否则每次 lookup 都要等一次 30s 超时）。
        return None

    import httpx

    try:
        from app.core.egress import client_kwargs

        async with httpx.AsyncClient(timeout=CATALOG_TIMEOUT, **client_kwargs("llm")) as client:
            response = await client.get(_catalog_url())
            response.raise_for_status()
        raw = response.json()
    except Exception as exc:  # noqa: BLE001 目录是增强信息，拉不到不该让导入失败
        logger.warning("拉取模型能力表失败，按未收录处理：%s", type(exc).__name__)
        _cache["failed_at"] = time.time()
        return _cache["index"]

    if not isinstance(raw, dict):
        logger.warning("模型能力表返回的不是 JSON 对象，忽略")
        _cache["failed_at"] = time.time()
        return _cache["index"]
    index = _index_catalog(raw)
    _cache["index"] = index
    _cache["at"] = now
    _cache["failed_at"] = 0.0
    logger.info("模型能力表已更新：%s 个型号", len(index))
    return index


def reset_catalog_cache() -> None:
    """清缓存（测试与「刷新能力表」用）。"""
    _cache["at"] = 0.0
    _cache["index"] = None
    _cache["failed_at"] = 0.0


def _completeness(record: dict) -> int:
    """一条目录记录的元数据完整度；用来在多 provider 重复收录时挑依据。"""
    score = 0
    if record.get("type"):
        score += 4
    modalities = record.get("modalities")
    if isinstance(modalities, dict):
        if isinstance(modalities.get("input"), list) and modalities["input"]:
            score += len(modalities["input"])
        if isinstance(modalities.get("output"), list) and modalities["output"]:
            score += 1
    for key in ("structured_output", "temperature", "tool_call", "limit", "cost"):
        if record.get(key) is not None:
            score += 1
    return score


def _entry_from_records(records: Iterable[dict]) -> CatalogEntry | None:
    """在同一个型号的多条目录记录里挑**最完整的一条**作为依据。

    为什么不取交集：同一型号常被十几个 provider 重复收录，字段残缺的那些会把
    能力判成「不支持」（实测过 ``kimi-k3`` 的看图、``gemini-4-carbon`` 的看视频
    就是这么被砍掉的），后果是能力永远分配不到模型，功能静默缺失。挑最完整的一
    条既可解释（页面能显示依据哪条记录），也不会被残缺记录带偏。
    """
    records = [r for r in records if isinstance(r, dict)]
    if not records:
        return None
    # 完整度最高者胜；并列时按 provider/model 名排序，保证结果与遍历顺序无关。
    best = max(
        records,
        key=lambda r: (
            _completeness(r),
            str(r.get("provider") or ""),
            str(r.get("id") or ""),
        ),
    )

    kind = str(best.get("type") or "").strip() or "unknown"
    modalities = best.get("modalities") if isinstance(best.get("modalities"), dict) else {}
    inputs = modalities.get("input") if isinstance(modalities.get("input"), list) else []
    outputs = modalities.get("output") if isinstance(modalities.get("output"), list) else []
    # 输出里有 image/video 说明它是生成类，不吃对话请求。
    emits_media = bool(outputs) and ("image" in outputs or "video" in outputs)

    is_chat = kind in ("chat", "unknown") and not emits_media
    return CatalogEntry(
        text=bool(is_chat and ("text" in inputs or not inputs)),
        json=best.get("structured_output") if isinstance(best.get("structured_output"), bool) else None,
        image=bool(is_chat and "image" in inputs),
        video=bool(is_chat and "video" in inputs),
        # 三类分开：「明确是向量模型」→True；「明确是对话/生成类」→False（结论，
        # 不是缺失）；「目录没说类型」→None（不知道，绝不猜）。
        embedding=True if kind == "embedding" else (None if kind == "unknown" else False),
        rerank=True if kind == "reranking" else (None if kind == "unknown" else False),
        kind="chat" if is_chat else kind,
        temperature=best.get("temperature") if isinstance(best.get("temperature"), bool) else None,
        matched=str(best.get("id") or best.get("canonical_model_id") or ""),
    )


async def lookup(model_key: str, *, index: dict | None = None) -> CatalogEntry | None:
    """查一个型号的能力；内置表优先，其次远端目录。都没有返回 ``None``。"""
    key = (model_key or "").strip()
    if not key:
        return None

    row = BUILTIN_ROWS.get(key)
    if row is not None:
        return _from_row(row, matched=f"builtin:{key}")

    # 内置表按下标精确匹配；远端目录按归一名字匹配，容忍 gpt-5.5 / gpt-5-5 这类写法差异。
    table = index if index is not None else await load_catalog()
    if not table:
        return None
    records = table.get(_norm(key))
    if not records:
        return None
    return _entry_from_records(records)


async def lookup_many(model_keys: Iterable[str]) -> dict[str, CatalogEntry | None]:
    """批量查；只拉一次目录。"""
    index = await load_catalog()
    return {key: await lookup(key, index=index) for key in model_keys}


def temperature_of_sync(model_key: str) -> bool | None:
    """同步查「该型号是否接受自定义 temperature」：内置表或已加载缓存，绝不联网。

    运行时请求构造（``ModelAccessService._invoke``）在同步函数里决定是否带
    temperature，不能 await 拉远端目录。内置表覆盖本实例在用的型号；远端目录
    已有缓存就顺手用上，没有则返回 ``None``（照原样发送）。
    """
    key = (model_key or "").strip()
    if not key:
        return None
    row = BUILTIN_ROWS.get(key)
    if row is not None:
        value = row.get("temperature")
        return value if isinstance(value, bool) else None
    table = _cache.get("index")
    if not isinstance(table, dict):
        return None
    records = table.get(_norm(key))
    if not records:
        return None
    entry = _entry_from_records(records)
    if entry is None or not isinstance(entry.temperature, bool):
        return None
    return entry.temperature


def describe(entry: CatalogEntry | None) -> str:
    """给页面/日志用的一句话依据说明。"""
    if entry is None:
        return "能力表未收录，无法判断"
    if entry.kind not in ("chat", "unknown"):
        return KIND_LABELS.get(entry.kind, f"{entry.kind} 类模型")
    if entry.kind == "chat" and entry.embedding:
        return "向量模型，走 /v1/embeddings，不做对话"
    if entry.kind == "chat" and entry.rerank:
        return "重排模型，走 /v1/rerank，不做对话"
    if entry.kind == "unknown" and entry.text is False:
        # 聚合站上常见「什么都能干」的型号名（omni 之类），目录没给 type。
        # 说清「不知道」比编一个结论诚实。
        return "能力表未标明型号类别，无法判断"
    caps = [label for key, label in (("text", "文字"), ("image", "看图"), ("video", "看视频")) if getattr(entry, key)]
    reason = "、".join(caps) or "无可用输入"
    tail = "；不支持自定义 temperature" if entry.temperature is False else ""
    origin = "内置能力表" if entry.matched.startswith("builtin:") else "models.dev"
    return f"{origin}：{reason}{tail}"


def dump_builtin() -> str:
    return json.dumps(BUILTIN_ROWS, ensure_ascii=False, indent=2, sort_keys=True)

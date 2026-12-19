"""生成知识导入 v1 正文。版本由快照发布方分配，实时指标独立于正文。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.core.crypto import redact_text
from app.services import queries

PART_LIMIT = 11_000
MAX_PARTS = 256
MAX_BYTES = 8 * 1024 * 1024
_SECRET = re.compile(
    r"cookie|password|authorization|token|secret|api[_-]?key|credential|"
    r"routing|headers|rawpayload|filepath|localpath|storageroot|url$|accesskey|"
    r"privatekey|sessionid|signature|passwd|bearer|path$|file$|filename|"
    r"localdir|storedir|directory$|密钥|密码|令牌|凭证|路径|文件名|目录|"
    r"文件地址|下载地址",
    re.IGNORECASE,
)


class ExportError(ValueError):
    """单条资料不能安全生成，调用方保留旧版并记录原因。"""


@dataclass(frozen=True)
class Anchor:
    """半开区间，字符按完整转录的 Unicode 码点计数。"""

    start_ms: int
    end_ms: int
    char_start: int
    char_end: int


@dataclass(frozen=True)
class KnowledgeDocument:
    asset_id: int
    body: bytes
    metrics: dict | None
    anchors: tuple[Anchor, ...]

    def manifest(self, source: str, revision: int) -> dict:
        if not re.fullmatch("[a-z0-9]{1,48}", source):
            raise ExportError("来源编号无效")
        if type(revision) is not int or not 0 < revision < 2**63:
            raise ExportError("版本号无效")
        return {
            "version": 1,
            "source": source,
            "item": f"asset{self.asset_id}",
            "revision": revision,
            "size": len(self.body),
            "sha256": hashlib.sha256(self.body).hexdigest(),
        }


def _public_link(raw: str) -> str:
    # 不导出签名参数、用户信息、锚点或本地文件地址。
    try:
        url = urlsplit(raw or "")
        if url.scheme in ("https", "http") and url.hostname and url.username is None:
            return url._replace(query="", fragment="").geturl()
    except ValueError:
        pass
    return ""


_LINK = re.compile(r"""(?i)(?:https?|file)://[^\s<>"'，。；]+""")
_CREDENTIAL = re.compile(
    r"""(?i)(?:cookie["']?\s*[:=：][^\r\n]*|"""
    r"""(?:bearer\s+|(?:authorization|access[_ -]?key|api[_ -]?key|secret|password|token|密钥|密码|令牌)["']?\s*[:=：]\s*(?:(?:basic|bearer)\s+)?)"""
    r"""(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s，。；]+))"""
)
_ABS_PATH = re.compile(
    r"""(?i)(?:
        (?<![A-Za-z0-9_])[a-z]:[\\/][^\s<>"'，。；：、（）()\[\]【】{},;!?]*|
        \\\\[^\s\\/]+\\[^\s<>"'，。；：、（）()\[\]【】{},;!?]*|
        (?<![A-Za-z0-9_.:/\-<>])/(?:[^\s/<>"'，。；：、（）()\[\]【】{},;!?]+/)*
        [^\s/<>"'，。；：、（）()\[\]【】{},;!?]+
    )""",
    re.VERBOSE,
)


def _clean(text: str) -> str:
    # Strip signed links, local paths and credentials before rendering, including
    # free text inside nested JSON.
    text = _LINK.sub(lambda match: _public_link(match.group()) or "[链接已隐藏]", text)
    text = _ABS_PATH.sub("[路径已隐藏]", text)
    return redact_text(_CREDENTIAL.sub("[凭据已隐藏]", text))


def _lines(label: str, value) -> Iterator[str]:
    """逐字段展开模型分析，避免把 JSON 语法截成多卷。"""
    if isinstance(value, dict):
        for key in sorted(value):
            if not _SECRET.search(re.sub(r"[\W_]", "", key)):
                yield from _lines(f"{label} / {_clean(key)}", value[key])
    elif isinstance(value, list):
        for index, child in enumerate(value, 1):
            yield from _lines(f"{label} {index}", child)
    elif value is not None and str(value).strip():
        yield f"{label}：{_clean(str(value))}"


def _split(text: str) -> Iterator[str]:
    start = 0
    while len(text) - start > PART_LIMIT:
        end = start + PART_LIMIT
        boundary = max(
            text.rfind(c, start + PART_LIMIT // 2, end) for c in "\n。！？；"
        )
        end = boundary + 1 if boundary >= 0 else end
        # 避免恰好在最后一个非空字符后切出只有换行符的卷。
        if len(text) - end <= PART_LIMIT and not text[end:].strip():
            end = start + (len(text) - start) // 2
        if not text[start:end].strip():
            raise ExportError("资料存在超长空白段")
        yield text[start:end]
        start = end
    if text[start:].strip():
        yield text[start:]
    elif text[start:]:
        raise ExportError("分卷后存在空白尾段")


def _timings(segments, body: str, duration: int) -> Iterator[Anchor]:
    """远端秒数转换为毫秒，只记录能够顺序匹配原文的时间段。"""
    cursor = previous = 0
    for seg in segments if isinstance(segments, list) else ():
        if not isinstance(seg, dict):
            continue
        start, end, quote = seg.get("start"), seg.get("end"), seg.get("text")
        if not isinstance(quote, str) or not quote.strip():
            continue
        if not all(
            type(v) in (int, float) and 0 <= v < 10**12 and math.isfinite(v)
            for v in (start, end)
        ):
            continue
        if start < previous or (duration and end > duration + 1):
            continue
        a, b = round(start * 1000), round(end * 1000)
        quote = _clean(quote)
        pos = body.find(quote.strip(), cursor)
        if pos < 0 or a >= b:
            continue
        cursor, previous = pos + len(quote.strip()), start
        yield Anchor(a, b, pos, cursor)


def generate(bundle: queries.AssetBundle, snapshot=None) -> KnowledgeDocument:
    asset, content = bundle.asset, bundle.content
    if asset.deleted_at is not None or not asset.id:
        raise ExportError("素材不可用")
    transcript = bundle.transcript
    body = _clean(transcript.full_text or "") if transcript else ""
    state = {
        "pending": "pending",
        "transcribing": "pending",
        "error": "error",
        "no_speech": "no_speech",
    }.get(asset.transcribe_status, "unknown")
    if body.strip():
        if state == "no_speech":
            raise ExportError("无人声状态与原文冲突")
        state = "ready"

    parts = []

    def add(origin, text):
        for chunk in _split(text):
            if len(parts) >= MAX_PARTS:
                raise ExportError("作品超过分卷上限")
            parts.append({"origin": origin, "text": chunk})

    title = _clean(content.title or "").strip() or f"作品 {asset.id}"
    fields = {
        "标题": title,
        "平台": content.platform,
        "作品编号": content.external_id,
        "作者": content.author_name,
        "作者编号": content.author_id,
        "发布时间": content.published_at,
        "时长（秒）": content.duration_sec,
        "作品链接": _public_link(content.url),
        "分类": content.auto_category,
    }
    anchors = (
        tuple(_timings(transcript.segments, body, content.duration_sec))
        if state == "ready"
        else ()
    )
    metadata = [line for k, v in fields.items() for line in _lines(k, v)]
    metadata.extend(
        f"[{a.start_ms},{a.end_ms}) 毫秒 → 原文字符 [{a.char_start},{a.char_end})"
        for a in anchors
    )
    add("metadata", "\n".join(metadata))
    if state == "ready":
        add("transcript", body)

    def section(origin, label, fields):
        text = "\n".join(line for k, v in fields.items() for line in _lines(k, v))
        if text:
            add(origin, label + "\n" + text)

    a = bundle.analysis
    if a:
        section(
            "analysis",
            "AI 速览",
            {"摘要": a.summary, "标签": a.tags, "提示版本": a.prompt_version},
        )
    v = bundle.understanding
    if v and v.status == "done":
        section(
            "visual",
            "AI 视频理解",
            {
                "分类": v.category,
                "分类置信度": v.category_confidence,
                "分类依据": v.category_reason,
                "证据类型": v.evidence_class,
                "视听信号": v.signals,
                "分段方案": v.chunk_plan,
                "分析来源": v.produced_by,
                "契约版本": v.contract_version,
                "提示版本": v.prompt_version,
                "置信度": v.understanding_confidence,
                "低置信度": v.low_confidence,
                "概要": v.summary,
                "维度": v.dimensions,
                "时间轴（t 为秒）": v.timeline,
                "关键片段": v.moments,
            },
        )
    b = bundle.breakdown
    if b and b.status == "done":
        section(
            "analysis",
            "AI 创作拆解",
            {
                "评分": b.score,
                "结论": b.verdict,
                "拆解": b.sections,
                "评论洞察": b.comment_insights,
                "数据上下文": b.data_context,
                "分析来源": b.produced_by,
                "契约版本": b.contract_version,
                "提示版本": b.prompt_version,
            },
        )

    payload = {"title": title[:256], "transcript_state": state, "parts": parts}
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    if len(encoded) > MAX_BYTES:
        raise ExportError("作品超过字节上限")
    metrics = None
    if snapshot is not None:
        if snapshot.content_id != content.id:
            raise ExportError("指标与作品不匹配")
        metrics = {
            k: getattr(snapshot, k)
            for k in ("play", "like", "comment", "favorite", "share")
        }
        metrics["captured_at"] = snapshot.captured_at.isoformat()
    return KnowledgeDocument(asset.id, encoded, metrics, anchors)


@dataclass(frozen=True)
class ExportFailure:
    asset_id: int
    reason: str
    code: str = "invalid_document"


def generate_batch(
    db: Session, asset_ids: list[int]
) -> Iterator[KnowledgeDocument | ExportFailure]:
    """调用前由服务端限定可读范围。缺失及软删除素材不参与导出。"""
    if len(asset_ids) > 500:
        raise ExportError("单批最多 500 条")
    bundles = queries.load_assets_bundle(db, asset_ids)
    snapshots = queries.latest_snapshots(db, [b.content.id for b in bundles.values()])
    for aid in dict.fromkeys(asset_ids):
        if aid in bundles:
            bundle = bundles[aid]
            try:
                yield generate(bundle, snapshots.get(bundle.content.id))
            except ExportError as exc:
                code = {
                    "无人声状态与原文冲突": "transcript_conflict",
                    "作品超过分卷上限": "too_many_parts",
                    "作品超过字节上限": "too_large",
                    "指标与作品不匹配": "metrics_mismatch",
                }.get(str(exc), "invalid_document")
                yield ExportFailure(aid, str(exc), code)
            except (ValueError, TypeError, RecursionError):
                yield ExportFailure(aid, "资料格式异常")

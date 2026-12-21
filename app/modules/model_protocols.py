"""模型协议适配：把统一请求翻译成 OpenAI / Anthropic / Gemini 原生格式。

业务模块只构造「messages + options」这一种请求，不感知供应商协议；本模块负责
端点、鉴权头、请求体与响应解析。视频输入是单独 transport，不与对话协议绑定。
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.core.egress import build_url

_V1_SUFFIX_RE = re.compile(r"/v1/?$")
_DATA_URI_RE = re.compile(r"^data:(?P<mime>[^;]+);base64,(?P<data>.*)$", re.DOTALL)

_PROTOCOLS = {"openai", "anthropic", "gemini"}
# 视频 transport 决定「视频字节塞进哪个 content 字段」与鉴权方式：
# - openai_video_url：OpenAI 兼容 chat 里用 ``image_url`` 承载 mp4 data URI。
#   某些网关（NAS 上的新旧网关）只认这个形态，``video_url`` 会被静默丢弃。
# - openai_video_type：OpenAI 兼容 chat 里用 ``video_url`` 承载 mp4 data URI。
#   通义/启元一类网关（qwen3.8-omni-flash 实测）只认这个形态，mp4 塞进
#   ``image_url`` 会被当图片解码并回 400。
# - gemini_inline：Gemini 原生 ``inlineData``。
_VIDEO_TRANSPORTS = {"openai_video_url", "openai_video_type", "gemini_inline"}
_AUTH_STYLES = {
    "openai_video_url": "bearer",
    "openai_video_type": "bearer",
    "gemini_inline": "gemini_api_key",
}


class ModelProtocolError(RuntimeError):
    """协议或响应结构错误；``error_class`` 供调用审计使用。"""

    error_class = "unknown"
    # 上游 HTTP 状态码；只有「上游真的回了个非 2xx」时才填，其余保持 None。
    # 调用方（``http_status_of``）靠它把 401/429/5xx 区分出来，不再依赖
    # ``httpx.HTTPStatusError``——为了让错误消息带上游原话，这里已经不抛它了。
    http_status: int | None = None

    def __init__(
        self, message: str, *, error_class: str | None = None, http_status: int | None = None
    ):
        super().__init__(message)
        if error_class:
            self.error_class = error_class
        if http_status is not None:
            self.http_status = int(http_status)


class UnsupportedCapabilityError(ModelProtocolError):
    error_class = "unsupported_capability"


class EmptyResponseError(ModelProtocolError):
    error_class = "empty_response"


class InvalidJSONError(ModelProtocolError):
    error_class = "invalid_json"


class SchemaMismatchError(ModelProtocolError):
    error_class = "schema_mismatch"


@dataclass(frozen=True)
class ProtocolRequest:
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    body: dict[str, Any] = field(default_factory=dict)
    # 模型清单等读取型接口是 GET；对话/视频是 POST。默认 POST，保持既有调用点语义不变。
    method: str = "POST"


def _finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


@dataclass(frozen=True)
class ModelRequest:
    """统一模型请求。

    业务调用方只描述语义（消息、温度、上限、超时、视频内容等），不直接拼上游
    JSON。``timeout`` / ``video_b64`` / ``transport`` 是平台侧字段，序列化时由
    本类与协议适配器消费，**绝不**进入上游请求体（MOD12）。
    """

    messages: list[dict[str, Any]] = field(default_factory=list)
    temperature: float | int | None = None
    max_tokens: int | None = None
    timeout: float = 90.0
    tools: list[dict[str, Any]] | None = None
    response_format: dict[str, Any] | None = None
    video_b64: str = ""
    mime: str = "video/mp4"
    transport: str | None = None

    @classmethod
    def coerce(cls, value: "ModelRequest | Mapping[str, Any] | object") -> "ModelRequest":
        """把历史 dict 请求转成类型化请求；未知键一律丢弃。"""
        if isinstance(value, cls):
            return value
        data: Mapping[str, Any] = value if isinstance(value, Mapping) else {}
        raw_messages = data.get("messages")
        messages: list[dict[str, Any]] = []
        if isinstance(raw_messages, list):
            messages = [dict(item) for item in raw_messages if isinstance(item, Mapping)]
        temperature = data.get("temperature")
        if not _finite_number(temperature):
            temperature = None
        raw_max_tokens = data.get("max_tokens")
        max_tokens: int | None = None
        if isinstance(raw_max_tokens, int) and not isinstance(raw_max_tokens, bool) and raw_max_tokens > 0:
            max_tokens = raw_max_tokens
        raw_timeout = data.get("timeout", 90.0)
        timeout = 90.0
        if _finite_number(raw_timeout) and float(raw_timeout) > 0:
            timeout = float(raw_timeout)
        raw_tools = data.get("tools")
        tools = (
            [dict(item) for item in raw_tools if isinstance(item, Mapping)]
            if isinstance(raw_tools, list)
            else None
        )
        raw_format = data.get("response_format")
        response_format = dict(raw_format) if isinstance(raw_format, Mapping) else None
        raw_video = data.get("video_b64")
        raw_mime = data.get("mime")
        raw_transport = data.get("transport")
        return cls(
            messages=messages,
            temperature=temperature,  # type: ignore[arg-type]
            max_tokens=max_tokens,
            timeout=timeout,
            tools=tools,
            response_format=response_format,
            video_b64=raw_video if isinstance(raw_video, str) else "",
            mime=raw_mime.strip() if isinstance(raw_mime, str) and raw_mime.strip() else "video/mp4",
            transport=raw_transport.strip().lower()
            if isinstance(raw_transport, str) and raw_transport.strip()
            else None,
        )


@dataclass(frozen=True)
class ModelResponse:
    """上游响应归一结果：只暴露业务真正需要的三个字段。"""

    text: str
    usage: dict[str, Any] = field(default_factory=dict)
    model: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"text": self.text, "usage": self.usage, "model": self.model}


def _capability_supports_temperature(capabilities: object) -> bool | None:
    if not isinstance(capabilities, Mapping):
        return None
    item = capabilities.get("temperature")
    if isinstance(item, Mapping):
        value = item.get("value")
        if isinstance(value, bool):
            return value
    return None


def _normalize_protocol_name(value: object) -> str:
    return str(value or "").strip().lower()


def resolve_protocol(model, provider) -> str:
    """生效协议：模型级覆盖优先，未设置则继承供应商。

    `model.protocol` 为 None 表示「跟随供应商」（存量数据与新导入模型的默认）。
    这样网关同时提供多协议时可按模型各自落定，而不用把协议钉在供应商上。
    """
    override = _normalize_protocol_name(getattr(model, "protocol", None))
    inherited = _normalize_protocol_name(getattr(provider, "protocol", None))
    return override or inherited


def validate_protocol(value: object) -> str:
    """校验并归一协议名；非法值抛 ``ModelProtocolError``。"""
    name = _normalize_protocol_name(value)
    if name not in _PROTOCOLS:
        raise ModelProtocolError(f"不支持的模型协议: {name!r}", error_class="bad_request")
    return name


def _protocol(provider) -> str:
    return validate_protocol(getattr(provider, "protocol", ""))


def normalize_transport(protocol: str | None, transport: str | None) -> str:
    """把视频 transport 归一；未指定时按供应商协议给默认值。"""
    value = (transport or "").strip().lower()
    if not value:
        return "gemini_inline" if (protocol or "").strip().lower() == "gemini" else "openai_video_url"
    if value not in _VIDEO_TRANSPORTS:
        raise ValueError(f"不支持的视频 transport: {transport!r}")
    return value


def auth_style_for_transport(transport: str) -> str:
    """视频鉴权风格由 transport 派生，不读取独立配置。"""
    normalized = normalize_transport("openai", transport)
    return _AUTH_STYLES[normalized]


def is_video_transport(value: object) -> bool:
    """``value`` 是否是已知的视频 transport 名（不抛错，供能力记录清洗用）。"""
    return isinstance(value, str) and value.strip().lower() in _VIDEO_TRANSPORTS


def _root(base_url: str) -> str:
    return (base_url or "").rstrip("/")


def _v1_root(base_url: str) -> str:
    return _V1_SUFFIX_RE.sub("", _root(base_url))


def _openai_url(base_url: str, path: str) -> str:
    return build_url(_root(base_url), path)


def _anthropic_url(base_url: str, path: str) -> str:
    return build_url(_v1_root(base_url), path)


def _gemini_url(base_url: str, path: str) -> str:
    return build_url(_v1_root(base_url), path)


def _merge_system(messages: list[dict]) -> tuple[str, list[dict]]:
    """抽出 system 消息，返回 (system, 其余消息)；保留原顺序。"""
    system_parts: list[str] = []
    rest: list[dict] = []
    for message in messages or []:
        role = str(message.get("role", "user"))
        content = message.get("content", "")
        if role == "system":
            system_parts.append(content if isinstance(content, str) else json.dumps(content, ensure_ascii=False))
        else:
            rest.append(message)
    return "\n\n".join(p for p in system_parts if p), rest


def _data_uri_parts(uri: str) -> tuple[str, str] | None:
    match = _DATA_URI_RE.match(uri or "")
    if not match:
        return None
    return match.group("mime"), match.group("data")


def _openai_content(content: object) -> object:
    return content


def _anthropic_content(content: object) -> object:
    """把 OpenAI 风格的 text/image_url 内容转成 Anthropic content blocks。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content)
    blocks: list[dict] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text":
            blocks.append({"type": "text", "text": str(item.get("text", ""))})
        elif kind == "image_url":
            url = item.get("image_url", {}).get("url", "") if isinstance(item.get("image_url"), dict) else ""
            parts = _data_uri_parts(str(url))
            if parts is None:
                raise UnsupportedCapabilityError("Anthropic 图片输入需要 base64 data URI")
            mime, data = parts
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}})
        elif kind == "image" and isinstance(item.get("source"), dict):
            blocks.append(item)
    return blocks


def _gemini_parts(content: object) -> list[dict]:
    if isinstance(content, str):
        return [{"text": content}] if content else []
    if not isinstance(content, list):
        return [{"text": str(content)}]
    parts: list[dict] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text":
            parts.append({"text": str(item.get("text", ""))})
        elif kind == "image_url":
            url = item.get("image_url", {}).get("url", "") if isinstance(item.get("image_url"), dict) else ""
            parsed = _data_uri_parts(str(url))
            if parsed is None:
                raise UnsupportedCapabilityError("Gemini 图片输入需要 base64 data URI")
            mime, data = parsed
            parts.append({"inlineData": {"mimeType": mime, "data": data}})
        elif kind == "inlineData":
            parts.append(item)
    return parts


def chat_request(
    provider,
    model: str,
    request: ModelRequest | Mapping[str, Any],
    *,
    api_key: str,
    protocol: str | None = None,
    supports_temperature: bool | None = None,
    capabilities: Mapping[str, Any] | None = None,
) -> ProtocolRequest:
    """构建一次对话请求；request 使用统一的 OpenAI 风格 messages。

    ``protocol`` 显式传入时优先（调用方用 ``resolve_protocol(model, provider)`` 取模型级
    协议）；不传则回退供应商协议，保持既有调用点语义。

    ``supports_temperature=False`` 时**剔除** ``temperature``。有些模型不接受任何自定义
    temperature（能力表 ``temperature=false``，例如 claude-fable-5-2、claude-sonnet-5-5），
    带上就回 400 ``does not support non-default temperature``——这不是模型不能用，
    是请求不合规，曾经因此把可用模型判成不可用。

    请求体只序列化协议白名单字段：``timeout`` / ``video_b64`` / ``transport`` 等
    平台私有键不会泄漏给上游（MOD12）。
    """
    protocol = validate_protocol(protocol) if protocol else _protocol(provider)
    req = ModelRequest.coerce(request)
    if supports_temperature is None:
        supports_temperature = _capability_supports_temperature(capabilities)

    body: dict[str, Any] = {"model": model}
    if req.temperature is not None and supports_temperature is not False:
        body["temperature"] = req.temperature
    if req.max_tokens is not None:
        body["max_tokens"] = req.max_tokens
    if req.tools is not None:
        body["tools"] = req.tools
    if req.response_format is not None:
        body["response_format"] = dict(req.response_format)
    messages = req.messages

    if protocol == "openai":
        body["messages"] = [
            {**m, "content": _openai_content(m.get("content", ""))} for m in messages
        ]
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return ProtocolRequest(_openai_url(provider.base_url, "/chat/completions"), headers, body)

    system, rest = _merge_system(messages)
    if protocol == "anthropic":
        converted = [
            {**m, "content": _anthropic_content(m.get("content", ""))} for m in rest
        ]
        body.pop("response_format", None)
        body.setdefault("max_tokens", 4096)
        body["messages"] = converted
        if system:
            body["system"] = system
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
            "x-api-key": api_key,
        }
        return ProtocolRequest(_anthropic_url(provider.base_url, "/v1/messages"), headers, body)

    # Gemini 原生：system 独立，content 使用 contents/parts。
    contents: list[dict] = []
    for message in rest:
        role = "model" if message.get("role") == "assistant" else "user"
        contents.append({"role": role, "parts": _gemini_parts(message.get("content", ""))})
    generation_config: dict[str, Any] = {}
    if "temperature" in body:
        generation_config["temperature"] = body.pop("temperature")
    if "max_tokens" in body:
        generation_config["maxOutputTokens"] = body.pop("max_tokens")
    if body.pop("response_format", None):
        generation_config["responseMimeType"] = "application/json"
    gemini_body: dict[str, Any] = {"contents": contents}
    if system:
        gemini_body["systemInstruction"] = {"parts": [{"text": system}]}
    if generation_config:
        gemini_body["generationConfig"] = generation_config
    headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
    return ProtocolRequest(
        _gemini_url(
            provider.base_url,
            f"/v1beta/models/{model}:generateContent",
        ),
        headers,
        gemini_body,
    )


def video_request(
    provider,
    model: str,
    video_b64: str,
    prompt: str,
    *,
    transport: str,
    api_key: str,
    mime: str = "video/mp4",
    protocol: str | None = None,
    request: ModelRequest | Mapping[str, Any] | None = None,
    temperature: float | int | None = None,
    supports_temperature: bool | None = None,
    capabilities: Mapping[str, Any] | None = None,
) -> ProtocolRequest:
    """按视频 transport 构建请求；鉴权只由 transport 决定。

    温度不再硬编码 0.2：由 ``temperature`` 或 ``request.temperature`` 显式带进来，
    并按 ``supports_temperature`` / 能力表决定是否发送（不接受自定义温度的模型
    会在带温度时直接回 400）。
    """
    effective = protocol or getattr(provider, "protocol", None)
    name = normalize_transport(effective, transport)
    req = ModelRequest.coerce(request) if request is not None else None
    if req is not None:
        if req.video_b64:
            video_b64 = req.video_b64
        if req.mime:
            mime = req.mime
        prompt = _video_prompt_text(req.messages, prompt)
        if temperature is None:
            temperature = req.temperature
    if supports_temperature is None:
        supports_temperature = _capability_supports_temperature(capabilities)
    temp_value = None if supports_temperature is False else temperature
    if not _finite_number(temp_value):
        temp_value = None

    if name == "gemini_inline":
        generation_config: dict[str, Any] = {"responseMimeType": "application/json"}
        if temp_value is not None:
            generation_config["temperature"] = temp_value
        body = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {"inlineData": {"mimeType": mime, "data": video_b64}},
                    ]
                }
            ],
            "generationConfig": generation_config,
        }
        return ProtocolRequest(
            _gemini_url(
                provider.base_url,
                f"/v1beta/models/{model}:generateContent",
            ),
            {"Content-Type": "application/json", "x-goog-api-key": api_key},
            body,
        )

    data_uri = f"data:{mime};base64,{video_b64}"
    # 两家网关对「mp4 走哪个 content 字段」的脾气相反，实测都留下过证据：
    # - NAS 网关：``video_url`` 被静默丢弃（模型回「没有收到视频」），
    #   ``image_url + video/mp4`` 正常读到三色顺序与画面文字 → openai_video_url。
    # - 启元 API（qiyuanapi，qwen3.8-omni-flash）：``image_url + video/mp4`` 回 400
    #   「图片无法读取或格式不符合要求」，``video_url + video/mp4`` 能读画面还能听到
    #   音频（说出 MV 歌词）→ openai_video_type。
    # 具体走哪个由模型能力记录里的 transport 决定（探针会两个都试一遍并记下赢家）。
    if name == "openai_video_type":
        video_part: dict[str, Any] = {"type": "video_url", "video_url": {"url": data_uri}}
    else:
        video_part = {"type": "image_url", "image_url": {"url": data_uri}}
    body = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    video_part,
                ],
            }
        ],
        "response_format": {"type": "json_object"},
    }
    if temp_value is not None:
        body["temperature"] = temp_value
    return ProtocolRequest(
        _openai_url(provider.base_url, "/chat/completions"),
        {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        body,
    )


def _video_prompt_text(messages: list[dict[str, Any]], fallback: str) -> str:
    """视频请求的提示词：取最后一条消息的文本内容，没有就用调用方给的值。"""
    for message in reversed(messages):
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):
            texts = [
                str(part.get("text") or "")
                for part in content
                if isinstance(part, Mapping) and part.get("type") == "text"
            ]
            joined = "".join(texts).strip()
            if joined:
                return joined
    return fallback


def embeddings_request(
    provider,
    model: str,
    texts: list[str],
    *,
    api_key: str,
    protocol: str | None = None,
) -> ProtocolRequest:
    """构建一次「文字 → 向量」请求（``POST /embeddings``）。

    为什么单独一个函数而不复用 ``chat_request``：向量接口的契约完全不同——
    请求体是 ``{"model", "input"}``，响应是 ``{"data": [{"embedding": [...]}]}``，
    既没有 ``messages`` 也没有 ``choices``。把它塞进对话路径只会在解析阶段炸，
    而那种失败看起来像「模型坏了」，其实是走错了端点。

    只有 OpenAI 兼容协议有这套端点。Anthropic 没有公开的 embeddings API，
    Gemini 的批量嵌入是另一个契约（``:batchEmbedContents``）且本项目尚未接入，
    所以这里对非 openai 协议直接抛 ``UnsupportedCapabilityError``——让调用方
    把「这个模型干不了这活」说清楚，而不是发一个注定 404 的请求。
    """
    name = validate_protocol(protocol) if protocol else _protocol(provider)
    if name != "openai":
        raise UnsupportedCapabilityError(
            f"{name} 协议没有兼容 OpenAI 的 /embeddings 端点，不能做文字向量化",
            error_class="unsupported_capability",
        )
    body = {"model": model, "input": list(texts)}
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return ProtocolRequest(_openai_url(provider.base_url, "/embeddings"), headers, body)


def rerank_request(
    provider,
    model: str,
    query: str,
    documents: list[str],
    *,
    api_key: str,
    protocol: str | None = None,
    top_n: int | None = None,
) -> ProtocolRequest:
    """构建一次「重排打分」请求（``POST /rerank``）。

    请求/响应契约沿用业界事实标准（Cohere 定义、Jina 与各中转站跟随）：

        {"model": m, "query": q, "documents": [..], "top_n": n}
        → {"results": [{"index": i, "relevance_score": s}, ...]}

    重排**不产出向量**：它吃「查询 + 候选文档」成对输入，输出的是分数。所以它
    不能被当成向量模型去建索引，两者在能力表里也刻意分开（见 model_catalog）。
    """
    name = validate_protocol(protocol) if protocol else _protocol(provider)
    if name != "openai":
        raise UnsupportedCapabilityError(
            f"{name} 协议没有兼容的 /rerank 端点，不能做重排",
            error_class="unsupported_capability",
        )
    body: dict[str, Any] = {"model": model, "query": query, "documents": list(documents)}
    if top_n is not None:
        body["top_n"] = int(top_n)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return ProtocolRequest(_openai_url(provider.base_url, "/rerank"), headers, body)


def parse_embeddings_response(data: dict) -> list[list[float]]:
    """解析向量响应，按 ``index`` 还原成与入参同序的向量列表。

    上游不保证 ``data`` 按入参顺序返回（OpenAI 官方就是按 ``index`` 字段排的），
    直接按数组顺序取会把「第 2 句的向量」当成「第 1 句的」，搜索结果从此错位
    且完全无声。这里显式按 index 落位，缺项直接报错。
    """
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        raise SchemaMismatchError("向量响应里没有 data")
    out: list[list[float] | None] = [None] * len(items)
    for position, item in enumerate(items):
        if not isinstance(item, dict):
            raise SchemaMismatchError("向量响应的 data 元素不是对象")
        vector = item.get("embedding")
        if not isinstance(vector, list) or not vector:
            raise SchemaMismatchError("向量响应缺少 embedding 数组")
        try:
            values = [float(x) for x in vector]
        except (TypeError, ValueError) as exc:
            raise SchemaMismatchError("向量里含有非数值") from exc
        index = item.get("index")
        slot = int(index) if isinstance(index, int) and 0 <= index < len(out) else position
        out[slot] = values
    if any(v is None for v in out):
        raise SchemaMismatchError("向量响应条数与请求不符")
    return [v for v in out if v is not None]


def parse_rerank_response(data: dict) -> list[dict]:
    """解析重排响应成 ``[{"index": i, "score": s}, ...]``，按分数降序。

    兼容两种在线实际存在的字段名：Cohere/Jina 用 ``relevance_score``，
    部分网关只给 ``score``。都没有就报错，不猜成 0——把「上游没给分数」
    当成「分数是 0」会让重排结果看起来像是全部不相关。
    """
    items = data.get("results") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        raise SchemaMismatchError("重排响应里没有 results")
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            raise SchemaMismatchError("重排响应的 results 元素不是对象")
        raw_score = item.get("relevance_score", item.get("score"))
        if raw_score is None:
            raise SchemaMismatchError("重排结果缺少 relevance_score / score")
        try:
            score = float(raw_score)
        except (TypeError, ValueError) as exc:
            raise SchemaMismatchError("重排分数不是数值") from exc
        index = item.get("index")
        if not isinstance(index, int):
            raise SchemaMismatchError("重排结果缺少 index")
        out.append({"index": index, "score": score})
    out.sort(key=lambda row: row["score"], reverse=True)
    return out


def list_models_request(provider, *, api_key: str) -> ProtocolRequest:
    """构建供应商模型清单请求。

    三家协议都是读取型接口，必须用 GET：OpenAI 兼容网关（OpenAI、DeepSeek、
    Moonshot、OpenRouter、星算AI 等）只把 ``/models`` 注册在 GET 上，用 POST 会被
    路由层直接判 404；Anthropic ``/v1/models`` 与 Gemini ``/v1beta/models`` 同理。
    """
    protocol = _protocol(provider)
    if protocol == "openai":
        return ProtocolRequest(
            _openai_url(provider.base_url, "/models"),
            {"Authorization": f"Bearer {api_key}"} if api_key else {},
            {},
            method="GET",
        )
    if protocol == "anthropic":
        return ProtocolRequest(
            _anthropic_url(provider.base_url, "/v1/models"),
            {"x-api-key": api_key, "anthropic-version": "2023-06-01"},
            {},
            method="GET",
        )
    return ProtocolRequest(
        _gemini_url(provider.base_url, "/v1beta/models"),
        {"x-goog-api-key": api_key},
        {},
        method="GET",
    )


def balance_requests(provider, *, api_key: str) -> list[tuple[str, ProtocolRequest]]:
    """构建「查余额」的候选请求（按顺序试第一个成功的）。

    统一走 newapi 兼容的两个只读端点 —— 这也是星算自己服务端实现的对外契约
    （见 nexai `server/relay/newapi-billing-compat.js`）：

        GET /v1/dashboard/billing/subscription  → { hard_limit_usd }   总额度
        GET /v1/dashboard/billing/usage         → { total_usage }      已用（单位：分）

    余额 = hard_limit_usd - total_usage / 100。

    ⚠️ 单位是照抄 newapi 约定的坑：`total_usage` 要除以 100 才是与
    `hard_limit_usd` 同口径的金额（newapi 的 Go 实现 `amount*100` 回填）。
    不除会算出「额度 20148 - 已用 1237902」这种负数。

    只对 OpenAI 兼容协议尝试：Anthropic / Gemini 原生网关没有这套端点，
    盲目打过去只会拿到 404，不如直接告诉调用方「该供应商不支持查余额」。
    """
    if _protocol(provider) != "openai":
        return []
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    return [
        (
            "subscription",
            ProtocolRequest(
                build_url(_root(provider.base_url), "/dashboard/billing/subscription"),
                dict(headers),
                {},
                method="GET",
            ),
        ),
        (
            "usage",
            ProtocolRequest(
                build_url(_root(provider.base_url), "/dashboard/billing/usage"),
                dict(headers),
                {},
                method="GET",
            ),
        ),
    ]


def parse_balance(subscription: dict, usage: dict) -> float:
    """按 newapi 口径算出可用余额（元）。字段缺失时按 0 处理。"""

    def _num(value: object) -> float:
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0.0

    limit = _num((subscription or {}).get("hard_limit_usd"))
    used_cents = _num((usage or {}).get("total_usage"))
    return round(limit - used_cents / 100.0, 4)


def parse_models(protocol: str, data: dict) -> list[str]:
    """解析各协议模型清单响应，去重且保持原顺序。"""
    name = (protocol or "").strip().lower()
    out: list[str] = []
    if name in ("openai", "anthropic"):
        items = data.get("data") if isinstance(data, dict) else None
        for item in items or []:
            if isinstance(item, dict) and item.get("id"):
                out.append(str(item["id"]))
    elif name == "gemini":
        for item in (data.get("models") if isinstance(data, dict) else None) or []:
            if not isinstance(item, dict):
                continue
            raw = str(item.get("name") or "")
            if raw.startswith("models/"):
                raw = raw[len("models/") :]
            if raw:
                out.append(raw)
    seen: set[str] = set()
    return [key for key in out if not (key in seen or seen.add(key))]


def parse_model_response(protocol: str, data: object) -> ModelResponse:
    """把各协议响应归一为类型化的 ``ModelResponse``。

    对上游返回的每一层都做类型守卫（MOD10）：结构不符抛 ``ModelProtocolError``
    子类（``EmptyResponseError`` / ``SchemaMismatchError``），绝不把
    ``AttributeError`` / ``TypeError`` 这类裸异常泄漏给调用方。
    """
    name = (protocol or "").strip().lower()
    if not isinstance(data, Mapping):
        raise SchemaMismatchError("模型响应不是 JSON 对象")
    model_raw = data.get("model")
    model = model_raw if isinstance(model_raw, str) else ""

    if name == "openai":
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise EmptyResponseError("模型响应没有 choices")
        choice = choices[0]
        if not isinstance(choice, Mapping):
            raise SchemaMismatchError("模型响应 choices[0] 不是对象")
        message_raw = choice.get("message")
        if message_raw is not None and not isinstance(message_raw, Mapping):
            raise SchemaMismatchError("模型响应 message 不是对象")
        message: Mapping[str, Any] = message_raw if isinstance(message_raw, Mapping) else {}
        text = message.get("content")
        if not isinstance(text, str) or not text.strip():
            # 空内容要区分原因：模型想调工具、被内容过滤、还是真的没说话。
            # 之前一律报「响应内容为空」，把 tool_calls 这种能解释的情况也说成空。
            finish = str(choice.get("finish_reason") or choice.get("finish") or "").strip()
            tool_calls = message.get("tool_calls")
            if finish == "tool_calls" or (isinstance(tool_calls, list) and tool_calls) or tool_calls:
                raise EmptyResponseError("模型要求调用工具（finish_reason=tool_calls），没有直接回答文本")
            if finish == "length":
                raise EmptyResponseError("模型输出被长度上限截断（finish_reason=length），没有可用文本")
            if finish == "content_filter":
                raise EmptyResponseError("模型输出被内容过滤拦截（finish_reason=content_filter）")
            if finish:
                raise EmptyResponseError(f"模型响应内容为空（finish_reason={finish}）")
            raise EmptyResponseError("模型响应内容为空")
        usage_raw = data.get("usage")
        return ModelResponse(
            text=text,
            usage=dict(usage_raw) if isinstance(usage_raw, Mapping) else {},
            model=model,
        )

    if name == "anthropic":
        blocks = data.get("content")
        if not isinstance(blocks, list):
            raise EmptyResponseError("模型响应没有 content")
        text_parts: list[str] = []
        for block in blocks:
            if not isinstance(block, Mapping):
                continue
            if block.get("type") == "text":
                part = block.get("text")
                if isinstance(part, str):
                    text_parts.append(part)
        text = "".join(text_parts)
        if not text.strip():
            stop = str(data.get("stop_reason") or "").strip()
            types = sorted(
                {
                    str(block.get("type"))
                    for block in blocks
                    if isinstance(block, Mapping) and block.get("type")
                }
            )
            if stop == "tool_use" or "tool_use" in types:
                raise EmptyResponseError("模型要求调用工具（stop_reason=tool_use），没有直接回答文本")
            if stop == "max_tokens":
                raise EmptyResponseError("模型输出被 max_tokens 截断，没有可用文本")
            if types:
                raise EmptyResponseError(f"模型响应内容为空（content 块类型：{'、'.join(types)}）")
            raise EmptyResponseError("模型响应内容为空")
        usage_raw = data.get("usage")
        return ModelResponse(
            text=text,
            usage=dict(usage_raw) if isinstance(usage_raw, Mapping) else {},
            model=model,
        )

    if name == "gemini":
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise EmptyResponseError("模型响应没有 candidates")
        first = candidates[0]
        if not isinstance(first, Mapping):
            raise SchemaMismatchError("模型响应 candidates[0] 不是对象")
        content = first.get("content")
        parts = content.get("parts") if isinstance(content, Mapping) else None
        if not isinstance(parts, list):
            raise EmptyResponseError("模型响应没有 parts")
        text_parts = []
        for part in parts:
            if isinstance(part, Mapping):
                value = part.get("text")
                if isinstance(value, str):
                    text_parts.append(value)
        text = "".join(text_parts)
        if not text.strip():
            finish = str(first.get("finishReason") or "").strip()
            if finish:
                raise EmptyResponseError(f"模型响应内容为空（finishReason={finish}）")
            raise EmptyResponseError("模型响应内容为空")
        usage_raw = data.get("usageMetadata")
        return ModelResponse(
            text=text,
            usage=dict(usage_raw) if isinstance(usage_raw, Mapping) else {},
            model=model,
        )

    raise ModelProtocolError(f"不支持的模型协议: {protocol!r}", error_class="bad_request")


def parse_chat_response(protocol: str, data: object) -> dict:
    """兼容旧调用方的字典形态；新代码优先使用 ``parse_model_response``。"""
    return parse_model_response(protocol, data).as_dict()


def classify_http_status(status_code: int) -> str:
    if status_code in (401, 403):
        return "auth"
    if status_code == 429:
        return "rate_limit"
    if 500 <= status_code <= 599:
        return "server"
    if 400 <= status_code <= 499:
        return "bad_request"
    return "unknown"


def classify_error(exc: BaseException) -> str:
    """把异常映射为稳定的 error_class 枚举。"""
    if isinstance(exc, ModelProtocolError):
        return exc.error_class
    # 调用方自定义的格式错误（如拆解的 BreakdownFormatError）自带 error_class，
    # 不认它就会全部落成 unknown，审计里看不出「模型没按格式回」。
    declared = getattr(exc, "error_class", "")
    if isinstance(declared, str) and declared:
        return declared
    from app.core.egress import EgressBlocked

    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.HTTPStatusError):
        return classify_http_status(exc.response.status_code)
    if isinstance(exc, httpx.TransportError):
        return "network"
    if isinstance(exc, EgressBlocked):
        return "blocked"
    if isinstance(exc, json.JSONDecodeError):
        return "invalid_json"
    return "unknown"


def http_status_of(exc: BaseException) -> int | None:
    """上游 HTTP 状态码；两种来源都认。

    ``send_request`` 现在抛 ``ModelProtocolError``（带 ``http_status``），但调用链
    里仍可能有别的 httpx 客户端直接抛 ``HTTPStatusError``，所以两边都取。
    """
    status = getattr(exc, "http_status", None)
    if isinstance(status, int):
        return status
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    return None


def _upstream_error_message(response: Any) -> str:
    """从非 2xx 响应里取出上游真正说了什么（只认结构化错误字段）。

    之前直接 ``raise_for_status()``，得到的只有「Client error '400 Bad Request'
    for url ...」——上游明明回了 ``claude_passthrough_only``、
    ``model_endpoint_mismatch``、``does not support non-default temperature``
    这类可执行的理由，全被丢掉了，于是页面上只能看到状态码，排障全靠猜。

    纯文本/HTML 正文不再回显：上游可能把网关内部信息甚至请求上下文写进
    正文，整段透传会把内部细节带进调用审计和界面，只保留状态码。
    """
    status = response.status_code
    detail = ""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        # OpenAI/Anthropic/Gemini 三家的错误体形状不同，逐个取：
        #   {"error": {"message": ..., "code": ...}} / {"error": {"type","message"}}
        #   {"error": "字符串"}
        if isinstance(error, dict):
            detail = str(error.get("message") or error.get("detail") or "").strip()
            code = str(error.get("code") or error.get("type") or "").strip()
            if code and detail:
                detail = f"[{code}] {detail}"
            elif code:
                detail = f"[{code}]"
        elif isinstance(error, str):
            detail = error.strip()
        if not detail:
            detail = str(payload.get("message") or payload.get("detail") or "").strip()
    detail = detail[:300]
    base = f"上游 HTTP {status}"
    return f"{base}：{detail}" if detail else base


async def send_request(request: ProtocolRequest, *, timeout: float) -> dict:
    """发送一次请求并返回响应 JSON；非 2xx 抛带**上游原话**的 ``ModelProtocolError``。

    GET（模型清单）不带请求体；POST（对话/视频）发送 JSON body。
    出站统一走 ``app.core.egress.request``（SSRF 校验、固定 IP、重定向上限）。
    """
    from app.core.egress import request as egress_request

    method = (request.method or "POST").upper()
    if method == "GET":
        response = await egress_request(
            "GET",
            request.url,
            purpose="llm",
            platform="llm",
            headers=request.headers,
            timeout=timeout,
        )
    else:
        response = await egress_request(
            method,
            request.url,
            purpose="llm",
            platform="llm",
            headers=request.headers,
            json=request.body,
            timeout=timeout,
        )
    if response.status_code >= 400:
        raise ModelProtocolError(
            _upstream_error_message(response),
            error_class=classify_http_status(response.status_code),
            http_status=response.status_code,
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise InvalidJSONError("上游返回不是 JSON") from exc
    if not isinstance(data, dict):
        raise SchemaMismatchError("上游响应不是 JSON 对象")
    return data

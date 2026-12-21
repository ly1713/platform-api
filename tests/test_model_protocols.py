"""模型协议适配器：请求构建、响应解析、错误分类与视频 transport 鉴权。"""

import httpx
import pytest
from types import SimpleNamespace

from app.models import AiProvider
from app.modules import model_protocols


def _patch_egress_transport(monkeypatch, handler):
    """把 egress 的 DNS 解析与 httpx transport 换成桩，避免真实联网。"""
    from app.core import egress

    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(egress.httpx, "AsyncClient", factory)
    monkeypatch.setattr(
        egress, "_resolve_public", lambda url: (egress.urlsplit(url).hostname, "93.184.216.34")
    )


def _provider(**kw) -> AiProvider:
    values = {
        "name": "p",
        "preset_key": "custom",
        "protocol": "openai",
        "base_url": "https://api.example.com/v1",
        "api_key_encrypted": "ciphertext",
    }
    values.update(kw)
    return AiProvider(**values)


def test_openai_chat_builds_bearer_request():
    provider = _provider()
    req = model_protocols.chat_request(
        provider,
        "gpt-x",
        {"messages": [{"role": "user", "content": "hi"}], "temperature": 0.2},
        api_key="sk-test",
    )
    assert req.url == "https://api.example.com/v1/chat/completions"
    assert req.headers["Authorization"] == "Bearer sk-test"
    assert req.body["model"] == "gpt-x"


def test_anthropic_chat_builds_native_request():
    provider = _provider(protocol="anthropic", base_url="https://api.anthropic.com")
    req = model_protocols.chat_request(
        provider,
        "claude-x",
        {
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "hi"},
            ],
            "temperature": 0.2,
        },
        api_key="sk-ant",
    )
    assert req.url == "https://api.anthropic.com/v1/messages"
    assert req.headers["x-api-key"] == "sk-ant"
    assert req.headers["anthropic-version"] == "2023-06-01"
    assert req.body["system"] == "sys"
    assert req.body["messages"] == [{"role": "user", "content": "hi"}]


def test_gemini_chat_builds_native_request():
    provider = _provider(
        protocol="gemini", base_url="https://generativelanguage.googleapis.com"
    )
    req = model_protocols.chat_request(
        provider,
        "gemini-x",
        {
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "hi"},
            ]
        },
        api_key="goog",
    )
    assert req.url == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-x:generateContent"
    )
    assert req.headers["x-goog-api-key"] == "goog"
    assert req.body["systemInstruction"]["parts"][0]["text"] == "sys"
    assert req.body["contents"][0]["parts"][0]["text"] == "hi"


def test_chat_parser_openai_anthropic_gemini():
    assert (
        model_protocols.parse_chat_response(
            "openai", {"choices": [{"message": {"content": "hello"}}]}
        )["text"]
        == "hello"
    )
    assert (
        model_protocols.parse_chat_response(
            "anthropic", {"content": [{"type": "text", "text": "hello"}]}
        )["text"]
        == "hello"
    )
    assert (
        model_protocols.parse_chat_response(
            "gemini",
            {"candidates": [{"content": {"parts": [{"text": "hello"}]}}]},
        )["text"]
        == "hello"
    )


def test_video_request_uses_transport_not_provider_protocol():
    provider = _provider(protocol="openai", base_url="https://api.example.com/v1")
    req = model_protocols.video_request(
        provider,
        "gemini-video",
        "video-base64",
        "describe",
        transport="gemini_inline",
        api_key="goog",
    )
    assert req.url == (
        "https://api.example.com/v1beta/models/gemini-video:generateContent"
    )
    assert req.headers["x-goog-api-key"] == "goog"
    assert "Authorization" not in req.headers
    assert req.body["contents"][0]["parts"][1]["inlineData"]["data"] == "video-base64"


def test_list_models_request_and_parser_by_protocol():
    openai = model_protocols.list_models_request(_provider(), api_key="k")
    assert openai.url == "https://api.example.com/v1/models"
    assert openai.headers["Authorization"] == "Bearer k"
    # 模型清单是读取型接口，必须 GET：OpenAI 兼容网关只把 /models 注册在 GET 上，
    # 用 POST 会被路由层判 404（用户侧表现为"不论接哪家供应商都 404"）。
    assert openai.method == "GET"
    assert model_protocols.parse_models("openai", {"data": [{"id": "a"}]}) == ["a"]

    anthropic = model_protocols.list_models_request(
        _provider(protocol="anthropic", base_url="https://api.anthropic.com"), api_key="k"
    )
    assert anthropic.url == "https://api.anthropic.com/v1/models"
    assert anthropic.headers["x-api-key"] == "k"
    assert anthropic.method == "GET"
    assert model_protocols.parse_models("anthropic", {"data": [{"id": "b"}]}) == ["b"]

    gemini = model_protocols.list_models_request(
        _provider(
            protocol="gemini", base_url="https://generativelanguage.googleapis.com"
        ),
        api_key="k",
    )
    assert gemini.url == "https://generativelanguage.googleapis.com/v1beta/models"
    assert gemini.method == "GET"
    assert model_protocols.parse_models(
        "gemini", {"models": [{"name": "models/c"}]}
    ) == ["c"]


def test_send_request_uses_get_for_model_listing_and_post_for_chat(monkeypatch):
    """回归：模型清单必须以 GET 发出，对话仍为 POST。

    真实网关（OpenAI / Moonshot / OpenRouter / 星算AI）只在 GET 上提供 /models，
    用 POST 一律 404。这里从 transport 层钉住方法，避免只改 request 构建器却
    在 send_request 里被无条件 POST 覆盖。
    """
    import asyncio

    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "a"}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})

    _patch_egress_transport(monkeypatch, handler)

    listing = model_protocols.list_models_request(_provider(), api_key="k")
    listed = asyncio.run(model_protocols.send_request(listing, timeout=5))
    assert listed == {"data": [{"id": "a"}]}

    chat = model_protocols.chat_request(
        _provider(), "gpt-x", {"messages": [{"role": "user", "content": "hi"}]}, api_key="k"
    )
    asyncio.run(model_protocols.send_request(chat, timeout=5))

    assert seen == [("GET", "/v1/models"), ("POST", "/v1/chat/completions")]


def test_classify_error_http_and_network():
    req = httpx.Request("GET", "https://x")
    resp_401 = httpx.Response(401, request=req)
    assert model_protocols.classify_error(
        httpx.HTTPStatusError("unauthorized", request=req, response=resp_401)
    ) == "auth"
    resp_500 = httpx.Response(503, request=req)
    assert model_protocols.classify_error(
        httpx.HTTPStatusError("server", request=req, response=resp_500)
    ) == "server"
    assert model_protocols.classify_error(httpx.ConnectTimeout("timeout")) == "timeout"
    assert model_protocols.classify_error(ValueError("bad")) == "unknown"


def test_normalize_transport_and_auth_style():
    assert model_protocols.normalize_transport("gemini", None) == "gemini_inline"
    assert model_protocols.normalize_transport("openai", None) == "openai_video_url"
    assert model_protocols.auth_style_for_transport("gemini_inline") == "gemini_api_key"
    assert model_protocols.auth_style_for_transport("openai_video_url") == "bearer"
    with pytest.raises(ValueError):
        model_protocols.normalize_transport("openai", "bogus")


def test_resolve_protocol_prefers_model_override_then_provider():
    provider = _provider(protocol="openai", base_url="https://gateway.example.com/v1")
    model = SimpleNamespace(protocol=None)
    assert model_protocols.resolve_protocol(model, provider) == "openai"
    model.protocol = "gemini"
    assert model_protocols.resolve_protocol(model, provider) == "gemini"
    model.protocol = "  Anthropic  "
    assert model_protocols.resolve_protocol(model, provider) == "anthropic"


def test_chat_request_honors_explicit_protocol_override():
    """同一供应商下，模型级协议覆盖能改变端点与鉴权（多协议网关场景）。"""
    provider = _provider(protocol="openai", base_url="https://gateway.example.com/v1")
    req = model_protocols.chat_request(
        provider,
        "gemini-x",
        {"messages": [{"role": "user", "content": "hi"}]},
        api_key="goog",
        protocol="gemini",
    )
    assert req.url == "https://gateway.example.com/v1beta/models/gemini-x:generateContent"
    assert req.headers["x-goog-api-key"] == "goog"
    assert "Authorization" not in req.headers


# ---------------------------------------------------------------- 本轮真实缺陷的回归
def test_upstream_error_message_keeps_what_the_server_actually_said(monkeypatch):
    """回归：非 2xx 必须保留上游原话。

    之前直接 ``raise_for_status()``，用户与排障只能看到
    「Client error '400 Bad Request' for url ...」，而上游其实回了
    ``claude_passthrough_only`` / ``model_endpoint_mismatch`` /
    ``does not support non-default temperature`` 这类可执行的理由。
    """
    import asyncio

    bodies = {
        "/v1/chat/completions": (
            400,
            {"error": {"code": "claude_passthrough_only",
                       "message": "该模型在当前分组下仅支持 Anthropic /v1/messages 调用"}},
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        status, payload = bodies[request.url.path]
        return httpx.Response(status, json=payload)

    _patch_egress_transport(monkeypatch, handler)
    req = model_protocols.chat_request(
        _provider(), "claude-sonnet-5", {"messages": [{"role": "user", "content": "hi"}]}, api_key="k"
    )
    with pytest.raises(model_protocols.ModelProtocolError) as caught:
        asyncio.run(model_protocols.send_request(req, timeout=5))

    message = str(caught.value)
    assert "400" in message
    # 上游的 code 与人话都要在
    assert "claude_passthrough_only" in message
    assert "仅支持 Anthropic" in message
    # 状态码仍可被调用方取出，错误分类不变
    assert caught.value.http_status == 400
    assert caught.value.error_class == "bad_request"
    assert model_protocols.http_status_of(caught.value) == 400


def test_upstream_error_message_does_not_echo_plain_text_body(monkeypatch):
    """纯文本/HTML 正文不回显，只保留状态码，避免把网关内部细节带进审计与界面。"""
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="upstream gateway exploded <html>secret</html>")

    _patch_egress_transport(monkeypatch, handler)
    req = model_protocols.chat_request(
        _provider(), "m", {"messages": [{"role": "user", "content": "hi"}]}, api_key="k"
    )
    with pytest.raises(model_protocols.ModelProtocolError) as caught:
        asyncio.run(model_protocols.send_request(req, timeout=5))
    assert "上游 HTTP 502" in str(caught.value)
    assert "upstream gateway exploded" not in str(caught.value)
    assert "secret" not in str(caught.value)


def test_chat_request_drops_temperature_when_model_rejects_it():
    """回归：claude-fable-5-2 / claude-sonnet-5-5 不接受自定义 temperature。

    实测：带 temperature=0 回 400，去掉后 200。模型本来可用，是请求不合规。
    """
    provider = _provider(protocol="openai")
    request = {"messages": [{"role": "user", "content": "hi"}], "temperature": 0}

    allowed = model_protocols.chat_request(
        provider, "t", request, api_key="k", supports_temperature=True
    )
    assert allowed.body["temperature"] == 0

    stripped = model_protocols.chat_request(
        provider, "t", request, api_key="k", supports_temperature=False
    )
    assert "temperature" not in stripped.body

    # 没给依据时保持原样，不擅自删参数
    untouched = model_protocols.chat_request(provider, "t", request, api_key="k")
    assert untouched.body["temperature"] == 0


def test_video_request_sends_video_as_image_url_not_video_url():
    """回归：NAS 网关吃 image_url 承载 mp4；video_url 会被静默丢弃。

    实测同一份 video/mp4 字节：
      image_url → {"colors":["红","蓝","绿"],"text":"TOKA"} ✅
      video_url → 模型回「没有收到视频」❌
    这是 44 个模型视频能力全部判红的直接原因。
    """
    provider = _provider(protocol="openai", base_url="https://api.example.com/v1")
    req = model_protocols.video_request(
        provider,
        "gpt-6-sol",
        "video-base64",
        "describe",
        transport="openai_video_url",
        api_key="k",
    )
    parts = req.body["messages"][0]["content"]
    kinds = [part["type"] for part in parts]
    assert "video_url" not in kinds
    assert "image_url" in kinds
    image = next(part for part in parts if part["type"] == "image_url")
    assert image["image_url"]["url"].startswith("data:video/mp4;base64,")


def test_video_request_video_type_transport_uses_video_url_field():
    """启元一类网关（qwen3.8-omni-flash 实测）只认 ``video_url`` 承载 mp4。

    mp4 放进 ``image_url`` 会被当图片解码并回 400，必须用 openai_video_type。
    """
    provider = _provider(protocol="openai", base_url="https://api.example.com/v1")
    req = model_protocols.video_request(
        provider,
        "qwen3.8-omni-flash",
        "video-base64",
        "describe",
        transport="openai_video_type",
        api_key="k",
    )
    parts = req.body["messages"][0]["content"]
    kinds = [part["type"] for part in parts]
    assert "video_url" in kinds
    assert "image_url" not in kinds
    video = next(part for part in parts if part["type"] == "video_url")
    assert video["video_url"]["url"].startswith("data:video/mp4;base64,")
    assert req.headers["Authorization"] == "Bearer k"
    assert model_protocols.normalize_transport("openai", "openai_video_type") == "openai_video_type"
    assert model_protocols.auth_style_for_transport("openai_video_type") == "bearer"


def test_empty_content_reports_finish_reason_instead_of_a_bare_empty():
    """回归：finish_reason=tool_calls 被误报成「响应内容为空」。

    实测 gemini-4-carbon 在视频探测里 finish_reason=tool_calls、content=null，
    旧代码只说一句「模型响应内容为空」，看不出到底是哪一类失败。
    """
    data = {
        "choices": [
            {"message": {"role": "assistant", "content": None}, "finish_reason": "tool_calls"}
        ]
    }
    with pytest.raises(model_protocols.EmptyResponseError) as caught:
        model_protocols.parse_chat_response("openai", data)
    text = str(caught.value)
    assert "tool_calls" in text
    assert "内容为空" not in text or "工具" in text

    truncated = {"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}
    with pytest.raises(model_protocols.EmptyResponseError) as caught2:
        model_protocols.parse_chat_response("openai", truncated)
    assert "length" in str(caught2.value)

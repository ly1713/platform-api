"""M1：egress 统一出站请求（校验、固定 IP、重定向、体积上限、URL 拼接）。"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.core import egress


def _patch_transport(monkeypatch, handler):
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(egress.httpx, "AsyncClient", factory)
    monkeypatch.setattr(
        egress, "_resolve_public", lambda url: (egress.urlsplit(url).hostname, "93.184.216.34")
    )


def test_build_url_keeps_base_path_and_does_not_swallow_path_into_query():
    assert egress.build_url("https://api.example.com/v1", "/chat/completions") == (
        "https://api.example.com/v1/chat/completions"
    )
    # base 带查询串时，路径不能被吞成查询参数
    assert egress.build_url("https://api.example.com/v1?tenant=a", "/chat/completions") == (
        "https://api.example.com/v1/chat/completions?tenant=a"
    )
    # 后缀自带查询串时以后缀为准
    assert egress.build_url("https://api.example.com/v1", "/models?page=2") == (
        "https://api.example.com/v1/models?page=2"
    )
    assert egress.build_url("https://api.example.com/v1/", "https://other.example/x") == (
        "https://other.example/x"
    )


@pytest.mark.parametrize(
    "address",
    [
        "100.64.0.1",  # CGNAT
        "100.127.255.254",
        "169.254.169.254",
        "127.0.0.1",
        "10.1.2.3",
        "192.168.1.1",
        "::1",
        "::ffff:127.0.0.1",
        "fe80::1",
        "224.0.0.1",
        "0.0.0.0",
    ],
)
def test_non_global_addresses_are_not_public(address):
    assert egress._is_public_ip(address) is False


@pytest.mark.parametrize("address", ["93.184.216.34", "1.1.1.1", "2606:2800:220:1:248:1893:25c8:1946"])
def test_public_addresses_are_public(address):
    assert egress._is_public_ip(address) is True


def test_request_sends_json_and_returns_structured_response(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True}, headers={"content-type": "application/json"})

    _patch_transport(monkeypatch, handler)
    response = asyncio.run(
        egress.request(
            "POST",
            "https://public.example/v1/chat/completions",
            purpose="llm",
            platform="llm",
            headers={"Authorization": "Bearer sk-secret"},
            json={"model": "m"},
            timeout=5,
        )
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert seen == {"method": "POST", "path": "/v1/chat/completions", "body": {"model": "m"}}


def test_request_303_turns_post_into_get_and_drops_body(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), request.content))
        if len(calls) == 1:
            return httpx.Response(303, headers={"location": "https://public.example/result"})
        return httpx.Response(200, json={"done": True})

    _patch_transport(monkeypatch, handler)
    response = asyncio.run(
        egress.request(
            "POST",
            "https://public.example/submit",
            headers={"Content-Type": "application/json"},
            json={"a": 1},
        )
    )
    assert response.json() == {"done": True}
    assert [call[0] for call in calls] == ["POST", "GET"]
    assert calls[1][2] == b""


def test_request_307_preserves_post_and_body(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.content))
        if len(calls) == 1:
            return httpx.Response(307, headers={"location": "https://public.example/v2"})
        return httpx.Response(200, json={"done": True})

    _patch_transport(monkeypatch, handler)
    asyncio.run(
        egress.request(
            "POST",
            "https://public.example/v1",
            headers={"Content-Type": "application/json"},
            json={"a": 1},
        )
    )
    assert [call[0] for call in calls] == ["POST", "POST"]
    assert calls[1][1] == calls[0][1] == b'{"a":1}'


def test_request_revalidates_each_redirect_and_blocks_private_target(monkeypatch):
    resolved = []

    def fake_getaddrinfo(host, *_args, **_kwargs):
        resolved.append(host)
        address = "93.184.216.34" if host == "public.example" else "127.0.0.1"
        return [(2, 1, 6, "", (address, 80))]

    class FakeResponse:
        status_code = 302
        headers = {"location": "http://127.0.0.1/internal"}
        content = b""

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def send(self, _request):
            return FakeResponse()

    monkeypatch.setattr(egress.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(egress.httpx, "AsyncClient", lambda **_kw: FakeClient())
    with pytest.raises(egress.EgressBlocked, match="内网"):
        asyncio.run(egress.request("GET", "http://public.example/x"))
    assert resolved == ["public.example", "127.0.0.1"]


def test_request_rejects_oversized_response(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 1024)

    _patch_transport(monkeypatch, handler)
    with pytest.raises(egress.EgressResponseTooLarge):
        asyncio.run(egress.request("GET", "https://public.example/big", max_bytes=16))


def test_request_blocks_non_http_scheme():
    with pytest.raises(egress.EgressBlocked):
        asyncio.run(egress.request("GET", "file:///etc/passwd"))

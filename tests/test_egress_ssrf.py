"""SSRF boundary for remote image URLs."""

import asyncio
import io

import pytest
from PIL import Image

from app.core import egress


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/x.jpg",
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.1/x.jpg",
    "http://192.168.1.2/x.jpg",
    "http://[::1]/x.jpg",
    "http://localhost/x.jpg",
])
def test_private_and_metadata_urls_are_rejected(monkeypatch, url):
    called = False

    def fake_getaddrinfo(*_args, **_kwargs):
        nonlocal called
        called = True
        host = url.split("/")[2].strip("[]")
        address = {"localhost": "127.0.0.1"}.get(host, host)
        return [(2, 1, 6, "", (address, 80))]

    monkeypatch.setattr(egress.socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(egress.EgressBlocked):
        asyncio.run(egress.fetch_image(url))


def test_hostname_resolving_to_private_address_is_rejected(monkeypatch):
    monkeypatch.setattr(
        egress.socket, "getaddrinfo",
        lambda *_a, **_k: [(2, 1, 6, "", ("10.0.0.7", 80))],
    )
    with pytest.raises(egress.EgressBlocked, match="内网"):
        asyncio.run(egress.fetch_image("http://private.example/x.jpg"))


def test_redirect_hops_are_checked_and_redirect_loop_is_bounded(monkeypatch):
    hosts = []

    def fake_resolve(url):
        host = egress.urlsplit(url).hostname
        hosts.append(host)
        if host == "public.example":
            return host, "93.184.216.34"
        return host, "127.0.0.1"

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

    monkeypatch.setattr(egress, "_resolve_public", fake_resolve)
    monkeypatch.setattr(egress.httpx, "AsyncClient", lambda **_kw: FakeClient())
    with pytest.raises(egress.EgressBlocked):
        asyncio.run(egress.fetch_image("http://public.example/x.jpg"))
    assert hosts == ["public.example"] + ["127.0.0.1"] * 5


def test_success_pins_public_ip_and_returns_image(monkeypatch):
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), (255, 0, 0)).save(buffer, format="PNG")
    png = buffer.getvalue()

    connected = {}

    class Backend:
        def __init__(self, address):
            connected["address"] = address

    class FakeResponse:
        status_code = 200
        headers = {"content-type": "image/png"}
        content = png

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def send(self, request):
            assert request.url.host == "public.example"
            return FakeResponse()

    monkeypatch.setattr(egress, "_resolve_public", lambda _u: ("public.example", "93.184.216.34"))
    monkeypatch.setattr(egress, "_PinnedBackend", Backend)
    monkeypatch.setattr(egress.httpx, "AsyncClient", lambda **_kw: FakeClient())
    response = asyncio.run(egress.fetch_image("https://public.example/x.png"))
    assert response.content == png
    assert response.content_type == "image/png"
    assert connected["address"] == "93.184.216.34"


@pytest.mark.parametrize("content_type", ["text/html", "image/svg+xml", "application/javascript", ""])
def test_non_image_content_types_are_never_proxied(monkeypatch, content_type):
    class FakeResponse:
        status_code = 200
        headers = {"content-type": content_type} if content_type else {}
        content = b"<script>alert(1)</script>"

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def send(self, _request):
            return FakeResponse()

    monkeypatch.setattr(egress, "_resolve_public", lambda _u: ("public.example", "93.184.216.34"))
    monkeypatch.setattr(egress, "_PinnedBackend", lambda _address: object())
    monkeypatch.setattr(egress.httpx, "AsyncClient", lambda **_kw: FakeClient())
    with pytest.raises(egress.EgressContentTypeBlocked):
        asyncio.run(egress.fetch_image("https://public.example/not-an-image"))


def test_oversize_image_is_rejected(monkeypatch):
    class FakeResponse:
        status_code = 200
        headers = {"content-type": "image/jpeg"}
        content = b"x" * 32

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def send(self, _request):
            return FakeResponse()

    monkeypatch.setattr(egress, "_resolve_public", lambda _u: ("public.example", "93.184.216.34"))
    monkeypatch.setattr(egress.httpx, "AsyncClient", lambda **_kw: FakeClient())
    with pytest.raises(egress.EgressResponseTooLarge):
        asyncio.run(egress.fetch_image("https://public.example/x.jpg", max_bytes=16))


def test_remote_image_with_matching_mime_but_non_image_bytes_is_rejected(monkeypatch):
    class FakeResponse:
        status_code = 200
        headers = {"content-type": "image/png"}
        content = b"<html><script>alert(1)</script></html>"

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def send(self, _request):
            return FakeResponse()

    monkeypatch.setattr(egress, "_resolve_public", lambda _u: ("public.example", "93.184.216.34"))
    monkeypatch.setattr(egress, "_PinnedBackend", lambda _address: object())
    monkeypatch.setattr(egress.httpx, "AsyncClient", lambda **_kw: FakeClient())
    with pytest.raises(egress.EgressContentTypeBlocked, match="签名"):
        asyncio.run(egress.fetch_image("https://public.example/disguised.png"))


def test_media_cache_revalidates_legacy_entries_and_relabels_from_signature(tmp_path, monkeypatch):
    from app.core import media_cache

    monkeypatch.setattr(media_cache.settings, "data_dir", tmp_path)
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), (0, 255, 0)).save(buffer, format="PNG")
    png = buffer.getvalue()
    # Simulate a pre-fix entry with a supported but wrong raster declaration.
    media_cache.write("legacy", 1, content_type="image/jpeg", body=png)
    cached = media_cache.read("legacy", 1)
    assert cached is not None
    assert cached[0] == "image/png"

    key = media_cache._key("legacy", 2)
    (tmp_path / "media_cache" / f"{key}.json").write_text('{"type":"image/png"}', "utf-8")
    (tmp_path / "media_cache" / f"{key}.bin").write_bytes(b"<svg><script>alert(1)</script></svg>")
    assert media_cache.read("legacy", 2) is None


def test_cover_proxy_rejects_private_url_without_connecting(client, session, tmp_path, monkeypatch):
    from app.models import ContentItem, MediaAsset, PlatformAccount
    import app.api.assets as assets_mod

    monkeypatch.setattr(assets_mod, "_cover_cache_dir", lambda: tmp_path / "cover-cache")
    account = PlatformAccount(platform="douyin", display_name="ssrf")
    session.add(account)
    session.flush()
    content = ContentItem(
        account_id=account.id,
        platform="douyin",
        external_id="ssrf-cover",
        cover_url="http://127.0.0.1/private.jpg",
    )
    session.add(content)
    session.flush()
    asset = MediaAsset(content_id=content.id)
    session.add(asset)
    session.commit()

    response = client.get(f"/api/assets/{asset.id}/cover")
    assert response.status_code == 422
    assert "不允许访问" in response.json()["detail"]


def test_cover_proxy_serves_valid_cached_bytes(client, session, tmp_path, monkeypatch):
    """有封面缓存的素材必须能出图，而不是 500。

    这条守的是一个真实的 ``UnboundLocalError``：``_read_cached_cover`` 把
    ``EgressContentTypeBlocked`` 的 import 写在 ``try`` 里面，下面那个 ``except``
    子句求值时它还是未绑定的局部名 → **凡是有封面缓存的素材一律 500**。
    只测「远端私网被拒」永远碰不到这段：那条路径根本走不到缓存读取。
    """
    from app.models import ContentItem, MediaAsset
    import app.api.assets as assets_mod

    cache_dir = tmp_path / "cover-cache"
    cache_dir.mkdir()
    monkeypatch.setattr(assets_mod, "_cover_cache_dir", lambda: cache_dir)

    content = ContentItem(account_id=1, platform="douyin", external_id="cached-cover")
    session.add(content)
    session.flush()
    asset = MediaAsset(content_id=content.id)
    session.add(asset)
    session.commit()

    # 1×1 PNG：签名可识别、声明类型合法，是缓存里正常会有的东西。
    png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
        b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    (cache_dir / f"{asset.id}.bin").write_bytes(png)
    (cache_dir / f"{asset.id}.json").write_text(
        '{"file": "%d.bin", "type": "image/png"}' % asset.id, "utf-8"
    )

    response = client.get(f"/api/assets/{asset.id}/cover")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("image/")
    assert response.content == png


def test_cover_proxy_ignores_poisoned_cache(client, session, tmp_path, monkeypatch):
    """历史缓存里伪装成图片的 HTML 必须被丢弃（回退去远端取，而不是回传脚本）。"""
    from app.models import ContentItem, MediaAsset
    import app.api.assets as assets_mod

    cache_dir = tmp_path / "cover-cache"
    cache_dir.mkdir()
    monkeypatch.setattr(assets_mod, "_cover_cache_dir", lambda: cache_dir)

    content = ContentItem(
        account_id=1, platform="douyin", external_id="poisoned-cover",
        cover_url="http://127.0.0.1/private.jpg",
    )
    session.add(content)
    session.flush()
    asset = MediaAsset(content_id=content.id)
    session.add(asset)
    session.commit()

    (cache_dir / f"{asset.id}.bin").write_bytes(b"<svg><script>alert(1)</script></svg>")
    (cache_dir / f"{asset.id}.json").write_text(
        '{"file": "%d.bin", "type": "image/svg+xml"}' % asset.id, "utf-8"
    )

    response = client.get(f"/api/assets/{asset.id}/cover")
    # 缓存被丢弃 → 回落到远端取图；这里远端是私网，所以是 422 而不是 500，
    # 也不是把那段脚本原样吐出去。
    assert response.status_code == 422, response.text
    assert b"script" not in response.content


def test_cover_proxy_survives_truncated_cache(client, session, tmp_path, monkeypatch):
    """缓存只有元数据、文件被清掉时：回落到远端，不能 500。

    这才是 ``UnboundLocalError`` 的触发条件——``except`` 子句只有在 ``try`` 里
    **真的抛了异常**时才会求值。上面那条「正常缓存」用例走的是正常返回分支，
    ``except`` 元组整段不执行，所以它抓不到这个 bug。
    """
    from app.models import ContentItem, MediaAsset
    import app.api.assets as assets_mod

    cache_dir = tmp_path / "cover-cache"
    cache_dir.mkdir()
    monkeypatch.setattr(assets_mod, "_cover_cache_dir", lambda: cache_dir)

    content = ContentItem(
        account_id=1, platform="douyin", external_id="truncated-cover",
        cover_url="http://127.0.0.1/private.jpg",
    )
    session.add(content)
    session.flush()
    asset = MediaAsset(content_id=content.id)
    session.add(asset)
    session.commit()

    # 元数据在、data 文件不在 → read_bytes() 抛 FileNotFoundError（OSError）。
    (cache_dir / f"{asset.id}.json").write_text(
        '{"file": "%d.bin", "type": "image/jpeg"}' % asset.id, "utf-8"
    )

    response = client.get(f"/api/assets/{asset.id}/cover")
    # 坏缓存被吞、回落远端；远端是私网 → 422。关键是有**确定的业务码**，
    # 而不是 UnboundLocalError 冒出的 500。
    assert response.status_code == 422, response.text

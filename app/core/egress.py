"""Unified outbound HTTP boundary for user- or remote-controlled URLs.

Image URLs from scraped pages are untrusted.  This client validates every hop,
including DNS results and redirects, and pins the validated address for the
actual connection so a second DNS answer cannot swap in a private address.
"""

from __future__ import annotations

import ipaddress
import json as _json
import socket
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

import httpx
import httpcore

from app.core import outbound


MAX_REDIRECTS = 5
MAX_IMAGE_BYTES = 20 * 1024 * 1024
# 对话/模型清单等 JSON 响应上限；正常响应远小于此值。
MAX_RESPONSE_BYTES = 32 * 1024 * 1024


def client_kwargs(platform: str) -> dict:
    """Proxy options for every outbound HTTP client.

    Keeping the name and shape here lets download/import/LLM callers opt into
    the same deployment-level egress policy without copying proxy logic.
    """
    return outbound.httpx_proxy_kwargs(platform)


def proxy_for(platform: str) -> str | None:
    """Proxy URL for libraries such as yt-dlp that take a plain string."""
    return outbound.proxy_for(platform)


def managed_client(
    platform: str = "",
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 20.0,
    follow_redirects: bool | None = None,
    use_proxy: bool = True,
    **kwargs: Any,
) -> httpx.AsyncClient:
    """Create an outbound client wired to the deployment proxy policy.

    This factory centralises client construction so no business module ever
    builds a bare ``httpx.AsyncClient``.  It deliberately does **not** perform
    SSRF validation: callers may only use it for fixed platform hosts, streaming
    downloads of already-validated URLs, or explicitly configured local
    services (updater sidecar, local model gateway).  User- or scrape-controlled
    URLs must go through :func:`request` / :func:`fetch_image` instead.
    """
    options: dict[str, Any] = dict(outbound.httpx_proxy_kwargs(platform)) if use_proxy else {}
    if headers is not None:
        options["headers"] = headers
    options["timeout"] = timeout
    if follow_redirects is not None:
        options["follow_redirects"] = follow_redirects
    options.update(kwargs)
    return httpx.AsyncClient(**options)


async def internal_request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    json: Any = None,
    content: bytes | None = None,
    timeout: float = 10.0,
    follow_redirects: bool | None = None,
) -> httpx.Response:
    """Call an explicitly configured local/trusted service (e.g. updater sidecar).

    Loopback/private addresses are intentional here and therefore bypass the
    public-address SSRF check in :func:`request`.  Never pass user-controlled
    URLs to this helper.
    """
    request_kwargs: dict[str, Any] = {}
    if headers is not None:
        request_kwargs["headers"] = headers
    if json is not None:
        request_kwargs["json"] = json
    if content is not None:
        request_kwargs["content"] = content
    async with managed_client(
        "", timeout=timeout, follow_redirects=follow_redirects, use_proxy=False
    ) as client:
        method_fn = getattr(client, method.lower())
        return await method_fn(url, **request_kwargs)


class EgressBlocked(ValueError):
    """The target is not allowed to be fetched by the server."""


class EgressResponseTooLarge(EgressBlocked):
    pass


class EgressContentTypeBlocked(EgressBlocked):
    """The remote response is not an image and must never be proxied as one."""


_RASTER_IMAGE_TYPES = {
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/avif",
    "image/bmp",
}

# File-signature prefixes for the raster formats we allow.  Content-Type is
# supplied by the origin and can be wrong (or was not checked by older cache
# entries), so the byte signature is the second, independent check.
_RASTER_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
)


def _signature_image_type(content: bytes) -> str | None:
    """Return the raster type implied by a file signature, if recognizable."""
    head = (content or b"")[:32]
    for signature, content_type in _RASTER_SIGNATURES:
        if head.startswith(signature):
            return content_type
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if len(head) >= 16 and head[4:8] == b"ftyp":
        # ISOBMFF uses major_brand followed by minor_version and compatible
        # brands.  Accept avif/avis in either position.
        brands = {head[8:12], head[16:20]}
        if brands & {b"avif", b"avis"}:
            return "image/avif"
    return None


def validate_image_bytes(
    content: bytes, declared_type: str | None, *, allow_missing_type: bool = False
) -> str:
    """Validate cached/remote image bytes against the raster allowlist.

    The server-controlled signature decides the response type.  The origin's
    declared type, when present, must still be a supported raster type; this
    rejects a masqueraded HTML/SVG response even if its first bytes happen to
    resemble an image.  ``allow_missing_type`` is reserved for local legacy
    cache entries written before MIME metadata was required.
    """
    if declared_type:
        _image_content_type(declared_type)
    elif not allow_missing_type:
        raise EgressContentTypeBlocked("远端内容缺少 Content-Type")
    actual = _signature_image_type(content)
    if actual is None:
        raise EgressContentTypeBlocked("图片内容缺少可识别的位图文件签名")
    return actual


def _image_content_type(value: str | None) -> str:
    content_type = (value or "").split(";", 1)[0].strip().lower()
    if content_type not in _RASTER_IMAGE_TYPES:
        raise EgressContentTypeBlocked(f"远端内容不是图片: {content_type or 'missing content-type'}")
    return content_type


@dataclass(frozen=True)
class ImageResponse:
    url: str
    status_code: int
    content_type: str
    content: bytes


@dataclass(frozen=True)
class HttpResponse:
    """egress 统一返回的原始响应；调用方自行解析正文。"""

    url: str
    status_code: int
    headers: Mapping[str, str]
    content: bytes

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return _json.loads(self.text)


def build_url(base: str, path: str) -> str:
    """把 base 与相对路径拼成完整 URL（按 URL 结构拼接，不用字符串相加）。

    字符串直接相加时，base 里的 ``?query`` 会把后面的路径吞成查询参数
    （``https://host/v1?x=1/chat/completions``）；这里用 urlsplit/urlunsplit
    保留 base 的路径段，路径与查询各归其位。
    """
    raw_base = (base or "").strip()
    suffix = (path or "").strip()
    if suffix.startswith(("http://", "https://")):
        return suffix
    base_parts = urlsplit(raw_base)
    suffix_parts = urlsplit(suffix)
    if not base_parts.scheme and not base_parts.netloc:
        root = raw_base.rstrip("/")
        if not suffix:
            return root
        tail = suffix.lstrip("/")
        return f"{root}/{tail}" if root else tail
    base_path = base_parts.path.rstrip("/")
    suffix_path = suffix_parts.path.lstrip("/")
    if suffix_path:
        joined = f"{base_path}/{suffix_path}"
    else:
        joined = base_path or "/"
    query = suffix_parts.query or base_parts.query
    return urlunsplit((base_parts.scheme, base_parts.netloc, joined, query, ""))


def _is_public_ip(value: str) -> bool:
    """只有全局可路由单播地址才允许连接。

    ``is_global`` 覆盖内网、回环、链路本地、保留段与 CGNAT（100.64.0.0/10），
    这里再排除组播；IPv4-mapped IPv6（``::ffff:127.0.0.1``）按其 IPv4 判断。
    """
    ip = ipaddress.ip_address(value)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global and not ip.is_multicast)


def _resolve_public(url: str) -> tuple[str, str]:
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise EgressBlocked("目标地址只允许 http/https")
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        raise EgressBlocked("目标地址缺少主机名")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise EgressBlocked(f"目标主机无法解析: {host}") from exc
    addresses = {str(info[4][0]) for info in infos}
    if not addresses or any(not _is_public_ip(address) for address in addresses):
        raise EgressBlocked("目标地址解析到内网、回环或元数据地址")
    return host, sorted(addresses)[0]


def is_public_image_url(url: str) -> bool:
    """Cheap preflight used by list APIs before the browser requests a cover."""
    try:
        _resolve_public(url)
        return True
    except (EgressBlocked, ValueError):
        return False


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    """Connect only to the already validated address at connect time."""

    def __init__(self, address: str):
        self.address = address
        self.inner = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        # httpx still sees the original host for Host/SNI; only the TCP target
        # is replaced with the address we checked immediately before this call.
        return await self.inner.connect_tcp(
            self.address, port, timeout=timeout, local_address=local_address, socket_options=socket_options
        )

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        return await self.inner.connect_unix_socket(path, timeout=timeout, socket_options=socket_options)

    async def sleep(self, seconds):
        return await self.inner.sleep(seconds)


async def request(
    method: str,
    url: str,
    *,
    purpose: str = "",
    platform: str = "",
    headers: Mapping[str, str] | None = None,
    json: Any = None,
    content: bytes | None = None,
    timeout: float = 20,
    max_bytes: int = MAX_RESPONSE_BYTES,
    max_redirects: int = MAX_REDIRECTS,
) -> HttpResponse:
    """唯一出站请求入口：DNS 校验 + 固定 IP + 逐跳重定向校验 + 响应体上限。

    ``purpose`` 保留给审计/策略（例如将来对不同的用途设置不同的地址白名单）。
    错误信息只描述失败类别，不携带上游正文。
    """
    del purpose
    verb = (method or "GET").upper()
    current = (url or "").strip()
    request_headers = dict(headers or {})
    body_json = json
    body_content = content
    for _hop in range(max_redirects + 1):
        _host, address = _resolve_public(current)
        kwargs = outbound.httpx_proxy_kwargs(platform)
        if kwargs:
            transport = httpx.AsyncHTTPTransport(**kwargs)
        else:
            transport = httpx.AsyncHTTPTransport()
            # httpcore is reached through httpx's transport; replace the DNS
            # backend so only the validated IP can be connected.
            transport._pool._network_backend = _PinnedBackend(address)
        request_kwargs: dict[str, Any] = {"headers": request_headers}
        if body_json is not None:
            request_kwargs["json"] = body_json
        elif body_content is not None:
            request_kwargs["content"] = body_content
        req = httpx.Request(verb, current, **request_kwargs)
        async with httpx.AsyncClient(transport=transport, timeout=timeout, follow_redirects=False) as client:
            response = await client.send(req)
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("location")
            if not location:
                raise EgressBlocked("重定向缺少 Location")
            current = str(httpx.URL(current).join(location))
            if response.status_code in (301, 302, 303) and verb not in ("GET", "HEAD"):
                verb = "GET"
                body_json = None
                body_content = None
                request_headers = {
                    key: value
                    for key, value in request_headers.items()
                    if key.lower() not in ("content-type", "content-length")
                }
            continue
        declared = response.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > max_bytes:
                    raise EgressResponseTooLarge("响应体积超过上限")
            except ValueError:
                pass
        body = response.content
        if len(body) > max_bytes:
            raise EgressResponseTooLarge("响应体积超过上限")
        return HttpResponse(
            url=current,
            status_code=response.status_code,
            headers=response.headers,
            content=body,
        )
    raise EgressBlocked("重定向次数过多")


async def fetch_image(
    url: str,
    *,
    purpose: str = "cover",
    platform: str = "",
    headers: dict[str, str] | None = None,
    timeout: float = 20,
    max_bytes: int = MAX_IMAGE_BYTES,
) -> ImageResponse:
    """Fetch one image with SSRF checks and bounded redirects."""
    response = await request(
        "GET",
        url,
        purpose=purpose,
        platform=platform,
        headers=headers,
        timeout=timeout,
        max_bytes=max_bytes,
    )
    content_type = validate_image_bytes(
        response.content, response.headers.get("content-type")
    )
    return ImageResponse(
        url=response.url,
        status_code=response.status_code,
        content_type=content_type,
        content=response.content,
    )

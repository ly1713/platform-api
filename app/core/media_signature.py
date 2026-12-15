"""短时签名媒体下载：让外部 agent 能取视频，而不必放开 admin 路由。

问题：视频理解的料必须包含**视频文件本体**（不像拆解只要文本）。而
``GET /api/assets/{id}/media`` 是 admin-only 的——把它改成公开，等于让任何知道
asset_id 的人下载整库素材。

设计（§8.3）：两条路分开。

1. ``POST /api/agent/understanding/{id}/media``（需 ``understand`` scope）返回一个
   **短时签名 URL**；这个调用有 Key，可审计。
2. ``GET /api/agent/media/{id}?exp=&sig=&key=`` 只认签名，不认会话、不认 Cookie。
   agent 的下载器（ffmpeg / curl）通常带不了自定义头，这一步必须无鉴权。
3. 签名里**绑死** ``asset_id``、``key_id`` 与过期时刻：拿到一个 URL 的人改不了
   asset_id 去偷别人素材，也续不了期。

密钥：从 ``crypto`` 的凭证密钥**派生**，而不是直接复用。直接复用同一个 key 做
AES-GCM 加密与 HMAC 签名会让两种用途互相约束（换签名算法就得考虑历史密文），
派生一次即可彻底分开，且不引入第二份需要备份的密钥文件。
"""

from __future__ import annotations

import hashlib
import hmac
import time

# 签名 URL 的有效期。15 分钟：足够 agent 排队+下载一条几百 MB 的视频，又不至于
# 让一个被贴到日志里的链接长期可用。
DEFAULT_TTL_SECONDS = 15 * 60

# 派生标签：改它等于作废所有已发出的链接（reload 后旧链接立刻 403）。
# 不同用途用不同标签派生独立密钥，互不影响。
_HMAC_LABEL = b"understand-media-url-v1"
_ARTICLE_HMAC_LABEL = b"article-image-url-v1"

# 文章图片签名有效期。文章 HTML 每次渲染都会重新签名，6 小时足够一次阅读会话。
ARTICLE_IMAGE_TTL_SECONDS = 6 * 3600


def _key_for(label: bytes) -> bytes:
    from app.core.crypto import _load_key

    return hmac.new(_load_key(), label, hashlib.sha256).digest()


def _signing_key() -> bytes:
    """从凭证密钥派生签名密钥。"""
    return _key_for(_HMAC_LABEL)


def _payload(asset_id: int, key_id: int | None, expires_at: int) -> bytes:
    # key_id 用 0 表示管理员通道（没有 ApiKey 行）。把「谁拿到的」写进签名，
    # 这样一条链接泄露时能追到是哪个 Key 泄露的。
    return f"{int(asset_id)}:{int(key_id or 0)}:{int(expires_at)}".encode()


def sign_media_url(asset_id: int, *, key_id: int | None = None, ttl: int = DEFAULT_TTL_SECONDS) -> dict:
    """生成一条签名下载路径。

    只返回**路径**不返回完整 URL：平台可能部署在反向代理后面，由谁拼出 origin
    由调用方决定（前端知道自己的域名，MCP 客户端知道它配的 base_url）。这里硬编码
    origin 会让本地部署和 NAS 部署产生两种行为。
    """
    expires_at = int(time.time()) + max(1, int(ttl))
    digest = hmac.new(
        _signing_key(), _payload(asset_id, key_id, expires_at), hashlib.sha256
    ).hexdigest()
    path = (
        f"/api/agent/media/{int(asset_id)}"
        f"?exp={expires_at}&key={int(key_id or 0)}&sig={digest}"
    )
    return {
        "path": path,
        "expires_at": expires_at,
        "expires_in": max(0, expires_at - int(time.time())),
    }


def verify_media_signature(
    asset_id: int, *, key_id: int | None, expires_at: int, signature: str, now: int | None = None
) -> bool:
    """校验签名与时效。时效与签名**都要**过：只校验签名的话链接永不过期。"""
    current = int(now if now is not None else time.time())
    if int(expires_at) <= current:
        return False
    expected = hmac.new(
        _signing_key(), _payload(asset_id, key_id, expires_at), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature or "")


def _article_image_payload(asset_id: int, index: int, expires_at: int) -> bytes:
    return f"article-image:{int(asset_id)}:{int(index)}:{int(expires_at)}".encode()


def sign_article_image(asset_id: int, index: int, *, ttl: int = ARTICLE_IMAGE_TTL_SECONDS) -> dict:
    """生成一张文章配图的短时签名（绑定素材、图片序号与过期时刻）。

    返回 ``{"sig", "expires_at", "expires_in"}``；调用方拼成
    ``/api/articles/{asset_id}/images/{index}?sig=...&exp=...``。
    """
    expires_at = int(time.time()) + max(1, int(ttl))
    digest = hmac.new(
        _key_for(_ARTICLE_HMAC_LABEL),
        _article_image_payload(asset_id, index, expires_at),
        hashlib.sha256,
    ).hexdigest()
    return {
        "sig": digest,
        "expires_at": expires_at,
        "expires_in": max(0, expires_at - int(time.time())),
    }


def verify_article_image_signature(
    asset_id: int, index: int, *, signature: str, expires_at: int, now: int | None = None
) -> bool:
    """校验文章图片签名与时效；任一不过都返回 False。"""
    current = int(now if now is not None else time.time())
    try:
        expires = int(expires_at)
    except (TypeError, ValueError):
        return False
    if expires <= current:
        return False
    expected = hmac.new(
        _key_for(_ARTICLE_HMAC_LABEL),
        _article_image_payload(asset_id, index, expires),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature or "")

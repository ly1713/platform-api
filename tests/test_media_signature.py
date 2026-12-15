"""M1：文章图片签名并入 media_signature（派生密钥 + 过期 + 资源绑定）。"""

from __future__ import annotations

import time

from app.core import media_signature


def test_article_image_signature_verifies_and_is_bound_to_asset_and_index():
    signed = media_signature.sign_article_image(7, 2)
    assert signed["sig"]
    assert signed["expires_at"] > int(time.time())
    assert signed["expires_in"] > 0
    assert media_signature.verify_article_image_signature(
        7, 2, signature=signed["sig"], expires_at=signed["expires_at"]
    )
    # 换素材、换序号都不认
    assert not media_signature.verify_article_image_signature(
        8, 2, signature=signed["sig"], expires_at=signed["expires_at"]
    )
    assert not media_signature.verify_article_image_signature(
        7, 1, signature=signed["sig"], expires_at=signed["expires_at"]
    )


def test_article_image_signature_expires_and_rejects_tampering():
    signed = media_signature.sign_article_image(7, 0, ttl=60)
    expires = signed["expires_at"]
    assert media_signature.verify_article_image_signature(
        7, 0, signature=signed["sig"], expires_at=expires, now=expires - 1
    )
    assert not media_signature.verify_article_image_signature(
        7, 0, signature=signed["sig"], expires_at=expires, now=expires
    )
    assert not media_signature.verify_article_image_signature(
        7, 0, signature=signed["sig"][:-1] + "x", expires_at=expires
    )
    assert not media_signature.verify_article_image_signature(
        7, 0, signature="", expires_at=expires
    )
    # 延长 exp 需要重新签名，篡改 exp 校验不过
    assert not media_signature.verify_article_image_signature(
        7, 0, signature=signed["sig"], expires_at=expires + 3600
    )


def test_article_image_key_is_domain_separated_from_media_url_key():
    assert media_signature._key_for(media_signature._ARTICLE_HMAC_LABEL) != (
        media_signature._signing_key()
    )

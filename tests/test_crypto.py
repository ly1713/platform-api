"""凭证加密往返与脱敏测试。密钥走环境变量，避免落盘。"""

import base64
import os

import pytest


@pytest.fixture(autouse=True)
def _env_key(monkeypatch):
    key = base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("PLATFORM_CREDENTIAL_ENC_KEY", key)
    # 重置已加载的模块级密钥缓存
    import app.config as config

    config.settings.credential_enc_key = key
    import app.core.crypto as crypto

    crypto._key = None
    yield
    crypto._key = None


def test_encrypt_decrypt_roundtrip():
    from app.core.crypto import decrypt_credential, encrypt_credential

    payload = {"sessdata": "abc123", "bili_jct": "tok", "中文": "值"}
    token = encrypt_credential(payload)
    assert token != str(payload)
    assert decrypt_credential(token) == payload


def test_each_encrypt_uses_fresh_nonce():
    from app.core.crypto import encrypt_credential

    p = {"k": "v"}
    assert encrypt_credential(p) != encrypt_credential(p)


def test_mask():
    from app.core.crypto import mask

    assert mask("") == ""
    assert mask("short") == "*" * 5
    assert mask("abcdefghij") == "abcd****ghij"


def test_redact_text_masks_configured_secret_and_auth_fields():
    from app.core.crypto import redact_text

    secret = "custom-secret-without-known-prefix"
    text = (
        f"upstream failed key={secret} Authorization: Bearer {secret} "
        "api_key=another-secret x-api-key=third-secret AIza" + "a" * 30
    )
    out = redact_text(text, extra_secrets=(secret,))
    assert secret not in out
    assert "another-secret" not in out
    assert "third-secret" not in out
    assert "AIza" + "a" * 30 not in out
    assert "[REDACTED]" in out


def test_redact_text_masks_json_auth_fields():
    import json

    from app.core.crypto import redact_text

    text = json.dumps(
        {
            "authorization": "Bearer legacy-secret-123",
            "x-api-key": "anthropic-secret",
            "api_key": "plain-secret",
            "protocol": "openai",
        }
    )
    out = redact_text(text)
    assert "legacy-secret-123" not in out
    assert "anthropic-secret" not in out
    assert "plain-secret" not in out
    assert '"protocol": "openai"' in out


def test_bad_key_length_rejected(monkeypatch):
    import app.config as config
    import app.core.crypto as crypto

    config.settings.credential_enc_key = base64.b64encode(b"tooshort").decode()
    crypto._key = None
    with pytest.raises(ValueError):
        crypto.encrypt_credential({"k": "v"})


def _swap_key(monkeypatch):
    """换一把全新的密钥（模拟「数据目录被换过 / secret.key 被重新生成」）。"""
    import app.config as config
    import app.core.crypto as crypto

    config.settings.credential_enc_key = base64.b64encode(os.urandom(32)).decode()
    crypto._key = None


def test_wrong_key_raises_readable_error_instead_of_empty_message(monkeypatch):
    """密钥对不上时必须**有话可说**。

    回归的是一条真实事故：``AESGCM.decrypt`` 校验失败抛的 ``InvalidTag`` 消息是空
    字符串，同步服务拼出来的就是 ``拉取失败: ``——后面什么都没有，同步记录里只剩一句
    空话。实测排查这个花了大半天，所以这条测试盯的不是"会不会抛异常"，而是
    "抛出来的话能不能直接照着修"。
    """
    from app.core.crypto import CredentialDecryptError, decrypt_credential, encrypt_credential

    token = encrypt_credential({"api_key": "sk-something"})
    _swap_key(monkeypatch)
    with pytest.raises(CredentialDecryptError) as err:
        decrypt_credential(token)
    message = str(err.value)
    assert message.strip(), "错误消息不能是空的"
    assert "不是同一把" in message            # 说清是什么坏了
    assert "secret.key" in message             # 说清去哪修
    assert "PLATFORM_CREDENTIAL_ENC_KEY" in message
    # 绝不能把密钥本身写进错误里
    import app.config as config

    assert config.settings.credential_enc_key not in message


def test_sync_error_text_is_not_blank_when_credential_cannot_be_decrypted():
    """同步服务那条 ``拉取失败: …`` 必须带上原因，而不是留个冒号。"""
    from app.core.crypto import CredentialDecryptError

    error = CredentialDecryptError("凭证解密失败：密钥对不上")
    rendered = f"拉取失败: {error}"
    assert rendered.strip() != "拉取失败:"
    assert "密钥对不上" in rendered


def test_malformed_ciphertext_reports_what_is_wrong():
    from app.core.crypto import CredentialDecryptError, decrypt_credential

    with pytest.raises(CredentialDecryptError) as err:
        decrypt_credential("这根本不是 base64")
    assert "base64" in str(err.value)

    # 合法 base64 但短于一个 nonce：不能让它掉进 IndexError
    import base64 as b64

    with pytest.raises(CredentialDecryptError) as err:
        decrypt_credential(b64.b64encode(b"short").decode())
    assert "长度" in str(err.value)


def test_key_source_label_names_the_file_and_a_reversible_safe_fingerprint():
    """诊断要能回答「现在用的是哪把密钥」，但只能给不可反推的指纹。"""
    import app.config as config
    import app.core.crypto as crypto
    from app.core.crypto import key_fingerprint, key_source_label

    config.settings.credential_enc_key = ""
    config.settings.credential_key_file = None
    crypto._key = None
    label = key_source_label()
    assert "secret.key" in label
    assert key_fingerprint()[:8] in label
    # 指纹是哈希前缀，不含密钥原文
    assert config.settings.credential_enc_key == ""

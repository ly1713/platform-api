"""凭证加密：AES-256-GCM。

密钥来源优先级（见 app/config.py）：
  1) 环境变量 PLATFORM_CREDENTIAL_ENC_KEY —— base64 编码的 32 字节，生产首选
  2) settings.credential_key_file 指向的文件 —— 可放项目目录之外
  3) 都没有则在 data_dir/secret.key 自动生成（开发兜底，0600 权限）

密钥绝不入库、绝不进 git。换机器迁移时必须带上密钥（文件或环境变量），否则凭证全部作废。
"""

import base64
import json
import os
import re
import secrets
from collections.abc import Iterable
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import settings

_key: bytes | None = None


class CredentialDecryptError(RuntimeError):
    """凭证解不开，且**能说清为什么**。

    单独一个类型，是为了让上层既能照常把它当普通异常处理（同步失败转成一条
    可读的错误），又能在需要时精确定位「是凭证问题、不是网络问题」。
    """

_SECRET_PATTERNS = (
    # JSON / dict 形式：{"authorization": "Bearer xxx"} / {"api_key": "xxx"}
    re.compile(
        r'(?i)(["\']?(?:authorization|proxy-authorization|x-api-key|api[_-]?key)["\']?\s*:\s*)'
        r'(["\'])(.*?)(\2)'
    ),
    re.compile(r"(?i)(authorization\s*[:=]\s*)([^\s,;]+)"),
    re.compile(r"(?i)(x-api-key\s*[:=]\s*)([^\s,;]+)"),
    re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)([^\s,;]+)"),
    re.compile(r"\b(sk-[A-Za-z0-9_\-]{6,})\b"),
    re.compile(r"\b(AIza[0-9A-Za-z_\-]{20,})\b"),
)


def _decode_key(text: str) -> bytes:
    raw = base64.b64decode(text.strip())
    if len(raw) != 32:
        raise ValueError("CREDENTIAL_ENC_KEY 必须是 base64 编码的 32 字节（AES-256）")
    return raw


def _load_key() -> bytes:
    global _key
    if _key is not None:
        return _key
    # 1) 环境变量
    if settings.credential_enc_key:
        _key = _decode_key(settings.credential_enc_key)
        return _key
    # 2) 可配置的密钥文件
    if settings.credential_key_file is not None:
        path = Path(settings.credential_key_file)
        if not path.exists():
            raise RuntimeError(
                f"指定的密钥文件不存在: {path}。"
                "请生成: python -c \"import base64,os;print(base64.b64encode(os.urandom(32)).decode())\" 写入该文件"
            )
        _key = _decode_key(path.read_text())
        return _key
    # 3) data_dir 下自动生成（开发兜底）
    fallback = settings.data_dir / "secret.key"
    if fallback.exists():
        _key = _decode_key(fallback.read_text())
    else:
        _key = AESGCM.generate_key(bit_length=256)
        fallback.write_text(base64.b64encode(_key).decode())
        os.chmod(fallback, 0o600)
    return _key


def key_is_ready() -> bool:
    """供诊断接口检查密钥是否可加载。"""
    try:
        _load_key()
        return True
    except Exception:
        return False


def key_is_configured() -> bool:
    """判断加密密钥是否已显式配置且可加载，**不触发自动生成兜底**。

    迁移场景必须用这个而不是 ``key_is_ready()``：后者在密钥缺失时会自动生成
    ``data/secret.key``，会用新密钥覆盖已有凭证的解密能力。
    """
    try:
        if settings.credential_enc_key:
            _decode_key(settings.credential_enc_key)
            return True
        if settings.credential_key_file is not None:
            path = Path(settings.credential_key_file)
            if not path.exists():
                return False
            _decode_key(path.read_text())
            return True
        fallback = settings.data_dir / "secret.key"
        if not fallback.exists():
            return False
        _decode_key(fallback.read_text())
        return True
    except Exception:
        return False


def key_fingerprint() -> str:
    """本机凭据密钥的稳定指纹（不可逆，不能反推密钥）。

    用途：需要一个「这台机器」的稳定标识时（例如向外部服务登记设备）用它当种子，
    不必再单独存一份随机 ID 到库里，也不会随数据目录迁移而分裂成两台设备。
    """
    import hashlib

    return hashlib.sha256(_load_key()).hexdigest()[:32]


def encrypt_credential(payload: dict) -> str:
    """dict -> base64(nonce + ciphertext)"""
    key = _load_key()
    nonce = secrets.token_bytes(12)
    data = json.dumps(payload, ensure_ascii=False).encode()
    ct = AESGCM(key).encrypt(nonce, data, None)
    return base64.b64encode(nonce + ct).decode()


def key_source_label() -> str:
    """当前这把密钥是从哪儿来的（人话，含可对照的短指纹，不含密钥本身）。

    出「密钥对不上」这种事故时，唯一有用的信息是**两边的密钥是不是同一把**。
    指纹是 sha256 前缀、不可反推，可以直接给用户看，好过让人去猜。
    """
    if settings.credential_enc_key:
        # 指纹要加载密钥才算得出来；这里只报来源，不擅自去解密。
        return "环境变量 PLATFORM_CREDENTIAL_ENC_KEY"
    if settings.credential_key_file is not None:
        return f"密钥文件 {Path(settings.credential_key_file)}"
    fallback = settings.data_dir / "secret.key"
    try:
        fingerprint = key_fingerprint()[:8]
    except Exception:  # noqa: BLE001 密钥坏了也要能报出「坏了」
        return f"{fallback}（无法加载）"
    return f"{fallback}（指纹 {fingerprint}）"


def decrypt_credential(token: str) -> dict:
    """解密一条凭证。

    AES-GCM 校验失败时 ``cryptography`` 抛的 ``InvalidTag`` **消息是空字符串**。
    直接往外抛的话，调用方拼出来的错误就是 ``拉取失败: ``——后面什么都没有，
    同步记录里只留一句空话。实测在验收环境里排查这个花了大半天，所以这里把
    空消息换成一句能直接行动的话：去哪把密钥换回来。
    """
    from cryptography.exceptions import InvalidTag

    key = _load_key()
    try:
        raw = base64.b64decode(token)
    except (ValueError, TypeError) as exc:
        raise CredentialDecryptError(f"凭证密文不是合法 base64（{exc}）") from exc
    if len(raw) <= 12:
        raise CredentialDecryptError("凭证密文长度异常（短于 nonce），这条记录无法解密")
    nonce, ct = raw[:12], raw[12:]
    try:
        data = AESGCM(key).decrypt(nonce, ct, None)
    except InvalidTag as exc:
        # 不乱猜「是不是换机器了」：只报**事实**（哪把密钥）+ 唯一能修的动作。
        raise CredentialDecryptError(
            "凭证解密失败：当前密钥和加密这条凭证时用的不是同一把"
            f"（现用 {key_source_label()}）。"
            "通常是数据目录被换过、或 secret.key 被重新生成。"
            "把原来的密钥文件放回去（或设 PLATFORM_CREDENTIAL_ENC_KEY 指向它）再重试；"
            "原密钥确实丢了就只能重新登录/重填一次凭证。"
        ) from exc
    try:
        return json.loads(data)
    except ValueError as exc:
        raise CredentialDecryptError(f"凭证解密成功但内容不是 JSON（{exc}）") from exc


def mask(value: str, keep: int = 4) -> str:
    """脱敏显示：AB****yz。短值整体打码。"""
    if not value:
        return ""
    if len(value) <= keep * 2:
        return "*" * len(value)
    return f"{value[:keep]}{'*' * 4}{value[-keep:]}"


def redact_text(text: str, *, extra_secrets: Iterable[str] = ()) -> str:
    """擦除错误/日志文本中的密钥。

    先替换“本次实际使用”的完整密钥（即使上游回显的格式没有 sk-/AIza 前缀），
    再兜底匹配常见鉴权字段和 Key 形状。调用方必须把结果写库或返回。
    """
    out = str(text or "")
    secrets_to_remove = [s for s in extra_secrets if isinstance(s, str) and s]
    for secret in sorted(secrets_to_remove, key=len, reverse=True):
        out = out.replace(secret, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        if pattern.groups == 4:
            out = pattern.sub(r"\1\2[REDACTED]\4", out)
        elif pattern.groups >= 2:
            out = pattern.sub(r"\1[REDACTED]", out)
        else:
            out = pattern.sub("[REDACTED]", out)
    return out

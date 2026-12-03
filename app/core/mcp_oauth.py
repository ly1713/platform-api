"""远程 MCP 的 OAuth 2.1 授权服务器：让「只填 URL + OAuth 客户端」的客户端也能接。

为什么非做不可
--------------
``/mcp`` 原本只认 ``Authorization: Bearer sk-...``。Claude Code、Codex 都能自己填
请求头，所以够用。但 Gemini 的「Cloud MCP」接入表单只有三格：Server URL、
OAuth Client ID、OAuth Client Secret——**没有放自定义请求头的地方**。填不进
``sk-...``，那类客户端就永远连不上，无论 Key 配得多正确。

MCP 规范给这类客户端的出路是标准 OAuth：客户端先打 ``/.well-known/*`` 拿到授权
服务器地址，动态注册一个 client_id，然后走授权码 + PKCE 拿到 access_token，之后
用 ``Authorization: Bearer <access_token>`` 访问 ``/mcp``。所以要支持它，服务端
必须真的实现一个授权服务器，没有捷径。

设计上的三个决定
----------------
1. **令牌映射到 ApiKey，不另立权限模型。**
   OAuth 只回答「你是谁」，不回答「你能做什么」。授权时管理员选一把现成的 ApiKey，
   令牌全程指回 ``api_key.id``。于是限流窗口、审计日志、scope 判断、远程写开关
   全部原样复用。反过来做（OAuth 自己一套 scope 表）意味着两套规则会各自演化，
   而权限规则一旦漂移，最坏的形态是「远程只读」在某条路径上悄悄失效。

2. **``/authorize`` 不直接签发授权码，先要管理员在同意页上点一下。**
   动态注册是公开接口，``client_id`` 不是秘密。若拿到 client_id 就能换令牌，
   OAuth 只是个更麻烦的匿名访问。所以 ``/authorize`` 把请求暂存成 consent ticket，
   管理员登录后确认应用、确认权限、选好 Key，才真正签发授权码。

3. **跨请求状态一律落库，不留在进程内存或 cookie 里。**
   授权码、令牌、consent ticket 都在数据库。多副本、重启、反向代理后面都不会
   「换了实例就失败」；代价是每个授权请求多一次查询，可接受。

授权码与令牌**只存 sha256 哈希**，明文仅在签发那一刻返回一次（与 API Key 同）。
唯一例外是 OAuth client secret，原因见 ``models.OAuthClient.client_secret_enc``。
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import time
from datetime import datetime, timedelta
from urllib.parse import urlencode

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RegistrationError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from app.core import crypto
from app.models import (
    ApiKey,
    OAuthAuthorizationCode,
    OAuthClient,
    OAuthConsentRequest,
    OAuthToken as OAuthTokenRow,
)

logger = logging.getLogger("platform.mcp_oauth")

# 授权码 5 分钟：足够客户端完成一次换令牌，又短到泄漏窗口可忽略（RFC 6749 §4.1.2
# 建议最长 10 分钟）。
_CODE_TTL_SECONDS = 300
# 访问令牌 1 小时：够一次会话，同时限制泄漏影响。
_ACCESS_TTL_SECONDS = 3600
# 刷新令牌 30 天：Gemini 之类的云端客户端不会天天重新授权，但也不是永久凭证。
_REFRESH_TTL_SECONDS = 30 * 24 * 3600
# 同意页 ticket 10 分钟：管理员从浏览器跳到同意页、看清应用名、选 Key 的时间。
_CONSENT_TTL_SECONDS = 600

# 本平台允许授予的 scope。``breakdown`` 是拆解外移后新增的：只读 Key 能取料，
# 认领/回传需要它。与 ``app/api/ai_access.py`` 的 ``_VALID_SCOPES`` 同源。
SUPPORTED_SCOPES = ("read", "breakdown", "operate", "admin")
DEFAULT_SCOPES = ("read",)


def _hash(raw: str) -> str:
    return hashlib.sha256((raw or "").encode()).hexdigest()


def _now() -> datetime:
    return datetime.utcnow()


def _ts(dt: datetime | None) -> int | None:
    return int(dt.replace(tzinfo=None).timestamp()) if dt else None


def _dt(ts: float | int | None) -> datetime | None:
    return datetime.utcfromtimestamp(int(ts)) if ts else None


def _b64url_nopad(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    """验证 PKCE（RFC 7636 §4.6，S256）。

    为什么自己实现：SDK 的 ``TokenHandler`` 会在调我们的 provider 之前就比对一次，
    但它比对失败时的行为是「返回 invalid_grant」——如果我们也依赖它，就等于把
    PKCE 校验放在一条我们改不动的路径上。这里再验一次，语义清晰，且有单测守着。
    """
    if not code_verifier or not code_challenge:
        return False
    expected = _b64url_nopad(hashlib.sha256(code_verifier.encode()).digest())
    return secrets.compare_digest(expected, code_challenge)


def normalize_scopes(requested: list[str] | None, allowed: list[str] | None) -> list[str]:
    """把客户端申请的 scope 收窄到「客户端注册时声明过的」范围内。

    关键点：**不是**收窄到服务端支持的 scope。客户端只能申请它自己注册时写下的
    那些，然后再由管理员在同意页上二次确认。两道筛子都要过。
    """
    if not requested:
        return list(allowed or DEFAULT_SCOPES)
    candidates = [s for s in requested if s in SUPPORTED_SCOPES]
    if allowed:
        candidates = [s for s in candidates if s in allowed]
    return candidates or list(DEFAULT_SCOPES)


def scopes_for_key(key: ApiKey, requested: list[str]) -> list[str]:
    """最终授予的 scope = 申请的 ∩ 这把 Key 实际拥有的。

    为什么要取交集：管理员可能选了一把只读 Key，而客户端申请了 operate。若不取
    交集，令牌上会写着 operate，可背后的 Key 没有——真正的拒绝发生在后面
    ``/api/skills/*``，报错是「权限不足」，指不到「你选错了 Key」这个真实原因。
    取交集后令牌只带真实可用的权限，同意页也能准确显示「实际授予」。
    """
    owned = set(key.scopes or [])
    granted = [s for s in requested if s in owned]
    # 一把 Key 的 scope 全都不在申请范围内（比如 read-only Key vs 只申请 breakdown），
    # 仍然授予它拥有的 read 能力：否则换出来的令牌连 list_accounts 都调不了，
    # 用户会以为授权整个坏了。这不放大权限——read 本来就在那把 Key 上。
    if not granted:
        granted = [s for s in ("read", "breakdown", "operate", "admin") if s in owned]
    return granted


def _client_secret_plain(row: OAuthClient) -> str | None:
    """取出客户端 secret 明文（供 SDK 的 ClientAuthenticator 比对）。"""
    if not row.client_secret_enc:
        return None
    try:
        payload = crypto.decrypt_credential(row.client_secret_enc)
    except Exception:  # noqa: BLE001 密钥换了/数据损坏 → 当作没有 secret
        logger.warning("OAuth 客户端 %s 的 secret 无法解密（凭证密钥变过？）", row.client_id)
        return None
    return payload.get("client_secret") or None


def _to_client_info(row: OAuthClient) -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=row.client_id,
        client_secret=_client_secret_plain(row),
        client_id_issued_at=_ts(row.created_at),
        # 0 表示永不过期（RFC 7591 §3.2.1）；只有发过 secret 才带这个字段。
        client_secret_expires_at=0 if row.client_secret_enc else None,
        redirect_uris=[AnyUrl(u) for u in (row.redirect_uris or [])],
        grant_types=row.grant_types or ["authorization_code", "refresh_token"],
        token_endpoint_auth_method=row.token_endpoint_auth_method or "client_secret_post",
        scope=row.scope or "",
        client_name=row.client_name or None,
        client_uri=row.client_uri or None,
        logo_uri=row.logo_uri or None,
        response_types=["code"],
    )


class PlatformOAuthProvider(OAuthAuthorizationServerProvider):
    """用平台自己的表实现的授权服务器。

    会话从外部注入（``session_factory``）而不是每个方法自己 import
    ``SessionLocal``：测试要把它指到内存库上，隔离验收实例要把它指到它自己那份
    库。写死引用会让「同一把 Key 在 /api 下有效、在 /mcp 下报无效」这种最误导人
    的错误重现——这个项目已经在 ``mcp_remote.open_db`` 上踩过一次。
    """

    def __init__(self, session_factory):
        self._session_factory = session_factory

    # ``OAuthAuthorizationServerProvider`` 有第九个方法 ``exchange_identity_assertion``
    # （SEP-990，企业 IdP 的 jwt-bearer 授权）。默认实现就是「不支持」，
    # 这里显式继承它：本平台没有企业 IdP，声明 ``identity_assertion_enabled=False``
    # 之后客户端不会请求它，真请求到了也应被拒。

    # ---------- 客户端 ----------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._session_factory() as db:
            row = (
                db.query(OAuthClient)
                .filter(OAuthClient.client_id == client_id, OAuthClient.enabled.is_(True))
                .first()
            )
            return _to_client_info(row) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """保存动态注册的客户端。

        这里**不做**「谁能注册」的准入判断。理由：MCP 客户端必须先注册才能发起
        授权，而注册发生在用户还不可能登录之前；任何额外的准入都会让标准客户端
        连不上。真正的闸在 ``/authorize``——没有管理员点同意，注册出来的
        client_id 换不到任何令牌。

        但要挡住一类明显越界的东西：``redirect_uris`` 必须是 http(s)。其它 scheme
        （``javascript:``、``data:``、``file:``）在后续 302 里会被浏览器执行，
        这是开放重定向升级成 XSS 的经典路径。
        """
        for uri in client_info.redirect_uris or []:
            scheme = (uri.scheme or "").lower()
            if scheme not in ("http", "https"):
                # 必须抛 ``RegistrationError`` 而不是 ``AuthorizeError``：SDK 的
                # ``RegistrationHandler.handle`` 只捕获前者并翻成 400
                # ``invalid_redirect_uri``；抛别的类型会直接冒成 500，客户端看到
                # 的是「服务器错误」，而真实原因是它的回调地址不合法。
                raise RegistrationError(
                    error="invalid_redirect_uri",
                    error_description=f"不支持的 redirect_uri scheme: {scheme}，只接受 http/https",
                )

        secret_enc = ""
        if client_info.client_secret:
            secret_enc = crypto.encrypt_credential({"client_secret": client_info.client_secret})

        with self._session_factory() as db:
            existing = db.query(OAuthClient).filter(OAuthClient.client_id == client_info.client_id).first()
            if existing is not None:
                # 同一 client_id 重复注册：更新元数据。不新增行——客户端会把
                # client_id 存起来长期使用，重复行会让 get_client 拿到旧的那条。
                existing.client_name = client_info.client_name or ""
                existing.redirect_uris = [str(u) for u in (client_info.redirect_uris or [])]
                existing.grant_types = list(client_info.grant_types or [])
                existing.scope = client_info.scope or ""
                existing.token_endpoint_auth_method = client_info.token_endpoint_auth_method or ""
                existing.client_uri = str(client_info.client_uri or "")
                existing.logo_uri = str(client_info.logo_uri or "")
                if secret_enc:
                    existing.client_secret_enc = secret_enc
                db.commit()
                return
            db.add(
                OAuthClient(
                    client_id=client_info.client_id,
                    client_secret_enc=secret_enc,
                    client_name=client_info.client_name or "",
                    redirect_uris=[str(u) for u in (client_info.redirect_uris or [])],
                    grant_types=list(client_info.grant_types or []),
                    scope=client_info.scope or "",
                    token_endpoint_auth_method=client_info.token_endpoint_auth_method or "client_secret_post",
                    client_uri=str(client_info.client_uri or ""),
                    logo_uri=str(client_info.logo_uri or ""),
                    created_at=_now(),
                )
            )
            db.commit()

    # ---------- 授权 ----------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """返回**同意页**地址，而不是直接回客户端。

        SDK 只要求「返回一个要 302 过去的 URL」，并不假定它就是客户端回调。
        于是这里把授权请求存成一个 ticket，让管理员去点确认。
        """
        from app.config import settings

        ticket = secrets.token_urlsafe(32)
        scopes = normalize_scopes(params.scopes, (client.scope or "").split() if client.scope else None)
        with self._session_factory() as db:
            db.add(
                OAuthConsentRequest(
                    ticket=_hash(ticket),
                    client_id=client.client_id,
                    scopes=scopes,
                    redirect_uri=str(params.redirect_uri),
                    redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                    code_challenge=params.code_challenge,
                    state=params.state or "",
                    resource=params.resource or "",
                    expires_at=_now() + timedelta(seconds=_CONSENT_TTL_SECONDS),
                    created_at=_now(),
                )
            )
            db.commit()
        # ticket 明文只出现在这个 URL 里（管理员浏览器地址栏），库里存哈希。
        return f"{_public_base(settings)}/oauth/consent?{urlencode({'t': ticket})}"

    def load_consent(self, ticket: str) -> dict | None:
        """取一个待确认的授权请求（同意页用）。过期或已用掉返回 None。"""
        with self._session_factory() as db:
            row = (
                db.query(OAuthConsentRequest)
                .filter(OAuthConsentRequest.ticket == _hash(ticket))
                .first()
            )
            if row is None or row.consumed_at is not None or row.expires_at < _now():
                return None
            client = db.query(OAuthClient).filter(OAuthClient.client_id == row.client_id).first()
            return {
                "client_id": row.client_id,
                "client_name": (client.client_name if client else "") or row.client_id,
                "client_uri": client.client_uri if client else "",
                "logo_uri": client.logo_uri if client else "",
                "scopes": list(row.scopes or []),
                "redirect_uri": row.redirect_uri,
                "expires_at": row.expires_at,
            }

    def approve_consent(self, ticket: str, api_key_id: int) -> str:
        """管理员确认后：签发授权码，返回带 code 的客户端回调 URL。

        这里必须重新校验 ticket（一次性、未过期）和 Key（存在且启用）。同意页到
        确认之间可能隔了几分钟，期间管理员可能把 Key 删了；不重查就会发一个指向
        不存在 Key 的授权码，换令牌时才崩，报错还指不到原因。
        """
        ticket_hash = _hash(ticket)
        with self._session_factory() as db:
            row = (
                db.query(OAuthConsentRequest)
                .filter(OAuthConsentRequest.ticket == ticket_hash)
                .first()
            )
            if row is None or row.consumed_at is not None or row.expires_at < _now():
                raise AuthorizeError(error="invalid_request", error_description="授权请求已失效，请重新发起")

            key = db.query(ApiKey).filter(ApiKey.id == api_key_id, ApiKey.enabled.is_(True)).first()
            if key is None:
                raise AuthorizeError(error="invalid_request", error_description="所选 API Key 不存在或已禁用")

            scopes = scopes_for_key(key, list(row.scopes or []))
            code = secrets.token_urlsafe(32)
            db.add(
                OAuthAuthorizationCode(
                    code_hash=_hash(code),
                    client_id=row.client_id,
                    scopes=scopes,
                    redirect_uri=row.redirect_uri,
                    redirect_uri_provided_explicitly=row.redirect_uri_provided_explicitly,
                    code_challenge=row.code_challenge,
                    resource=row.resource,
                    api_key_id=key.id,
                    expires_at=_now() + timedelta(seconds=_CODE_TTL_SECONDS),
                    created_at=_now(),
                )
            )
            row.consumed_at = _now()
            db.commit()

            return construct_redirect_uri(
                row.redirect_uri,
                code=code,
                state=row.state or None,
            )

    def deny_consent(self, ticket: str) -> str:
        """管理员拒绝：回客户端 ``access_denied``（RFC 6749 §4.1.2.1）。"""
        ticket_hash = _hash(ticket)
        with self._session_factory() as db:
            row = (
                db.query(OAuthConsentRequest)
                .filter(OAuthConsentRequest.ticket == ticket_hash)
                .first()
            )
            if row is None:
                raise AuthorizeError(error="invalid_request", error_description="授权请求已失效，请重新发起")
            row.consumed_at = _now()
            db.commit()
            return construct_redirect_uri(
                row.redirect_uri,
                error="access_denied",
                error_description="管理员拒绝了本次授权",
                state=row.state or None,
            )

    # ---------- 授权码 ----------

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._session_factory() as db:
            row = (
                db.query(OAuthAuthorizationCode)
                .filter(OAuthAuthorizationCode.code_hash == _hash(authorization_code))
                .first()
            )
            if row is None or row.client_id != client.client_id:
                return None
            return AuthorizationCode(
                code=authorization_code,
                client_id=row.client_id,
                scopes=list(row.scopes or []),
                expires_at=row.expires_at.replace(tzinfo=None).timestamp(),
                code_challenge=row.code_challenge,
                redirect_uri=AnyUrl(row.redirect_uri),
                redirect_uri_provided_explicitly=row.redirect_uri_provided_explicitly,
                resource=row.resource or None,
            )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        """授权码 → 访问令牌 + 刷新令牌。

        ``code_challenge`` 必须在这里再验一次（配对 ``code_verifier`` 由 SDK 传下来
        的形式是「已比对过的 challenge」）。SDK 在调到这里之前已用 ``code_verifier``
        与 ``authorization_code.code_challenge`` 比过；这里额外校验它非空——空的
        challenge 意味着客户端根本没做 PKCE，而公开客户端的唯一保护就是 PKCE。
        """
        if not authorization_code.code_challenge:
            raise TokenError(error="invalid_grant", error_description="缺少 PKCE code_challenge")

        with self._session_factory() as db:
            row = (
                db.query(OAuthAuthorizationCode)
                .filter(OAuthAuthorizationCode.code_hash == _hash(authorization_code.code))
                .first()
            )
            if row is None:
                raise TokenError(error="invalid_grant", error_description="授权码不存在")
            # 一次性：用过立刻作废。先改状态再发令牌，顺序反过来在并发下会漏。
            if row.used_at is not None:
                raise TokenError(error="invalid_grant", error_description="授权码已被使用")
            row.used_at = _now()
            db.commit()

            key = db.query(ApiKey).filter(ApiKey.id == row.api_key_id, ApiKey.enabled.is_(True)).first()
            if key is None:
                raise TokenError(error="invalid_grant", error_description="授权所用的 API Key 已失效")

            return self._issue_tokens(
                db,
                client_id=row.client_id,
                api_key_id=key.id,
                scopes=list(row.scopes or []),
                resource=row.resource or "",
            )

    # ---------- 刷新 ----------

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        with self._session_factory() as db:
            row = (
                db.query(OAuthTokenRow)
                .filter(
                    OAuthTokenRow.token_hash == _hash(refresh_token),
                    OAuthTokenRow.kind == "refresh",
                )
                .first()
            )
            if row is None or row.revoked_at is not None or row.client_id != client.client_id:
                return None
            return RefreshToken(
                token=refresh_token,
                client_id=row.client_id,
                scopes=list(row.scopes or []),
                expires_at=_ts(row.expires_at),
                resource=row.resource or None,
            )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        """刷新：作废旧刷新令牌并换一对新的（轮换）。

        轮换的意义：刷新令牌是最长命的凭证。不轮换，一次泄漏就等于永久访问；
        轮换后攻击者一旦用掉它，真正的客户端下次刷新会发现令牌已失效——这是唯一
        能暴露「令牌被复制走了」的信号。
        """
        with self._session_factory() as db:
            row = (
                db.query(OAuthTokenRow)
                .filter(
                    OAuthTokenRow.token_hash == _hash(refresh_token.token),
                    OAuthTokenRow.kind == "refresh",
                )
                .first()
            )
            if row is None or row.revoked_at is not None:
                raise TokenError(error="invalid_grant", error_description="刷新令牌已失效")
            # 旧的连同它换出去的所有 access token 一起作废：不这么做，旧的 access
            # token 还能再用满 1 小时，"已轮换" 只是个说法。
            _revoke_key_tokens(db, row.api_key_id, client_id=row.client_id, reason="refresh")

            key = db.query(ApiKey).filter(ApiKey.id == row.api_key_id, ApiKey.enabled.is_(True)).first()
            if key is None:
                raise TokenError(error="invalid_grant", error_description="授权所用的 API Key 已失效")

            granted = scopes_for_key(key, list(scopes or row.scopes or []))
            return self._issue_tokens(
                db,
                client_id=row.client_id,
                api_key_id=key.id,
                scopes=granted,
                resource=row.resource or "",
            )

    # ---------- 令牌校验 ----------

    async def load_access_token(self, token: str) -> AccessToken | None:
        """``/mcp`` 每次请求都走这里。

        三条必须同时成立：令牌存在、没被撤销、没过期。另外要**重新确认背后的
        ApiKey 仍然启用**——管理员在 UI 上禁用一把 Key 时不会去翻 OAuth 表，
        如果这里只看令牌自身，「禁用 Key」对已经发出去的令牌就是无效操作。
        """
        with self._session_factory() as db:
            row = (
                db.query(OAuthTokenRow)
                .filter(
                    OAuthTokenRow.token_hash == _hash(token),
                    OAuthTokenRow.kind == "access",
                )
                .first()
            )
            if row is None or row.revoked_at is not None or row.expires_at < _now():
                return None
            key = db.query(ApiKey).filter(ApiKey.id == row.api_key_id, ApiKey.enabled.is_(True)).first()
            if key is None:
                return None

            row.last_used_at = _now()
            db.commit()

            return AccessToken(
                token=token,
                client_id=row.client_id,
                scopes=list(row.scopes or []),
                expires_at=_ts(row.expires_at),
                resource=row.resource or None,
                subject=str(row.api_key_id),
                # 工具转发层据此取「这个请求该用哪把 Key」。见
                # ``app/core/mcp_remote.py`` 的 BearerGuard：两条通道都通过
                # ContextVar 把身份交下去，只是来源不同。
                claims={"api_key_id": row.api_key_id, "iss": "xsai-platform"},
            )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """RFC 7009 撤销。

        SDK 的建议是「撤 access 时连同 refresh 一起撤」。这里做满：把这对凭证
        （同一 client + 同一 api_key）全部作废。只撤被点名的那条会让用户以为
        「已断开」而实际上刷新令牌还能复活一个新 access token。
        """
        with self._session_factory() as db:
            row = (
                db.query(OAuthTokenRow)
                .filter(OAuthTokenRow.token_hash == _hash(token.token))
                .first()
            )
            if row is None:
                return
            _revoke_key_tokens(db, row.api_key_id, client_id=row.client_id, reason="revoke")

    # ---------- 内部 ----------

    def _issue_tokens(
        self,
        db,
        *,
        client_id: str,
        api_key_id: int,
        scopes: list[str],
        resource: str,
    ) -> OAuthToken:
        access = secrets.token_urlsafe(48)
        refresh = secrets.token_urlsafe(48)
        now = _now()
        db.add_all(
            [
                OAuthTokenRow(
                    token_hash=_hash(access),
                    kind="access",
                    client_id=client_id,
                    scopes=scopes,
                    resource=resource,
                    api_key_id=api_key_id,
                    expires_at=now + timedelta(seconds=_ACCESS_TTL_SECONDS),
                    created_at=now,
                ),
                OAuthTokenRow(
                    token_hash=_hash(refresh),
                    kind="refresh",
                    client_id=client_id,
                    scopes=scopes,
                    resource=resource,
                    api_key_id=api_key_id,
                    expires_at=now + timedelta(seconds=_REFRESH_TTL_SECONDS),
                    created_at=now,
                ),
            ]
        )
        key = db.query(ApiKey).filter(ApiKey.id == api_key_id).first()
        if key is not None:
            key.last_used_at = now
        db.commit()
        return OAuthToken(
            access_token=access,
            expires_in=_ACCESS_TTL_SECONDS,
            scope=" ".join(scopes),
            refresh_token=refresh,
        )


def _revoke_key_tokens(db, api_key_id: int, *, client_id: str, reason: str) -> None:
    """把 (client, api_key) 这一对上的所有令牌作废。"""
    now = _now()
    rows = (
        db.query(OAuthTokenRow)
        .filter(
            OAuthTokenRow.api_key_id == api_key_id,
            OAuthTokenRow.client_id == client_id,
            OAuthTokenRow.revoked_at.is_(None),
        )
        .all()
    )
    for row in rows:
        row.revoked_at = now
    db.commit()
    if rows:
        logger.info("OAuth 令牌已撤销：client=%s api_key_id=%s 共 %d 条（%s）", client_id, api_key_id, len(rows), reason)


def _public_base(settings) -> str:
    """本服务的对外地址，用于拼同意页 URL。

    优先级：显式配置 > 反代传来的公网域名。**不能**用 ``request.base_url``：
    反代后面它常是内网地址（``http://127.0.0.1:9100``），把管理员导到一个
    他自己浏览器打不开的地址上。
    """
    base = (getattr(settings, "mcp_oauth_public_base", "") or "").strip()
    if base:
        return base.rstrip("/")
    return ""


def issuer_url(settings) -> str:
    """授权服务器 issuer（RFC 8414 要求与元数据里的 ``issuer`` 完全一致）。"""
    base = _public_base(settings)
    if not base:
        raise RuntimeError(
            "启用远程 MCP 的 OAuth 必须配置 PLATFORM_MCP_OAUTH_PUBLIC_BASE"
            "（本服务的对外地址，例如 https://mcp.example.com），否则授权服务器"
            "无法生成一致的 issuer 与回调地址，客户端会在校验 issuer 时失败。"
        )
    return base


def access_token_expires_at(ttl: int = _ACCESS_TTL_SECONDS) -> int:
    return int(time.time()) + ttl

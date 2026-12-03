"""远程 MCP 端点：把 ``mcp_server`` 的工具挂到 HTTP 上，客户端填 URL 即可接入。

为什么需要它
------------
``mcp_server/server.py`` 走 stdio，是给「Claude Code 和平台装在同一台机器」设计的
本地小进程。Docker 部署的用户（NAS 就是典型）机器上不一定有 platform-api 源码，
而接入向导要求填「platform-api 目录」，于是 MCP 对这部分用户等于不可用。

这里把同一批工具挂成本服务的 ``/mcp`` 端点，客户端配置里只写一个 URL + 一个
API Key。工具定义仍只有一份（``mcp_server/server.py``），本模块不新增任何工具。

鉴权：逐请求校验，复用同一套 Key 体系
--------------------------------------
stdio 版把 Key 放在环境变量里，全程只有一个本地进程用它，天然安全。远程版每个
请求都带 Key，**必须逐请求校验**——否则这个端点就是「知道路径即可调用全部工具」。

SDK 自带的 OAuth 体系（``token_verifier``）是为标准 OAuth 授权服务器设计的，接
进来要自建一个 OAuth AS；本平台只有 API Key 体系，为此引入一整套 OAuth 不划算，
也超出「先让局域网能用」的范围。所以：

1. 前置 ASGI 包装读出 ``Authorization: Bearer sk-...``，用**和 ``/api/skills/*``
   完全相同的那套** ``api_auth`` 校验（同一张表、同一份 scope、同一份限流窗口、
   同样落 ``api_call_log``）；
2. 校验通过后把 Key 放进 ``ContextVar``，工具的 HTTP 转发层从这里取；
3. 失败时在 MCP 层之前返回 401/403/429，**不进 JSON-RPC**。

第 1 步复用同一套校验是关键：远程 MCP 不能变成绕过限流与审计的旁路。同理，
**能做什么由 Key 的 scope 决定**，不另立一套策略——想只读就在前端建一把 read
Key，和调用 ``/api/skills/*`` 时的规则一字不差。

为什么 Key 走 ContextVar 而不是加工具形参
------------------------------------------
工具函数体是 ``_get("/api/skills/...")``，Key 由模块级 ``_KEY`` 决定。给每个工具
加 ``key`` 形参会让它出现在 MCP 的工具 schema 里——模型会看到一个「要填密钥」的
参数，既荒谬（密钥不该由模型提供）又会诱发它瞎填。ContextVar 对模型完全不可见。

已实测：同步工具跑在 ``anyio.to_thread`` 里，``ContextVar`` 随 context 传播，
stateless 与有状态两种传输都能读到当前请求的 Key。
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import logging
import secrets
from collections.abc import Iterable
from contextlib import asynccontextmanager

from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger("platform.mcp_remote")

# 当前请求携带的 API Key 明文。只活在一次请求里，不落任何存储、不进日志。
# 默认 None 而非空串：None 让 mcp_server 明确回退到自身环境变量（stdio 场景），
# 空串会变成「配了但为空」的含混状态。
_REQUEST_API_KEY: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mcp_request_api_key", default=None
)

# 当前进程实际监听的端口，由中间件从 ASGI scope 的 Host 头里取。
# 为什么不用 settings.port：那是配置默认值，``uvicorn --port 9331`` 时它仍是
# 9100。工具据此拼出的转发地址会指到别的实例上（真实踩过）。
_SELF_PORT: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mcp_self_port", default=None
)

# 当前请求的 OAuth 身份：``(api_key_id, scopes)``。API Key 通道下为 None。
#
# 为什么需要它：工具层需要**一把 sk- 明文**去转发 ``/api/skills/*``，而 OAuth
# 令牌只能换出 api_key_id（Key 明文从来不落库）。两条路的解法：
#   - 拒绝 OAuth，只支持 API Key（那 Gemini 就永远接不上）；
#   - 让请求带着 api_key_id 转发，由服务端在同一进程内直接认出身份。
# 选后者：同源转发（``_base()`` 在远程模式下打本进程），不经过网络边界，也就
# 不需要第二份明文凭证。
#
# **它只在 ContextVar 里传是不够的。** 工具层转发 ``/api/skills/*`` 是**真的发
# 一次 HTTP 请求**（httpx → ``127.0.0.1:<本进程端口>``），那是一次新的 ASGI 调用，
# 有的服务器/中间件会把它放进新的 asyncio 任务里跑——而 ContextVar 的传播是
# 「asyncio.create_task 复制当时的 context」，新任务未必带着它。实测：OAuth 握手
# 完全成功、``/mcp`` 放行，但**每一个工具调用**转发到后端时都变成
# ``401 缺少 API Key``（后端拿不到身份，也拿不到 Bearer，因为 OAuth 通道刻意不
# 带 Authorization 头）。这条链只做单段测试是发现不了的，必须真跑工具。
#
# 因此身份**同时**放进一个仅本机可用的请求头并在服务端读回：
# 明文 Key 从不落库这条约束不变（头里传的是 api_key_id，不是凭证），且它只在
# 回环转发里出现。见 ``IDENTITY_HEADER`` 与 ``app/core/api_auth._oauth_identity_key``。
_REQUEST_IDENTITY: contextvars.ContextVar[tuple[int, tuple[str, ...]] | None] = contextvars.ContextVar(
    "mcp_request_identity", default=None
)

# OAuth 身份在**进程内回环转发**时携带的请求头。
#
# 它承载的是 ``api_key_id``（一个整数）而不是凭证：拿到它无法冒充任何东西——
# 服务端读它之前会先验 HMAC（见 ``identity_from_header``），而签名密钥是进程启动
# 时随机的、只活在本进程内存里，外部请求算不出来。
IDENTITY_HEADER = "X-Platform-MCP-Identity"

# 签名密钥：进程启动时随机生成，**从不落盘、从不写日志、不出进程**。
#
# 为什么用随机密钥而不是配置里的一项：它保护的是「同进程内的身份传递」，
# 一旦可配置就会有人把它写进 .env、跟着配置备份一起泄露；而它本来就只在
# 一次进程生命周期内有意义，重启即失效是正确行为（重启后旧签名自然作废）。
_IDENTITY_SECRET: bytes = secrets.token_bytes(32)


def sign_identity(api_key_id: int, scopes: Iterable[str]) -> str:
    """给 ``(api_key_id, scopes)`` 签一个只能在本进程内验证的标签。

    只在 OAuth 通道的**回环转发**上使用，见 ``_REQUEST_IDENTITY`` 上的长注释。
    """
    payload = f"{int(api_key_id)}|{','.join(sorted(scopes))}"
    mac = hmac.new(_IDENTITY_SECRET, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}|{mac}"


def identity_from_header(value: str | None) -> tuple[int, tuple[str, ...]] | None:
    """验证并解析 ``IDENTITY_HEADER``，失败一律返回 None（不抛异常）。

    返回 None 时必须让调用方**回落到正常鉴权**（没有 Bearer 就 401），不能因为
    「头格式怪」就放行——这是唯一一条能凭空造出身份的通路，必须 fail-closed。
    """
    raw = (value or "").strip()
    if not raw:
        return None
    parts = raw.split("|")
    if len(parts) != 3:
        return None
    id_part, scope_part, mac = parts
    expected = hmac.new(_IDENTITY_SECRET, f"{id_part}|{scope_part}".encode(), hashlib.sha256).hexdigest()
    # 定时安全比较：这个头可被外部伪造，逐字符比较会泄漏正确前缀。
    if not hmac.compare_digest(mac, expected):
        return None
    try:
        api_key_id = int(id_part)
    except ValueError:
        return None
    scopes = tuple(s for s in scope_part.split(",") if s)
    return api_key_id, scopes

# 是否处在一次**远程** MCP 请求内。
#
# 不能再用「Key 明文是不是空的」来判断：OAuth 通道下 Key 明文刻意留空（令牌
# 不是 Key，不能当 Bearer 发给后端），于是空串既是「stdio 没配 Key」也是
# 「OAuth 请求」，两种语义完全不同——混在一起会让远程写开关（默认关闭）对
# OAuth 请求失效，等于开了个绕过开关的洞。
_IN_REMOTE_REQUEST: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mcp_in_remote_request", default=False
)


def in_remote_request() -> bool:
    """当前是否在一次远程 MCP 请求内（stdio 下为 False）。"""
    return _IN_REMOTE_REQUEST.get()


def current_self_port() -> str | None:
    """当前 MCP 请求打到的是本进程的哪个端口；不在远程请求内时返回 None。"""
    return _SELF_PORT.get()


def current_identity() -> tuple[int, tuple[str, ...]] | None:
    """当前请求的 OAuth 身份（api_key_id, scopes）；API Key 通道或 stdio 下为 None。

    供 ``app.core.api_auth.require_scope`` 在「请求里没有 sk- 但有 OAuth 身份」时
    取出真实身份。它只在本进程内有效，跨进程不传播——所以远程模式必须打自己。
    """
    return _REQUEST_IDENTITY.get()


def open_db():
    """要一个数据库会话生成器。

    **属性查找**而非 ``from app.db import get_db``：后者的名字在 import 时就
    绑死了。测试与隔离验收实例会把会话换到另一个库上，绑死的引用会连回默认库，
    表现是中间件说「API Key 无效」，而同一把 Key 走 ``/api/skills/*`` 却是好的
    ——最误导人的一种错误。

    单独抽成函数（而不是中间件里直接调用）是为了让测试能替换它，从而在不碰
    真实库的情况下验证鉴权分支。
    """
    import app.db as db_mod

    return db_mod.get_db()


def current_api_key() -> str | None:
    """取当前 MCP 请求的 API Key 明文。

    三种情况：stdio 下为 None（回落到环境变量）；API Key 通道下是 ``sk-...``；
    **OAuth 通道下是空串**——令牌不是 Key，不能当 Bearer 发给后端。空串与 None
    的区别是有意义的，工具层据此决定走哪条转发路径。
    """
    return _REQUEST_API_KEY.get()


def operate_blocked_reason() -> str | None:
    """远程通道下不允许写操作时，返回一句给 agent 看的原因；允许则返回 None。

    只对**远程**通道生效（stdio 是本机小进程，不管）。
    默认不允许远程写：远程写权限等于「任何拿到这把 Key 的人都能替你扫码登录、
    建采集任务」，而写操作恰恰是最需要「我在自己机器上点」的那部分。
    """
    if not _IN_REMOTE_REQUEST.get():
        return None
    from app.config import settings

    if settings.mcp_remote_allow_operate:
        return None
    return (
        "当前 MCP 通道是远程的（/mcp），且服务端未开启远程写权限"
        "（PLATFORM_MCP_REMOTE_ALLOW_OPERATE=false），只能查询。"
        "需要建任务/登录/改配置请在本机调用，或让管理员打开该开关。"
    )


def _bearer(scope: Scope) -> str:
    for name, value in scope.get("headers") or []:
        if name == b"authorization":
            raw = value.decode("latin-1").strip()
            if raw.lower().startswith("bearer "):
                return raw[7:].strip()
    return ""


def _scope_port(scope: Scope) -> str | None:
    """从 Host 头里取本进程实际监听的端口。

    MCP 客户端必须连到本机某个端口才发得出这个请求，所以 Host 里的端口就是
    「自己」的端口——比 settings.port（配置默认值）可靠，比瞎猜端口安全。
    反代场景下 Host 是外部域名+端口，但那种部署里 ``PLATFORM_API_BASE`` 通常
    已显式配好，走不到这个兜底。
    """
    for name, value in scope.get("headers") or []:
        if name == b"host":
            host = value.decode("latin-1").strip()
            # [::1]:9100 / 192.168.2.4:9100 / nas.local:9100
            if host.startswith("["):
                _, _, tail = host.partition("]")
                return tail.lstrip(":") or None
            if ":" in host:
                return host.rsplit(":", 1)[1] or None
            return None
    return None


class _AsgiApp:
    """把一个纯 ASGI 应用包成 ``Route`` 认可的 endpoint。

    见 ``mount_remote_mcp`` 里的注释：Starlette 用 ``inspect.isfunction`` 区分
    「端点函数」与「ASGI 应用」。传函数会被当成 HTTP 端点，只收到 ``request``。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.app(scope, receive, send)


class BearerGuard:
    """校验远程 MCP 请求的 API Key，并把 Key 交给工具转发层。

    失败必须在 MCP 层之前拒绝：MCP 的 JSON-RPC 错误对客户端显示成「工具调用
    失败」，而不是「你该去建个 Key」，用户照着改不出来。这里用标准
    401/403/429 + ``WWW-Authenticate``，客户端报错才可读。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw = _bearer(scope)
        if not raw:
            await _reject(
                send,
                401,
                "缺少凭证：以 Authorization: Bearer <API Key> 发送，或先走 OAuth 授权拿 access_token",
                challenge=True,
            )
            return

        # 顺序固定：先试 API Key，再试 OAuth 令牌。
        #
        # 为什么不按前缀分流（``sk-`` 走 Key、其余走 OAuth）：前缀是平台自己的约定，
        # 而 OAuth 令牌是 ``token_urlsafe`` 生成的，将来任何一边改了格式，分流就会把
        # 合法凭证送进错误的校验器，报「无效令牌」而两端都查不出问题。逐个试的代价
        # 是一次多余查询，换来的是格式变化不会静默打断接入。
        status, reason = await _try_api_key(raw)
        if status is None:
            identity: tuple[int, tuple[str, ...]] | None = None
        else:
            # 只有「这把凭证不是有效 API Key」才值得再试 OAuth 令牌。
            #
            # 401 是「不认识这个凭证」，换条路还有意义；403（scope 不足）/ 429
            # （限流）意味着凭证**认出来了**，只是不被允许——此时再去试 OAuth，
            # 必然也失败，然后拿 OAuth 的失败原因覆盖掉真正的原因。实测后果：
            # 一把没有 read 的 Key 调 /mcp，得到的是「本部署未启用 OAuth」而不是
            # 「权限不足」，用户完全照不出来该怎么改。
            if status != 401:
                await _reject(send, status, reason or "无权访问此端点", challenge=status == 401)
                return
            identity, oauth_reason = await _try_oauth(raw)
            if identity is None:
                # 两条都不通过。报错必须让用户能照着改，所以不能简单地「后一条覆盖
                # 前一条」：拿一个 ``sk-...`` 打过来时，真实原因是「这把 Key 无效」，
                # 而 OAuth 未启用只在**它本来就是 OAuth 令牌**时才是有用信息。
                # 两条都说清楚，用户才知道该去查 Key 还是该去开 OAuth。
                await _reject(send, 401, _combine_reject(raw, reason, oauth_reason), challenge=True)
                return

        # OAuth 通道下 Key 明文是**空**的：令牌不是 Key，绝不能当 Bearer 发给后端。
        # 身份改由 _REQUEST_IDENTITY 承载。
        token = _REQUEST_API_KEY.set(raw if identity is None else "")
        port_token = _SELF_PORT.set(_scope_port(scope))
        remote_token = _IN_REMOTE_REQUEST.set(True)
        identity_token = _REQUEST_IDENTITY.set(identity)
        try:
            await self.app(scope, receive, send)
        finally:
            _REQUEST_IDENTITY.reset(identity_token)
            _IN_REMOTE_REQUEST.reset(remote_token)
            _SELF_PORT.reset(port_token)
            _REQUEST_API_KEY.reset(token)


def _combine_reject(raw: str, key_reason: str | None, oauth_reason: str | None) -> str:
    """把两条通道的失败原因合成一句**能照着改**的话。

    ``sk-`` 前缀是平台自己的 API Key 格式，用户发这种东西过来就是想要 Key 鉴权；
    此时真实原因几乎总是「这把 Key 无效/被禁用」，OAuth 那条只是附带的背景信息。
    反过来说，一个不像 Key 的凭证更可能是 OAuth 令牌，该把 OAuth 的原因放前面。
    """
    key_reason = (key_reason or "").strip()
    oauth_reason = (oauth_reason or "").strip()
    if not oauth_reason:
        return key_reason
    if not key_reason:
        return oauth_reason
    if (raw or "").startswith("sk-"):
        return f"{key_reason}（同时：{oauth_reason}）"
    return f"{oauth_reason}（同时：{key_reason}）"


async def _try_api_key(raw: str) -> tuple[int | None, str | None]:
    """用 API Key 体系校验；通过返回 ``(None, None)``，不通过返回 ``(状态码, 原因)``。

    带上状态码而不只是原因，是为了让调用方能区分「这个凭证不认识」（401，值得
    再试 OAuth）和「认识但不允许」（403/429，不该再试）。见 ``BearerGuard`` 的
    注释——这两者混在一起的后果是报错指向配置而非真实原因。

    这里只判断通过与否，不设置 ContextVar——设置点集中在
    ``BearerGuard.__call__``，异常路径上不会残留身份。
    """
    from app.core.api_auth import authenticate_scope

    gen = open_db()
    db = next(gen)
    try:
        try:
            # 只要能读就能用这个端点；写操作仍由工具背后的 /api/skills/*
            # 按 Key 实际 scope 再拦一次，两处规则同源。
            authenticate_scope(raw, db, ("read", "breakdown", "operate", "admin"))
            return None, None
        except Exception as exc:  # noqa: BLE001 鉴权失败与 DB 故障都要变成可读拒绝
            status = getattr(exc, "status_code", 500)
            detail = getattr(exc, "detail", None) or f"鉴权失败：{type(exc).__name__}"
            if not isinstance(status, int) or status >= 500:
                logger.warning("远程 MCP 鉴权异常：%s", exc)
                return 500, "鉴权暂时不可用（服务端内部错误），请稍后重试"
            return status, str(detail)
    finally:
        db.close()


async def _try_oauth(raw: str) -> tuple[tuple[int, tuple[str, ...]] | None, str | None]:
    """用 OAuth 令牌验证；返回 ``((api_key_id, scopes) | None, 失败原因)``。

    为什么不返回一把 ``sk-...``：ApiKey 只存哈希，明文从来不落库，令牌只能换出
    ``api_key_id``。所以转发层改成带「身份」而不是带「密钥」，见
    ``current_identity()`` 与 ``app/core/api_auth.require_scope``。
    """
    from app.config import settings

    if not getattr(settings, "mcp_oauth_enabled", False):
        # 没开 OAuth：不给「令牌无效」这种误导，直接说清楚这个部署没这个能力。
        return None, "本部署未启用 OAuth（PLATFORM_MCP_OAUTH_ENABLED=false），请改用 API Key"

    from app.core import mcp_oauth

    provider = mcp_oauth.PlatformOAuthProvider(_session_factory)
    try:
        info = await provider.load_access_token(raw)
    except Exception as exc:  # noqa: BLE001 数据库故障不该让连接变成 500 谜题
        logger.warning("OAuth 令牌校验异常：%s", exc)
        return None, "OAuth 令牌校验暂时不可用，请稍后重试"
    if info is None:
        return None, "令牌无效或已过期：请重新走 OAuth 授权，或改用 API Key"
    api_key_id = (info.claims or {}).get("api_key_id")
    if not api_key_id:
        return None, "令牌缺少身份信息，请重新授权"
    return (int(api_key_id), tuple(info.scopes or [])), None


async def _reject(send: Send, status: int, message: str, *, challenge: bool = False) -> None:
    import json

    body = json.dumps(
        {"error": "unauthorized" if status == 401 else "denied", "detail": message},
        ensure_ascii=False,
    ).encode()
    headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(body)).encode()),
    ]
    if challenge:
        headers.append((b"www-authenticate", b'Bearer realm="xsai-platform"'))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def build_allowed_hosts(configured: str) -> list[str]:
    """把 ``PLATFORM_MCP_ALLOWED_HOSTS`` 解析成 SDK 的 Host 白名单。

    默认（未配置）= 只放行本机。这是**故意的**安全默认：不改任何配置就打开
    端点时，它只在回环地址上可用，暴露不到局域网。要局域网用必须显式写进来。

    ``*`` 表示全放行（交给反代/防火墙控），用它是明确的知情选择。
    """
    text = (configured or "").strip()
    if text == "*":
        return ["*"]
    if not text:
        return ["127.0.0.1:*", "localhost:*", "[::1]:*", "127.0.0.1", "localhost"]
    hosts: list[str] = []
    for part in text.replace(";", ",").split(","):
        item = part.strip()
        if not item:
            continue
        hosts.extend(_expand_host(item))
    return hosts or ["127.0.0.1:*", "localhost:*", "127.0.0.1", "localhost"]


def _expand_host(item: str) -> list[str]:
    """一条用户写的 host → SDK 需要的那几条精确/端口通配项。

    没写端口的要展开成**两条**：``host`` 本身和 ``host:*``。

    只补 ``host:*`` 是错的，而且错得很隐蔽：HTTPS 走 443 时客户端发的 Host 头是
    ``mcp.example.com``（默认端口不写进 Host），SDK 只认精确匹配，于是配置
    「看着完全对，却一直 421 Invalid Host header」。实测：
    ``PLATFORM_MCP_ALLOWED_HOSTS=mcp.xsai5.xyz`` 时 ``_validate_host('mcp.xsai5.xyz')
    is False``，只有带端口的才通过。反过来只放裸名又会挡掉 ``:9100`` 的直连。

    IPv6 要按方括号判端口，不能看有没有冒号：``[::1]`` 里全是冒号但没有端口。
    """
    if item == "*":
        return ["*"]
    has_port = item.rsplit("]", 1)[-1].count(":") > 0 if item.startswith("[") else ":" in item
    return [item] if has_port else [item, f"{item}:*"]


_BUILT: dict[str, object] = {}


def _build():
    """构建（并缓存）远程 MCP 子应用。未启用返回 None。

    缓存而不是每次现建：``streamable_http_app()`` 会创建 session manager 并把它
    记在 server 上，重复构建会让 lifespan 与实际在用的那个不是同一个实例。
    """
    if not _BUILT:
        from app.config import settings

        # 开关判断必须在**任何** mcp 相关 import 之前。反过来的顺序会让未启用
        # 端点的部署也在启动时 import mcp SDK，而 SDK 只在 `mcp` extra 里——默认
        # 镜像不装它，于是「关着的功能」把整个服务带崩。
        if not settings.mcp_remote_enabled:
            _BUILT["app"] = None
            _BUILT["lifespan"] = None
            return None

        try:
            from mcp.server.transport_security import TransportSecuritySettings
            # 延迟导入：mcp_server 依赖 mcp SDK，而 SDK 只在 `mcp` extra 里。
            from mcp_server.server import mcp
        except ImportError as exc:  # pragma: no cover - 取决于部署是否装 extra
            # 开了端点却缺 SDK：**不**让整个服务起不来。用户此刻更可能需要的是
            # 一个能打开的网页去关掉这个开关或看一眼原因，而不是一个连不上的服务。
            # 代价是远程端点静默缺席，所以日志必须是 error 且写清怎么修。
            logger.error(
                "远程 MCP 端点已开启（PLATFORM_MCP_REMOTE_ENABLED=true）但缺少 MCP "
                "SDK，端点未挂载：%s。请安装 extra：uv sync --extra mcp，或改用带 "
                "mcp extra 的官方镜像。其余功能不受影响。",
                exc,
            )
            _BUILT["app"] = None
            _BUILT["lifespan"] = None
            return None

        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=build_allowed_hosts(settings.mcp_allowed_hosts),
            # 远程调用方都是服务端（Claude Code / Codex / 云端 Agent），不带浏览器
            # Origin。留空即「不校验 Origin」，否则反代后面会被误杀；Host 校验才是
            # DNS rebinding 真正依赖的那一半，保留。
            allowed_origins=[],
        )

        extra_routes = _oauth_wiring(settings)

        sub = mcp.streamable_http_app(
            # 子应用内路径写成完整端点路径，配合外层精确 Route 直达、不重定向。
            # 子应用自己按这个路径注册路由，外层只把同名路径交给它。
            streamable_http_path=(settings.mcp_remote_path or "/mcp"),
            json_response=True,
            # stateless：不按 mcp-session-id 维护会话。远程端点前面常有反代、可能
            # 被轮询到不同副本，绑定会话会随机 400。这批工具本身无状态，够用。
            stateless_http=True,
            transport_security=security,
            host="0.0.0.0",
        )
        _BUILT["app"] = BearerGuard(sub)
        _BUILT["extra_routes"] = extra_routes
        _BUILT["lifespan"] = sub.router.lifespan_context
        # 一行可核对的启用日志。没有它时，「端点到底挂没挂上」只能靠猜——而
        # 最常见的事故恰恰是「开了开关但缺 MCP extra」，那时只有一条 error。
        # 这条是**成功**信号，方便部署文档里写 `docker compose logs | grep`。
        logger.info(
            "远程 MCP 端点已启用：path=%s 鉴权=%s Host 白名单=%s",
            settings.mcp_remote_path or "/mcp",
            "API Key + OAuth" if extra_routes else "仅 API Key",
            build_allowed_hosts(settings.mcp_allowed_hosts),
        )
    return _BUILT["app"]


def _session_factory():
    """要一个数据库会话（供 OAuth provider 使用）。

    **属性查找**而不是在模块顶部 ``from app.db import SessionLocal``：绑死的名字在
    测试与隔离实例上会连回默认库，表现是「同一把 Key 在 /api 下有效、在 /mcp 下
    报无效」。这个坑在本文件的 ``open_db`` 上已经踩过一次，这里刻意保持一致。
    """
    import app.db as db_mod

    return db_mod.SessionLocal()


def _oauth_wiring(settings) -> list:
    """OAuth 需要额外挂到**宿主**上的路由；未启用返回空列表。

    为什么不用 ``streamable_http_app(auth=...)``
    -------------------------------------------
    那是 SDK 1.x 的写法。当前依赖的 SDK 2.x 里 ``MCPServer.streamable_http_app()``
    **不接受** ``auth`` / ``auth_server_provider`` 参数——它只转发实例上已存的那份
    （``self.settings.auth``），而 ``MCPServer`` 在 ``mcp_server/server.py`` 里是以
    无 auth 的参数构造的。照 1.x 的写法传参会在启动时直接
    ``TypeError: unexpected keyword argument 'auth'``，整个远程端点起不来。

    更根本的一点：即便参数收得下，子应用的 ``/authorize``、``/token`` 等路由也
    仍然是**子应用内部**的路径，而宿主只挂了精确的 ``/mcp`` 一条，外部访问不到。

    所以这里用 SDK 公开的 ``create_auth_routes`` / ``create_protected_resource_routes``
    直接在宿主上建路由。好处是 PKCE 校验、client 认证、元数据生成这些仍然由 SDK
    实现（不是我们抄一遍），我们只决定它们挂在哪。

    为什么**不**传 ``token_verifier``
    --------------------------------
    给了它，SDK 就会用 ``RequireAuthMiddleware`` 包住 ``/mcp``，而那个中间件只认
    OAuth 令牌，``sk-...`` 一律判未认证。Claude Code / Codex 现在正是用 API Key
    接的，不能因为加了 OAuth 就断掉。``/mcp`` 的准入统一由 ``BearerGuard`` 负责：
    先试 API Key，失败再试 OAuth 令牌。两条通道一个入口，规则不可能漂移。
    """
    if not getattr(settings, "mcp_oauth_enabled", False):
        return []

    from urllib.parse import urlsplit

    from mcp.server.auth.routes import create_auth_routes, create_protected_resource_routes
    from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
    from pydantic import AnyHttpUrl
    from starlette.routing import Route

    from app.core import mcp_oauth

    try:
        base = mcp_oauth.issuer_url(settings)
    except RuntimeError as exc:
        # 配了开关却没配对外地址：不让整个服务起不来（用户此刻更需要能打开网页
        # 去改配置），但必须 error 级并写清怎么修，否则表现为「客户端连不上、
        # 服务端毫无日志」。
        logger.error("远程 MCP 的 OAuth 已开启但配置不完整，OAuth 未启用：%s", exc)
        return []

    parts = urlsplit(base)
    origin = f"{parts.scheme}://{parts.netloc}"

    path = (settings.mcp_remote_path or "/mcp").strip() or "/mcp"
    if not path.startswith("/"):
        path = "/" + path

    resource = f"{origin}{parts.path.rstrip('/')}{path}" if parts.path else f"{origin}{path}"

    default_scopes = [
        s.strip()
        for s in (getattr(settings, "mcp_oauth_default_scopes", "") or "").replace(";", ",").split(",")
        if s.strip()
    ] or list(mcp_oauth.DEFAULT_SCOPES)

    provider = mcp_oauth.PlatformOAuthProvider(_session_factory)

    registration = ClientRegistrationOptions(
        # 必须开：MCP 客户端（Gemini 在内）都靠自助注册拿 client_id。
        # 关掉就得由管理员手工录入每个客户端，而客户端每次接入都可能换回调端口。
        enabled=True,
        valid_scopes=list(mcp_oauth.SUPPORTED_SCOPES),
        default_scopes=default_scopes,
    )
    revocation = RevocationOptions(enabled=True)

    extra = [
        # 同意页必须挂在**宿主**的根路径上：它不属于 SDK 的 OAuth 协议面，
        # 是「人来拍板」这一步。独立部署的实例 ``SERVE_FRONTEND=false``（没有
        # SPA），所以它是一个自带样式的独立页面，见 ``app/core/mcp_oauth_page.py``。
        Route("/oauth/consent", endpoint=_ConsentApp(provider), methods=["GET", "POST"], name="mcp-oauth-consent"),
    ]
    try:
        # SDK 这几个函数签名上是 ``AnyHttpUrl``，但内部直接读 ``.scheme`` / ``.host``，
        # 传 str 会在 validate_issuer_url 里 AttributeError。这里显式转成 pydantic 类型。
        issuer_pyd = AnyHttpUrl(origin)
        resource_pyd = AnyHttpUrl(resource)
        extra.extend(
            create_auth_routes(
                provider=provider,
                issuer_url=issuer_pyd,
                client_registration_options=registration,
                revocation_options=revocation,
            )
        )
        # RFC 9728 受保护资源元数据：客户端据此知道该去哪个授权服务器换令牌。
        # 少了这一条，Gemini 这类客户端连不上——它不知道 issuer 是谁。
        extra.extend(
            create_protected_resource_routes(
                resource_url=resource_pyd,
                authorization_servers=[issuer_pyd],
                scopes_supported=list(mcp_oauth.SUPPORTED_SCOPES),
                resource_name="星算工作台",
            )
        )
    except ValueError as exc:
        # issuer 不合法（HTTP 且非回环）时 SDK 抛 ValueError。同样不让服务起不来，
        # 但必须说清是哪个配置项、为什么不行。
        logger.error(
            "远程 MCP 的 OAuth 配置不合法，OAuth 未启用：%s。"
            "PLATFORM_MCP_OAUTH_PUBLIC_BASE 必须是 HTTPS 地址"
            "（localhost / 127.0.0.1 除外，仅供本机调试）",
            exc,
        )
        return []

    logger.info(
        "远程 MCP 的 OAuth 已启用：issuer=%s resource=%s 可授予 scope=%s",
        origin,
        resource,
        list(mcp_oauth.SUPPORTED_SCOPES),
    )
    return extra


class _ConsentApp:
    """``/oauth/consent``：管理员在此确认一次授权。

    GET  渲染同意页（应用名、要的权限、用哪把 Key）
    POST 处理决定：同意 → 302 回客户端带 code；拒绝 → 302 回客户端带 error

    为什么是纯 ASGI 而不是 FastAPI 路由
    -----------------------------------
    它要在**独立实例**上可用，而那个实例没有前端产物；同时它不能依赖管理员会话
    中间件（那边的鉴权是给 SPA 用的 Bearer/Cookie 组合）。这里自己读会话 Cookie
    与 Bearer，复用 ``security.token_valid``，逻辑只有一条：**必须有管理员会话**。
    这一页是「人来拍板」的地方，匿名能通过就等于没有授权环节。
    """

    def __init__(self, provider) -> None:
        self.provider = provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        from urllib.parse import parse_qs

        from app.core import mcp_oauth_page as page

        if scope["type"] != "http":
            await send({"type": "http.response.start", "status": 404, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return

        query = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
        ticket = (query.get("t") or [""])[0]

        # ---- 管理员会话：必须已登录 ----
        logged_in = self._logged_in(scope)

        if scope["method"] == "POST":
            raw = await _read_body(receive)
            form = parse_qs(raw.decode("latin-1"))
            ticket = (form.get("t") or [ticket])[0]
            decision = (form.get("decision") or ["deny"])[0]
            api_key_id = (form.get("api_key_id") or [""])[0]
            if not logged_in:
                # 不能直接报 401 了事：用户此刻正站在同意页上，需要知道去登录、
                # 且登录后回到**这一页**继续。所以把同意页原样再渲染一遍，
                # 里面自带「去登录」提示。
                ctx = self._page_ctx(ticket, logged_in=False)
                if ctx is None:
                    status, body = page.render_error("链接已失效", "这个授权请求已过期或已被处理过。")
                    await _html(send, status, body)
                    return
                await _html(send, 401, page.render_consent(**ctx))
                return
            try:
                if decision == "approve":
                    if not api_key_id.isdigit():
                        raise ValueError("没有选择 API Key")
                    target = self.provider.approve_consent(ticket, int(api_key_id))
                else:
                    target = self.provider.deny_consent(ticket)
            except Exception as exc:  # noqa: BLE001 授权失败要给人看得懂的原因
                detail = getattr(exc, "error_description", None) or str(exc) or "授权请求已失效"
                status, body = page.render_error("授权未完成", detail)
                await _html(send, status, body)
                return
            await _html(send, 200, page.render_success(target))
            return

        ctx = self._page_ctx(ticket, logged_in=logged_in)
        if ctx is None:
            status, body = page.render_error("链接已失效", "这个授权请求已过期或已被处理过。")
            await _html(send, status, body)
            return
        await _html(send, 200, page.render_consent(**ctx))

    def _logged_in(self, scope: Scope) -> bool:
        """是否带一个有效的管理员会话（Cookie 或 Bearer）。"""
        from app.core import security

        token = ""
        for name, value in scope.get("headers") or []:
            if name == b"authorization":
                token = value.decode("latin-1").removeprefix("Bearer ").strip()
            elif name == b"cookie":
                for part in value.decode("latin-1").split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == security.SESSION_COOKIE:
                        token = v
        if not token:
            return False
        gen = open_db()
        db = next(gen)
        try:
            return bool(security.token_valid(token, db))
        except Exception:  # noqa: BLE001 会话校验失败一律当未登录
            return False
        finally:
            db.close()

    def _page_ctx(self, ticket: str, *, logged_in: bool) -> dict | None:
        """拼同意页的渲染上下文；ticket 无效返回 None。"""
        if not ticket:
            return None
        info = self.provider.load_consent(ticket)
        if info is None:
            return None

        gen = open_db()
        db = next(gen)
        try:
            from app.models import ApiKey

            # 只取展示需要的字段。**绝不**把 key_hash 或明文交给模板：
            # 这一页会被截图、会被贴进工单，任何一次疏忽都是密钥泄漏。
            rows = (
                db.query(ApiKey)
                .filter(ApiKey.enabled.is_(True))
                .order_by(ApiKey.id.desc())
                .all()
            )
            keys = [
                {"id": k.id, "name": k.name, "prefix": k.prefix, "scopes": list(k.scopes or [])}
                for k in rows
            ]
        finally:
            db.close()

        from app.config import settings

        base = (getattr(settings, "mcp_oauth_public_base", "") or "").rstrip("/")
        return {
            "request": info,
            "keys": keys,
            "scopes": info["scopes"],
            "action_url": f"{base}/oauth/consent?t={ticket}",
            "logged_in": logged_in,
            "login_url": f"{base}/#/login",
        }


async def _read_body(receive: Receive) -> bytes:
    body = b""
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        body += message.get("body", b"")
        if not message.get("more_body"):
            break
    return body


async def _html(send: Send, status: int, body: str) -> None:
    payload = body.encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"text/html; charset=utf-8"),
                (b"content-length", str(len(payload)).encode()),
                # 同意页里有一次性 ticket，不能被缓存或进历史后回放。
                (b"cache-control", b"no-store"),
                (b"x-frame-options", b"DENY"),
                (b"referrer-policy", b"no-referrer"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


def mount_remote_mcp(app) -> str | None:
    """把远程 MCP 挂到 ``app`` 上，返回实际路径；未启用返回 None。

    为什么用精确 ``Route`` 而不是 ``Mount``：两种 ``Mount`` 方案都试过，都不行。

    - ``Mount("/mcp", sub)`` + 子应用内 ``streamable_http_path="/"``：``/mcp`` 会
      被 307 重定向到 ``/mcp/``。多数 MCP 客户端不跟随 POST 的重定向，接入直接失败，
      而报错只会说「连不上」。
    - ``Mount("/", sub)`` + 子应用内 ``"/mcp"``：不重定向，但 ``Mount("/")`` 是通配
      前缀，把 ``/``、``/index.html``、``/api/*`` 全吞进 MCP 子应用，SPA 整站 404。

    精确 ``Route`` 只接住 ``/mcp`` 这一条路径，其余照常落到后面的路由（SPA 兜底）。
    ``DELETE`` 也要挂：Streamable HTTP 用 DELETE 结束会话。
    """
    from app.config import settings
    from starlette.routing import Route

    sub = _build()
    if sub is None:
        return None

    path = (settings.mcp_remote_path or "/mcp").strip() or "/mcp"
    if not path.startswith("/"):
        path = "/" + path

    app.router.routes.append(
        # endpoint 必须是**类实例**而不是函数：Starlette 的 ``Route`` 判定
        # 「ASGI 应用」看的是 ``inspect.isfunction(endpoint)``——函数一律按
        # request/response 端点处理，只传一个 ``request`` 过去，于是 ASGI 签名
        # 的函数会报 ``missing 2 required positional arguments``。包成类就走
        # ASGI 分支，原样收到 (scope, receive, send)。
        Route(path, endpoint=_AsgiApp(sub), methods=["GET", "POST", "DELETE"], name="mcp-remote")
    )
    # OAuth 的路由（同意页 + 授权/token/注册/元数据）是在宿主上**直接建**的，
    # 不在子应用里，见 ``_oauth_wiring``。这里只负责把它们挂上去。
    #
    # 顺序：``/mcp`` 之前挂。客户端先打 ``/.well-known/*`` 再访问 ``/mcp``，
    # 两条路径不重叠，但把协议面放在前面能让「/mcp 被 SPA 兜底吞掉」这类问题
    # 更容易在排错时被发现。
    for route in reversed(_BUILT.get("extra_routes") or []):
        app.router.routes.insert(0, route)
    return path


@asynccontextmanager
async def mcp_lifespan():
    """远程 MCP 子应用的生命周期；未启用时是空壳。

    必须由外层 FastAPI 转接：SDK 的 streamable-http 传输无论 stateless 与否都要
    跑一次 session manager 的 ``run()``，否则每个请求都 500
    ``Task group is not initialized``（实测，只 Mount 不接 lifespan 就是这个错）。
    """
    lifespan = _BUILT.get("lifespan")
    if lifespan is None:
        yield
        return
    async with lifespan(None):
        yield

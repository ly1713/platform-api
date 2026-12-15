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
import logging
from contextlib import asynccontextmanager

from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger("platform.mcp_remote")

# 当前请求携带的 API Key 明文。只活在一次请求里，不落任何存储、不进日志。
# 默认 None 而非空串：None 让 mcp_server 明确回退到自身环境变量（stdio 场景），
# 空串会变成「配了但为空」的含混状态。
_REQUEST_API_KEY: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mcp_request_api_key", default=None
)

# 当前进程实际监听的端口：优先取 ASGI scope["server"]（服务器填的真实绑定端口），
# 拿不到才退回 settings.port。绝不读 Host 请求头——那是调用方可控的输入，
# 反代下还是外部域名端口，拿它拼内部转发地址既不可靠也有被指向任意端口的问题。
_SELF_PORT: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mcp_self_port", default=None
)


def current_self_port() -> str | None:
    """当前 MCP 请求打到的是本进程的哪个端口；不在远程请求内时返回 None。"""
    return _SELF_PORT.get()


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
    """取当前 MCP 请求的 API Key；不在远程请求内时返回 None（stdio 场景）。"""
    return _REQUEST_API_KEY.get()


def operate_blocked_reason() -> str | None:
    """远程通道下不允许写操作时，返回一句给 agent 看的原因；允许则返回 None。

    只对**远程**通道生效（请求内没有 Key 就是 stdio，本机小进程，不管）。
    默认不允许远程写：远程写权限等于「任何拿到这把 Key 的人都能替你扫码登录、
    建采集任务」，而写操作恰恰是最需要「我在自己机器上点」的那部分。
    """
    if _REQUEST_API_KEY.get() is None:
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
    """取本进程实际监听的端口。

    首选 ASGI ``scope["server"]``（uvicorn/hypercorn 填的是真实绑定地址，例如
    ``("0.0.0.0", 9331)``），它不受任何请求头影响；缺失时退回 ``settings.port``。
    不再解析 ``Host`` 头：请求头由调用方控制，反代后还是外部端口，不可靠。
    """
    server = scope.get("server")
    if isinstance(server, (tuple, list)) and len(server) >= 2:
        try:
            port = int(server[1])
        except (TypeError, ValueError):
            port = 0
        if port > 0:
            return str(port)
    from app.config import settings

    configured = getattr(settings, "port", None)
    try:
        value = int(configured)
    except (TypeError, ValueError):
        return None
    return str(value) if value > 0 else None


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
                "缺少 API Key：请在前端「AI 接入」页创建，再以 Authorization: Bearer <key> 发送",
                challenge=True,
            )
            return

        from app.core.api_auth import authenticate_scope

        gen = open_db()
        db = next(gen)
        try:
            try:
                # 只校验 Key 本身（存在、启用、未超频），不在这里限定 scope：
                # 具体接口需要什么权限由工具背后的 /api/skills/* 与
                # /api/agent/* 按 authz 策略表判定，两处规则同源。这里只拒绝
                # 一个 scope 都没有的 Key（它什么接口都进不去）。
                from fastapi import HTTPException

                key = authenticate_scope(raw, db)
                if not [scope_name for scope_name in (key.scopes or []) if scope_name]:
                    raise HTTPException(status_code=403, detail="API Key 未授予任何 scope")
            except Exception as exc:  # noqa: BLE001 鉴权失败与 DB 故障都要变成可读拒绝
                status = getattr(exc, "status_code", 500)
                detail = getattr(exc, "detail", None) or f"鉴权失败：{type(exc).__name__}"
                if not isinstance(status, int) or status >= 500:
                    logger.warning("远程 MCP 鉴权异常：%s", exc)
                    status = 500
                await _reject(send, status, str(detail), challenge=status == 401)
                return
        finally:
            db.close()

        token = _REQUEST_API_KEY.set(raw)
        port_token = _SELF_PORT.set(_scope_port(scope))
        try:
            await self.app(scope, receive, send)
        finally:
            _SELF_PORT.reset(port_token)
            _REQUEST_API_KEY.reset(token)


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
        _BUILT["lifespan"] = sub.router.lifespan_context
    return _BUILT["app"]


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
    logger.info(
        "远程 MCP 端点已启用：%s（Host 白名单：%s）", path,
        build_allowed_hosts(settings.mcp_allowed_hosts),
    )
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

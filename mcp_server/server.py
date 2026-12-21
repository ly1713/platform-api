"""MCP Server：给 Claude Code / Codex 一键接入。

设计原则（总纲红线"API 即产品"）：MCP 工具是 HTTP API 的薄封装，
不含任何业务逻辑，全部转发到 platform-api 的 /api/skills/*，
用 API Key 鉴权。这样前端、HTTP 客户端、MCP 三条通道能力完全对等。

运行（stdio，给 Claude Code / Codex 用）：
    pip install "mcp>=2" httpx
    PLATFORM_API_BASE=http://127.0.0.1:9100 PLATFORM_API_KEY=sk-xxx \
        python -m mcp_server.server

自检（不启动 MCP，只验证配置与连通性）：
    PLATFORM_API_KEY=sk-xxx python -m mcp_server.server --self-check

工具清单与 app/api/skills.py 的路由一一对应，改一边必须改另一边（有测试守着）。
"""

import functools
import json
import os
import sys

import httpx

# MCP SDK 2.x 把 FastMCP 改名为 MCPServer；同时兼容 1.x 的 FastMCP。
try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # pragma: no cover - 兼容 mcp 1.x
    try:
        from mcp.server.fastmcp import FastMCP as _Server
    except ImportError as exc:  # pragma: no cover
        raise SystemExit(
            "需要安装 MCP SDK：pip install 'mcp>=2'\n"
            "MCP 是给 Claude Code/Codex 接入用的，普通 HTTP 客户端无需它。"
        ) from exc

# 默认指向本机后端；Claude Code / Codex 在不同机器运行时改成实际地址。
_BASE = os.environ.get("PLATFORM_API_BASE", "http://127.0.0.1:9100").rstrip("/")
_KEY = os.environ.get("PLATFORM_API_KEY", "")

mcp = _Server("xsai-platform")


def _base() -> str:
    """转发目标地址。

    远程模式下打**自己这个进程**：MCP 端点和 ``/api/skills/*`` 同在一个服务里，
    直连省一次往返。更重要的是不能用 ``PLATFORM_API_BASE`` 的默认值——那个
    ``127.0.0.1:9100`` 在远程部署里可能是另一台机、另一个实例。实测踩过：本机
    另一个开发实例占着 9100，远程工具把带本服务 Key 的请求全发给了它，回来
    只是「API Key 无效」，错误信息完全指向不了真实原因。

    端口来自 ASGI ``scope["server"]`` 记录的真实监听端口（拿不到才退回
    ``settings.port``），绝不读调用方可控的 Host 头。远程模式下问自己，
    用回环地址最稳。
    """
    try:
        from app.core.mcp_remote import current_api_key, current_self_port
    except ImportError:  # 单独跑 stdio 时没有 app 包，正常
        return _BASE
    if current_api_key() is None:
        return _BASE
    # 端口取自 ASGI scope 的真实监听端口；拿不到才退回配置默认。
    port = current_self_port()
    return f"http://127.0.0.1:{port}" if port else _BASE


def _effective_key() -> str:
    """当前通道该用的 API Key。

    两种部署方式共用这份工具定义：

    - **stdio**（本机小进程）：Key 来自 ``PLATFORM_API_KEY`` 环境变量，全程一个
      使用者，天然可信。
    - **远程 HTTP**（挂在 platform-api 的 ``/mcp``）：Key 由**每个请求**携带，
      已由 ``app.core.mcp_remote.BearerGuard`` 用和 ``/api/skills/*`` 同一套逻辑
      校验过，放在 ContextVar 里。

    远程优先：进程级环境变量在整个服务里是共享的，若它先命中，所有远程调用者都会
    以同一个身份落审计日志，等于把「谁调了什么」抹平。请求里的 Key 才是真身份。
    """
    try:
        from app.core.mcp_remote import current_api_key
    except ImportError:  # 单独跑 stdio 时没有 app 包，正常
        return _KEY
    return current_api_key() or _KEY


def _client() -> httpx.Client:
    key = _effective_key()
    if not key:
        raise RuntimeError("未配置 PLATFORM_API_KEY，请在前端「AI 接入」页创建 API Key")
    return httpx.Client(
        base_url=_base(),
        headers={"Authorization": f"Bearer {key}"},
        timeout=float(os.environ.get("PLATFORM_API_TIMEOUT", "60")),
    )


def _tool_error_cls():
    """MCP 的「业务错误」异常类：只有它能原样送到 agent 眼前。"""
    from mcp.server.mcpserver.exceptions import ToolError

    return ToolError


def _resource_error_cls():
    from mcp.server.mcpserver.exceptions import ResourceError

    return ResourceError


class BackendError(RuntimeError):
    """后端返回了非 2xx。保存已翻译好的人话，供上层决定包成哪种 MCP 错误。"""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


def _as_tool(fn):
    """把工具里的后端错误翻译成 ``ToolError``，否则 agent 看不到原因。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except BackendError as exc:
            raise _tool_error_cls()(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise _tool_error_cls()(f"连不上后端 {_base()}：{exc}") from exc

    return wrapper


def _as_resource(fn):
    """resource 版：SDK 只对 ``ResourceError`` 保留原文。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except BackendError as exc:
            raise _resource_error_cls()(str(exc)) from exc
        except ValueError as exc:
            raise _resource_error_cls()(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise _resource_error_cls()(f"连不上后端 {_base()}：{exc}") from exc

    return wrapper


def tool():
    """``@mcp.tool()`` 的替代：注册前统一包一层错误翻译。

    为什么不在 19 个工具上各加一个 ``@_as_tool``：那需要每个工具都记得写，
    新加一个忘了写就退回「Error executing tool」的哑巴错误。这里把两件事合成
    一个装饰器，注册工具时不可能漏。
    """

    def register(fn):
        return mcp.tool()(_as_tool(fn))

    return register


def _raise_for_status(resp: httpx.Response) -> None:
    """把后端的状态码变成 agent 能照着改的话。

    两个坑叠在一起，必须一起解决：

    1. httpx 自己的错误串只有 URL 和码，``{"detail": "..."}`` 里的真实原因被丢掉；
    2. MCP SDK 对「普通异常」只回 ``Error executing tool <name>``，原文留在服务端
       —— 于是 agent 越权时看到的是一句没有信息量的话，而不是「scope 不够」。

    （2）是 SDK 的既定行为：只有 ``ToolError`` / ``ResourceError`` 的文本会
    原样到达客户端，其余一律被抹成通用信息。因此这里抛 ``BackendError``，
    由 ``tool`` / ``_as_resource`` 在注册边界翻成对侧能透传的类型。
    """
    if resp.is_success:
        return
    detail = ""
    try:
        body = resp.json()
        if isinstance(body, dict):
            detail = str(body.get("detail") or body.get("message") or "")
    except ValueError:
        detail = resp.text.strip()[:300]
    # 搜索风控底座会在错误响应头里带机器可读信息；把它们拼进 agent 能看到的话，
    # 避免 agent 把「风控冷却 2 小时」当成普通失败立刻重试。
    code = resp.headers.get("X-Search-Error-Code", "").strip()
    retryable = resp.headers.get("X-Search-Retryable", "").strip().lower()
    retry_after = resp.headers.get("Retry-After", "").strip()
    extra = ""
    if code:
        extra += f" [code={code}]"
    if retryable:
        extra += f" [retryable={retryable}]"
    if retry_after:
        extra += f"；请至少等待 {retry_after} 秒后再试（Retry-After={retry_after}），不要立刻重试"

    if resp.status_code in (401, 403):
        raise BackendError(
            f"权限不足（HTTP {resp.status_code}）：{detail or '请检查 PLATFORM_API_KEY 的 scope'}",
            resp.status_code,
        )
    if resp.status_code == 404:
        raise BackendError(f"目标不存在（HTTP 404）：{detail or 'id 写错了？'}", resp.status_code)
    if resp.status_code == 409:
        raise BackendError(
            f"冲突/需要处理（HTTP 409）：{detail or '资源已被占用'}{extra}",
            resp.status_code,
        )
    if resp.status_code == 429:
        raise BackendError(
            f"请求被限流（HTTP 429）：{detail or '请稍后再试'}{extra}",
            resp.status_code,
        )
    if resp.status_code == 503:
        raise BackendError(
            f"平台暂不可用/风控冷却中（HTTP 503）：{detail or '请稍后再试'}{extra}",
            resp.status_code,
        )
    if resp.status_code == 504:
        raise BackendError(
            f"上游搜索超时（HTTP 504）：{detail or '请稍后重试'}{extra}",
            resp.status_code,
        )
    raise BackendError(
        f"后端返回 HTTP {resp.status_code}：{detail or resp.text[:200]}{extra}",
        resp.status_code,
    )


def _get(path: str, **params):
    with _client() as c:
        resp = c.get(path, params={k: v for k, v in params.items() if v is not None})
        _raise_for_status(resp)
        return resp.json()


def _get_text(path: str, **params) -> str:
    """读纯文本端点（如 ``/api/agent/contract``）。

    单独一个函数而不是让 ``_get`` 猜：契约端点返回 ``text/plain``，无条件
    ``.json()`` 会抛 ``JSONDecodeError``，而 MCP 把异常包成
    "Error reading resource" —— 真实原因（「这不是 JSON」）在客户端完全看不到。
    """
    with _client() as c:
        resp = c.get(path, params={k: v for k, v in params.items() if v is not None})
        _raise_for_status(resp)
        return resp.text


def _post(path: str, body: dict | None = None, params: dict | None = None, *, remote_ok: str = ""):
    # 写操作唯一的出口就在这里（43 个工具里所有写都走 _post）。把远程写开关
    # 做在这一层，新增工具不可能漏——放到工具定义里就会漏。
    #
    # ``remote_ok``：远程通道下也**应当**允许的写，值为允许它的理由（必须写理由，
    # 逼下一个人先想清楚爆炸半径）。默认空字符串＝照旧拦，仍然是 fail-closed。
    #
    # 为什么不能只按 HTTP 动词判：``POST`` 在 MCP 工具面里既表示「改账号/建任务/
    # 删素材」（真写，远程必须拦），也表示两件**远程恰恰该做**的事——
    #   * ``/api/skills/assets/export`` 是纯读取，只是用 POST 传 id 列表；
    #   * ``/api/agent/breakdown/{id}/claim|report|release`` 是外部 agent 的本职
    #     工作，由独立的 ``breakdown`` scope 管，与账号无关。
    # 按动词一刀切会让「远程 + 外部拆解」这条设计好的链路在远程通道上完全不可用
    # ——而 Docker/NAS 用户只有远程这一条通道，等于外置拆解对他们整体失效。
    try:
        from app.core.mcp_remote import operate_blocked_reason
    except ImportError:  # 单独跑 stdio 时没有 app 包
        pass
    else:
        blocked = operate_blocked_reason()
        if blocked and not remote_ok:
            raise BackendError(blocked, 403)
    with _client() as c:
        resp = c.post(path, json=body, params={k: v for k, v in (params or {}).items() if v is not None})
        _raise_for_status(resp)
        return resp.json()


def _envelope(path: str, **params) -> dict:
    """读「返回列表」的端点，包成 ``{"items": [...], "count": n}``。

    存在的唯一原因是 MCP SDK 的一个坑：工具返回**裸 list** 时，SDK 逐个元素
    转内容块，空 list 就转出**零个内容块**。客户端拿到 ``content: []`` 的成功
    响应，无法区分「确实没有数据」和「工具出错了」——agent 会卡在这里反复重试。

    ``{"count": 0}`` 是有内容的，语义也明确。``count`` 用后端返回的条数，
    不重算：将来端点加了分页，这里给的就该是「本页几条」。

    只用于 ``@tool()``；resource 的读者是模型，返回裸文本更自然。
    """
    rows = _get(path, **params)
    if isinstance(rows, list):
        return {"items": rows, "count": len(rows)}
    return rows


# ---------- 账号 ----------
@tool()
def list_accounts() -> dict:
    """列出所有平台账号及其登录态（在线/掉线/异常）。"""
    # 返回 {"items": [...], "count": n} 而不是裸 list：MCP SDK 把空 list 转成
    # **零个内容块**（``_convert_to_content([]) == []``），agent 收到的是「成功但
    # 什么都没有」，分不清「真的没有账号」和「工具坏了」。包一层就有内容了。
    return _envelope("/api/skills/accounts")


@tool()
def check_account(account_id: int) -> dict:
    """对指定账号立即做一次登录态体检。"""
    return _post(f"/api/skills/accounts/{account_id}/check", {})


@tool()
def start_qr_login(platform: str, account_id: int | None = None) -> dict:
    """发起扫码登录，返回二维码图片(base64)和 session_id。
    platform: bilibili / kuaishou / zhihu / douyin / xhs（支持扫码的才可）。
    返回后用 poll_qr_login 轮询状态。"""
    return _post("/api/skills/accounts/qr-login", None, params={"platform": platform, "account_id": account_id})


@tool()
def poll_qr_login(session_id: str) -> dict:
    """轮询扫码状态：pending/scanned/success/expired。success 后账号自动入库。"""
    return _get(f"/api/skills/accounts/qr-login/{session_id}")


@tool()
def update_cookie(
    platform: str,
    cookie: str,
    display_name: str = "",
    account_id: int | None = None,
    external_id: str = "",
) -> dict:
    """手动用 Cookie 录入/更新账号；同平台多账号时必须指定 account_id 或 external_id。"""
    return _post(
        "/api/skills/accounts/cookie",
        {
            "platform": platform,
            "cookie": cookie,
            "display_name": display_name,
            "account_id": account_id,
            "external_id": external_id,
        },
    )


# ---------- 采集/同步 ----------
@tool()
def search_platform(
    platform: str,
    keyword: str,
    sort: str = "popular",
    limit: int = 20,
    account_id: int = 0,
) -> dict:
    """试搜平台关键词，**直接把搜索结果返回给你**（标题/链接/作者/播放点赞）。

    这是「平台上有什么」的入口，与 `search_assets`（搜素材库已有内容）完全不同。
    纯读：不落库、不建采集任务、不触发任何下载，所以可以放心先搜后决定。

    platform: bilibili / douyin / xhs / kuaishou / zhihu
    sort: popular（最热）或 latest（最新）
    account_id: 0 表示自动选一个在线账号；搜哪个平台就必须有该平台的登录账号

    每条结果带 author_id、author_name 以及 followed（当前账号是否已关注该作者）；
    想把结果里的博主加入关注/追更，把 platform + author_id + author_name 传给 follow_creator。
    """
    return _get(
        "/api/skills/crawl-tasks/search",
        platform=platform,
        keyword=keyword,
        sort=sort,
        limit=limit,
        account_id=account_id or None,
    )


@tool()
def list_crawled_contents(
    task_id: int = 0,
    platform: str = "",
    keyword: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """列出**已采集入库**的内容，有没有素材行都能查到。

    补 `search_assets` 的盲区：那边是素材库视图（必须有 media_asset 行），
    `to_candidate=false` 抓进来的内容一条都看不到。想知道"某个采集任务到底抓到了
    什么"，用 `list_crawl_runs` 拿 fetched/added 数字，再用这个拿具体内容。

    task_id: 0 表示不限任务；传 task_id 可回溯该任务抓到的全部内容
    """
    return _get(
        "/api/skills/crawl-tasks/contents",
        task_id=task_id or None,
        platform=platform or None,
        keyword=keyword or None,
        limit=limit,
        offset=offset,
    )


@tool()
def create_crawl_task(
    platform: str,
    keyword: str,
    sort: str = "popular",
    limit_per_run: int = 50,
    interval_minutes: int = 1440,
    comment_mode: str = "off",
    account_id: int = 0,
    min_play: int = 0,
    to_candidate: bool = True,
    enabled: bool = True,
) -> dict:
    """创建关键词采集任务。account_id=0 表示自动轮换；指定则固定用该账号。"""
    return _post("/api/skills/crawl-tasks", {
        "platform": platform,
        "keyword": keyword,
        "sort": sort,
        "limit_per_run": limit_per_run,
        "interval_minutes": interval_minutes,
        "comment_mode": comment_mode,
        "account_id": account_id or None,
        "min_play": min_play,
        "to_candidate": to_candidate,
        "enabled": enabled,
    })


@tool()
def list_crawl_tasks() -> dict:
    """列出所有关键词采集任务及状态。"""
    return _envelope("/api/skills/crawl-tasks")


@tool()
def run_crawl_task(task_id: int) -> dict:
    """立即触发一个已有的关键词采集任务执行，返回 job_id。"""
    return _post(f"/api/skills/crawl-tasks/{task_id}/run", {})


@tool()
def list_subscriptions(
    platform: str = "",
    account_id: int = 0,
    source_type: str = "",
    enabled: bool | None = None,
) -> list:
    """列出所有订阅源（收藏夹/点赞/合集/关注）及其同步状态。
    返回的 id 可直接传给 trigger_sync 触发同步。"""
    return _get(
        "/api/skills/subscriptions",
        platform=platform or None,
        account_id=account_id or None,
        source_type=source_type or None,
        enabled=enabled,
    )


@tool()
def trigger_sync(subscription_id: int) -> dict:
    """手动触发一个订阅源（收藏夹/关注博主）的同步，返回 job_id。"""
    return _post(f"/api/skills/subscriptions/{subscription_id}/sync", {})


@tool()
def list_followed_creators(platform: str = "", account_id: int = 0) -> dict:
    """列出已关注的博主及同步状态（platform: bilibili / douyin / xhs / zhihu）。
    返回的 id 可直接传给 trigger_sync 触发该博主同步。"""
    params = {}
    if platform:
        params["platform"] = platform
    if account_id:
        params["account_id"] = account_id
    return _envelope("/api/skills/followed-creators", **params)


@tool()
def follow_creator(
    platform: str,
    author_id: str,
    author_name: str = "",
    account_id: int = 0,
    sync_videos: bool = False,
) -> dict:
    """把平台上的一个博主加入关注/追更列表（通常直接传 search_platform 的返回）。

    platform: bilibili / douyin / xhs / zhihu（快手暂不支持按博主关注）
    author_id: 搜索结果里的 author_id
    author_name: 搜索结果里的 author_name，仅用于显示
    account_id: 0 = 自动使用该平台一个可用账号；也可传 search_platform 返回的 account_id
    sync_videos: false（默认）= 只建立关注关系；true = 同时开启视频同步并下载

    幂等：已关注时复用同一行；归档过的会恢复关注。返回的 id 可直接传给 trigger_sync。
    """
    body = {
        "platform": platform,
        "author_id": author_id,
        "author_name": author_name,
        "sync_videos": sync_videos,
    }
    if account_id:
        body["account_id"] = account_id
    return _post("/api/skills/followed-creators", body)


# ---------- 素材/转录/分析/加工 ----------
@tool()
def search_assets(
    platform: str = "",
    keyword: str = "",
    account_id: int = 0,
    author_id: str = "",
    category: str = "",
    content_type: str = "",
    download_status: str = "",
    transcribe_status: str = "",
    analyze_status: str = "",
    sort: str = "latest",
    limit: int = 20,
    offset: int = 0,
) -> dict:
    """搜索素材库内容（支持平台/关键词/账号/作者/分类/类型/加工状态筛选、排序与分页）。
    sort: latest / published_at / synced_at / like_count。

    返回 ``{"items": [...], "count": n}`` 而不是裸 list：MCP SDK 把裸 list
    逐个元素转内容块，空 list 会转出零个内容块，客户端分不清「没数据」和「出错」。
    """
    return _envelope(
        "/api/skills/assets",
        platform=platform or None,
        keyword=keyword or None,
        account_id=account_id or None,
        author_id=author_id or None,
        category=category or None,
        content_type=content_type or None,
        download_status=download_status or None,
        transcribe_status=transcribe_status or None,
        analyze_status=analyze_status or None,
        sort=sort,
        limit=limit,
        offset=offset,
    )


@tool()
def semantic_search_assets(
    query: str,
    platform: str = "",
    account_id: int = 0,
    category: str = "",
    content_type: str = "",
    transcribe_status: str = "",
    top_k: int = 20,
) -> dict:
    """按**意思**搜索素材库：说「露营踩坑」能搜到讲装备翻车的视频，不需要标题里出现这些字。

    与 `search_assets`（标题字面匹配）互补：这条靠嵌入模型把每条素材的文字
    （标题 + 转录）压成向量，按余弦相似度找最近的；配了重排模型会再读一遍重新
    打分。筛选条件与 `search_assets` 同义——先收窄，再按意思排。

    前置条件是「模型接入 → 工作分配」里配好嵌入模型、且素材建过索引。没配时会
    返回 409 并说明去哪配——那是**用户的选择**，不是错误，不要当故障重试。

    返回的每条都是和列表页一样的完整素材卡片，另带 `score`（相关度，越大越像）
    与 `source_text_chars`（这条向量覆盖了多少字）。
    """
    return _get(
        "/api/skills/semantic-search",
        query=query,
        platform=platform or None,
        account_id=account_id or None,
        category=category or None,
        content_type=content_type or None,
        transcribe_status=transcribe_status or None,
        top_k=top_k,
    )


@tool()
def get_asset_detail(asset_id: int) -> dict:
    """获取单条素材详情（元数据、互动指标、状态、转录与 AI 摘要/标签）。"""
    return _get(f"/api/skills/assets/{asset_id}")


@tool()
def get_transcript(asset_id: int) -> dict:
    """获取某素材的转录文本（分段+全文）。"""
    return _get(f"/api/skills/assets/{asset_id}/transcript")


@tool()
def get_article(asset_id: int) -> dict:
    """读取文章类素材（如微信公众号文章）的清洗后正文与元数据。"""
    return _get(f"/api/skills/assets/{asset_id}/article")


@tool()
def get_asset_comments(asset_id: int, limit: int = 50, offset: int = 0) -> dict:
    """分页读取素材的热门评论（按点赞数倒序）。

    返回**与其它列表工具一致**的 ``{"items": [...], "count": n, "total": n}``。

    后端这个端点原本叫 ``comments`` / ``total``，与 ``search_assets`` /
    ``list_accounts`` 等返回的 ``items`` / ``count`` 不一致。对人不算事，对 agent
    是硬伤：它读过的列表工具都长 ``items``，于是照着读 ``data["items"]`` 得到空，
    结论变成「这条视频没有评论」——而真实原因是字段名不匹配，且**不报错**。
    实测就是这么错过一次（验收脚本按 ``items`` 读，5 条评论读成 0 条）。

    不直接改后端契约：``web/src`` 的素材详情页按 ``comments`` 渲染，改字段是
    破坏性变更。在工具边界做一次归一化，两边的读者都满足。
    """
    data = _get(f"/api/skills/assets/{asset_id}/comments", limit=limit, offset=offset)
    if not isinstance(data, dict):
        return data
    items = data.get("comments") or data.get("items") or []
    return {
        "items": items,
        # ``count`` 与其它列表工具一致 = 本页条数；``total`` 保留后端给的总数，
        # 分页时需要它，抹掉会让「还有多少」无法判断。
        "count": len(items),
        "total": data.get("total", len(items)),
        "offset": offset,
    }


@tool()
def get_breakdown(asset_id: int) -> dict:
    """查询某素材的爆款拆解报告（未完成时返回当前状态、认领信息与执行器模式）。"""
    return _get(f"/api/skills/assets/{asset_id}/breakdown")


@tool()
def get_understanding(asset_id: int) -> dict:
    """查询某素材的高级档视频理解结果（分类、维度、时间轴、关键片段）。"""
    return _get(f"/api/skills/assets/{asset_id}/understanding")


@tool()
def process_asset(
    asset_id: int,
    action: str,
    force: bool = False,
    force_category: str = "",
    use_cover: bool | None = None,
) -> dict:
    """触发素材加工任务。
    action: download（下载）/ transcribe（转录）/ analyze（AI摘要标签）/
            understand（高级档视频理解）/ breakdown（爆款拆解）。"""
    body: dict = {"action": action, "force": force}
    if force_category:
        body["force_category"] = force_category
    if use_cover is not None:
        body["use_cover"] = use_cover
    return _post(f"/api/skills/assets/{asset_id}/process", body)


@tool()
def delete_asset(asset_id: int, confirm: bool = False, reason: str = "") -> dict:
    """软删除指定素材（由 worker 异步清理本地文件）。必须显式传 confirm=True 才会执行。"""
    return _post(
        f"/api/skills/assets/{asset_id}/delete",
        {"confirm": confirm, "reason": reason},
    )


@tool()
def get_analytics() -> dict:
    """获取数据看板摘要（账号、任务、热门内容）。"""
    return _get("/api/skills/analytics")


@tool()
def export_assets(asset_ids: list[int], format: str = "md") -> dict:
    """把素材导出成文档。

    format:
      * ``md``（默认）：标题 / 摘要 / 标签 / 转录全文——作品档案；
      * ``json``：同上，机器可读；
      * ``breakdown``：**互动数据 + 爆款拆解结论 + 评论依据**的完整分析报告。
        做完拆解后要「落成文档」用这个——``md`` 里没有拆解结论。
    """
    if format not in ("md", "json", "breakdown"):
        raise BackendError(
            f"不支持的 format: {format}；可选 md / json / breakdown", 422
        )
    return _post(
        "/api/skills/assets/export",
        {"asset_ids": asset_ids, "format": format},
        # 只是用 POST 传 id 列表，不改任何状态；远程必须能用——「把视频数据落成
        # 文档」正是远程 agent 的核心诉求，拦掉它等于让这条链在远程断掉。
        remote_ok="导出是纯读取，只借 POST 传 id 列表，不修改任何状态",
    )


@tool()
def import_article(url: str) -> dict:
    """导入单篇微信公众号文章到素材库（mp.weixin.qq.com/s... 链接）。"""
    return _post("/api/skills/import-article", {"url": url})


# ---------- 处理队列 ----------
@tool()
def list_jobs(
    status: str = "",
    job_type: str = "",
    limit: int = 50,
    offset: int = 0,
) -> list:
    """列出处理队列中的任务（可按 status=queued/running/done/failed 和 job_type 筛选）。"""
    return _get(
        "/api/skills/jobs",
        status=status or None,
        job_type=job_type or None,
        limit=limit,
        offset=offset,
    )


@tool()
def get_job(job_id: int, include_logs: bool = False, log_limit: int = 100) -> dict:
    """查看单条队列任务的进度与错误信息；include_logs=True 时附带执行日志。"""
    return _get(
        f"/api/skills/jobs/{job_id}",
        include_logs=include_logs,
        log_limit=log_limit,
    )


@tool()
def retry_job(job_id: int) -> dict:
    """重试一条失败的处理队列任务。"""
    return _post(f"/api/skills/jobs/{job_id}/retry", {})


# ---------- 采集管理 / 关注与同步开关 / 深度分析 ----------
@tool()
def update_crawl_task(
    task_id: int,
    enabled: bool | None = None,
    keyword: str | None = None,
    sort: str | None = None,
    limit_per_run: int | None = None,
    interval_minutes: int | None = None,
    comment_mode: str | None = None,
    min_play: int | None = None,
    to_candidate: bool | None = None,
    account_id: int | None = None,
    platform: str | None = None,
) -> dict:
    """局部编辑或启停一个关键词采集任务（仅传需要修改的字段）。"""
    body = {
        k: v
        for k, v in {
            "enabled": enabled,
            "keyword": keyword,
            "sort": sort,
            "limit_per_run": limit_per_run,
            "interval_minutes": interval_minutes,
            "comment_mode": comment_mode,
            "min_play": min_play,
            "to_candidate": to_candidate,
            "account_id": account_id,
            "platform": platform,
        }.items()
        if v is not None
    }
    return _post(f"/api/skills/crawl-tasks/{task_id}/update", body)


@tool()
def delete_crawl_task(task_id: int, confirm: bool = False) -> dict:
    """删除一个关键词采集任务。必须显式传 confirm=True 才会执行。"""
    return _post(f"/api/skills/crawl-tasks/{task_id}/delete", {"confirm": confirm})


@tool()
def list_crawl_runs(task_id: int, limit: int = 20) -> list:
    """查看某个关键词采集任务的历次运行记录（抓取数、新增数、状态、报错）。"""
    return _get(f"/api/skills/crawl-tasks/{task_id}/runs", limit=limit)


@tool()
def refresh_followed_creators(account_id: int, force: bool = False) -> dict:
    """从平台刷新指定账号的关注博主列表（默认走 6h 缓存，受风控冷却保护）。"""
    return _post("/api/skills/followed-creators/refresh", {"account_id": account_id, "force": force})


@tool()
def update_followed_creator(
    fc_id: int,
    sync_enabled: bool | None = None,
    sync_videos: bool | None = None,
    full_sync: bool | None = None,
) -> dict:
    """切换单个关注博主的跟踪状态、视频同步开关或全量同步开关。"""
    body = {
        k: v
        for k, v in {
            "sync_enabled": sync_enabled,
            "sync_videos": sync_videos,
            "full_sync": full_sync,
        }.items()
        if v is not None
    }
    return _post(f"/api/skills/followed-creators/{fc_id}/update", body)


@tool()
def list_sync_switches(account_id: int) -> dict:
    """查看账号总开关（沉默期）以及收藏/稍后再看/关注列表的同步开关状态。"""
    return _get(f"/api/skills/accounts/{account_id}/sync-switches")


@tool()
def update_sync_switch(
    account_id: int,
    key: str,
    enabled: bool,
    only_new: bool | None = None,
) -> dict:
    """切换账号级同步开关。key: account（账号沉默期总开关）/ favorite / watch_later / creator。"""
    body: dict = {"key": key, "enabled": enabled}
    if only_new is not None:
        body["only_new"] = only_new
    return _post(f"/api/skills/accounts/{account_id}/sync-switches", body)


@tool()
def get_creator_analytics(limit: int = 20, account_id: int = 0) -> list:
    """查看作者维度内容量与粉丝排行榜。"""
    return _get("/api/skills/analytics/creators", limit=limit, account_id=account_id or None)


@tool()
def get_keyword_analytics(limit: int = 20) -> list:
    """查看各关键词采集任务的累计产出排行。"""
    return _get("/api/skills/analytics/keywords", limit=limit)


@tool()
def get_content_trend(content_id: int) -> list:
    """查看单条内容的历史互动指标（播放/点赞/评论/收藏/分享）变化趋势。"""
    return _get(f"/api/skills/analytics/content/{content_id}/trend")


@tool()
def get_creator_report(author_id: str, platform: str = "") -> dict:
    """获取单个对标博主的内容策略深度报告（概览/发布节奏/Top/爆款规律/内容支柱/对标基准/缺口）。"""
    return _get(f"/api/skills/analytics/creator/{author_id}/report", platform=platform or None)


@tool()
def list_creator_distill_runs(
    platform: str = "", author_id: str = "", track: str = "", limit: int = 20
) -> dict:
    """列出博主蒸馏运行记录（可按平台/博主/轨道筛选），看哪些博主已有蒸馏报告。"""
    return _get(
        "/api/skills/creator-distill/runs",
        platform=platform or None,
        author_id=author_id or None,
        track=track or None,
        limit=limit,
    )


@tool()
def get_creator_distill_report(run_id: int, include_markdown: bool = False) -> dict:
    """读取博主蒸馏报告：结构化方法论、证据校验、语料覆盖；include_markdown=true 附带 Markdown。"""
    return _get(
        f"/api/skills/creator-distill/runs/{run_id}",
        include_markdown=include_markdown,
    )


@tool()
def refresh_asset_metrics(asset_id: int) -> dict:
    """入队刷新单条素材的最新互动指标（播放/点赞/评论/收藏/分享），返回 job_id。"""
    return _post(f"/api/skills/assets/{asset_id}/refresh-metrics", {})


# 认领 / 回传 / 放弃在远程通道下**必须**可用：这三条是「平台把拆解外移给外部
# agent」的协议本体。拦掉它们，远程通道就只剩只读，外置拆解对 Docker/NAS 用户
# 整体失效——而他们恰恰只有远程这一条通道。
#
# 为什么这不违反「远程默认只读」：这三条 API 用的是独立的 ``breakdown`` scope
# （见 app/api/agent_breakdown.py 的 WRITE_SCOPES），管的是「素材的拆解结论」，
# 不碰账号登录态、Cookie、采集任务。真正危险的写（扫码登录 / 改 Cookie / 删素材）
# 仍然被 PLATFORM_MCP_REMOTE_ALLOW_OPERATE 拦着，一个都没放开。
_BREAKDOWN_REMOTE_OK = (
    "外部拆解认领/回传属于 breakdown scope 的协议本体，不涉及账号登录态与采集任务"
)


# ---------- 爆款拆解（外移给外部 agent；走 /api/agent/*） ----------
#
# 这一组是「平台当服务端、外部 agent 当执行方」的入口。设计要点：
# - 工具是**薄封装**（同上面全部工具），业务在 services/breakdown_*.py；
# - 料包自带全部规则（判据表/证据话术/硬性规则/自定义提示词），agent 不必
#   再调一次接口猜「还有什么约束」；
# - 回传必须带 claim 时拿到的 lease_token，否则 409（防止 A 的迟到结果覆盖 B 的）；
# - 规则另有 resource 形态（见下），不占工具定义的上下文预算。


@tool()
def list_pending_breakdowns(limit: int = 10) -> dict:
    """列出等着外部处理的爆款拆解任务（未认领或租约已过期）。"""
    return _get("/api/agent/breakdown/pending", limit=limit)


@tool()
def get_breakdown_packet(
    asset_id: int,
    max_chars: int | None = None,
    comment_limit: int | None = None,
) -> dict:
    """取一条素材的完整拆解料包（含规则），不建租约。

    只看料不接活时用这个；要接活请用 claim_breakdown，它同时返回租约。
    """
    params = {}
    if max_chars is not None:
        params["max_chars"] = max_chars
    if comment_limit is not None:
        params["comment_limit"] = comment_limit
    return _get(f"/api/agent/breakdown/{asset_id}/packet", **params)


@tool()
def claim_breakdown(asset_id: int, agent_name: str = "", max_chars: int | None = None) -> dict:
    """认领一条素材：返回 lease_token + 完整料包。

    同一 agent 在租约内重复调用返回同一个 token（幂等）；被别人持有的素材会
    返回 409 并说明剩余分钟数。
    """
    params = {"agent_name": agent_name or None, "max_chars": max_chars}
    return _post(
        f"/api/agent/breakdown/{asset_id}/claim",
        params=params,
        remote_ok=_BREAKDOWN_REMOTE_OK,
    )


@tool()
def submit_breakdown_report(
    asset_id: int,
    lease_token: str,
    report: dict,
    model: str = "",
    usage: dict | None = None,
) -> dict:
    """回传拆解报告。report 结构见 resource ``breakdown://contract``。

    校验失败返回 422 并逐条说明原因（可直接据此修改后重传）；
    部分判据命中被丢弃不报错，会在 ``dropped_entries`` 里列出原因。
    """
    return _post(
        f"/api/agent/breakdown/{asset_id}/report",
        {
            "lease_token": lease_token,
            "report": report,
            "model": model,
            "usage": usage or {},
        },
        remote_ok=_BREAKDOWN_REMOTE_OK,
    )


@tool()
def release_breakdown(asset_id: int, lease_token: str, reason: str = "") -> dict:
    """放弃认领，把素材还回队列（次数保留）。"""
    return _post(
        f"/api/agent/breakdown/{asset_id}/release",
        {"lease_token": lease_token, "reason": reason},
        remote_ok=_BREAKDOWN_REMOTE_OK,
    )


# ---------- 视频理解（外移给外部 agent） ----------
#
# 与拆解同一套协议，多两件材料：料包里带**短时签名的视频地址**（外部自己下载），
# 以及一份可直接喂给模型的 ``prompt``（与内部提示词同源）。
#
# 为什么要给 prompt 而不只说「按维度作答」：外部 agent 的模型能力千差万别，
# 让它自己拼提示词，产出的字段结构与平台内部链路就永远对不上；给了 prompt，
# 两条路径的输出在契约层才能收敛到同一份校验。
_UNDERSTAND_REMOTE_OK = (
    "外部视频理解认领/回传属于 understand scope 的协议本体，不涉及账号登录态与采集任务"
)


@tool()
def list_pending_understanding(limit: int = 10) -> dict:
    """列出等着外部视频理解的素材（未认领或租约已过期）。"""
    return _get("/api/agent/understanding/pending", limit=limit)


@tool()
def get_understanding_packet(asset_id: int, max_chars: int | None = None) -> dict:
    """取一条素材的理解料包（含提示词与签名视频地址），不建租约。

    只看料不接活时用这个。料包里的 ``media.download_path`` 是相对路径，拼上你配置的
    base_url 用普通 HTTP GET 下载即可（**不要**带 Authorization 头，链接只认签名）。
    链接 15 分钟过期，过期后调 get_understanding_media 重签，不必重取整份料包。
    """
    return _get(
        f"/api/agent/understanding/{asset_id}/packet",
        max_chars=max_chars,
    )


@tool()
def get_understanding_media(asset_id: int) -> dict:
    """重新签发一条素材的视频下载地址（料包里的链接过期时用）。"""
    return _post(f"/api/agent/understanding/{asset_id}/media")


@tool()
def claim_understanding(asset_id: int, agent_name: str = "", max_chars: int | None = None) -> dict:
    """认领一条素材：返回 lease_token + 完整料包（含提示词与视频地址）。

    同一 agent 在租约内重复调用返回同一个 token（幂等）；被别人持有的素材返回 409
    并说明剩余分钟数。租约默认 30 分钟。
    """
    params = {"agent_name": agent_name or None, "max_chars": max_chars}
    return _post(
        f"/api/agent/understanding/{asset_id}/claim",
        params=params,
        remote_ok=_UNDERSTAND_REMOTE_OK,
    )


@tool()
def submit_understanding_report(
    asset_id: int,
    lease_token: str,
    result: dict,
    reported_category: str = "",
    model: str = "",
    usage: dict | None = None,
) -> dict:
    """回传视频理解结果。result 结构见 resource ``understand://contract``。

    校验失败返回 422 并逐条说明原因；个别非法条目只会被丢弃，列在 ``dropped_entries``
    里，不影响整体入库。``reported_category`` 可选：你看完视频认为类型判错时填，
    平台会据此修正内容类型（不填则保持不变）。
    """
    return _post(
        f"/api/agent/understanding/{asset_id}/report",
        {
            "lease_token": lease_token,
            "result": result,
            "reported_category": reported_category,
            "model": model,
            "usage": usage or {},
        },
        remote_ok=_UNDERSTAND_REMOTE_OK,
    )


@tool()
def release_understanding(asset_id: int, lease_token: str, reason: str = "") -> dict:
    """放弃认领，把素材还回队列（次数保留）。"""
    return _post(
        f"/api/agent/understanding/{asset_id}/release",
        {"lease_token": lease_token, "reason": reason},
        remote_ok=_UNDERSTAND_REMOTE_OK,
    )


# ---------- resources（规则不占工具上下文） ----------


@mcp.resource("breakdown://contract")
@_as_resource
def breakdown_contract_resource() -> str:
    """拆解报告输出契约：字段、类型、样例、硬性规则、契约版本。

    文本由后端渲染（单一真相在 ``app/core/breakdown_contract.py``），这里**不复制**
    字段表：复制就是第三份手写副本，改了源码忘了改这里时，agent 会照着过期契约
    生产报告，而失败原因看起来像它自己不守格式。
    """
    return _get_text("/api/agent/contract")


@mcp.resource("breakdown://rules/hook-criteria")
@_as_resource
def breakdown_criteria_resource() -> str:
    """当前生效的爆点判据表（用户在设置页可改，以平台为准）。"""
    # 端点给的是 {criteria, max_matches, text}；这里只取渲染好的 text。
    # resource 的读者是模型，它要的是能直接照抄的判据表，不是包一层的 JSON。
    # 兜底别省：端点瘦身过的话 `["text"]` 会 KeyError，而 ResourceError 只会
    # 显示成一句无信息量的话，所以缺字段时退回整包 JSON，至少还有内容。
    data = _get("/api/agent/hook-criteria")
    if isinstance(data, dict) and isinstance(data.get("text"), str):
        return data["text"]
    return json.dumps(data, ensure_ascii=False)


@mcp.resource("breakdown://packet/{asset_id}")
@_as_resource
def breakdown_packet_resource(asset_id: str) -> str:
    """一条素材的完整料包全文（料包大时直接读，不塞进对话上下文）。"""
    try:
        asset = int(asset_id)
    except ValueError as exc:
        # 模板 resource 的 asset_id 来自 URI，是字符串。写错时给出人话，
        # 否则会以 ValueError 冒到 SDK，变回无信息量的通用错误。
        raise ValueError(f"asset_id 必须是整数，收到 {asset_id!r}") from exc
    return json.dumps(
        _get(f"/api/agent/breakdown/{asset}/packet"), ensure_ascii=False, indent=2
    )


@mcp.resource("understand://contract")
@_as_resource
def understand_contract_resource() -> str:
    """视频理解输出契约：字段、类型、样例、硬性规则、契约版本。

    与拆解契约同一判断：文本由后端渲染（单一真相在 ``app/core/understand_contract.py``），
    这里不复制字段表。
    """
    return _get_text("/api/agent/understanding/contract")


@mcp.resource("understand://packet/{asset_id}")
@_as_resource
def understand_packet_resource(asset_id: str) -> str:
    """一条素材的理解料包全文（含提示词、维度定义与视频下载地址）。"""
    try:
        asset = int(asset_id)
    except ValueError as exc:
        raise ValueError(f"asset_id 必须是整数，收到 {asset_id!r}") from exc
    return json.dumps(
        _get(f"/api/agent/understanding/{asset}/packet"), ensure_ascii=False, indent=2
    )


def _self_check() -> None:
    """不启动 MCP transport，只验证接入链路是否真的通。

    验三件事，缺一件都算没接通：

    1. 工具真的注册上了（数量 + 清单）；
    2. **工具通道**读得回数据（列一次账号）；
    3. **resource 通道**读得出内容——这一条是 2026-11-29 那个缺陷留下的教训：
       当时自检只数工具、只列账号，三个 resource 全废也照样打勾。
       带模板的 resource（``breakdown://packet/{id}``）需要真实 asset_id，跳过。
    """
    print("MCP server : xsai-platform")
    print(f"API base   : {_base()}")
    key = _effective_key()
    print(f"API key    : {'已配置 ' + key[:10] + '…' if key else '❌ 未配置 PLATFORM_API_KEY'}")
    tools = sorted(t.name for t in mcp._tool_manager.list_tools())
    print(f"工具数      : {len(tools)}")
    if not key:
        raise SystemExit("先在前端「AI 接入」页创建 API Key，再设 PLATFORM_API_KEY")

    try:
        accounts = _get("/api/skills/accounts")
    except BackendError as exc:
        raise SystemExit(f"❌ 工具通道不通：{exc}") from exc
    except httpx.HTTPError as exc:
        raise SystemExit(f"❌ 连不上后端 {_base()}：{exc}") from exc
    print(f"✅ 工具通道连通，当前账号数：{len(accounts)}")

    # 直接调 resource 函数，等于验证「客户端读 resource 时走的那条路」。
    try:
        contract_chars = len(breakdown_contract_resource())
        criteria_chars = len(breakdown_criteria_resource())
    except Exception as exc:  # noqa: BLE001 resource 全挂时仍要看得到清单
        raise SystemExit(f"❌ resource 通道不通：{exc}") from exc
    print(f"✅ resource 通道连通：contract {contract_chars} 字符，判据表 {criteria_chars} 字符")

    print("工具清单：")
    for name in tools:
        print(f"  - {name}")
    templates = sorted(t.uri_template for t in mcp._resource_manager.list_templates())
    print("resource 清单：")
    for uri in sorted(mcp._resource_manager._resources):
        print(f"  - {uri}")
    for uri in templates:
        print(f"  - {uri}（模板，需真实 asset_id）")
    raise SystemExit(0)


if __name__ == "__main__":
    if "--self-check" in sys.argv:
        _self_check()
    mcp.run()

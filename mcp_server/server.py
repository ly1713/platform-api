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


def _client() -> httpx.Client:
    if not _KEY:
        raise RuntimeError("未配置 PLATFORM_API_KEY，请在前端「AI 接入」页创建 API Key")
    return httpx.Client(
        base_url=_BASE,
        headers={"Authorization": f"Bearer {_KEY}"},
        timeout=float(os.environ.get("PLATFORM_API_TIMEOUT", "60")),
    )


def _raise_with_detail(resp: httpx.Response) -> None:
    """把后端返回的 detail 保留进异常信息，避免 httpx 默认吞掉响应体导致 Agent 无法自纠。"""
    if not resp.is_error:
        return
    detail_text = ""
    try:
        payload = resp.json()
        if isinstance(payload, dict) and "detail" in payload:
            detail = payload["detail"]
            detail_text = (
                detail
                if isinstance(detail, str)
                else json.dumps(detail, ensure_ascii=False)
            )
        else:
            detail_text = json.dumps(payload, ensure_ascii=False)
    except Exception:
        detail_text = (resp.text or "").strip()
    detail_text = detail_text[:1500]
    method = resp.request.method if resp.request else "HTTP"
    path = resp.request.url.path if resp.request else ""
    msg = f"HTTP {resp.status_code} ({method} {path})"
    if detail_text:
        msg = f"{msg}: {detail_text}"
    raise RuntimeError(msg)


def _get(path: str, **params):
    with _client() as c:
        resp = c.get(path, params={k: v for k, v in params.items() if v is not None})
        _raise_with_detail(resp)
        return resp.json()


def _get_text(path: str, **params) -> str:
    """读取纯文本接口（如 /api/agent/contract 的 PlainTextResponse）。"""
    with _client() as c:
        resp = c.get(path, params={k: v for k, v in params.items() if v is not None})
        _raise_with_detail(resp)
        return resp.text


def _post(path: str, body: dict | None = None, params: dict | None = None):
    with _client() as c:
        resp = c.post(path, json=body, params={k: v for k, v in (params or {}).items() if v is not None})
        _raise_with_detail(resp)
        return resp.json()


# ---------- 账号 ----------
@mcp.tool()
def list_accounts() -> list:
    """列出所有平台账号及其登录态（在线/掉线/异常）。"""
    return _get("/api/skills/accounts")


@mcp.tool()
def check_account(account_id: int) -> dict:
    """对指定账号立即做一次登录态体检。"""
    return _post(f"/api/skills/accounts/{account_id}/check", {})


@mcp.tool()
def start_qr_login(platform: str, account_id: int | None = None) -> dict:
    """发起扫码登录，返回二维码图片(base64)和 session_id。
    platform: bilibili / kuaishou / zhihu / douyin / xhs（支持扫码的才可）。
    返回后用 poll_qr_login 轮询状态。"""
    return _post("/api/skills/accounts/qr-login", None, params={"platform": platform, "account_id": account_id})


@mcp.tool()
def poll_qr_login(session_id: str) -> dict:
    """轮询扫码状态：pending/scanned/success/expired。success 后账号自动入库。"""
    return _get(f"/api/skills/accounts/qr-login/{session_id}")


@mcp.tool()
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
@mcp.tool()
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


@mcp.tool()
def list_crawl_tasks() -> list:
    """列出所有关键词采集任务及状态。"""
    return _get("/api/skills/crawl-tasks")


@mcp.tool()
def run_crawl_task(task_id: int) -> dict:
    """立即触发一个已有的关键词采集任务执行，返回 job_id。"""
    return _post(f"/api/skills/crawl-tasks/{task_id}/run", {})


@mcp.tool()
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


@mcp.tool()
def trigger_sync(subscription_id: int) -> dict:
    """手动触发一个订阅源（收藏夹/关注博主）的同步，返回 job_id。"""
    return _post(f"/api/skills/subscriptions/{subscription_id}/sync", {})


@mcp.tool()
def list_followed_creators(platform: str = "", account_id: int = 0) -> list:
    """列出已关注的博主及同步状态（platform: bilibili / douyin）。
    返回的 id 可直接传给 trigger_sync 触发该博主同步。"""
    params = {}
    if platform:
        params["platform"] = platform
    if account_id:
        params["account_id"] = account_id
    return _get("/api/skills/followed-creators", **params)


# ---------- 素材/转录/分析/加工 ----------
@mcp.tool()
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
) -> list:
    """搜索素材库内容（支持平台/关键词/账号/作者/分类/类型/加工状态筛选、排序与分页）。
    sort: latest / published_at / synced_at / like_count。"""
    return _get(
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


@mcp.tool()
def get_asset_detail(asset_id: int) -> dict:
    """获取单条素材详情（元数据、互动指标、状态、转录与 AI 摘要/标签）。"""
    return _get(f"/api/skills/assets/{asset_id}")


@mcp.tool()
def get_transcript(asset_id: int) -> dict:
    """获取某素材的转录文本（分段+全文）。"""
    return _get(f"/api/skills/assets/{asset_id}/transcript")


@mcp.tool()
def get_article(asset_id: int) -> dict:
    """读取文章类素材（如微信公众号文章）的清洗后正文与元数据。"""
    return _get(f"/api/skills/assets/{asset_id}/article")


@mcp.tool()
def get_asset_comments(asset_id: int, limit: int = 50, offset: int = 0) -> dict:
    """分页读取素材的热门评论（按点赞数倒序）。"""
    return _get(f"/api/skills/assets/{asset_id}/comments", limit=limit, offset=offset)


@mcp.tool()
def get_breakdown(asset_id: int) -> dict:
    """查询某素材的爆款拆解报告（未完成时返回当前状态、认领信息与执行器模式）。"""
    return _get(f"/api/skills/assets/{asset_id}/breakdown")


@mcp.tool()
def get_understanding(asset_id: int) -> dict:
    """查询某素材的高级档视频理解结果（分类、维度、时间轴、关键片段）。"""
    return _get(f"/api/skills/assets/{asset_id}/understanding")


@mcp.tool()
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


@mcp.tool()
def delete_asset(asset_id: int, confirm: bool = False, reason: str = "") -> dict:
    """软删除指定素材（由 worker 异步清理本地文件）。必须显式传 confirm=True 才会执行。"""
    return _post(
        f"/api/skills/assets/{asset_id}/delete",
        {"confirm": confirm, "reason": reason},
    )


@mcp.tool()
def get_analytics() -> dict:
    """获取数据看板摘要（账号、任务、热门内容）。"""
    return _get("/api/skills/analytics")


@mcp.tool()
def export_assets(asset_ids: list[int], format: str = "md") -> dict:
    """把素材的转录+分析导出为 markdown 或 json。"""
    return _post("/api/skills/assets/export", {"asset_ids": asset_ids, "format": format})


@mcp.tool()
def import_article(url: str) -> dict:
    """导入单篇微信公众号文章到素材库（mp.weixin.qq.com/s... 链接）。"""
    return _post("/api/skills/import-article", {"url": url})


# ---------- 处理队列 ----------
@mcp.tool()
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


@mcp.tool()
def get_job(job_id: int, include_logs: bool = False, log_limit: int = 100) -> dict:
    """查看单条队列任务的进度与错误信息；include_logs=True 时附带执行日志。"""
    return _get(
        f"/api/skills/jobs/{job_id}",
        include_logs=include_logs,
        log_limit=log_limit,
    )


@mcp.tool()
def retry_job(job_id: int) -> dict:
    """重试一条失败的处理队列任务。"""
    return _post(f"/api/skills/jobs/{job_id}/retry", {})


# ---------- 采集管理 / 关注与同步开关 / 深度分析 ----------
@mcp.tool()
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


@mcp.tool()
def delete_crawl_task(task_id: int, confirm: bool = False) -> dict:
    """删除一个关键词采集任务。必须显式传 confirm=True 才会执行。"""
    return _post(f"/api/skills/crawl-tasks/{task_id}/delete", {"confirm": confirm})


@mcp.tool()
def list_crawl_runs(task_id: int, limit: int = 20) -> list:
    """查看某个关键词采集任务的历次运行记录（抓取数、新增数、状态、报错）。"""
    return _get(f"/api/skills/crawl-tasks/{task_id}/runs", limit=limit)


@mcp.tool()
def refresh_followed_creators(account_id: int, force: bool = False) -> dict:
    """从平台刷新指定账号的关注博主列表（默认走 6h 缓存，受风控冷却保护）。"""
    return _post("/api/skills/followed-creators/refresh", {"account_id": account_id, "force": force})


@mcp.tool()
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


@mcp.tool()
def list_sync_switches(account_id: int) -> dict:
    """查看账号总开关（沉默期）以及收藏/稍后再看/关注列表的同步开关状态。"""
    return _get(f"/api/skills/accounts/{account_id}/sync-switches")


@mcp.tool()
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


@mcp.tool()
def get_creator_analytics(limit: int = 20, account_id: int = 0) -> list:
    """查看作者维度内容量与粉丝排行榜。"""
    return _get("/api/skills/analytics/creators", limit=limit, account_id=account_id or None)


@mcp.tool()
def get_keyword_analytics(limit: int = 20) -> list:
    """查看各关键词采集任务的累计产出排行。"""
    return _get("/api/skills/analytics/keywords", limit=limit)


@mcp.tool()
def get_content_trend(content_id: int) -> list:
    """查看单条内容的历史互动指标（播放/点赞/评论/收藏/分享）变化趋势。"""
    return _get(f"/api/skills/analytics/content/{content_id}/trend")


@mcp.tool()
def get_creator_report(author_id: str, platform: str = "") -> dict:
    """获取单个对标博主的内容策略深度报告（概览/发布节奏/Top/爆款规律/内容支柱/对标基准/缺口）。"""
    return _get(f"/api/skills/analytics/creator/{author_id}/report", platform=platform or None)


@mcp.tool()
def refresh_asset_metrics(asset_id: int) -> dict:
    """入队刷新单条素材的最新互动指标（播放/点赞/评论/收藏/分享），返回 job_id。"""
    return _post(f"/api/skills/assets/{asset_id}/refresh-metrics", {})


# ---------- 爆款拆解（外移给外部 agent；走 /api/agent/*） ----------
#
# 这一组是「平台当服务端、外部 agent 当执行方」的入口。设计要点：
# - 工具是**薄封装**（同上面全部工具），业务在 services/breakdown_*.py；
# - 料包自带全部规则（判据表/证据话术/硬性规则/自定义提示词），agent 不必
#   再调一次接口猜「还有什么约束」；
# - 回传必须带 claim 时拿到的 lease_token，否则 409（防止 A 的迟到结果覆盖 B 的）；
# - 规则另有 resource 形态（见下），不占工具定义的上下文预算。


@mcp.tool()
def list_pending_breakdowns(limit: int = 10) -> dict:
    """列出等着外部处理的爆款拆解任务（未认领或租约已过期）。"""
    return _get("/api/agent/breakdown/pending", limit=limit)


@mcp.tool()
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


@mcp.tool()
def claim_breakdown(asset_id: int, agent_name: str = "", max_chars: int | None = None) -> dict:
    """认领一条素材：返回 lease_token + 完整料包。

    同一 agent 在租约内重复调用返回同一个 token（幂等）；被别人持有的素材会
    返回 409 并说明剩余分钟数。
    """
    params = {"agent_name": agent_name or None, "max_chars": max_chars}
    return _post(f"/api/agent/breakdown/{asset_id}/claim", params=params)


@mcp.tool()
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
    )


@mcp.tool()
def release_breakdown(asset_id: int, lease_token: str, reason: str = "") -> dict:
    """放弃认领，把素材还回队列（次数保留）。"""
    return _post(
        f"/api/agent/breakdown/{asset_id}/release",
        {"lease_token": lease_token, "reason": reason},
    )


# ---------- resources（规则不占工具上下文） ----------


@mcp.resource("breakdown://contract")
def breakdown_contract_resource() -> str:
    """拆解报告输出契约：字段、类型、样例、硬性规则、契约版本。

    文本由后端渲染（单一真相在 ``app/core/breakdown_contract.py``），这里**不复制**
    字段表：复制就是第三份手写副本，改了源码忘了改这里时，agent 会照着过期契约
    生产报告，而失败原因看起来像它自己不守格式。
    """
    return _get_text("/api/agent/contract")


@mcp.resource("breakdown://rules/hook-criteria")
def breakdown_criteria_resource() -> str:
    """当前生效的爆点判据表（用户在设置页可改，以平台为准）。"""
    data = _get("/api/agent/hook-criteria")
    if isinstance(data, dict) and isinstance(data.get("text"), str):
        return data["text"]
    return json.dumps(data, ensure_ascii=False)


@mcp.resource("breakdown://packet/{asset_id}")
def breakdown_packet_resource(asset_id: str) -> str:
    """一条素材的完整料包全文（料包大时直接读，不塞进对话上下文）。"""
    data = _get(f"/api/agent/breakdown/{int(asset_id)}/packet")
    return json.dumps(data, ensure_ascii=False)


if __name__ == "__main__":
    if "--self-check" in sys.argv:
        # 不启动 MCP transport，只验证：能否连上后端 + Key 是否有效 + 工具能否列账号。
        print(f"MCP server : xsai-platform")
        print(f"API base   : {_BASE}")
        print(f"API key    : {'已配置 ' + _KEY[:10] + '…' if _KEY else '❌ 未配置 PLATFORM_API_KEY'}")
        print(f"工具数      : {len(mcp._tool_manager.list_tools())}")
        if not _KEY:
            raise SystemExit("先在前端「AI 接入」页创建 API Key，再设 PLATFORM_API_KEY")
        try:
            accounts = _get("/api/skills/accounts")
        except RuntimeError as exc:
            raise SystemExit(f"❌ 后端请求失败：{exc}") from exc
        except httpx.HTTPError as exc:
            raise SystemExit(f"❌ 连不上后端 {_BASE}：{exc}") from exc
        print(f"✅ 连通成功，当前账号数：{len(accounts)}")
        print("工具清单：")
        for t in sorted(t.name for t in mcp._tool_manager.list_tools()):
            print(f"  - {t}")
        raise SystemExit(0)
    mcp.run()

"""对外工具清单（单一来源）：MCP 工具 / resource / scope 的权威目录。

为什么需要这个模块：同一份清单曾被写死三次——AI 接入页一个数组、MCP server
一份、接入提示词里一句「14 个工具」。三处漏改任一处的后果不是报错，而是**用户
照着界面上的说明接了个不存在的工具**，或者 agent 自检时数出来的数量与文档不符。

因此：目录在这里，``/api/agent/manifest`` 渲染它，前端读接口，MCP server 的工具
定义由测试与它对齐。任何一处改动都只有这一个地方要改。

注意这里**不是** MCP server 的实现：真正的工具是 ``mcp_server/server.py`` 里的
薄封装（转发 HTTP）。本模块只描述「有哪些工具、要什么权限、干什么用」。
"""

from __future__ import annotations

# 平台能力工具：转发 /api/skills/*。
# scope 与 app/api/skills.py 的 require_scope 一致（改一处必须改另一处，有测试守着）。
SKILL_TOOLS: tuple[dict, ...] = (
    {
        "name": "list_accounts",
        "method": "GET",
        "path": "/api/skills/accounts",
        "scope": "read",
        "summary": "列出所有平台账号及其登录态",
    },
    {
        "name": "check_account",
        "method": "POST",
        "path": "/api/skills/accounts/{account_id}/check",
        "scope": "operate",
        "summary": "对指定账号立即做一次登录态体检",
    },
    {
        "name": "start_qr_login",
        "method": "POST",
        "path": "/api/skills/accounts/qr-login",
        "scope": "operate",
        "summary": "发起扫码登录，返回二维码",
    },
    {
        "name": "poll_qr_login",
        "method": "GET",
        "path": "/api/skills/accounts/qr-login/{session_id}",
        "scope": "operate",
        "summary": "轮询扫码状态，成功后账号自动入库",
    },
    {
        "name": "update_cookie",
        "method": "POST",
        "path": "/api/skills/accounts/cookie",
        "scope": "operate",
        "summary": "手动用 Cookie 录入或更新账号",
    },
    {
        "name": "search_platform",
        "method": "GET",
        "path": "/api/skills/crawl-tasks/search",
        "scope": "read",
        "summary": "试搜平台关键词，直接返回搜索结果（不落库、不建任务、不下载）",
    },
    {
        "name": "list_crawled_contents",
        "method": "GET",
        "path": "/api/skills/crawl-tasks/contents",
        "scope": "read",
        "summary": "列出已采集入库的内容，没有素材行也能查到",
    },
    {
        "name": "create_crawl_task",
        "method": "POST",
        "path": "/api/skills/crawl-tasks",
        "scope": "operate",
        "summary": "按关键词创建采集任务",
    },
    {
        "name": "list_crawl_tasks",
        "method": "GET",
        "path": "/api/skills/crawl-tasks",
        "scope": "read",
        "summary": "列出采集任务及状态",
    },
    {
        "name": "trigger_sync",
        "method": "POST",
        "path": "/api/skills/subscriptions/{subscription_id}/sync",
        "scope": "operate",
        "summary": "手动触发一个订阅源的同步",
    },
    {
        "name": "list_followed_creators",
        "method": "GET",
        "path": "/api/skills/followed-creators",
        "scope": "read",
        "summary": "列出已关注博主及同步状态",
    },
    {
        "name": "follow_creator",
        "method": "POST",
        "path": "/api/skills/followed-creators",
        "scope": "operate",
        "summary": "把搜索结果里的博主加入关注列表（platform + author_id）",
    },
    {
        "name": "search_assets",
        "method": "GET",
        "path": "/api/skills/assets",
        "scope": "read",
        "summary": "搜索素材库内容及其加工状态",
    },
    {
        "name": "semantic_search_assets",
        "method": "GET",
        "path": "/api/skills/semantic-search",
        "scope": "read",
        "summary": "按意思搜索素材（标题+转录向量召回，配了重排则二审；需先配嵌入模型并建索引）",
    },
    {
        "name": "get_transcript",
        "method": "GET",
        "path": "/api/skills/assets/{asset_id}/transcript",
        "scope": "read",
        "summary": "取某素材的转录文本（分段 + 全文）",
    },
    {
        "name": "get_analytics",
        "method": "GET",
        "path": "/api/skills/analytics",
        "scope": "read",
        "summary": "数据看板摘要（账号、任务、热门内容）",
    },
    {
        "name": "export_assets",
        "method": "POST",
        "path": "/api/skills/assets/export",
        "scope": "read",
        "summary": "把素材的转录与分析导出为 markdown 或 json",
    },
    {
        "name": "import_article",
        "method": "POST",
        "path": "/api/skills/import-article",
        "scope": "operate",
        "summary": "导入单篇微信公众号文章",
    },
    {
        "name": "delete_asset",
        "method": "POST",
        "path": "/api/skills/assets/{asset_id}/delete",
        "scope": "operate",
        "summary": "软删除指定素材（需 confirm=true）",
    },
    {
        "name": "get_asset_detail",
        "method": "GET",
        "path": "/api/skills/assets/{asset_id}",
        "scope": "read",
        "summary": "获取单条素材详情（元数据、互动指标、AI 摘要与标签）",
    },
    {
        "name": "get_article",
        "method": "GET",
        "path": "/api/skills/assets/{asset_id}/article",
        "scope": "read",
        "summary": "读取文章类素材（如公众号）的正文内容",
    },
    {
        "name": "get_asset_comments",
        "method": "GET",
        "path": "/api/skills/assets/{asset_id}/comments",
        "scope": "read",
        "summary": "分页读取素材的热门评论",
    },
    {
        "name": "get_breakdown",
        "method": "GET",
        "path": "/api/skills/assets/{asset_id}/breakdown",
        "scope": "read",
        "summary": "查询素材的爆款拆解报告或当前处理状态",
    },
    {
        "name": "get_understanding",
        "method": "GET",
        "path": "/api/skills/assets/{asset_id}/understanding",
        "scope": "read",
        "summary": "查询素材的高级档视频理解结果",
    },
    {
        "name": "process_asset",
        "method": "POST",
        "path": "/api/skills/assets/{asset_id}/process",
        "scope": "operate",
        "summary": "触发素材加工（下载/转录/AI分析/视频理解/爆款拆解）",
    },
    {
        "name": "list_subscriptions",
        "method": "GET",
        "path": "/api/skills/subscriptions",
        "scope": "read",
        "summary": "列出所有订阅源（收藏夹/点赞/合集/关注）及其同步状态",
    },
    {
        "name": "run_crawl_task",
        "method": "POST",
        "path": "/api/skills/crawl-tasks/{task_id}/run",
        "scope": "operate",
        "summary": "立即触发一个关键词采集任务执行",
    },
    {
        "name": "list_jobs",
        "method": "GET",
        "path": "/api/skills/jobs",
        "scope": "read",
        "summary": "查看处理队列任务列表（按状态/类型筛选）",
    },
    {
        "name": "get_job",
        "method": "GET",
        "path": "/api/skills/jobs/{job_id}",
        "scope": "read",
        "summary": "查看单条队列任务的进度、错误与执行日志",
    },
    {
        "name": "retry_job",
        "method": "POST",
        "path": "/api/skills/jobs/{job_id}/retry",
        "scope": "operate",
        "summary": "重试一条失败的处理队列任务",
    },
    {
        "name": "update_crawl_task",
        "method": "POST",
        "path": "/api/skills/crawl-tasks/{task_id}/update",
        "scope": "operate",
        "summary": "编辑或启停关键词采集任务",
    },
    {
        "name": "delete_crawl_task",
        "method": "POST",
        "path": "/api/skills/crawl-tasks/{task_id}/delete",
        "scope": "operate",
        "summary": "删除关键词采集任务（需 confirm=true）",
    },
    {
        "name": "list_crawl_runs",
        "method": "GET",
        "path": "/api/skills/crawl-tasks/{task_id}/runs",
        "scope": "read",
        "summary": "查看关键词采集任务的历次运行记录",
    },
    {
        "name": "refresh_followed_creators",
        "method": "POST",
        "path": "/api/skills/followed-creators/refresh",
        "scope": "operate",
        "summary": "刷新指定账号的关注博主列表",
    },
    {
        "name": "update_followed_creator",
        "method": "POST",
        "path": "/api/skills/followed-creators/{fc_id}/update",
        "scope": "operate",
        "summary": "切换单个关注博主的同步开关",
    },
    {
        "name": "list_sync_switches",
        "method": "GET",
        "path": "/api/skills/accounts/{account_id}/sync-switches",
        "scope": "read",
        "summary": "查看账号总开关与收藏/稍后再看/关注同步开关",
    },
    {
        "name": "update_sync_switch",
        "method": "POST",
        "path": "/api/skills/accounts/{account_id}/sync-switches",
        "scope": "operate",
        "summary": "切换账号沉默期总开关或收藏/稍后再看/关注同步开关",
    },
    {
        "name": "get_creator_analytics",
        "method": "GET",
        "path": "/api/skills/analytics/creators",
        "scope": "read",
        "summary": "查看作者维度内容量与粉丝排行",
    },
    {
        "name": "get_keyword_analytics",
        "method": "GET",
        "path": "/api/skills/analytics/keywords",
        "scope": "read",
        "summary": "查看关键词采集任务产出排行",
    },
    {
        "name": "get_content_trend",
        "method": "GET",
        "path": "/api/skills/analytics/content/{content_id}/trend",
        "scope": "read",
        "summary": "查看单条内容的历史互动指标趋势",
    },
    {
        "name": "get_creator_report",
        "method": "GET",
        "path": "/api/skills/analytics/creator/{author_id}/report",
        "scope": "read",
        "summary": "获取单个对标博主的内容策略深度报告",
    },
    {
        "name": "list_creator_distill_runs",
        "method": "GET",
        "path": "/api/skills/creator-distill/runs",
        "scope": "read",
        "summary": "列出博主蒸馏运行记录（状态、语料窗口、是否已有报告）",
    },
    {
        "name": "get_creator_distill_report",
        "method": "GET",
        "path": "/api/skills/creator-distill/runs/{run_id}",
        "scope": "read",
        "summary": "读取博主蒸馏报告（结构化方法论、证据校验、语料覆盖，可选 Markdown）",
    },
    {
        "name": "refresh_asset_metrics",
        "method": "POST",
        "path": "/api/skills/assets/{asset_id}/refresh-metrics",
        "scope": "operate",
        "summary": "入队刷新单条素材的最新互动指标",
    },
)

# 拆解外移工具：转发 /api/agent/*。
# 认领/回传/放弃都要 ``breakdown`` scope：只读 Key 能看料，但改不了报告。
BREAKDOWN_SCOPE = "breakdown"

BREAKDOWN_TOOLS: tuple[dict, ...] = (
    {
        "name": "list_pending_breakdowns",
        "method": "GET",
        "path": "/api/agent/breakdown/pending",
        "scope": "read",
        "summary": "列出等着外部处理的爆款拆解",
    },
    {
        "name": "get_breakdown_packet",
        "method": "GET",
        "path": "/api/agent/breakdown/{asset_id}/packet",
        "scope": "read",
        "summary": "取一条素材的完整拆解料包（含规则，不建租约）",
    },
    {
        "name": "claim_breakdown",
        "method": "POST",
        "path": "/api/agent/breakdown/{asset_id}/claim",
        "scope": BREAKDOWN_SCOPE,
        "summary": "认领素材，返回租约与料包",
    },
    {
        "name": "submit_breakdown_report",
        "method": "POST",
        "path": "/api/agent/breakdown/{asset_id}/report",
        "scope": BREAKDOWN_SCOPE,
        "summary": "回传拆解报告（需 lease_token）",
    },
    {
        "name": "release_breakdown",
        "method": "POST",
        "path": "/api/agent/breakdown/{asset_id}/release",
        "scope": BREAKDOWN_SCOPE,
        "summary": "放弃认领，把素材还回队列",
    },
)

# 视频理解外移工具：转发 /api/agent/understanding/*。
# 独立 scope 而不是复用 ``breakdown``：两者是不同工位（一个看画面、一个写论证），
# 用户可能只想外派其中一个。共用 scope 会让「我只想外派拆解」变成不得不连理解一起放开。
UNDERSTAND_SCOPE = "understand"

UNDERSTAND_TOOLS: tuple[dict, ...] = (
    {
        "name": "list_pending_understanding",
        "method": "GET",
        "path": "/api/agent/understanding/pending",
        "scope": "read",
        "summary": "列出等着外部视频理解的素材",
    },
    {
        "name": "get_understanding_packet",
        "method": "GET",
        "path": "/api/agent/understanding/{asset_id}/packet",
        "scope": "read",
        "summary": "取一条素材的理解料包（含签名视频地址与提示词，不建租约）",
    },
    {
        "name": "get_understanding_media",
        "method": "POST",
        "path": "/api/agent/understanding/{asset_id}/media",
        "scope": "read",
        "summary": "重新签发视频下载地址（料包里的链接 15 分钟后过期时用）",
    },
    {
        "name": "claim_understanding",
        "method": "POST",
        "path": "/api/agent/understanding/{asset_id}/claim",
        "scope": UNDERSTAND_SCOPE,
        "summary": "认领素材，返回租约与料包",
    },
    {
        "name": "submit_understanding_report",
        "method": "POST",
        "path": "/api/agent/understanding/{asset_id}/report",
        "scope": UNDERSTAND_SCOPE,
        "summary": "回传视频理解结果（需 lease_token）",
    },
    {
        "name": "release_understanding",
        "method": "POST",
        "path": "/api/agent/understanding/{asset_id}/release",
        "scope": UNDERSTAND_SCOPE,
        "summary": "放弃认领，把素材还回队列",
    },
)

RESOURCES: tuple[dict, ...] = (
    {"uri": "breakdown://contract", "summary": "报告输出契约（字段 / 类型 / 样例 / 硬性规则）"},
    {"uri": "breakdown://rules/hook-criteria", "summary": "当前生效的爆点判据表"},
    {"uri": "breakdown://packet/{asset_id}", "summary": "完整料包全文（料包大时读它）"},
    {"uri": "understand://contract", "summary": "视频理解输出契约（字段 / 维度 / 样例 / 硬性规则）"},
    {"uri": "understand://packet/{asset_id}", "summary": "视频理解料包全文（含提示词与视频地址）"},
)

SCOPES: dict[str, str] = {
    "knowledge": "只读导出全部素材的知识资料和最新指标",
    "read": "查询类（含取拆解/理解料包）",
    BREAKDOWN_SCOPE: "认领拆解任务并回传报告",
    UNDERSTAND_SCOPE: "认领视频理解任务并回传结果",
    "operate": "建任务 / 登录等写操作",
    "admin": "设置类",
}

# 分组也由后端给。前端按路径前缀猜「哪些是拆解工具」是一种隐性重复：
# 将来若把某个平台工具挪到 /api/agent 下，它会无声地换组；而分组文案一旦
# 在前端写，就又是一份会漂移的副本。
GROUPS: dict[str, dict[str, str]] = {
    "platform": {
        "title": "平台能力",
        "note": "账号登录态、采集、素材与数据看板。",
    },
    "breakdown": {
        "title": "爆款拆解（外部 Agent 执行）",
        "note": "平台发料、你出报告：认领拿租约，按契约回传。只读 Key 能看料，交作业需要 breakdown 权限。",
    },
    "understand": {
        "title": "视频理解（外部 Agent 执行）",
        "note": "平台给录像与提示词、你出画面理解：料包里带短时视频链接，交作业需要 understand 权限。",
    },
}


def all_tools() -> list[dict]:
    """全部对外工具，顺序即界面展示顺序。"""
    items: list[dict] = []
    for group, tools in (
        ("platform", SKILL_TOOLS),
        ("breakdown", BREAKDOWN_TOOLS),
        ("understand", UNDERSTAND_TOOLS),
    ):
        for tool in tools:
            items.append({**tool, "group": group})
    return items


def tool_names() -> list[str]:
    return [t["name"] for t in all_tools()]

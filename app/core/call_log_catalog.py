"""调用日志的人话目录：把日志里的 ``tool`` 标识翻成「做了什么」。

为什么需要这一层：``api_call_log.tool`` 存的是路由 / 工具标识
（``search_assets``、``agent.claim_breakdown``、``model_access.list_providers``）。
原样铺在「AI 接入 → 调用日志」的表格里，普通人看到的是一串英文标识符——不知道
这条记录是助手在查素材，还是在改模型配置，更别说分出哪些是写操作。

这里给每个动作配一个中文短名 + 一句说明，``/api/ai/call-logs`` 直接返回，前端
不再维护第二份（写死一份的后果是加个工具就会安静地变成过期文档）。
对外工具（``agent_manifest`` 里的那批）的说明文案直接取清单里的 ``summary``，
不另抄；``model_access.*`` 是管理页动作，不在对外清单里，单独登记。

新增会写日志的动作时，在下面补一条；``tests/test_ai_call_logs.py`` 会扫描所有
写日志的调用点，漏登记直接测试失败。
"""

from __future__ import annotations

from app.core import agent_manifest

# 对外工具的日志名 → 中文短名（表格里「做了什么」那一列只放得下一行）。
# 名字必须与写日志时用的字面量一致（包括 agent. 前缀）。
_TOOL_LABELS: dict[str, str] = {
    # ---------- 平台能力（/api/skills/*） ----------
    "list_accounts": "查看账号列表",
    "check_account": "检查账号登录态",
    "start_qr_login": "发起扫码登录",
    "poll_qr_login": "查询扫码结果",
    "update_cookie": "更新账号登录态",
    "search_platform": "试搜平台内容",
    "list_crawled_contents": "查看已采集内容",
    "create_crawl_task": "创建采集任务",
    "list_crawl_tasks": "查看采集任务",
    "trigger_sync": "触发订阅同步",
    "list_followed_creators": "查看关注博主",
    "follow_creator": "关注博主",
    "search_assets": "搜索素材库",
    "semantic_search": "按意思搜素材",
    "get_transcript": "查看转录文字",
    "get_analytics": "查看数据看板",
    "export_assets": "导出素材",
    "import_article": "导入公众号文章",
    "delete_asset": "删除素材",
    "get_asset_detail": "查看素材详情",
    "get_article": "读取文章正文",
    "get_asset_comments": "查看素材评论",
    "get_breakdown": "查看爆款拆解",
    "get_understanding": "查看视频理解",
    "process_asset": "触发素材加工",
    "list_subscriptions": "查看订阅源",
    "run_crawl_task": "运行采集任务",
    "list_jobs": "查看处理队列",
    "get_job": "查看单个任务",
    "retry_job": "重试任务",
    "update_crawl_task": "修改采集任务",
    "delete_crawl_task": "删除采集任务",
    "list_crawl_runs": "查看采集运行记录",
    "refresh_followed_creators": "刷新关注博主",
    "update_followed_creator": "切换博主同步开关",
    "list_sync_switches": "查看同步开关",
    "update_sync_switch": "切换同步开关",
    "get_creator_analytics": "查看博主排行",
    "get_keyword_analytics": "查看关键词排行",
    "get_content_trend": "查看内容趋势",
    "get_creator_report": "查看博主报告",
    "list_creator_distill_runs": "查看博主蒸馏记录",
    "get_creator_distill_report": "读取博主蒸馏报告",
    "refresh_asset_metrics": "刷新素材数据",
    # ---------- 爆款拆解（外部 Agent） ----------
    "agent.list_pending_breakdowns": "查看待拆解素材",
    "agent.get_breakdown_packet": "取拆解料包",
    "agent.claim_breakdown": "认领拆解任务",
    "agent.submit_breakdown_report": "回传拆解报告",
    "agent.release_breakdown": "放弃拆解认领",
    # ---------- 视频理解（外部 Agent） ----------
    "agent.list_pending_understanding": "查看待理解素材",
    "agent.get_understanding_packet": "取理解料包",
    "agent.issue_understanding_media": "重签视频地址",
    "agent.claim_understanding": "认领理解任务",
    "agent.submit_understanding_report": "回传理解报告",
    "agent.release_understanding": "放弃理解认领",
}

# 日志里出现过、但与清单工具名不一致的历史名字。
# 不动历史数据，靠别名对上清单里的 summary。
_ALIASES: dict[str, str] = {
    "semantic_search": "semantic_search_assets",
    "agent.issue_understanding_media": "get_understanding_media",
}

# 本机 GPU 转录 agent 的动作：不是 MCP 对外工具，清单里没有，单独登记说明。
_AGENT_TRANSCRIBE_ACTIONS: dict[str, tuple[str, str]] = {
    "agent.transcribe_status": ("查看转录队列", "查看转录任务队列与外部执行器开关状态"),
    "agent.claim_transcribe": ("认领转录任务", "本机 GPU agent 认领一条待转录任务并取得租约"),
    "agent.transcribe_heartbeat": ("转录心跳", "续期转录任务租约，证明任务仍在执行"),
    "agent.report_transcribe": ("回传转录结果", "提交转录文本并结束任务（需租约令牌）"),
    "agent.fail_transcribe": ("报告转录失败", "上报转录失败，按是否可重试决定重排或置错"),
    "agent.release_transcribe": ("释放转录任务", "主动让出转录任务，素材退回待转录"),
    "agent.enqueue_pending_transcribe": ("补录待转录素材", "把尚未入队的待转录素材补进转录队列"),
}

# 模型接入（管理页按钮）动作：不是 MCP 对外工具，清单里没有，单独登记说明。
_MODEL_ACCESS_ACTIONS: dict[str, tuple[str, str]] = {
    "model_access.list_providers": ("查看模型供应商", "列出已接入的模型供应商（密钥已脱敏）"),
    "model_access.create_provider": ("添加模型供应商", "接入一个新的模型供应商"),
    "model_access.patch_provider": ("修改模型供应商", "修改供应商名称、地址或密钥"),
    "model_access.delete_provider": ("删除模型供应商", "删除一个模型供应商及其模型"),
    "model_access.test_provider": ("测试供应商连通性", "用供应商密钥发一次真实请求"),
    "model_access.discover_models": ("拉取供应商模型", "向供应商拉取可用模型列表"),
    "model_access.refresh_balance": ("刷新供应商余额", "查询并更新供应商账户余额"),
    "model_access.refresh_latency": ("刷新模型延迟", "重新测量模型的响应速度"),
    "model_access.preview_models": ("预览供应商模型", "接入前预览供应商返回的模型"),
    "model_access.provider_import_models": ("导入供应商模型", "把供应商的模型导入平台"),
    "model_access.xingsuan_login": ("星算账号登录", "用星算账号一键接入模型"),
    "model_access.xingsuan_assign": ("自动分配模型", "把星算模型自动分配到工作槽位"),
    "model_access.list_models": ("查看模型列表", "列出已导入的模型"),
    "model_access.reconcile_probes": ("核对模型探测结果", "重新核对模型能力探测结果"),
    "model_access.import_models": ("导入模型", "导入选中的模型"),
    "model_access.patch_model": ("修改模型", "修改模型显示名、启停或协议"),
    "model_access.delete_model": ("删除模型", "删除一个已导入的模型"),
    "model_access.probe": ("探测模型能力", "真实调用一次模型，确认它能否干活"),
    "model_access.manual_capability": ("手动设置模型能力", "手动标记模型能力（如视频理解）"),
    "model_access.list_assignments": ("查看工作分配", "查看各工作槽位分配的模型"),
    "model_access.update_assignment": ("修改工作分配", "修改工作槽位的主用 / 备用模型"),
    "model_access.recommend_assignments": ("推荐工作分配", "按模型能力给出推荐分配"),
    "model_access.list_calls": ("查看模型调用记录", "查看模型调用审计"),
    "model_access.get_call_group": ("查看同组调用", "查看同一次业务调用的全部尝试"),
}


def _build_actions() -> dict[str, dict[str, str]]:
    by_name = {t["name"]: t for t in agent_manifest.all_tools()}
    actions: dict[str, dict[str, str]] = {}
    for tool, label in _TOOL_LABELS.items():
        name = _ALIASES.get(tool, tool)
        if name.startswith("agent."):
            name = name[len("agent.") :]
        meta = by_name.get(name)
        actions[tool] = {"label": label, "summary": meta["summary"] if meta else ""}
    for tool, (label, summary) in _AGENT_TRANSCRIBE_ACTIONS.items():
        actions[tool] = {"label": label, "summary": summary}
    for tool, (label, summary) in _MODEL_ACCESS_ACTIONS.items():
        actions[tool] = {"label": label, "summary": summary}
    return actions


CALL_ACTIONS: dict[str, dict[str, str]] = _build_actions()


def describe(tool: str) -> dict[str, str]:
    """返回 ``{label, summary}``；没登记过的动作如实回显原始标识，不编名字。"""
    item = CALL_ACTIONS.get(tool)
    if item is None:
        return {"label": tool, "summary": ""}
    return {"label": item["label"], "summary": item["summary"]}

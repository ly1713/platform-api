"""同步/采集运行记录的共享状态与错误前缀。

``sync_run`` 与 ``crawl_run`` 用同一组状态：``running / success / skipped / error``。
``skipped`` 表示平台按配置/事实选择不做（账号未启用、凭据未录、来源不支持、
并发触发被跳过等）——不是故障，不应让任务重试三次并触发告警。
"""

from __future__ import annotations

RUN_RUNNING = "running"
RUN_SUCCESS = "success"
RUN_SKIPPED = "skipped"
RUN_ERROR = "error"

#: 运行失败文案前缀：handler 凭它把「登录态失效」与「风控冷却」映射成正确的
#: 重试策略，而不是不加区分地按普通暂时失败重试。
AUTH_EXPIRED_ERROR_PREFIX = "账号登录态已失效，请重新登录："
RATE_LIMIT_ERROR_PREFIX = "平台风控冷却："


def item_failure_status(
    attempted: int, failed: int, first_error: str = ""
) -> tuple[str, str]:
    """单条入库失败后的运行状态与可读摘要。

    - 无失败：返回 ``("", "")``；
    - 全部进入处理的条目都失败：``("error", ...)`` —— 不能让整次运行假装成功；
    - 部分失败：``("success", "部分失败（...）")`` —— 其余条目已正常入库，状态
      保持 success，同时把失败数写进 ``run.error`` 供历史/UI 看到，不静默吞掉。
    """
    if failed <= 0:
        return "", ""
    detail = f"{failed}/{attempted} 条内容处理失败"
    note = str(first_error or "").strip().replace("\n", " ")[:200]
    if note:
        detail = f"{detail}；首条：{note}"
    if attempted > 0 and failed >= attempted:
        return RUN_ERROR, f"全部内容处理失败（{detail}）"
    return RUN_SUCCESS, f"部分失败（{detail}）"

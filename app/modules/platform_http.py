"""平台 HTTP 契约：统一识别平台信封状态码并分类异常。

以前各平台适配器在分页循环里各自判断状态码，遇到非 0 往往 ``break``，
把「Cookie 失效 / 风控」当成「没有更多数据」返回 ``[]``，同步仍被记成成功。
现在所有平台响应都经 :func:`check_envelope`（或 :func:`call_platform`）校验：
非 0 一律抛 :class:`PlatformError` 子类，由上层决定账号状态与冷却。

异常分类：
- :class:`PlatformAuthError`：登录态失效，需要重新登录；
- :class:`PlatformRateLimitError`：风控 / 限流，需要冷却；
- :class:`PlatformApiError`：其它平台业务错误（仍应让本次同步失败，但不误判账号）。
"""

from __future__ import annotations

from typing import Any

# 登录态失效的文本特征
_AUTH_MARKERS = (
    "未登录",
    "登录已过期",
    "登录过期",
    "登录失效",
    "登录态无效",
    "请重新登录",
    "请先登录",
    "重新扫码",
    "cookie",
    "unauthorized",
    "not logged",
    "login required",
    "invalid token",
)

# 风控 / 限流文本特征
_RISK_MARKERS = (
    "风控",
    "频繁",
    "访问过于",
    "too many",
    "rate limit",
    "captcha",
    "验证码",
    "滑块",
    "verify",
    "blocked",
    "argus",
    "稍后再试",
    "请稍后",
    "安全验证",
    "risk",
)


class PlatformError(RuntimeError):
    """平台级失败的基类（继承 RuntimeError 兼容既有调用方/测试的捕获）。"""

    def __init__(
        self,
        message: str,
        *,
        platform: str = "",
        code: Any = None,
        http_status: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.platform = platform
        self.code = code
        self.http_status = http_status
        self.message = message
        # 业务/内容事实错误默认不重试；5xx/408 等瞬时上游故障才值得重试。
        self.retryable = bool(retryable or (http_status is not None and (http_status >= 500 or http_status in (408, 425))))


class PlatformAuthError(PlatformError):
    """平台登录态失效（Cookie 过期 / 未登录）。"""


class PlatformRateLimitError(PlatformError):
    """平台风控 / 限流，应进入冷却。"""


class PlatformApiError(PlatformError):
    """平台业务错误（非认证、非风控）。"""


def _text(message: Any) -> str:
    return str(message or "").strip()


def looks_like_auth(message: Any, code: Any = None) -> bool:
    low = _text(message).lower()
    return any(marker in low for marker in _AUTH_MARKERS)


def looks_like_risk(message: Any, code: Any = None) -> bool:
    text = f"{_text(message)} {code if code is not None else ''}".lower()
    return any(marker in text for marker in _RISK_MARKERS)


def classify_failure(
    platform: str,
    message: Any,
    *,
    code: Any = None,
    context: str = "",
    http_status: int | None = None,
) -> PlatformError:
    """按平台返回的错误文本/状态码分类异常（不抛出，返回实例）。"""
    prefix = context or f"{platform} 请求失败"
    msg = _text(message)
    detail = f"{prefix}：{msg}" if msg else f"{prefix}（code={code}）"
    if looks_like_risk(msg, code):
        return PlatformRateLimitError(detail, platform=platform, code=code, http_status=http_status)
    if looks_like_auth(msg, code):
        return PlatformAuthError(detail, platform=platform, code=code, http_status=http_status)
    return PlatformApiError(
        detail,
        platform=platform,
        code=code,
        http_status=http_status,
        retryable=http_status is not None and (http_status >= 500 or http_status in (408, 425)),
    )


def raise_for_http_status(
    status_code: int,
    *,
    platform: str,
    context: str = "",
    risk_statuses: tuple[int, ...] = (),
) -> None:
    """把非 2xx 的 HTTP 状态转成平台异常。

    ``risk_statuses`` 是该平台用 HTTP 状态表示风控的集合（例如 B 站 412/403）。
    """
    if status_code is None or 200 <= int(status_code) < 400:
        return
    status = int(status_code)
    prefix = context or f"{platform} 请求失败"
    if status in risk_statuses or status == 429:
        raise PlatformRateLimitError(
            f"{prefix}：平台限流或风控（HTTP {status}）",
            platform=platform,
            http_status=status,
        )
    if status in (401, 403):
        raise PlatformAuthError(
            f"{prefix}：登录态无效或无权访问（HTTP {status}）",
            platform=platform,
            http_status=status,
        )
    raise PlatformApiError(
        f"{prefix}：平台请求失败（HTTP {status}）",
        platform=platform,
        http_status=status,
        retryable=status >= 500 or status in (408, 425),
    )


def read_json_response(
    response: Any,
    *,
    platform: str,
    context: str = "",
    risk_statuses: tuple[int, ...] = (),
) -> Any:
    """先校验 HTTP 状态、再解析 JSON；两件事失败都转成 ``PlatformError``。

    以前适配器直接 ``resp.json()``：HTTP 500/401 的 HTML 错误页会抛裸
    ``JSONDecodeError``，被上层当普通异常重试三次；HTTP 200 但信封失败又可能被
    当成空数据。统一收口后，上层只需按 ``PlatformError`` 的类别处理。
    """
    status = getattr(response, "status_code", 200)
    raise_for_http_status(
        status, platform=platform, context=context or f"{platform} 请求失败", risk_statuses=risk_statuses
    )
    try:
        return response.json()
    except Exception as exc:  # noqa: BLE001 不同 HTTP 客户端异常类型不同
        retryable = isinstance(status, int) and (status >= 500 or status in (408, 425))
        raise PlatformApiError(
            f"{context or platform + ' 接口'}：平台返回非 JSON 响应（HTTP {status}）",
            platform=platform,
            http_status=status if isinstance(status, int) else None,
            retryable=retryable,
        ) from exc


def _check_douyin(payload: dict, *, context: str) -> dict:
    code = payload.get("status_code")
    if code in (0, None):
        return payload
    msg = payload.get("status_msg") or payload.get("status_message") or payload.get("message") or ""
    raise classify_failure(
        "douyin", msg, code=code, context=context or "抖音接口返回错误"
    )


# B站公开错误码约定：
# -101 账号未登录、-102 账号被封停；
# -352/-412/-509/-799/-4129 风控/限流类。
# -400 是请求参数错误、-403 是权限不足（如评论区关闭/UP主限制），不能当登录态失效。
_BILI_AUTH_CODES = {-101, -102}
_BILI_RISK_CODES = {-352, -412, -509, -799, -4129}


def _check_bilibili(payload: dict, *, context: str) -> dict:
    code = payload.get("code")
    if code in (0, None):
        return payload
    msg = payload.get("message") or payload.get("msg") or ""
    try:
        numeric = int(code)
    except (TypeError, ValueError):
        numeric = None
    if numeric in _BILI_AUTH_CODES:
        raise PlatformAuthError(
            f"{context or 'B站接口返回错误'}：{msg or '账号未登录或登录已过期'}（code={code}）",
            platform="bilibili",
            code=code,
        )
    if numeric in _BILI_RISK_CODES:
        raise PlatformRateLimitError(
            f"{context or 'B站接口返回错误'}：{msg or '平台风控校验失败'}（code={code}）",
            platform="bilibili",
            code=code,
        )
    raise classify_failure(
        "bilibili", msg or f"code={code}", code=code, context=context or "B站接口返回错误"
    )


def _check_xhs(payload: dict, *, context: str) -> dict:
    # 小红书接口用 success/msg
    if payload.get("success") is False:
        msg = payload.get("msg") or payload.get("message") or ""
        raise classify_failure(
            "xhs", msg, code=payload.get("code"), context=context or "小红书接口返回错误"
        )
    return payload


def _check_kuaishou(payload: dict, *, context: str) -> dict:
    result = payload.get("result")
    if result is None or result == 1:
        return payload
    raise classify_failure(
        "kuaishou",
        payload.get("message") or payload.get("error_msg") or payload.get("error") or "",
        code=result,
        context=context or "快手接口返回错误",
    )


def _check_zhihu(payload: dict, *, context: str) -> dict:
    """知乎接口错误信封。

    知乎常见两种失败形状：
    - ``{"error": {"code": 10000, "message": "..."}}``（搜索/评论/列表）；
    - ``{"code": 40001, "message": "..."}``（旧接口）。
    以前调用方只取 ``data``，错误响应被当成空列表，表现为「成功但 0 条」。
    """
    error = payload.get("error")
    if error:
        code = error.get("code") if isinstance(error, dict) else None
        message = error.get("message") if isinstance(error, dict) else str(error)
        raise classify_failure(
            "zhihu",
            message or "知乎接口返回错误",
            code=code,
            context=context or "知乎接口返回错误",
        )
    if payload.get("success") is False:
        raise classify_failure(
            "zhihu",
            payload.get("message") or payload.get("msg") or "",
            code=payload.get("code"),
            context=context or "知乎接口返回错误",
        )
    code = payload.get("code")
    if code not in (None, 0, "0"):
        raise classify_failure(
            "zhihu",
            payload.get("message") or payload.get("msg") or "",
            code=code,
            context=context or "知乎接口返回错误",
        )
    return payload


_ENVELOPES = {
    "douyin": _check_douyin,
    "bilibili": _check_bilibili,
    "xhs": _check_xhs,
    "kuaishou": _check_kuaishou,
    "zhihu": _check_zhihu,
}


def check_envelope(platform: str, payload: Any, *, context: str = "") -> dict:
    """校验平台响应信封，非 0/失败一律抛 :class:`PlatformError` 子类。"""
    if not isinstance(payload, dict):
        raise PlatformApiError(
            f"{context or platform + ' 接口'}：平台返回格式异常（非 JSON 对象）",
            platform=platform,
        )
    checker = _ENVELOPES.get(platform)
    if checker is None:
        return payload
    return checker(payload, context=context)


def call_platform(
    platform: str,
    payload: Any,
    *,
    context: str = "",
) -> dict:
    """统一入口：校验一个已解析的平台响应。

    适配器在 HTTP 层用 :func:`raise_for_http_status` 处理状态码，解析 JSON 后
    调用本函数做信封校验。浏览器兜底拿到的 payload 同样走这里。
    """
    return check_envelope(platform, payload, context=context)

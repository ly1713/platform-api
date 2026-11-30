"""星算AI 账号登录：用邮箱+密码换一把可用的中转密钥。

为什么要有这条通道：在此之前用户必须先在星算官网手动建密钥、复制、粘贴，
再挨个勾模型。账号密码登录能把这一串动作压成一次请求——登录后直接拿到
「该账号能看到哪些模型」和「一把能调用它们的密钥」。

边界（刻意划清）：

- 本模块**只做 HTTP 对话**，不碰数据库、不写日志里的密码/令牌。落库与编排见
  ``app/services/xingsuan_provision.py``。
- 登录走的是星算桌面端自己的契约 ``POST /api/desktop/v1/auth/login``（站点域名），
  不是模型中转域名：``api.xsai5.xyz`` 上只有 ``/v1/*``，打 ``/api/*`` 会 404。
- 登录失败到第 3 次时星算要求图形验证码（``NEED_CAPTCHA``）。这不是异常，
  是必须交给用户完成的下一步，所以用返回值表达而不是抛异常。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

import httpx

from app.core.crypto import redact_text

# 站点 API（登录、验证码、密钥）。模型调用走另一个域名，由目录接口下发。
_LOGIN_PATH = "/api/desktop/v1/auth/login"
_CAPTCHA_PATH = "/api/desktop/v1/auth/captcha"
_GROUP_MODELS_PATH = "/api/desktop/v1/me/group-models"
_KEY_MATERIAL_PATH = "/api/desktop/v1/me/api-key/material"
_ME_PATH = "/api/desktop/v1/me"

# 星算对缺 UA 的请求在边缘层直接 403；带上明确客户端标识既过闸，也便于对面排查。
_CLIENT_HEADER = "xingsuan-workbench/platform-api"

# 登录结果里需要原样保留的几种业务状态。其余一律归到 ``error``。
CAPTCHA_CODES = frozenset({"NEED_CAPTCHA", "CAPTCHA_INVALID"})


class XingsuanError(RuntimeError):
    """星算接口不可用或返回了无法解释的响应。"""


@dataclass
class CaptchaChallenge:
    id: str
    image_data_url: str

    def to_dict(self) -> dict:
        return {"id": self.id, "image_data_url": self.image_data_url}


@dataclass
class LoginOutcome:
    """登录的三种结局。

    ``status`` 取值：
    - ``ok``：拿到 access_token；
    - ``need_captcha``：星算要求图形验证码，``captcha`` 是刚取到的一张；
    - ``invalid_credentials``：邮箱或密码不对；
    - ``error``：其它失败（网络、被限流、设备数超限等），``message`` 是可读原因。
    """

    status: str
    message: str = ""
    access_token: str = ""
    refresh_token: str = ""
    user_email: str = ""
    captcha: CaptchaChallenge | None = None
    raw: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def device_id_for(seed: str) -> str:
    """把任意稳定种子映射成一个星算能接受的设备标识（≤64 字符）。

    必须稳定：星算按 device_id 记账「在线设备」，每次登录换一个新 id 会一路
    吃掉 5 台上限，最后连自己的旧设备都挤不掉。
    """
    token = uuid.uuid5(uuid.NAMESPACE_URL, f"xingsuan-workbench:{seed}").hex[:20]
    return f"xsai-workbench-{token}"


def _site_url(site: str, path: str) -> str:
    return f"{(site or '').rstrip('/')}{path}"


def _error_of(payload: object) -> tuple[str, str, dict]:
    """拆星算的错误信封 ``{"error": {"code", "message", "details"}}``。"""
    if not isinstance(payload, dict):
        return "", "", {}
    error = payload.get("error")
    if not isinstance(error, dict):
        return "", "", {}
    return (
        str(error.get("code") or ""),
        str(error.get("message") or ""),
        error.get("details") if isinstance(error.get("details"), dict) else {},
    )


class XingsuanAccountClient:
    """星算站点 API 的最小客户端；一次登录流程用一个实例。"""

    def __init__(self, *, site: str, timeout: float = 30.0):
        self.site = (site or "").rstrip("/")
        self.timeout = timeout
        self._access_token = ""

    def _headers(self, *, auth: bool = False) -> dict:
        headers = {"Accept": "application/json", "X-Client": _CLIENT_HEADER}
        if auth and self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"
        return headers

    async def _request(
        self, method: str, path: str, *, json_body: dict | None = None, auth: bool = False
    ) -> tuple[int, object]:
        from app.core.egress import client_kwargs

        if not self.site:
            raise XingsuanError("未配置星算站点地址")
        async with httpx.AsyncClient(timeout=self.timeout, **client_kwargs("llm")) as client:
            response = await client.request(
                method,
                _site_url(self.site, path),
                headers=self._headers(auth=auth),
                json=json_body,
            )
        try:
            payload = response.json()
        except ValueError:
            payload = None
        return response.status_code, payload

    async def fetch_captcha(self) -> CaptchaChallenge | None:
        status, payload = await self._request("GET", _CAPTCHA_PATH)
        if status >= 400 or not isinstance(payload, dict):
            return None
        captcha = payload.get("captcha") if isinstance(payload.get("captcha"), dict) else payload
        captcha_id = str((captcha or {}).get("id") or "").strip()
        image = str((captcha or {}).get("imageDataUrl") or (captcha or {}).get("image_data_url") or "").strip()
        if not captcha_id or not image:
            return None
        return CaptchaChallenge(id=captcha_id, image_data_url=image)

    async def login(
        self,
        *,
        email: str,
        password: str,
        device_id: str,
        device_name: str = "星采工作台",
        captcha: tuple[str, str] | None = None,
        app_version: str = "",
    ) -> LoginOutcome:
        body: dict = {
            "email": email.strip(),
            "password": password,
            "device_id": device_id,
            "device_name": device_name,
            "device_model": "platform-api",
            "platform": "linux",
            "client_type": "desktop",
            "app_version": (app_version or "platform-api")[:32],
        }
        if captcha and captcha[0] and captcha[1]:
            body["captcha_id"] = captcha[0]
            body["captcha_code"] = captcha[1]
        try:
            status, payload = await self._request("POST", _LOGIN_PATH, json_body=body)
        except (httpx.HTTPError, XingsuanError) as exc:
            return LoginOutcome(
                status="error",
                message=redact_text(f"无法连接星算登录接口: {exc}", extra_secrets=(password,))[:300],
            )

        if 200 <= status < 300 and isinstance(payload, dict) and payload.get("access_token"):
            token = str(payload.get("access_token") or "")
            self._access_token = token
            user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
            return LoginOutcome(
                status="ok",
                access_token=token,
                refresh_token=str(payload.get("refresh_token") or ""),
                user_email=str(user.get("email") or email.strip()),
            )

        code, message, details = _error_of(payload)
        message = redact_text(message, extra_secrets=(password,))[:300]
        if code in CAPTCHA_CODES and code == "NEED_CAPTCHA":
            return LoginOutcome(
                status="need_captcha",
                message=message or "登录失败次数过多，请输入图形验证码",
                captcha=await self.fetch_captcha(),
            )
        if code == "CAPTCHA_INVALID":
            # 验证码错了也算一次失败，必须换一张新的给用户重试。
            return LoginOutcome(
                status="need_captcha",
                message=message or "图形验证码不正确",
                captcha=await self.fetch_captcha(),
            )
        if code == "INVALID_CREDENTIALS" or status in (401, 403):
            hint = ""
            remaining = details.get("threshold")
            fail_count = details.get("failCount")
            if isinstance(remaining, int) and isinstance(fail_count, int):
                left = max(0, int(remaining) - int(fail_count))
                hint = f"（再错 {left} 次需要输入验证码）" if left else ""
            return LoginOutcome(status="invalid_credentials", message=(message or "邮箱或密码不正确") + hint)
        return LoginOutcome(
            status="error",
            message=message or f"星算登录接口返回 HTTP {status}",
        )

    async def list_group_models(self) -> dict:
        """当前账号下的分组、密钥与模型清单（未登录则抛错）。"""
        status, payload = await self._request("GET", _GROUP_MODELS_PATH, auth=True)
        if status >= 400 or not isinstance(payload, dict):
            code, message, _details = _error_of(payload)
            raise XingsuanError(message or code or f"读取账号模型失败（HTTP {status}）")
        return payload

    async def fetch_balance(self) -> float | None:
        """当前账号的**权威可用余额**（元）；读不到返回 None。

        为什么读 ``/me`` 而不是像普通供应商那样走 newapi 兼容的两个端点：
        ``/me`` 直接下发 ``balance_cents``（星算服务端算好的真实可用余额），
        一次请求拿到结果，不依赖中转域是否暴露 billing 端点，也不用做
        「额度 - 已用」的减法——那个减法里的 ``total_usage`` 单位坑极多。

        注意 ``balance_cents`` 是**向下取整到分**的整数，所以 0 可能代表
        「真的没钱」也可能代表「还剩不到 1 分」。这里只做单位换算，
        不替上游改写语义。
        """
        status, payload = await self._request("GET", _ME_PATH, auth=True)
        if status >= 400 or not isinstance(payload, dict):
            return None
        user = payload.get("user") if isinstance(payload.get("user"), dict) else payload
        cents = user.get("balance_cents")
        if cents is None:
            return None
        try:
            return round(float(cents) / 100.0, 2)
        except (TypeError, ValueError):
            return None

    async def fetch_api_key_material(self, *, group_id: str) -> dict:
        """取某分组下可直接用于调用的密钥明文。

        星算会复用账号已有的可用密钥；没有才新建，所以这个接口可以重复调用。
        """
        from urllib.parse import urlencode

        query = urlencode({"group_id": group_id})
        status, payload = await self._request("GET", f"{_KEY_MATERIAL_PATH}?{query}", auth=True)
        if status >= 400 or not isinstance(payload, dict):
            code, message, _details = _error_of(payload)
            raise XingsuanError(message or code or f"读取账号密钥失败（HTTP {status}）")
        return payload


def model_capabilities_of(bucket: dict) -> dict[str, set[str]]:
    """把 group-models 的模型列表整成 ``{模型名: 声明能力集合}``。

    声明能力只用于**决定测什么**（比如没声明视频输入的模型不必花一次视频探测），
    能力本身仍然必须实测通过才算数，见 ``model_probe``。
    """
    out: dict[str, set[str]] = {}
    for model in (bucket.get("models") if isinstance(bucket.get("models"), list) else []):
        if not isinstance(model, dict):
            continue
        name = str(model.get("public_model_id") or "").strip()
        if not name:
            continue
        caps = {str(item).strip().lower() for item in (model.get("capabilities") or []) if str(item).strip()}
        out.setdefault(name, set()).update(caps)
    return out

"""扫码登录会话存储（内存 + 绝对截止时间）。

一次扫码 = 一个 session：前端/AI 先 POST 创建拿二维码，再轮询状态。
适配器自己的上下文放在 session.data 里（B站是 qrcode_key，浏览器方案是 browser_session）。

状态机（非终态 → 终态）::

    pending → scanned → confirming → verifying → success | error | expired

- ``deadline_at`` 是**绝对截止时间**，创建时 = now + ``qr_session_ttl``。平台要求
  人工过滑块（captcha）时，适配层通过 ``QrPoll.extend_seconds`` 告知，API 调
  :func:`extend_deadline` 把同一截止时间往后推——会话存活判定、GC、浏览器端
  ``_session_deadline`` 用同一口径，不会在用户正拖滑块时把会话掐掉。
- ``verifying`` 是「已拿到平台成功、正在落库与验活」阶段。并发轮询进入这里时
  只能拿到 ``pending / 正在完成登录校验``，绝不能提前拿到 ``success`` 但
  ``account_id`` 为空；真正终态要等账号事务提交后由 :func:`finish_qr` 写入。
- 终态在内存里保留 ``_ENDED_TTL`` 秒，让迟到的轮询回放真实原因（风控/确认超时）
  而不是一句与事实无关的「会话不存在」。
"""

import time
import uuid
from dataclasses import dataclass, field

from app.config import settings

# 非终态阶段（顺序即推进方向；verifying 之后只能进终态）。
PHASES = ("pending", "scanned", "confirming", "verifying")
# 允许「重新回到 pending」的阶段：抖音的码约 60s 自动换新，换码后平台状态回到 new，
# 用户需要重新扫。所以只有 verifying 是不可逆的。
_RESETTABLE_PHASES = frozenset({"pending", "scanned", "confirming"})


@dataclass
class QrSession:
    platform: str
    data: dict
    display_name: str = ""
    # 「重新扫码」用：显式指定要覆盖哪个账号。扫码失败过的账号常常**根本没有
    # external_id**（探活没过），靠身份匹配会走成"已有账号但身份不明 -> 409"，
    # 用户就没法原地重试。带上 account_id 就能精确覆盖那一个。
    account_id: int | None = None
    created: float = field(default_factory=time.time)
    # 绝对截止时间（unix 秒）。命中滑块验证时会往后推，见 extend_deadline。
    deadline_at: float = 0.0
    # 非终态阶段：pending / scanned / confirming / verifying。
    phase: str = "pending"
    # 会话结束后的**终态**（status/message）。会话本身会被移除，但终态要留一小会儿：
    # 否则任何迟到的轮询（同一 tick 的第二发请求、用户手快再点一次）都会撞上
    # "会话不存在或已过期"，把「已确认但拿不到登录态」「风控拦截」这类真实原因盖掉，
    # 用户看到的就是一句和事实无关的"过期"。真机排查时这一点最误导人。
    ended_status: str = ""
    ended_message: str = ""
    ended_at: float = 0.0
    ended_account_id: int | None = None

    def __post_init__(self) -> None:
        if not self.deadline_at:
            self.deadline_at = self.created + settings.qr_session_ttl

    @property
    def expired(self) -> bool:
        return time.time() > self.deadline_at

    @property
    def remaining(self) -> int:
        return max(0, int(self.deadline_at - time.time()))

    @property
    def ended(self) -> bool:
        return bool(self.ended_status)


_sessions: dict[str, QrSession] = {}

# 终态保留时长：够覆盖同一次操作里所有在途/重复的轮询，又不会无限堆积。
_ENDED_TTL = 120


def _gc_ended() -> None:
    now = time.time()
    for sid in [s for s, v in _sessions.items() if v.ended and now - v.ended_at > _ENDED_TTL]:
        _sessions.pop(sid, None)


def create(
    platform: str, data: dict, display_name: str = "", account_id: int | None = None
) -> str:
    _gc()
    _gc_ended()
    session_id = uuid.uuid4().hex
    _sessions[session_id] = QrSession(
        platform=platform, data=data, display_name=display_name, account_id=account_id
    )
    return session_id


def get(session_id: str) -> QrSession | None:
    sess = _sessions.get(session_id)
    # 已结束的会话不再返回给适配器（浏览器上下文早就关了），但终态仍在库里可查。
    if sess and sess.ended:
        return None
    if sess and sess.expired:
        _sessions.pop(session_id, None)
        return None
    return sess


def remove(session_id: str) -> None:
    """结束会话并保留终态（默认当作正常收尾，不覆盖已记的原因）。"""
    _sessions.pop(session_id, None)


def remaining_seconds(session_id: str) -> int | None:
    """会话还剩多少秒（用于创建响应的 expires_in 与轮询回传）。"""
    sess = _sessions.get(session_id)
    return sess.remaining if sess is not None else None


def extend_deadline(session_id: str, seconds: int) -> int | None:
    """把会话截止时间至少推后到 now + seconds（只增不减）；返回新的剩余秒数。"""
    sess = _sessions.get(session_id)
    if sess is None or sess.ended:
        return None
    if seconds and seconds > 0:
        sess.deadline_at = max(sess.deadline_at, time.time() + float(seconds))
    return sess.remaining


def set_phase(session_id: str, phase: str) -> str | None:
    """推进非终态阶段。已结束会话不动；verifying 不可回退。"""
    sess = _sessions.get(session_id)
    if sess is None or sess.ended:
        return None
    if phase not in PHASES:
        return sess.phase
    if sess.phase == "verifying" and phase != "verifying":
        return sess.phase
    if sess.phase != phase and phase == "pending" and sess.phase not in _RESETTABLE_PHASES:
        return sess.phase
    sess.phase = phase
    return sess.phase


def begin_verify(session_id: str) -> str:
    """成功轮询抢处理权，返回：

    - ``claimed``：本次抢到，调用方去落库/验活，结束后必须调 :func:`finish_qr`；
    - ``busy``：另一轮正在 verifying，调用方回 pending 让前端稍后再轮询；
    - ``ended``：会话已终态，调用方回放 :func:`terminal_status`；
    - ``expired``：会话已超时，已写成 expired 终态；
    - ``unknown``：会话不存在（从未创建 / 已被 GC）。
    """
    sess = _sessions.get(session_id)
    if sess is None:
        return "unknown"
    if sess.ended:
        return "ended"
    if sess.expired:
        finish(session_id, "expired", "二维码已超时，请重新发起")
        return "expired"
    if sess.phase == "verifying":
        return "busy"
    sess.phase = "verifying"
    return "claimed"


def finish(session_id: str, status: str, message: str = "") -> None:
    """把会话标记为结束，并记住真实原因；之后的轮询会如实回放这个原因。"""
    sess = _sessions.get(session_id)
    if sess is None:
        return
    sess.ended_status = status
    sess.ended_message = message
    sess.ended_at = time.time()
    sess.data = {}


def finish_success(session_id: str, account_id: int | None, message: str = "") -> None:
    """成功也是终态：重复轮询要回放"成功"，而不是回头说"会话不存在"。"""
    finish(session_id, "success", message)
    sess = _sessions.get(session_id)
    if sess is not None:
        sess.ended_account_id = account_id


def finish_qr(
    session_id: str,
    status: str,
    account_id: int | None = None,
    message: str = "",
) -> None:
    """扫码处理结束的唯一出口（必须在账号事务提交之后调用）。

    ``status == "success"`` 时带上落库后的 account_id；其余终态（error/expired）
    同样如实记录原因，供后续迟到轮询回放。
    """
    if status == "success":
        finish_success(session_id, account_id, message)
        return
    finish(session_id, status, message)
    if account_id is not None:
        # 验活失败也会把账号落库了：迟到轮询回放失败原因时一并带上账号 id，
        # 前端才能把"失败"定位到具体账号（例如提示重新扫码/更新凭证）。
        sess = _sessions.get(session_id)
        if sess is not None:
            sess.ended_account_id = account_id


def claim(session_id: str, status: str, message: str = "") -> bool:
    """占位：把会话标成终态，但允许后续 ``finish_success`` 补上 account_id。

    返回 True 表示本次调用抢到了处理权（此前未结束）；False 表示已被别人处理——
    调用方应放弃，避免并发轮询重复落库（一次扫码建两个账号）。

    保留给旧调用方/测试；新的成功轮询流程应使用 :func:`begin_verify` +
    :func:`finish_qr`（并发轮询期间不会出现「success 但 account_id 为空」）。
    """
    sess = _sessions.get(session_id)
    if sess is None or sess.ended:
        return False
    sess.ended_status = status
    sess.ended_message = message
    sess.ended_at = time.time()
    return True


def terminal_status(session_id: str) -> tuple[str, str, int | None] | None:
    """取已结束会话的终态 (status, message, account_id)；没有则 None。"""
    sess = _sessions.get(session_id)
    if sess is not None and sess.ended:
        return sess.ended_status, sess.ended_message, sess.ended_account_id
    return None


def _gc() -> None:
    # 已结束的记录由 _gc_ended 按 _ENDED_TTL 回收，别在这里按会话 TTL 提前删掉。
    for sid in [sid for sid, s in _sessions.items() if s.expired and not s.ended]:
        _sessions.pop(sid, None)

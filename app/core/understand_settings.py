"""视频理解的执行器配置：谁来做、要不要兜底、租约多长。

形状**刻意照抄** ``breakdown_settings``（同一套 ``system_setting`` KV + 读取侧兜底），
因为「谁来做这件事」在两个功能上是同一个问题，两套写法只会让用户在两页之间看到不一致。

与拆解的两处**有意不同**，各有理由：

- 默认 ``internal``（拆解默认 ``external``）：拆解只要转录文本，外派零成本；视频理解要
  视频文件，外派要求外部能连回平台。把新用户的主要加工路径默认指到一个可能不通的地方，
  是拿「没配 agent」当「配错了」。
- ``internal_fallback`` 默认 ``false``（拆解默认 ``true``）：拆解兜底只花一次文本调用；
  视频理解兜底要**再压一次视频**（实测 18 分钟片压到 15MB 需 313 秒）。无人认领通常是
  「外部没接上」，默认兜底等于悄悄烧算力。

``off`` 是第三个取值的意义：用户明确说「我不用这个功能」。它与「没配置」走同一条跳过路径，
但原因码不同——两者给用户的下一步动作不一样（一个去设置页打开，一个去配模型）。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import SystemSetting

# system_setting key（单一事实来源；API / dispatch / worker 复用此映射）。
UNDERSTAND_KEYS: dict[str, str] = {
    "executor": "understand_executor",
    "internal_fallback": "understand_internal_fallback",
    "claim_lease_min": "understand_claim_lease_min",
    "max_attempts": "understand_max_attempts",
}

EXECUTOR_INTERNAL = "internal"
EXECUTOR_EXTERNAL = "external"
EXECUTOR_OFF = "off"

EXECUTORS = (EXECUTOR_INTERNAL, EXECUTOR_EXTERNAL, EXECUTOR_OFF)

_DEFAULTS: dict[str, tuple[object, str]] = {
    "understand_executor": (EXECUTOR_INTERNAL, "str"),
    "understand_internal_fallback": (False, "bool"),
    # 30 分钟覆盖实测最长理解（含一次 313 秒压片）+ 人工排查余量。
    "understand_claim_lease_min": (30, "int"),
    "understand_max_attempts": (3, "int"),
}


def _coerce(raw, default, kind: str):
    """与 breakdown_settings._coerce 同语义：空/非法一律回退默认。"""
    if raw is None or str(raw) == "":
        return default
    try:
        if kind == "int":
            return int(str(raw).strip())
        if kind == "bool":
            text = str(raw).strip().lower()
            if text in ("1", "true", "yes", "on"):
                return True
            if text in ("0", "false", "no", "off"):
                return False
            return default
        return str(raw)
    except (TypeError, ValueError):
        return default


def resolve_understand_settings_from_rows(rows: dict[str, str]) -> dict:
    """从 system_setting 行映射解析理解配置（不依赖 DB Session，便于测试）。

    返回键是短名（``executor`` / ``internal_fallback`` / ...），与 ``UNDERSTAND_KEYS`` 一致。
    """
    out: dict = {}
    for key, (default, kind) in _DEFAULTS.items():
        short = key[len("understand_"):]
        value = _coerce(rows.get(key), default, kind)
        if kind == "int":
            if not isinstance(value, int) or isinstance(value, bool):
                value = default
            # 0 次认领等于「永不外放」，1 分钟租约等于「刚认领就失联」——都是误配，
            # 回退默认比让外部 agent 永远认领不到更可解释。
            if value < 1:
                value = default
        if key == "understand_executor" and value not in EXECUTORS:
            # 手改 KV 写错时回退 internal：写错的人想要的几乎一定不是「平台别再理解了」。
            # 静默停摆比报错更难被发现（与拆解同一判断，理由逐字相同）。
            value = EXECUTOR_INTERNAL
        out[short] = value
    return out


def get_understand_settings(db: Session) -> dict:
    """返回理解配置（短名 -> 值），缺失/非法回退内置默认。"""
    rows = {s.key: s.value for s in db.scalars(select(SystemSetting)).all()}
    return resolve_understand_settings_from_rows(rows)

"""转录执行方式配置：平台 worker 自己跑，还是交给外部 GPU Agent 认领。

形状照抄 ``understand_settings`` / ``breakdown_settings``（同一套 ``system_setting``
KV + 读取侧兜底）。区别在于「谁来做转录」是比理解/拆解更底层的通道开关：

- 设置页写入 ``system_setting['transcribe_executor']`` 后立即生效，不需要重启；
  worker 每条车道循环、外部认领接口、状态接口都读取同一份判定；
- 没有写入过设置时回退到部署环境变量 ``PLATFORM_TRANSCRIBE_EXECUTOR``（默认
  ``internal``），所以老部署脚本/容器配置继续可用；
- 非法值（手改 KV 写错）回退到环境变量默认值，不让平台悄悄停掉转录。
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.config import settings
from app.models import SystemSetting

SETTING_KEY = "transcribe_executor"

EXECUTOR_INTERNAL = "internal"
EXECUTOR_EXTERNAL = "external"
EXECUTORS = (EXECUTOR_INTERNAL, EXECUTOR_EXTERNAL)


def env_executor() -> str:
    """部署环境变量给出的默认执行方式；非法值按 internal 处理。"""
    raw = (settings.transcribe_executor or EXECUTOR_INTERNAL).strip().lower()
    return raw if raw in EXECUTORS else EXECUTOR_INTERNAL


def get_executor(db: Session | None = None) -> tuple[str, str]:
    """返回 ``(executor, source)``，source 为 ``setting`` 或 ``env``。"""
    if db is not None:
        row = db.get(SystemSetting, SETTING_KEY)
        raw = (row.value if row is not None else "").strip().lower()
        if raw in EXECUTORS:
            return raw, "setting"
    return env_executor(), "env"


def get_transcribe_settings(db: Session) -> dict:
    executor, source = get_executor(db)
    return {
        "executor": executor,
        "source": source,
        "env_default": env_executor(),
    }


def set_executor(db: Session, executor: str) -> dict:
    value = str(executor or "").strip().lower()
    if value not in EXECUTORS:
        raise ValueError("executor 只能是 internal 或 external")
    row = db.get(SystemSetting, SETTING_KEY)
    if row is None:
        row = SystemSetting(key=SETTING_KEY)
        db.add(row)
    row.value = value
    db.commit()
    return get_transcribe_settings(db)

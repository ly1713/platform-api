"""版本持久化：把网页升级的目标版本写回 .env，确保重启不回退。

为什么必须有这个模块：
升级时 updater 用临时环境变量 `PLATFORM_VERSION=vX docker compose pull/up` 重建服务，
但**不从盘上记住**这个版本。于是下一次 `docker compose up -d`（或宿主机重启、watchdog
拉起）会按 .env 里的默认值解析镜像 tag，把服务静默切回旧版本——网页升级名存实亡。

修法：升级成功后把 `PLATFORM_VERSION=<版本>` 原子写回 compose 同目录的 .env，
让"当前版本"成为持久事实。写入委托给 :mod:`app.ops.envfile`（与安装脚本、运维 CLI
共用同一套 shell 风格解析/引号/原子写/EBUSY 兜底/属主权限保留逻辑）。

同一个动作还负责 `PLATFORM_UPDATER_VERSION`：边车镜像 tag 默认跟随主版本，
但 .env 里一旦单独钉着它，边车就再也不跟着升（连续六次踩到，见
``write_pinned_version`` 的说明）。
"""

from __future__ import annotations

import os  # noqa: F401 - tests monkeypatch this module's os.replace hook
from pathlib import Path

from app.ops import envfile

_KEY = "PLATFORM_VERSION"
# 边车镜像 tag。compose 里是 `PLATFORM_UPDATER_VERSION:-${PLATFORM_VERSION:-latest}`，
# 只要 .env 单独钉着这一条，边车就永远停在那个版本——主版本升到 N 次它也原地不动。
_KEY_UPDATER = "PLATFORM_UPDATER_VERSION"


def read_pinned_version(env_path: str | Path, key: str = _KEY) -> str | None:
    """读取 .env 中固定的版本；文件不存在或无该键返回 None。"""
    path = Path(env_path)
    if not path.exists():
        return None
    try:
        values = envfile.read_env(path)
    except envfile.EnvFileError:
        # Tolerate hand-edited/legacy files that the strict parser rejects;
        # reading a version must never crash an upgrade.
        values = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith(f"{key}="):
                values[key] = stripped.split("=", 1)[1].strip().strip('"').strip("'")
                break
    value = str(values.get(key) or "").strip()
    return value or None


def write_pinned_version(
    env_path: str | Path, version: str, *, updater_version: str | None = None
) -> None:
    """把 `PLATFORM_VERSION=version` 原子写回 .env，保留其余内容。

    ``updater_version`` 给定时同时写 ``PLATFORM_UPDATER_VERSION``。

    为什么需要这第二个键（2026-12-03 起连续六次踩到，v1.0.30 才修）：
    compose 里边车镜像是 ``${PLATFORM_UPDATER_VERSION:-${PLATFORM_VERSION:-latest}}``。
    只写 ``PLATFORM_VERSION`` 时，只要 .env 里已经钉着一条更旧的
    ``PLATFORM_UPDATER_VERSION``，边车就永远不跟着升——网页一键升级"成功"了，
    跑的还是几个版本前的边车。更糟的是那条旧边车镜像哪天被清掉，下次
    ``docker compose up -d`` 直接 manifest unknown，一键升级入口消失。

    反过来也不能无条件跟着写：目标版本可能**没有**配套边车镜像（回溯旧版、
    仓库迁移）。所以是否传 ``updater_version`` 由调用方探测后决定——见
    ``service._updater_image_available``。

    具体写盘（保留注释与其它行、替换/去重键、临时文件 + rename、EBUSY 原地写、
    保留原属主/权限、新文件 600）全部由 :func:`app.ops.envfile.upsert_env` 负责。
    """
    from app.core.version_re import is_valid_version

    if not is_valid_version(version):
        raise ValueError(f"非法版本号，拒绝写入 .env：{version!r}")
    if updater_version is not None and not is_valid_version(updater_version):
        raise ValueError(f"非法边车版本号，拒绝写入 .env：{updater_version!r}")

    updates: dict[str, object] = {_KEY: version}
    if updater_version is not None:
        updates[_KEY_UPDATER] = updater_version
    envfile.upsert_env(env_path, updates)

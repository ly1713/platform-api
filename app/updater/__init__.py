"""升级边车（updater sidecar）——见 service.py。

为什么单独一个服务：一键升级需要控制 Docker（pull + recreate api/worker）。
把 docker socket 交给主 API 进程 = 把最高权限暴露给对外服务的攻击面。
这里隔离成独立进程，且：
- 不映射任何宿主端口，只在 compose 内部网络可达；
- 所有升级请求必须带共享密钥 X-Updater-Token；
- 版本号过白名单正则，拒绝任意 tag / shell 片段；
- 只操作 platform-api / platform-worker，绝不动 db 和自己。

**导入本包不加载 FastAPI 应用。** 这里刻意做成惰性：
`app.updater.versionstate` 是个纯写盘模块，`scripts/pin_env_version.py` 要在**宿主机**
上单独调用它（升级脚本的环境，没有服务端环境变量）。如果 `__init__` 在导入时就把
`service`（进而 `app.config`）拉起来，`Settings()` 会把部署目录 .env 里的
`PLATFORM_VERSION` 当成未知字段直接抛 `ValidationError` —— 一个「写一行版本号」的
工具被整条服务端配置链拖死。2026-12-09 实测踩到。

服务本身仍按原样用 `uvicorn app.updater.service:app` 启动，不经过这里。
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - 仅给类型检查器看
    from fastapi import FastAPI as _FastAPI

    app: _FastAPI

__all__ = ["app"]


def __getattr__(name: str):
    """惰性转出 ``app``：真正要用时才导入 service。"""
    if name == "app":
        from app.updater.service import app as _app

        return _app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

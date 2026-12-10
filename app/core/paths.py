"""数据目录相关的纯路径工具（**不依赖 app.config**）。

为什么单独成一个模块：桌面版启动器必须**先**决定数据目录、**再**把 SQLite 地址
写进环境、**最后**才能导入 ``app.config``。可 ``app.config`` 是模块级单例
（末尾 ``settings = Settings()``），一旦被导入，``database_url`` 就定型了，
之后再写环境变量完全无效。

这几个函数原本就写在 ``app.config`` 里，于是启动器只要调用它们就顺手把
``app.config`` 导了进来，``settings`` 定型成**默认 PostgreSQL 地址**，桌面版
（只用 SQLite、不装 psycopg2）在建库第一步就死：
``ModuleNotFoundError: No module named 'psycopg2'``。

2026-12-10 在 M1 上解压绿色包双击 ``start.command`` 实测复现。修法就是把纯路径
逻辑下沉到本模块这个叶子节点（只依赖 os/sys/pathlib），让启动器能在完全不碰
``app.config`` 的前提下做完这三件事。``app.config`` 继续 re-export 这些名字，
既有调用方不受影响。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def portable_data_dir() -> Path:
    """各平台约定的用户数据目录，桌面版数据落在这里。

      - Windows: %LOCALAPPDATA%\\XingCai
      - macOS:   ~/Library/Application Support/XingCai
      - 其它:    ~/.local/share/XingCai
    """
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "XingCai"


def source_data_dir() -> Path:
    """源码/容器形态的数据目录（仓库旁的 data/）。"""
    return Path(__file__).resolve().parent.parent.parent / "data"


def is_writable_dir(path: Path) -> bool:
    """真实写一个探针文件判断目录可写。

    ``os.access(W_OK)`` 在 Windows 上不可靠（对 ACL 与 UAC 虚拟化都不敏感），
    所以直接写。
    """
    probe = path / ".write-probe"
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False

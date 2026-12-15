"""存储路径与任务临时工作区的统一约定。

素材数据目录里只允许放**交付物**（视频/音频/字幕/NFO）。中间产物（压缩后的
``inline.mp4``、切片 ``chunk_XX.mp4``、解码出的 PCM）以前散落在素材目录下的
``_inline`` / ``_cover`` 子目录里：任务崩了就永久残留，清理逻辑也不知道它们存在，
孤儿扫描还会把它们当成用户文件报出来。

现在一律放进 :class:`JobWorkspace`：位于系统临时根（可用 ``PLATFORM_WORKSPACE_DIR``
覆盖），任务结束（成功、失败、取消）在 ``finally`` 里整目录删除。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path


def _default_workspace_root() -> Path:
    return Path(tempfile.gettempdir()) / "xsai-workbench"


@dataclass(frozen=True)
class StoragePaths:
    """一份存储布局的只读视图（数据根 / 缓存根 / 临时工作区根）。"""

    data_root: Path
    cache_root: Path
    workspace_root: Path

    @property
    def cover_cache(self) -> Path:
        return self.cache_root / "cover_cache"

    @property
    def media_cache(self) -> Path:
        return self.cache_root / "media_cache"

    @classmethod
    def current(cls) -> "StoragePaths":
        from app.config import settings

        data_root = Path(settings.data_dir)
        workspace = getattr(settings, "workspace_dir", None)
        workspace_root = Path(workspace) if workspace else _default_workspace_root()
        # 缓存目录历史上就在 data_dir 下（cover_cache / media_cache），保持位置不变，
        # 只是把“去哪儿找”收成一个入口。
        return cls(data_root=data_root, cache_root=data_root, workspace_root=workspace_root)


class JobWorkspace:
    """一次任务独占的临时目录，退出时整目录删除（同步/异步 with 均可）。"""

    def __init__(
        self,
        job_id: int | str | None = None,
        asset_id: int | str | None = None,
        *,
        root: str | os.PathLike[str] | None = None,
        prefix: str = "",
    ) -> None:
        base = Path(root) if root is not None else StoragePaths.current().workspace_root
        label = f"{prefix}job-{job_id}" if job_id is not None else f"{prefix}inline"
        if asset_id is not None:
            label += f"-asset-{asset_id}"
        slug = uuid.uuid4().hex[:8]
        self._path = base / f"{label}-{os.getpid()}-{slug}"

    @property
    def path(self) -> Path:
        """目录路径本身（**不**创建）。创建由 :meth:`ensure` 或 :meth:`file` 负责。

        以前 ``path`` 一读取就 mkdir，``cleanup()`` 之后再访问 ``path`` 又会把空
        目录建回来——清理断言和调试查看都会「复活」残留目录。
        """
        return self._path

    def ensure(self) -> Path:
        self._path.mkdir(parents=True, exist_ok=True)
        return self._path

    def file(self, name: str) -> Path:
        """工作区内的一个文件路径（父目录按需创建）。"""
        target = self._path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def cleanup(self) -> None:
        shutil.rmtree(self._path, ignore_errors=True)

    def __enter__(self) -> "JobWorkspace":
        self.ensure()
        return self

    def __exit__(self, *_exc) -> bool:
        self.cleanup()
        return False

    async def __aenter__(self) -> "JobWorkspace":
        self.ensure()
        return self

    async def __aexit__(self, *_exc) -> bool:
        self.cleanup()
        return False

"""任务临时工作区：路径隔离、按需创建、退出即整目录清理。"""

import asyncio

from app.core.workspace import JobWorkspace, StoragePaths


def test_job_workspace_creates_cleans_and_names_file(tmp_path):
    ws = JobWorkspace(42, 7, root=tmp_path, prefix="understand-")
    assert not ws.path.exists()  # 懒创建：没用就不在磁盘上落空目录
    target = ws.file("nested/chunk_01.mp4")
    target.write_bytes(b"data")
    assert ws.path.exists()
    assert target.is_file()
    assert "job-42" in ws.path.name
    assert "asset-7" in ws.path.name
    assert ws.path.name.startswith("understand-")

    ws.cleanup()
    assert not ws.path.exists()
    ws.cleanup()  # 幂等


def test_job_workspace_context_manager_cleans_on_exception(tmp_path):
    try:
        with JobWorkspace(root=tmp_path) as ws:
            path = ws.file("x.txt")
            path.write_text("x")
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert not path.exists()
    assert not ws.path.exists()


def test_job_workspace_async_context_manager(tmp_path):
    async def run():
        async with JobWorkspace(root=tmp_path, prefix="a-") as ws:
            path = ws.file("y.txt")
            path.write_text("y")
            assert path.exists()
        return ws, path

    ws, path = asyncio.run(run())
    assert not path.exists()
    assert not ws.path.exists()


def test_storage_paths_use_configured_workspace_dir(monkeypatch, tmp_path):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "workspace_dir", tmp_path / "work")
    paths = StoragePaths.current()
    assert paths.data_root == tmp_path / "data"
    assert paths.cache_root == tmp_path / "data"
    assert paths.cover_cache == tmp_path / "data" / "cover_cache"
    assert paths.media_cache == tmp_path / "data" / "media_cache"
    assert paths.workspace_root == tmp_path / "work"

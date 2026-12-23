"""whisper 模型缓存与加载超时（2026-12-23 NAS heavy 车道卡死事故回归）。

事实前提：升级重建 worker 容器会丢掉 HF 默认缓存；首次下载走 xet 传输无限挂起，
一条 transcribe 任务把默认 1 槽的 heavy 车道占死 16 小时。这里守住：

1. 模块导入即关闭 xet 并给下载/元数据设超时（env 可覆盖）。
2. 模型缓存默认落在持久卷 data_dir/whisper-models，可用 whisper_model_dir 覆盖。
3. 缓存里已有 HF 快照（model.bin）时直接按本地目录加载，完全不碰网络。
4. 加载（含下载）有超时，超时后抛错并记住原因，冷却期内快速失败。
"""

import os
import subprocess
import sys
import threading

import pytest

from app.config import settings


@pytest.fixture
def fresh_model_state(monkeypatch):
    import app.modules.transcription as t

    monkeypatch.setattr(t, "_model", None)
    monkeypatch.setattr(t, "_model_key", None)
    monkeypatch.setattr(t, "_model_loader", None)
    monkeypatch.setattr(t, "_model_loader_started_at", 0.0)
    monkeypatch.setattr(t, "_model_load_error", "")
    monkeypatch.setattr(t, "_model_load_error_at", 0.0)
    monkeypatch.setattr(t, "_resolve_device", lambda device: ("cpu", "int8"))
    return t


def test_import_sets_hf_xet_and_timeout_defaults():
    env = {k: v for k, v in os.environ.items() if not k.startswith("HF_HUB_")}
    res = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, app.modules.transcription; "
            "print(os.environ.get('HF_HUB_DISABLE_XET'), "
            "os.environ.get('HF_HUB_DOWNLOAD_TIMEOUT'), "
            "os.environ.get('HF_HUB_ETAG_TIMEOUT'))",
        ],
        cwd=os.getcwd(),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "1 30 30"


def test_model_cache_root_default_and_override(monkeypatch, tmp_path):
    import app.modules.transcription as t

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "whisper_model_dir", "")
    assert t._model_cache_root() == tmp_path / "whisper-models"

    custom = tmp_path / "custom-models"
    monkeypatch.setattr(settings, "whisper_model_dir", str(custom))
    assert t._model_cache_root() == custom


def _make_snapshot(cache_root, repo_id, rev="abc123", size=1_000_001):
    snap = cache_root / f"models--{repo_id.replace('/', '--')}" / "snapshots" / rev
    snap.mkdir(parents=True)
    with open(snap / "model.bin", "wb") as f:
        f.truncate(size)
    return snap


def test_resolve_local_model_path(tmp_path):
    import app.modules.transcription as t

    cache_root = tmp_path / "cache"
    assert t._resolve_local_model_path("medium", cache_root) is None

    # model.bin 太小视为没下完
    _make_snapshot(cache_root, "Systran/faster-whisper-medium", rev="tiny", size=100)
    assert t._resolve_local_model_path("medium", cache_root) is None

    snap = _make_snapshot(cache_root, "Systran/faster-whisper-medium", rev="ok")
    assert t._resolve_local_model_path("medium", cache_root) == str(snap)

    # 直接传仓库 id 也能找到
    assert t._resolve_local_model_path("Systran/faster-whisper-medium", cache_root) == str(snap)
    # 未知名字不猜
    assert t._resolve_local_model_path("not-a-model", cache_root) is None

    # 直接传本地目录（含 model.bin）
    direct = tmp_path / "direct-model"
    direct.mkdir()
    (direct / "model.bin").write_bytes(b"x")
    assert t._resolve_local_model_path(str(direct), cache_root) == str(direct)


class _FakeWhisperModel:
    calls: list = []

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        _FakeWhisperModel.calls.append((args, kwargs))


class _FakeModule:
    WhisperModel = _FakeWhisperModel


def test_load_model_prefers_local_snapshot(monkeypatch, tmp_path, fresh_model_state):
    t = fresh_model_state
    _FakeWhisperModel.calls = []
    monkeypatch.setitem(sys.modules, "faster_whisper", _FakeModule)
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "whisper_model_dir", "")
    cache_root = tmp_path / "whisper-models"
    snap = _make_snapshot(cache_root, "Systran/faster-whisper-medium")

    model = t._load_model("medium", "cpu")
    assert isinstance(model, _FakeWhisperModel)
    assert _FakeWhisperModel.calls == [((str(snap),), {"device": "cpu", "compute_type": "int8"})]
    assert t._model_key == ("medium", "cpu", "int8")
    assert t._model_load_error == ""
    # 已缓存：第二次直接返回，不再加载
    assert t._load_model("medium", "cpu") is model
    assert len(_FakeWhisperModel.calls) == 1


def test_load_model_downloads_into_persistent_cache(monkeypatch, tmp_path, fresh_model_state):
    t = fresh_model_state
    _FakeWhisperModel.calls = []
    monkeypatch.setitem(sys.modules, "faster_whisper", _FakeModule)
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "whisper_model_dir", "")
    cache_root = tmp_path / "whisper-models"

    t._load_model("medium", "cpu")
    assert _FakeWhisperModel.calls == [
        (("medium",), {"device": "cpu", "compute_type": "int8", "download_root": str(cache_root)})
    ]
    assert cache_root.is_dir()


def test_load_model_timeout_and_cooldown(monkeypatch, tmp_path, fresh_model_state):
    t = fresh_model_state
    monkeypatch.setitem(sys.modules, "faster_whisper", _FakeModule)
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "whisper_load_timeout_seconds", 1)

    started = threading.Event()
    release = threading.Event()

    def stuck_resolve(name, root):
        started.set()
        release.wait(10)
        raise RuntimeError("stuck loader finally failed")

    monkeypatch.setattr(t, "_resolve_local_model_path", stuck_resolve)
    try:
        with pytest.raises(RuntimeError) as ei:
            t._load_model("medium", "cpu")
        assert "加载超时" in str(ei.value)
        assert "whisper-models" in str(ei.value)
        assert started.wait(5)
        loader = t._model_loader
        assert loader is not None and loader.is_alive()

        # 冷却期内再次调用：直接复用上次失败原因，不新起加载线程
        with pytest.raises(RuntimeError) as ei2:
            t._load_model("medium", "cpu")
        assert "加载超时" in str(ei2.value)
        assert t._model_loader is loader
    finally:
        release.set()
        if t._model_loader is not None:
            t._model_loader.join(5)


def test_load_model_remembered_error_raises_fast(monkeypatch, fresh_model_state):
    import time as _time

    t = fresh_model_state
    monkeypatch.setattr(settings, "whisper_load_timeout_seconds", 600)
    t._model_load_error = "previous failure"
    t._model_load_error_at = _time.monotonic()

    with pytest.raises(RuntimeError, match="previous failure"):
        t._load_model("medium", "cpu")
    assert t._model_loader is None


def test_resolve_local_model_path_falls_back_without_faster_whisper(monkeypatch, tmp_path):
    """测试/快速环境没装 faster_whisper 时，标准模型名也要能命中本地缓存。"""
    import app.modules.transcription as t

    cache_root = tmp_path / "cache"
    snap = _make_snapshot(cache_root, "Systran/faster-whisper-medium")
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    monkeypatch.setitem(sys.modules, "faster_whisper.utils", None)
    assert t._resolve_local_model_path("medium", cache_root) == str(snap)

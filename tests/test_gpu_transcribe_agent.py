"""本机 GPU 转录 agent 脚本的跨平台小工具单测。"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "gpu_transcribe_agent.py"


@pytest.fixture()
def agent_module():
    spec = importlib.util.spec_from_file_location("gpu_transcribe_agent_test", SCRIPT_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_load_env_file_parses_and_preserves_process_env(agent_module, tmp_path, monkeypatch):
    env_file = tmp_path / "env"
    env_file.write_text(
        "\n".join(
            [
                "# comment",
                "",
                "XSAI_TEST_A=plain",
                "export XSAI_TEST_B='quoted value'",
                'XSAI_TEST_C="double quoted"',
                "XSAI_TEST_EXISTING=from-file",
                "NOT_A_PAIR",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("XSAI_TEST_EXISTING", "from-process")
    monkeypatch.delenv("XSAI_TEST_A", raising=False)
    monkeypatch.delenv("XSAI_TEST_B", raising=False)
    monkeypatch.delenv("XSAI_TEST_C", raising=False)
    monkeypatch.delenv("NOT_A_PAIR", raising=False)

    assert agent_module.load_env_file(env_file) == env_file
    assert os.environ["XSAI_TEST_A"] == "plain"
    assert os.environ["XSAI_TEST_B"] == "quoted value"
    assert os.environ["XSAI_TEST_C"] == "double quoted"
    assert os.environ["XSAI_TEST_EXISTING"] == "from-process"
    assert "NOT_A_PAIR" not in os.environ

    assert agent_module.load_env_file(tmp_path / "missing") is None


def test_map_local_path_posix_and_windows_target(agent_module, tmp_path):
    posix_map = [("/mnt/douyin-archive", str(tmp_path / "抖音案例库"))]
    mapped = agent_module.map_local_path("/mnt/douyin-archive/a/b.mp4", posix_map)
    assert mapped == os.path.join(str(tmp_path / "抖音案例库"), "a", "b.mp4")
    assert agent_module.map_local_path("/mnt/douyin-archive", posix_map) == str(tmp_path / "抖音案例库")
    assert agent_module.map_local_path("/mnt/other/x.mp4", posix_map) is None
    assert agent_module.map_local_path("", posix_map) is None

    # Windows 目标路径（正斜杠）：按本机分隔符拼尾段，不把反斜杠当远程路径分隔符。
    win_map = [("/mnt/douyin-archive", "D:/素材库/抖音案例库")]
    win_mapped = agent_module.map_local_path("/mnt/douyin-archive/a/b.mp4", win_map)
    assert win_mapped == os.path.join("D:/素材库/抖音案例库", "a", "b.mp4")


def test_child_line_queue_streams_and_signals_eof(agent_module):
    child = subprocess.Popen(
        [sys.executable, "-c", "print('one'); print('two')"],
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        lines = agent_module._child_line_queue(child)
        assert agent_module._child_line_queue(child) is lines
        assert lines.get(timeout=5).strip() == "one"
        assert lines.get(timeout=5).strip() == "two"
        assert lines.get(timeout=5) is None
    finally:
        child.wait(timeout=5)

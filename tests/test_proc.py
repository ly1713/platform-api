"""外部工具统一入口 ``proc.run_tool``：输出、超时、取消、管道不死锁。

旧实现散在各模块里同步 ``subprocess.run/communicate``：卡住事件循环、ffmpeg
超时永远挂着、只读 stdout 不读 stderr 时子进程写满管道死锁、取消后子进程变孤儿。
"""

import asyncio
import sys
import time
from pathlib import Path

import pytest

from app.core import proc


def test_run_tool_captures_output():
    res = asyncio.run(
        proc.run_tool([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr)"])
    )
    assert res.ok
    assert res.returncode == 0
    assert "out" in res.stdout
    assert "err" in res.stderr
    assert res.tail().startswith("err")


def test_run_tool_timeout_kills_process_and_returns_timed_out():
    started = time.monotonic()
    res = asyncio.run(proc.run_tool([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.3))
    elapsed = time.monotonic() - started
    assert res.timed_out is True
    assert res.ok is False
    assert elapsed < 5


def test_run_tool_cancel_token_raises_cancelled_error():
    async def run():
        token = proc.CancelToken()
        task = asyncio.create_task(
            proc.run_tool([sys.executable, "-c", "import time; time.sleep(30)"], cancel=token)
        )
        await asyncio.sleep(0.2)
        token.cancel("worker 停止")
        with pytest.raises(asyncio.CancelledError):
            await task

    started = time.monotonic()
    asyncio.run(run())
    assert time.monotonic() - started < 5


def test_run_tool_does_not_deadlock_on_large_stderr():
    """stderr 写满管道（> 64KB）也必须正常结束，而不是等 stderr 被读取。"""
    script = (
        "import sys\n"
        "sys.stderr.write('e' * (1024 * 1024))\n"
        "sys.stderr.flush()\n"
        "sys.stdout.write('done')\n"
    )
    res = asyncio.run(proc.run_tool([sys.executable, "-c", script], timeout=10, max_output=4096))
    assert res.ok
    assert res.stdout == "done"
    assert len(res.stderr.encode("utf-8")) <= 4096


def test_run_tool_writes_output_files(tmp_path):
    out_path = tmp_path / "m.out"
    err_path = tmp_path / "m.err"
    script = (
        "import sys\n"
        "sys.stdout.write('O' * 4096)\n"
        "sys.stderr.write('E' * 4096)\n"
    )
    res = asyncio.run(
        proc.run_tool(
            [sys.executable, "-c", script],
            stdout_path=out_path,
            stderr_path=err_path,
            timeout=10,
        )
    )
    assert res.ok
    assert out_path.read_text() == "O" * 4096
    assert err_path.read_text() == "E" * 4096


def test_cancel_scope_and_check_cancelled():
    token = proc.CancelToken()
    with proc.cancel_scope(token):
        token.cancel("停止")
        assert proc.current_cancel() is token
        with pytest.raises(asyncio.CancelledError, match="停止"):
            proc.check_cancelled()
    assert proc.current_cancel() is None


def test_spawn_background_starts_and_terminates_process_group():
    async def run():
        child = await proc.spawn_background(
            [sys.executable, "-c", "import time; time.sleep(30)"]
        )
        try:
            assert child.pid > 0
            assert child.poll() is None
            await child.terminate()
            code = await child.wait(timeout=5)
            assert child.poll() is not None
            assert code is not None
        finally:
            if child.poll() is None:
                await child.kill()
                await child.wait()

    asyncio.run(run())


def test_spawn_background_wait_timeout_kills():
    async def run():
        child = await proc.spawn_background(
            [sys.executable, "-c", "import time; time.sleep(30)"]
        )
        try:
            with pytest.raises(TimeoutError):
                await child.wait(timeout=0.1)
            assert child.poll() is None
        finally:
            await child.kill()
            await child.wait()

    asyncio.run(run())


def test_run_tool_stdout_path_only_does_not_misindex_stderr(tmp_path):
    """只重定向 stdout 时 drain 只剩 stderr：修复前 outputs[1] 会 IndexError。"""
    out_path = tmp_path / "m.out"
    script = "import sys\nsys.stdout.write('OUT')\nsys.stderr.write('ERR')\n"
    res = asyncio.run(
        proc.run_tool(
            [sys.executable, "-c", script],
            stdout_path=out_path,
            timeout=10,
        )
    )
    assert res.ok
    assert out_path.read_text() == "OUT"
    assert res.stdout == ""
    assert res.stderr == "ERR"


def test_run_tool_stderr_path_only_returns_stdout(tmp_path):
    err_path = tmp_path / "m.err"
    script = "import sys\nsys.stdout.write('OUT')\nsys.stderr.write('ERR')\n"
    res = asyncio.run(
        proc.run_tool(
            [sys.executable, "-c", script],
            stderr_path=err_path,
            timeout=10,
        )
    )
    assert res.ok
    assert res.stdout == "OUT"
    assert res.stderr == ""
    assert err_path.read_text() == "ERR"

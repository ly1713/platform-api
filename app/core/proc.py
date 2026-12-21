"""外部工具（ffmpeg / ffprobe 等）的唯一异步入口。

为什么要有这一层：worker 跑在 asyncio 事件循环里，一次同步 ``subprocess.run``
会冻结整个进程的所有车道（下载、采集、转录全部停摆）。超时、取消、管道
阻塞（只读 stdout 不读 stderr 导致子进程写满 stderr 卡死）也必须由一处统一
处理，而不是每个调用点各自拼 ``subprocess.Popen``。

约定：
- 用 ``start_new_session=True`` 让子进程自成进程组；超时/取消时整组 SIGKILL，
  ffmpeg 的子进程不会被留成孤儿。
- stdout/stderr 并发排空，只保留尾部 ``max_output`` 字节（日志用途）；
  需要完整产物时用 ``stdout_path`` / ``stderr_path`` 直接写到文件。
- 超时返回 ``ToolResult(timed_out=True)``；取消（取消令牌或任务 cancel）会杀进程并
  抛 ``asyncio.CancelledError``，由 worker 负责把任务放回队列。
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import signal
from collections import defaultdict, deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MAX_OUTPUT = 64 * 1024


class CancelToken:
    """协作式取消信号：worker 停止时先置令牌，给 handler 一个体面的收尾窗口。"""

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self.reason = ""

    def cancel(self, reason: str = "") -> None:
        if not self._event.is_set():
            self.reason = reason
            self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> str:
        await self._event.wait()
        return self.reason


_current_cancel: contextvars.ContextVar[CancelToken | None] = contextvars.ContextVar(
    "xsai_cancel_token", default=None
)


def current_cancel() -> CancelToken | None:
    return _current_cancel.get()


@contextmanager
def cancel_scope(token: CancelToken | None):
    reset = _current_cancel.set(token)
    try:
        yield token
    finally:
        _current_cancel.reset(reset)


def check_cancelled(cancel: CancelToken | None = None) -> None:
    token = cancel if cancel is not None else current_cancel()
    if token is not None and token.cancelled:
        raise asyncio.CancelledError(token.reason or "任务已取消")


class BackgroundProcess:
    """Handle for a long-running process started via the shared proc boundary.

    Xvfb / browser-like sidecar processes must stay alive while the request is
    served, so they cannot use :func:`run_tool` (which waits for completion).
    They still go through ``asyncio.create_subprocess_exec`` here so process
    group cleanup and signal handling stay in one place.
    """

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc

    @property
    def pid(self) -> int:
        return self._proc.pid

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode

    def poll(self) -> int | None:
        return self._proc.returncode

    async def terminate(self) -> None:
        if self._proc.returncode is not None:
            return
        if os.name == "posix":
            try:
                os.killpg(os.getpgid(self._proc.pid), signal.SIGTERM)
                return
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            self._proc.terminate()
        except ProcessLookupError:
            pass

    async def kill(self) -> None:
        _kill_process(self._proc)

    async def wait(self, timeout: float | None = None) -> int:
        if timeout is None:
            return await self._proc.wait()
        try:
            return await asyncio.wait_for(self._proc.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            raise TimeoutError from None


async def spawn_background(
    args: list[str] | tuple[str, ...],
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: dict[str, str] | None = None,
) -> BackgroundProcess:
    """Start a non-blocking background tool process (stdout/stderr discarded).

    The child gets its own process group on POSIX so :meth:`BackgroundProcess.
    terminate` / :meth:`kill` can clean up the whole group.
    """
    argv = [str(part) for part in args]
    if not argv:
        raise ValueError("spawn_background 需要至少一个参数")
    spawn_kwargs: dict = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.DEVNULL,
        "stderr": asyncio.subprocess.DEVNULL,
        "cwd": os.fspath(cwd) if cwd is not None else None,
        "env": env,
    }
    if os.name == "posix":
        spawn_kwargs["start_new_session"] = True
    proc = await asyncio.create_subprocess_exec(*argv, **spawn_kwargs)
    return BackgroundProcess(proc)


@dataclass(frozen=True)
class ToolResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    cancelled: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.cancelled

    def tail(self, limit: int = 400) -> str:
        text = (self.stderr or "").strip() or (self.stdout or "").strip()
        return text[-limit:]


def _kill_process(proc: asyncio.subprocess.Process) -> None:
    """整组杀掉（POSIX），保证 ffmpeg 不会留下仍占着管道的孤儿。"""
    if proc.returncode is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


async def _drain(stream: asyncio.StreamReader | None, max_bytes: int) -> bytes:
    if stream is None:
        return b""
    chunks: deque[bytes] = deque()
    total = 0
    try:
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            while total > max_bytes and chunks:
                head = chunks[0]
                overflow = total - max_bytes
                if len(head) <= overflow:
                    chunks.popleft()
                    total -= len(head)
                else:
                    chunks[0] = head[overflow:]
                    total -= overflow
    except (asyncio.CancelledError, ConnectionResetError):
        pass
    return b"".join(chunks)


async def _collect_drains(tasks: list[asyncio.Task], timeout: float = 5.0) -> list[bytes]:
    if not tasks:
        return []
    try:
        return list(
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=timeout)
        )
    except asyncio.TimeoutError:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return [b"" for _ in tasks]


async def run_tool(
    args: list[str] | tuple[str, ...],
    *,
    timeout: float | None = None,
    cwd: str | os.PathLike[str] | None = None,
    cancel: CancelToken | None = None,
    max_output: int = DEFAULT_MAX_OUTPUT,
    stdout_path: str | os.PathLike[str] | None = None,
    stderr_path: str | os.PathLike[str] | None = None,
    env: dict[str, str] | None = None,
) -> ToolResult:
    """运行一个外部命令，超时/取消都会杀掉整个进程组。"""
    token = cancel if cancel is not None else current_cancel()
    check_cancelled(token)
    argv = [str(part) for part in args]
    if not argv:
        raise ValueError("run_tool 需要至少一个参数")

    out_handle = open(Path(stdout_path), "wb") if stdout_path is not None else None
    err_handle = open(Path(stderr_path), "wb") if stderr_path is not None else None
    proc: asyncio.subprocess.Process | None = None
    drain_tasks: list[asyncio.Task] = []
    cancel_task: asyncio.Task | None = None
    try:
        spawn_kwargs: dict = {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": out_handle if out_handle is not None else asyncio.subprocess.PIPE,
            "stderr": err_handle if err_handle is not None else asyncio.subprocess.PIPE,
            "cwd": os.fspath(cwd) if cwd is not None else None,
            "env": env,
        }
        if os.name == "posix":
            spawn_kwargs["start_new_session"] = True
        proc = await asyncio.create_subprocess_exec(*argv, **spawn_kwargs)

        stdout_task = (
            asyncio.create_task(_drain(proc.stdout, max_output))
            if proc.stdout is not None else None
        )
        stderr_task = (
            asyncio.create_task(_drain(proc.stderr, max_output))
            if proc.stderr is not None else None
        )
        drain_tasks = [t for t in (stdout_task, stderr_task) if t is not None]

        wait_task = asyncio.create_task(proc.wait())
        waiters: set[asyncio.Task] = {wait_task}
        if token is not None:
            cancel_task = asyncio.create_task(token.wait())
            waiters.add(cancel_task)

        timed_out = False
        cancelled = False
        try:
            done, _pending = await asyncio.wait(
                waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            # 外层任务被 cancel：杀进程后继续向上传播。
            _kill_process(proc)
            await asyncio.gather(wait_task, return_exceptions=True)
            raise

        if cancel_task is not None and cancel_task in done:
            cancelled = True
            _kill_process(proc)
            await asyncio.gather(wait_task, return_exceptions=True)
        elif wait_task not in done:
            timed_out = True
            _kill_process(proc)
            await asyncio.gather(wait_task, return_exceptions=True)

        outputs = await _collect_drains(drain_tasks)
        # drain_tasks 只包含真正走管道的流：stdout 被重定向到文件时只剩 stderr，
        # 不能用固定的 outputs[1] 取 stderr（会 IndexError，video_signals 实测踩过）。
        cursor = 0
        stdout = ""
        stderr = ""
        if stdout_task is not None:
            stdout = outputs[cursor].decode("utf-8", errors="replace")
            cursor += 1
        if stderr_task is not None:
            stderr = outputs[cursor].decode("utf-8", errors="replace")
        if cancelled:
            reason = token.reason if token is not None and token.reason else "任务已取消"
            raise asyncio.CancelledError(reason)
        returncode = proc.returncode if proc.returncode is not None else -signal.SIGKILL
        return ToolResult(
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            cancelled=False,
        )
    except BaseException:
        if proc is not None:
            _kill_process(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except Exception:  # noqa: BLE001 清理路径尽力而为
                pass
        for task in drain_tasks:
            task.cancel()
        if drain_tasks:
            await asyncio.gather(*drain_tasks, return_exceptions=True)
        raise
    finally:
        if cancel_task is not None:
            cancel_task.cancel()
            await asyncio.gather(cancel_task, return_exceptions=True)
        if out_handle is not None:
            out_handle.close()
        if err_handle is not None:
            err_handle.close()

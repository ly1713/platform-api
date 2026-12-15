"""Local (no-Docker) service control shared by installer/upgrade/restore.

A no-Docker install can run as:

* ``systemd --user`` units ``stargather-platform-{api,worker}.service``
* macOS ``launchd`` agents ``com.stargather.platform-{api,worker}``
* detached processes with pid files in ``PLATFORM_DATA_DIR``

The old upgrade path only called the pid-file stop helper, which silently
did nothing for ``--service`` installs (units have ``Restart=always`` /
``KeepAlive``, so the old version kept answering on the port and the new
process was rejected).  Everything now goes through one detector.

``scripts/ops.py`` runs with the system Python, so this module is standard
library only and never imports ``app.config``.
"""

from __future__ import annotations

import os
import re
import signal
import socket
import subprocess
import time
from pathlib import Path
from typing import Callable, Mapping
from xml.sax.saxutils import escape as xml_escape

from . import envfile, health

API_UNIT = "stargather-platform-api"
WORKER_UNIT = "stargather-platform-worker"
API_LABEL = "com.stargather.platform-api"
WORKER_LABEL = "com.stargather.platform-worker"
API_EXPECTED = "uvicorn app.main:app"
WORKER_EXPECTED = "app.workers.runner"


class ServiceError(RuntimeError):
    """A service could not be stopped, started or reached healthy state."""


def _runner(runner):
    return runner or subprocess.run


def _run(runner, args, *, cwd=None, env=None, timeout=60, text=True):
    try:
        return _runner(runner)(
            args,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            capture_output=True,
            text=text,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        class Missing:
            returncode = 127
            stdout = "" if text else b""
            stderr = f"{args[0]} not found"

        return Missing()


def port_in_use(host: str, port: int, *, timeout: float = 0.4) -> bool:
    probe_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    try:
        with socket.create_connection((probe_host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _process_args(pid: int, runner=None) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        if raw:
            return raw.replace(b"\x00", b" ").decode("utf-8", "replace")
    except OSError:
        pass
    proc = _run(runner, ["ps", "-p", str(pid), "-o", "args="], timeout=10)
    if getattr(proc, "returncode", 1) != 0:
        return ""
    out = proc.stdout
    return out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out)


def pid_is_ours(pid: int | str | None, expected: str, *, runner=None) -> bool:
    try:
        number = int(str(pid).strip())
    except (TypeError, ValueError):
        return False
    if number <= 0 or not _pid_exists(number):
        return False
    return expected in _process_args(number, runner=runner)


def _children(pid: int, runner=None) -> list[int]:
    proc = _run(runner, ["pgrep", "-P", str(pid)], timeout=10)
    if getattr(proc, "returncode", 1) != 0:
        return []
    out = proc.stdout.decode() if isinstance(proc.stdout, bytes) else str(proc.stdout or "")
    result: list[int] = []
    for token in out.split():
        try:
            result.append(int(token))
        except ValueError:
            pass
    return result


def stop_pidfile(
    pidfile: str | Path,
    expected: str,
    *,
    runner=None,
    sleep: Callable[[float], None] = time.sleep,
    kill: Callable[[int, int], None] = os.kill,
    wait_seconds: float = 5.0,
) -> bool:
    """Stop the recorded process if it is still ours; always clear pidfile."""
    path = Path(pidfile)
    if not path.exists():
        return False
    raw = path.read_text(encoding="utf-8", errors="replace").strip() if path.is_file() else ""
    stopped = False
    if pid_is_ours(raw, expected, runner=runner):
        pid = int(raw)
        for child in _children(pid, runner=runner):
            try:
                kill(child, signal.SIGTERM)
            except OSError:
                pass
        try:
            kill(pid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline and pid_is_ours(pid, expected, runner=runner):
            sleep(0.25)
        if pid_is_ours(pid, expected, runner=runner):
            try:
                kill(pid, signal.SIGKILL)
            except OSError:
                pass
            for _ in range(20):
                if not pid_is_ours(pid, expected, runner=runner):
                    break
                sleep(0.1)
        stopped = True
    try:
        path.write_text("", encoding="utf-8")
    except OSError:
        pass
    return stopped


class LocalServices:
    """Control API/worker of a source (no-Docker) install."""

    def __init__(
        self,
        root: str | Path,
        *,
        env_file: str | Path | None = None,
        runner=None,
        popen=None,
        environ: Mapping[str, str] | None = None,
        uname: Callable[[], str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        project_dir: str | Path | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.env_file = Path(env_file) if env_file else self.root / ".env.local-install"
        self._configured_project = Path(project_dir) if project_dir is not None else None
        self._runner = runner
        self._popen = popen
        self._environ = environ
        self._uname = uname or (lambda: os.uname().sysname if hasattr(os, "uname") else "Linux")
        self._sleep = sleep

    # -- configuration -------------------------------------------------
    def load_env(self) -> dict[str, str]:
        base = dict(os.environ if self._environ is None else self._environ)
        values = envfile.read_env(self.env_file)
        # Sourcing the file historically overlaid the process environment;
        # explicit CLI overrides not present in the file still work because
        # missing keys come from ``base``.
        base.update(values)
        base.setdefault("PLATFORM_DATA_DIR", str(self.root / "data"))
        base.setdefault("PLATFORM_PORT", "9100")
        base.setdefault("PLATFORM_HOST", "127.0.0.1")
        return base

    @property
    def project_dir(self) -> Path:
        """Directory whose code is executed (a release dir or the install root)."""
        if self._configured_project is not None:
            return self._configured_project.resolve()
        link = self.root / "current"
        if link.is_symlink():
            try:
                target = link.resolve(strict=True)
                if target.is_dir():
                    return target
            except OSError:
                pass
        return self.root

    @property
    def data_dir(self) -> Path:
        return Path(self.load_env().get("PLATFORM_DATA_DIR") or self.root / "data")

    @property
    def port(self) -> int:
        try:
            return int(self.load_env().get("PLATFORM_PORT") or 9100)
        except ValueError:
            return 9100

    @property
    def host(self) -> str:
        return self.load_env().get("PLATFORM_HOST") or "127.0.0.1"

    @property
    def base_url(self) -> str:
        host = self.host
        if host in {"0.0.0.0", "::", ""}:
            host = "127.0.0.1"
        return f"http://{host}:{self.port}"

    # -- detection -----------------------------------------------------
    def _systemd_available(self) -> bool:
        proc = _run(
            self._runner,
            ["systemctl", "--user", "cat", f"{API_UNIT}.service"],
            timeout=15,
        )
        return getattr(proc, "returncode", 1) == 0

    def _launchd_available(self) -> bool:
        if self._uname() != "Darwin":
            return False
        proc = _run(self._runner, ["launchctl", "list"], timeout=15)
        if getattr(proc, "returncode", 1) != 0:
            return False
        out = proc.stdout
        text = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or "")
        return API_LABEL in text

    def kind(self) -> str:
        if self._systemd_available():
            return "systemd"
        if self._launchd_available():
            return "launchd"
        return "pid"

    # -- lifecycle -----------------------------------------------------
    def stop(self) -> dict:
        kind = self.kind()
        if kind == "systemd":
            proc = _run(
                self._runner,
                ["systemctl", "--user", "stop", API_UNIT, WORKER_UNIT],
                timeout=60,
            )
            if getattr(proc, "returncode", 1) != 0:
                err = getattr(proc, "stderr", "")
                raise ServiceError(
                    "停止 systemd 用户服务失败："
                    + (err.decode() if isinstance(err, bytes) else str(err))
                )
            return {"ok": True, "kind": kind}
        if kind == "launchd":
            uid = os.getuid()
            errors = []
            for label in (API_LABEL, WORKER_LABEL):
                target = f"gui/{uid}/{label}"
                proc = _run(self._runner, ["launchctl", "bootout", target], timeout=60)
                if getattr(proc, "returncode", 1) != 0:
                    # Older macOS or already-unloaded job.
                    alt = _run(self._runner, ["launchctl", "stop", label], timeout=30)
                    if getattr(alt, "returncode", 1) != 0:
                        errors.append(f"{label}: bootout/stop 失败")
            if len(errors) == 2:
                raise ServiceError("停止 launchd 服务失败：" + "; ".join(errors))
            return {"ok": True, "kind": kind}
        env = self.load_env()
        data = Path(env.get("PLATFORM_DATA_DIR") or self.root / "data")
        stop_pidfile(
            data / "server.pid",
            API_EXPECTED,
            runner=self._runner,
            sleep=self._sleep,
        )
        stop_pidfile(
            data / "worker.pid",
            WORKER_EXPECTED,
            runner=self._runner,
            sleep=self._sleep,
        )
        return {"ok": True, "kind": kind}

    def _start_launchd_label(self, label: str) -> None:
        uid = os.getuid()
        target = f"gui/{uid}/{label}"
        proc = _run(self._runner, ["launchctl", "kickstart", "-k", target], timeout=30)
        if getattr(proc, "returncode", 1) == 0:
            return
        plist = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        if plist.exists():
            boot = _run(
                self._runner,
                ["launchctl", "bootstrap", f"gui/{uid}", str(plist)],
                timeout=30,
            )
            if getattr(boot, "returncode", 1) == 0:
                return
            again = _run(self._runner, ["launchctl", "kickstart", "-k", target], timeout=30)
            if getattr(again, "returncode", 1) == 0:
                return
            err = getattr(again, "stderr", "")
            raise ServiceError(
                f"启动 launchd 服务 {label} 失败："
                + (err.decode() if isinstance(err, bytes) else str(err))
            )
        err = getattr(proc, "stderr", "")
        raise ServiceError(
            f"启动 launchd 服务 {label} 失败："
            + (err.decode() if isinstance(err, bytes) else str(err))
        )

    def _start_pidfile(self) -> dict:
        if not self.env_file.exists():
            raise ServiceError(
                f"缺少安装配置 {self.env_file}；请先运行 scripts/install-local.sh"
            )
        env = self.load_env()
        data = Path(env.get("PLATFORM_DATA_DIR") or self.root / "data")
        data.mkdir(parents=True, exist_ok=True)
        host = env.get("PLATFORM_HOST") or "127.0.0.1"
        try:
            port = int(env.get("PLATFORM_PORT") or 9100)
        except ValueError:
            port = 9100
        if port_in_use(host, port):
            raise ServiceError(
                f"端口 {port} 已被其他进程占用；为避免把旧服务误判为新实例，拒绝启动"
            )
        popen = self._popen or subprocess.Popen
        project = self.project_dir
        venv_python = project / ".venv" / "bin" / "python"
        if venv_python.exists():
            api_cmd = [
                str(venv_python),
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                host,
                "--port",
                str(port),
            ]
            worker_cmd = [str(venv_python), "-m", "app.workers.runner"]
        else:
            api_cmd = ["uv", "run", "uvicorn", "app.main:app", "--host", host, "--port", str(port)]
            worker_cmd = ["uv", "run", "python", "-m", "app.workers.runner"]
        commands = [
            ("server", api_cmd, API_EXPECTED),
            ("worker", worker_cmd, WORKER_EXPECTED),
        ]
        pids: dict[str, int] = {}
        opened = []
        try:
            for name, args, _expected in commands:
                log = open(data / f"{name}.log", "wb")
                opened.append(log)
                proc = popen(
                    args,
                    cwd=str(project),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                pids[name] = int(proc.pid)
                (data / f"{name}.pid").write_text(str(proc.pid), encoding="utf-8")
        finally:
            for fh in opened:
                try:
                    fh.close()
                except OSError:
                    pass
        # uv may exit quickly when the managed process fails; surface it now
        # instead of declaring success because some other server answered.
        self._sleep(2)
        dead = []
        for name, pid in pids.items():
            expected = API_EXPECTED if name == "server" else WORKER_EXPECTED
            if not _pid_exists(pid) or not pid_is_ours(pid, expected, runner=self._runner):
                dead.append(name)
        if dead:
            # Do not leave a half-running install behind (e.g. API up, worker
            # dead means all jobs queue forever).
            for name, pid in pids.items():
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            for name, pid in pids.items():
                (data / f"{name}.pid").write_text("", encoding="utf-8")
            raise ServiceError(
                "API 或 worker 启动后立即退出；日志：\n"
                f"   {data / 'server.log'}\n"
                f"   {data / 'worker.log'}"
            )
        return {"ok": True, "kind": "pid", "api_pid": pids["server"], "worker_pid": pids["worker"]}

    def start(self) -> dict:
        kind = self.kind()
        if kind == "systemd":
            proc = _run(
                self._runner,
                ["systemctl", "--user", "start", API_UNIT, WORKER_UNIT],
                timeout=60,
            )
            if getattr(proc, "returncode", 1) != 0:
                err = getattr(proc, "stderr", "")
                raise ServiceError(
                    "启动 systemd 用户服务失败："
                    + (err.decode() if isinstance(err, bytes) else str(err))
                )
            return {"ok": True, "kind": kind}
        if kind == "launchd":
            self._start_launchd_label(API_LABEL)
            self._start_launchd_label(WORKER_LABEL)
            return {"ok": True, "kind": kind}
        return self._start_pidfile()

    def status(self) -> dict:
        kind = self.kind()
        if kind == "systemd":
            proc = _run(
                self._runner,
                ["systemctl", "--user", "is-active", API_UNIT, WORKER_UNIT],
                timeout=15,
            )
            out = proc.stdout
            text = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or "")
            return {"kind": kind, "active": text.split(), "returncode": proc.returncode}
        if kind == "launchd":
            proc = _run(self._runner, ["launchctl", "list"], timeout=15)
            out = proc.stdout
            text = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or "")
            return {
                "kind": kind,
                "api": API_LABEL in text,
                "worker": WORKER_LABEL in text,
            }
        data = self.data_dir
        info = {"kind": kind}
        for name, expected in (("server", API_EXPECTED), ("worker", WORKER_EXPECTED)):
            pidfile = data / f"{name}.pid"
            raw = pidfile.read_text(encoding="utf-8").strip() if pidfile.exists() else ""
            info[name] = pid_is_ours(raw, expected, runner=self._runner)
            info[f"{name}_pid"] = raw
        return info

    def wait_healthy(
        self,
        expected_version: str = "",
        *,
        expected_commit: str = "",
        timeout: float = 90.0,
        interval: float = 2.0,
    ) -> dict:
        return health.wait_healthy(
            self.base_url,
            expected_version,
            expected_commit=expected_commit,
            timeout=timeout,
            interval=interval,
            sleep=self._sleep,
        )

    # -- service definition rebinding (local releases) -----------------
    def configure_project(self, project_dir: str | Path) -> dict:
        """Point the installed service definitions at ``project_dir``.

        Returns a saved-state dict that :meth:`restore_configuration` can use
        to restore the previous definitions if the upgrade rolls back.
        """
        kind = self.kind()
        project = Path(project_dir).resolve()
        if kind == "pid":
            return {"kind": "pid", "files": {}}
        saved: dict = {"kind": kind, "files": {}}
        py = project / ".venv" / "bin" / "python"
        try:
            if kind == "systemd":
                unit_dir = Path.home() / ".config" / "systemd" / "user"
                for unit in (API_UNIT, WORKER_UNIT):
                    path = unit_dir / f"{unit}.service"
                    if not path.exists():
                        raise ServiceError(f"找不到 systemd 单元文件：{path}")
                    original = path.read_text(encoding="utf-8")
                    saved["files"][str(path)] = original
                    lines: list[str] = []
                    for line in original.splitlines():
                        if line.startswith("WorkingDirectory="):
                            lines.append(f"WorkingDirectory={project}")
                        elif line.startswith("ExecStart="):
                            rest = line[len("ExecStart=") :].strip()
                            parts = rest.split(None, 1)
                            if len(parts) == 2:
                                lines.append(f"ExecStart={py} {parts[1]}")
                            else:
                                lines.append(f"ExecStart={py}")
                        else:
                            lines.append(line)
                    envfile.atomic_write_text(path, "\n".join(lines) + "\n")
                proc = _run(
                    self._runner, ["systemctl", "--user", "daemon-reload"], timeout=60
                )
                if getattr(proc, "returncode", 1) != 0:
                    err = getattr(proc, "stderr", "")
                    raise ServiceError(
                        "systemctl daemon-reload 失败："
                        + (err.decode() if isinstance(err, bytes) else str(err))
                    )
                return saved
            # launchd
            agents = Path.home() / "Library" / "LaunchAgents"
            for label in (API_LABEL, WORKER_LABEL):
                path = agents / f"{label}.plist"
                if not path.exists():
                    raise ServiceError(f"找不到 launchd plist：{path}")
                original = path.read_text(encoding="utf-8")
                saved["files"][str(path)] = original
                new = re.sub(
                    r"(<key>WorkingDirectory</key>\s*<string>).*?(</string>)",
                    lambda m: m.group(1) + xml_escape(str(project)) + m.group(2),
                    original,
                    count=1,
                    flags=re.S,
                )
                new = re.sub(
                    r"(<key>ProgramArguments</key>\s*<array>\s*<string>).*?(</string>)",
                    lambda m: m.group(1) + xml_escape(str(py)) + m.group(2),
                    new,
                    count=1,
                    flags=re.S,
                )
                envfile.atomic_write_text(path, new)
            return saved
        except Exception:
            # Never leave half-rewritten service definitions pointing at the
            # new release when configuring it failed.
            try:
                self.restore_configuration(saved)
            except Exception:  # noqa: BLE001 - original failure is more important
                pass
            raise

    def restore_configuration(self, saved: dict) -> None:
        kind = (saved or {}).get("kind") or self.kind()
        for path, original in ((saved or {}).get("files") or {}).items():
            target = Path(path)
            if original is None:
                try:
                    target.unlink()
                except OSError:
                    pass
            else:
                envfile.atomic_write_text(target, original)
        if kind == "systemd":
            proc = _run(self._runner, ["systemctl", "--user", "daemon-reload"], timeout=60)
            if getattr(proc, "returncode", 1) != 0:
                err = getattr(proc, "stderr", "")
                raise ServiceError(
                    "systemctl daemon-reload 失败："
                    + (err.decode() if isinstance(err, bytes) else str(err))
                )

    def restart(self) -> dict:
        self.stop()
        return self.start()

#!/usr/bin/env python3
"""本机 GPU 转录 agent：认领 NAS 的 ``transcribe`` 任务，用本机 GPU 跑 faster-whisper。

设计要点（对应 2026-12 把 NAS CPU 转录挪到本机 GPU 的改造）：

- **双进程**：父进程（本脚本主模式）只做认领/心跳/回传/GPU 占用监控，不加载模型；
  子进程（``--worker``）才真正导入 faster-whisper 并在 CUDA 上推理。子进程跑完队列
  或让位时立刻退出，VRAM 随之释放——平时不占着显存。
- **最低优先级、空闲才工作、随时让出**：
  * 认领前用 nvidia-smi 看目标 GPU 是否有其它计算进程、空闲显存是否够；
    有占用或显存不够就直接退出（systemd timer 60 秒后再看），不抢 GPU。
  * 转录过程中每隔几秒复查 GPU；一旦出现不属于自己的计算进程，立刻杀掉子进程、
    释放任务（任务回队列、退还本次尝试额度）、退出让位。
  * 同时配合 ``local-llm/scripts/gpu-yield.sh`` 与 gateway 的停服列表：高优先级
    服务启动时 systemd 会给本服务发 SIGTERM，本脚本收到后秒级杀子进程并释放任务。
- **素材获取**：优先按 ``XSAI_PATH_MAP`` 把 NAS 容器内路径映射为本机挂载路径直接读盘
  （省一次下载）；映射不到再走平台签名下载地址（``/api/agent/media/{asset_id}``）
  流式落临时文件。临时文件用完即删。
- **协议**：父进程与子进程 stdin/stdout 行分隔 JSON；子进程把所有杂散输出重定向到
  stderr，协议通道不会被模型库/FFmpeg 的打印污染。
- **桶**：租约靠心跳续期；心跳被拒（404/409）视为租约失效，放弃任务不再回传。

环境变量（默认读 ~/.config/platform-transcribe-agent/env，Windows 即
%USERPROFILE%/.config/platform-transcribe-agent/env；可用 ``XSAI_ENV_FILE`` 改路径，
文件权限建议 600）：

- ``XSAI_ENV_FILE``：配置文件路径（可选；不设时读默认路径，进程环境变量优先于文件）
- ``XSAI_API_BASE``：平台地址（默认 http://127.0.0.1:9100）
- ``XSAI_API_KEY``：具备 read+operate scope 的 API Key（必填）
- ``XSAI_AGENT_NAME``：留痕名字（默认 local-gpu-agent）
- ``XSAI_GPU_INDEX``：``auto`` 或 GPU 序号（默认 auto）
- ``XSAI_GPU_MIN_FREE_MB``：认领前要求的最小空闲显存，默认 4000（medium float16 实测峰值约 2.2GB）
- ``XSAI_LEASE_SECONDS``：认领租约长度，默认 300
- ``XSAI_HEARTBEAT_SECONDS``：覆盖服务端建议的心跳间隔（默认 0=用服务端值）
- ``XSAI_FOREIGN_CHECK_SECONDS``：转录中复查 GPU 占用的间隔，默认 2
- ``XSAI_PATH_MAP``：``远程前缀=本地前缀``，多条用 ``;`` 分隔
- ``XSAI_TMP_DIR``：签名下载临时目录（默认 ~/.cache/xsai-transcribe-agent/tmp）
- ``XSAI_MAX_JOBS``：处理 N 条后退出（测试用；默认 0=不限）
- ``PLATFORM_WHISPER_MODEL`` / ``PLATFORM_WHISPER_DEVICE`` / ``PLATFORM_WHISPER_COMPUTE_TYPE``
  / ``PLATFORM_WHISPER_MODEL_DIR`` / ``PLATFORM_WHISPER_LOAD_TIMEOUT_SECONDS``：子进程模型配置，
  脚本给本机默认值（medium / cuda / float16 / 加载超时 120s）。

运行平台：Linux 与 Windows 均可（需要 NVIDIA 驱动与 PATH 里的 nvidia-smi；
Windows 用任务计划程序常驻，Linux 推荐 systemd 用户服务/定时器）。macOS 没有
NVIDIA/CUDA，不支持作为 GPU Agent 运行（平台内置转录仍可用）。完整配置说明见
仓库 ``docs/gpu-transcribe-agent.md``。
"""

from __future__ import annotations

import json
import logging
import os
import queue as queue_mod
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

LOG = logging.getLogger("gpu-transcribe-agent")

DEFAULT_API_BASE = "http://127.0.0.1:9100"

#: 各类请求的超时。释放/失败类走短超时：系统停服时网关会同步等待本进程退出，
#: 必须保证最坏情况下也能在几秒内收工。
DEFAULT_TIMEOUT = httpx.Timeout(30.0, connect=5.0)
CLAIM_TIMEOUT = httpx.Timeout(30.0, connect=5.0)
HEARTBEAT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
REPORT_TIMEOUT = httpx.Timeout(60.0, connect=5.0)
FAIL_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
URGENT_TIMEOUT = httpx.Timeout(4.0, connect=2.0)
DOWNLOAD_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)


# ============================================================
# 环境与通用小工具
# ============================================================


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


DEFAULT_ENV_FILE = Path.home() / ".config" / "platform-transcribe-agent" / "env"


def load_env_file(path: Path | None = None) -> Path | None:
    """读取 KEY=VALUE 配置文件并补进进程环境（已存在的环境变量优先）。

    systemd 的 EnvironmentFile 会提前注入环境；Windows/macOS 没有 systemd，靠这个
    加载器让所有平台用同一份配置文件。支持 # 注释、export 前缀和成对引号。
    """
    if path is None:
        requested = _env("XSAI_ENV_FILE")
        candidate = Path(requested).expanduser() if requested else DEFAULT_ENV_FILE
    else:
        candidate = Path(path).expanduser()
    if not candidate.is_file():
        return None
    try:
        lines = candidate.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value
    return candidate


def _apply_whisper_env_defaults() -> None:
    """子进程继承本进程环境；这里给本机 GPU 转录的默认模型配置。"""
    os.environ.setdefault("PLATFORM_WHISPER_MODEL", "medium")
    os.environ.setdefault("PLATFORM_WHISPER_DEVICE", "cuda")
    os.environ.setdefault("PLATFORM_WHISPER_COMPUTE_TYPE", "float16")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("PLATFORM_WHISPER_LOAD_TIMEOUT_SECONDS", "120")


def parse_path_map(raw: str) -> list[tuple[str, str]]:
    """解析 ``远程前缀=本地前缀`` 列表；最长前缀优先。"""
    pairs: list[tuple[str, str]] = []
    for chunk in (raw or "").split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        src, dst = chunk.split("=", 1)
        src = src.strip().rstrip("/") or "/"
        dst = dst.strip().rstrip("/") or "/"
        if src and dst:
            pairs.append((src, dst))
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    return pairs


def map_local_path(remote: str, path_map: list[tuple[str, str]]) -> str | None:
    if not remote:
        return None
    for src, dst in path_map:
        prefix = src.rstrip("/")
        if remote == src or (prefix and remote.startswith(prefix + "/")) or src == "/":
            tail = remote[len(prefix):].lstrip("/")
            if not tail:
                return dst
            # 统一按本机分隔符拼：Windows 的映射目标可能是 D:\media。
            return os.path.join(dst, *tail.split("/"))
    return None


# ============================================================
# GPU 状态探测（nvidia-smi）
# ============================================================


@dataclass
class GpuInfo:
    index: int
    uuid: str
    total_mb: float
    used_mb: float
    free_mb: float
    util: int


@dataclass
class GpuCheck:
    ok: bool
    reason: str
    gpu_index: int | None = None
    free_mb: float | None = None


def _run_nvidia_smi(args: list[str], timeout: float = 8.0) -> str:
    proc = subprocess.run(
        ["nvidia-smi", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"nvidia-smi 失败（exit={proc.returncode}）：{proc.stderr.strip()[:200]}")
    return proc.stdout


def query_gpus() -> list[GpuInfo]:
    text = _run_nvidia_smi(
        [
            "--query-gpu=index,uuid,memory.total,memory.used,utilization.gpu",
            "--format=csv,noheader,nounits",
        ]
    )
    gpus: list[GpuInfo] = []
    for line in text.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            index = int(parts[0])
            uuid = parts[1]
            total = float(parts[2])
            used = float(parts[3])
            util = int(float(parts[4]))
        except ValueError:
            continue
        free = max(0.0, total - used)
        gpus.append(GpuInfo(index, uuid, total, used, free, util))
    return gpus


def query_compute_apps() -> dict[str, list[tuple[int, str]]]:
    """按 GPU UUID 分组返回计算进程 ``[(pid, process_name), ...]``。"""
    text = _run_nvidia_smi(
        ["--query-compute-apps=gpu_uuid,pid,used_memory,process_name", "--format=csv,noheader,nounits"]
    )
    apps: dict[str, list[tuple[int, str]]] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or "No running" in line:
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 4:
            continue
        uuid = parts[0]
        try:
            pid = int(parts[1])
            float(parts[2] or 0)
        except ValueError:
            continue
        name = ",".join(parts[3:])
        apps.setdefault(uuid, []).append((pid, name))
    return apps


def descendant_pids(root_pid: int) -> set[int]:
    """root_pid 及其所有子孙进程（Linux /proc）。用于区分「自己的子进程」与外来 GPU 进程。

    Windows 没有 /proc：返回仅含自身 pid 的集合；调用方会把直接子进程 pid 一并加入
    allowed_pids，而本脚本的 GPU 子进程不会再派生孙进程，足够区分外来占用。
    """
    pids = {root_pid}
    if os.name != "posix" or not os.path.isdir("/proc"):
        return pids
    changed = True
    while changed:
        changed = False
        try:
            entries = os.listdir("/proc")
        except OSError:
            break
        for entry in entries:
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid in pids:
                continue
            try:
                with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
                    data = fh.read()
                ppid = int(data[data.rfind(")") + 2 :].split()[1])
            except (OSError, ValueError, IndexError):
                continue
            if ppid in pids:
                pids.add(pid)
                changed = True
    return pids


def check_gpu(gpu_index_env: str, min_free_mb: float, allowed_pids: set[int]) -> GpuCheck:
    """目标 GPU 是否空闲可用：无外来计算进程且空闲显存达标。"""
    try:
        gpus = query_gpus()
        apps = query_compute_apps()
    except Exception as exc:  # noqa: BLE001 读不到状态就保守不工作
        return GpuCheck(False, f"读取 GPU 状态失败：{exc}")
    if not gpus:
        return GpuCheck(False, "没有探测到 GPU")
    candidates = gpus
    if gpu_index_env not in ("", "auto"):
        try:
            wanted = int(gpu_index_env)
        except ValueError:
            return GpuCheck(False, f"XSAI_GPU_INDEX 非法：{gpu_index_env}")
        candidates = [gpu for gpu in gpus if gpu.index == wanted]
        if not candidates:
            return GpuCheck(False, f"找不到 GPU {wanted}")
    last_reason = "GPU 不可用"
    for gpu in sorted(candidates, key=lambda item: item.free_mb, reverse=True):
        foreign = [
            f"pid={pid}:{name}"
            for pid, name in apps.get(gpu.uuid, [])
            if pid not in allowed_pids
        ]
        if foreign:
            last_reason = f"GPU{gpu.index} 有其它进程：{', '.join(foreign)}"
            continue
        if gpu.free_mb < min_free_mb:
            last_reason = (
                f"GPU{gpu.index} 空闲显存 {gpu.free_mb:.0f}MiB < 阈值 {min_free_mb:.0f}MiB"
            )
            continue
        return GpuCheck(True, "", gpu.index, gpu.free_mb)
    return GpuCheck(False, last_reason)


def foreign_processes(gpu_index: int, allowed_pids: set[int]) -> list[str]:
    """转录期间的让位监控：返回该 GPU 上不属于自己子进程树的计算进程。"""
    try:
        gpus = query_gpus()
        apps = query_compute_apps()
    except Exception as exc:  # noqa: BLE001 状态读不到时保守让位
        return [f"无法读取 GPU{gpu_index} 占用状态：{exc}"]
    gpu = next((item for item in gpus if item.index == gpu_index), None)
    if gpu is None:
        return [f"GPU{gpu_index} 不存在"]
    return [
        f"pid={pid}:{name}"
        for pid, name in apps.get(gpu.uuid, [])
        if pid not in allowed_pids
    ]


# ============================================================
# 平台 API 客户端
# ============================================================


class ApiClient:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base = base_url.rstrip("/")
        self._client = httpx.Client(
            base_url=self.base,
            headers={"Authorization": f"Bearer {api_key}"},
        )

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:  # noqa: BLE001
            pass

    def _request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        retries: int = 3,
        timeout: httpx.Timeout | None = None,
    ) -> tuple[int, object]:
        last_exc: Exception | None = None
        attempts = max(1, retries)
        for attempt in range(1, attempts + 1):
            try:
                resp = self._client.request(
                    method, path, json=payload, timeout=timeout or DEFAULT_TIMEOUT
                )
            except httpx.HTTPError as exc:
                last_exc = exc
                LOG.warning(
                    "%s %s 网络错误（第 %s/%s 次）：%s", method, path, attempt, attempts, exc
                )
                if attempt < attempts:
                    time.sleep(min(3.0, float(attempt)))
                continue
            if resp.status_code >= 500 and attempt < attempts:
                LOG.warning(
                    "%s %s 返回 HTTP %s（第 %s/%s 次），将重试",
                    method,
                    path,
                    resp.status_code,
                    attempt,
                    attempts,
                )
                time.sleep(min(3.0, float(attempt)))
                continue
            return resp.status_code, _json_or_text(resp)
        raise RuntimeError(f"{method} {path} 连续 {attempts} 次请求失败：{last_exc}")

    def claim(self, *, agent_name: str, lease_seconds: int, include_path: bool):
        return self._request(
            "POST",
            "/api/agent/transcribe/claim",
            {
                "agent_name": agent_name,
                "lease_seconds": lease_seconds,
                "include_path": include_path,
            },
            retries=3,
            timeout=CLAIM_TIMEOUT,
        )

    def heartbeat(self, job_id: int, token: str, *, lease_seconds: int | None = None):
        body: dict = {"lease_token": token}
        if lease_seconds:
            body["lease_seconds"] = lease_seconds
        # 心跳失败由调用方在下一轮继续重试，这里不叠加重试，避免拖慢让位响应。
        return self._request(
            "POST",
            f"/api/agent/transcribe/{job_id}/heartbeat",
            body,
            retries=1,
            timeout=HEARTBEAT_TIMEOUT,
        )

    def report(self, job_id: int, token: str, *, result: dict, model: str, agent_name: str):
        return self._request(
            "POST",
            f"/api/agent/transcribe/{job_id}/report",
            {
                "lease_token": token,
                "result": result,
                "model": model,
                "agent_name": agent_name,
            },
            retries=3,
            timeout=REPORT_TIMEOUT,
        )

    def fail(
        self,
        job_id: int,
        token: str,
        *,
        error: str,
        retryable: bool,
        code: str = "",
    ):
        return self._request(
            "POST",
            f"/api/agent/transcribe/{job_id}/fail",
            {
                "lease_token": token,
                "error": error,
                "retryable": bool(retryable),
                "code": code,
            },
            retries=3,
            timeout=FAIL_TIMEOUT,
        )

    def release(self, job_id: int, token: str, *, reason: str = ""):
        return self._request(
            "POST",
            f"/api/agent/transcribe/{job_id}/release",
            {"lease_token": token, "reason": reason},
            retries=2,
            timeout=URGENT_TIMEOUT,
        )


def _json_or_text(resp: httpx.Response) -> object:
    try:
        return resp.json()
    except Exception:  # noqa: BLE001
        return {"raw": resp.text[:500]}


def _best_effort(fn, *args, **kwargs):
    """停服/让位路径上的收尾请求：失败只记日志，绝不阻塞退出。"""
    try:
        status, payload = fn(*args, **kwargs)
        if status != 200:
            LOG.warning("收尾请求未成功 HTTP %s：%s", status, payload)
        return status, payload
    except Exception as exc:  # noqa: BLE001
        LOG.warning("收尾请求失败（已忽略）：%s", exc)
        return None, None


# ============================================================
# 素材获取
# ============================================================


def download_media(
    api: ApiClient, download_path: str, filename: str, tmp_dir: Path
) -> Path:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(filename).suffix or ".mp4"
    fd, tmp_name = tempfile.mkstemp(prefix="media-", suffix=suffix, dir=str(tmp_dir))
    os.close(fd)
    dest = Path(tmp_name)
    url = api.base + download_path
    try:
        with api._client.stream("GET", url, timeout=DOWNLOAD_TIMEOUT) as resp:
            if resp.status_code != 200:
                body = resp.read()[:300]
                raise RuntimeError(f"下载素材失败 HTTP {resp.status_code}: {body!r}")
            with open(dest, "wb") as out:
                for chunk in resp.iter_bytes(chunk_size=256 * 1024):
                    out.write(chunk)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    if dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        raise RuntimeError("下载素材得到空文件")
    return dest


def resolve_media(
    job: dict,
    api: ApiClient,
    path_map: list[tuple[str, str]],
    tmp_dir: Path,
) -> tuple[Path, bool]:
    """返回 (本地媒体路径, 是否为临时下载文件)。"""
    media = job.get("media") or {}
    filename = str(media.get("file_name") or f"asset-{job.get('asset_id')}.mp4")
    remote_path = str(media.get("path") or "")
    if remote_path:
        local = map_local_path(remote_path, path_map)
        if local:
            path = Path(local)
            if path.is_file():
                return path, False
            LOG.warning("映射后的本地文件不存在，回退到签名下载：%s -> %s", remote_path, local)
    download_path = str(media.get("download_path") or "")
    if not download_path:
        raise RuntimeError("认领回包既没有可用本地路径也没有下载地址")
    return download_media(api, download_path, filename, tmp_dir), True


# ============================================================
# 子进程（真正加载模型、跑 CUDA 推理）
# ============================================================


def _worker_main() -> int:
    # 协议通道专用 fd：把 stdout 复制一份留给协议，把 fd 1 重定向到 stderr，
    # 这样模型库/FFmpeg 的任何杂散 print 都不会污染 JSON 行协议。
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    proto = os.fdopen(proto_fd, "w", buffering=1, encoding="utf-8")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    project_root = str(Path(__file__).resolve().parents[1])
    if project_root not in sys.path:
        sys.path.insert(0, project_root)
    import asyncio

    from app.modules import transcription

    def emit(obj: dict) -> None:
        proto.write(json.dumps(obj, ensure_ascii=False) + "\n")
        proto.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        if line == "__exit__":
            break
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            emit({"ok": False, "error_type": "ProtocolError", "error": f"请求不是合法 JSON: {exc}"})
            continue
        job_id = req.get("job_id")
        media_path = str(req.get("media_path") or "")
        options = req.get("options") or {}
        started = time.monotonic()
        try:
            result = asyncio.run(transcription.transcribe(media_path, options))
            emit(
                {
                    "job_id": job_id,
                    "ok": True,
                    "result": result,
                    "elapsed": round(time.monotonic() - started, 2),
                }
            )
        except FileNotFoundError as exc:
            emit({"job_id": job_id, "ok": False, "error_type": "FileNotFoundError", "error": str(exc)})
        except Exception as exc:  # noqa: BLE001 子进程把所有异常转成协议回包，父进程决定重试语义
            LOG.exception("转录失败 job=%s", job_id)
            emit(
                {
                    "job_id": job_id,
                    "ok": False,
                    "error_type": type(exc).__name__,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        try:
            sys.stderr.flush()
        except Exception:  # noqa: BLE001
            pass
    try:
        proto.close()
    except Exception:  # noqa: BLE001
        pass
    return 0


def spawn_worker(gpu_index: int) -> subprocess.Popen:
    env = dict(os.environ)
    env["CUDA_VISIBLE_DEVICES"] = str(gpu_index)
    env.setdefault("HF_HUB_OFFLINE", "1")
    project_root = str(Path(__file__).resolve().parents[1])
    popen_kwargs: dict = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    else:
        popen_kwargs["start_new_session"] = True
    return subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=None,  # 继承父进程 stderr（systemd 下进 journald）
        text=True,
        encoding="utf-8",
        bufsize=1,
        env=env,
        cwd=project_root,
        **popen_kwargs,
    )


def terminate_worker(child: subprocess.Popen | None, *, grace: float = 1.5) -> None:
    """立刻终止子进程（让位/停服时用）：SIGTERM → 等 grace → SIGKILL。"""
    if child is None or child.poll() is not None:
        return
    if os.name == "nt":
        try:
            child.terminate()
        except Exception:  # noqa: BLE001
            pass
        try:
            child.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            child.kill()
        except Exception:  # noqa: BLE001
            pass
        try:
            child.wait(timeout=2.0)
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        os.killpg(os.getpgid(child.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            child.terminate()
        except Exception:  # noqa: BLE001
            pass
    try:
        child.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(os.getpgid(child.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            child.kill()
        except Exception:  # noqa: BLE001
            pass
    try:
        child.wait(timeout=2.0)
    except Exception:  # noqa: BLE001
        pass


def close_worker_idle(child: subprocess.Popen | None, *, grace: float = 3.0) -> None:
    """队列跑空时让子进程自己退出、释放 VRAM（先礼后兵）。"""
    if child is None or child.poll() is not None:
        return
    try:
        if child.stdin is not None:
            child.stdin.write("__exit__\n")
            child.stdin.flush()
            child.stdin.close()
    except Exception:  # noqa: BLE001
        pass
    try:
        child.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    terminate_worker(child, grace=1.0)


def _child_line_queue(child: subprocess.Popen) -> "queue_mod.Queue[str | None]":
    """为每个子进程起一个 stdout 读取线程。

    不用 select：Windows 的 select 只支持 socket，不支持管道；线程 + Queue 在
    Linux/Windows 都能用，而且同一个子进程只起一个线程，空闲保持时不会重复读。
    """
    existing = getattr(child, "_xsai_line_queue", None)
    if existing is not None:
        return existing
    lines: "queue_mod.Queue[str | None]" = queue_mod.Queue()
    setattr(child, "_xsai_line_queue", lines)
    stdout = child.stdout

    def _pump() -> None:
        try:
            if stdout is not None:
                for raw_line in stdout:
                    lines.put(raw_line)
        except Exception:  # noqa: BLE001
            pass
        finally:
            lines.put(None)

    threading.Thread(target=_pump, name="gpu-agent-stdout", daemon=True).start()
    return lines


def run_job_with_child(
    api: ApiClient,
    child: subprocess.Popen,
    job: dict,
    media_path: Path,
    *,
    should_stop,
    gpu_index: int,
    heartbeat_interval: float,
    lease_seconds: int,
    foreign_interval: float,
) -> tuple[str, object]:
    """把一条任务交给子进程，期间续租并监控 GPU 占用。

    返回 ``(outcome, data)``：

    - ``done``：data 为转录结果 dict；
    - ``child_error``：data 为 ``{"error_type", "error"}``；
    - ``yield``：GPU 出现外来进程，需要让位；
    - ``stop``：收到停止信号；
    - ``lease_lost``：心跳被服务端拒绝（404/409）。
    """
    if child.stdin is None or child.stdout is None:
        return "child_error", {"error_type": "WorkerBroken", "error": "子进程管道不可用"}
    request = {
        "job_id": job["job_id"],
        "media_path": str(media_path),
        "options": job.get("options") or {},
    }
    try:
        child.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
        child.stdin.flush()
    except (BrokenPipeError, OSError) as exc:
        return "child_error", {"error_type": "WorkerBroken", "error": f"写入子进程失败: {exc}"}

    lines = _child_line_queue(child)
    now = time.monotonic()
    next_heartbeat = now + max(5.0, heartbeat_interval)
    next_foreign = now + min(foreign_interval, 2.0)
    while True:
        if should_stop():
            return "stop", None
        timeout = max(0.05, min(1.0, next_heartbeat - now, next_foreign - now))
        try:
            line = lines.get(timeout=timeout)
        except queue_mod.Empty:
            got_line = False
            line = None
        else:
            got_line = True
        if got_line:
            if line is None:
                rc = child.poll()
                if rc is None:
                    try:
                        rc = child.wait(timeout=0.5)
                    except Exception:  # noqa: BLE001
                        rc = child.poll()
                return "child_error", {
                    "error_type": "WorkerExited",
                    "error": f"转录子进程提前退出（exit={rc}）",
                }
            try:
                response = json.loads(line)
            except json.JSONDecodeError:
                LOG.warning("忽略子进程非协议输出：%s", line[:200])
                continue
            if response.get("job_id") != job["job_id"]:
                continue
            if response.get("ok"):
                return "done", response.get("result") or {}
            return "child_error", {
                "error_type": response.get("error_type") or "",
                "error": response.get("error") or "未知转录错误",
            }
        now = time.monotonic()
        if should_stop():
            return "stop", None
        if now >= next_heartbeat:
            next_heartbeat = now + max(5.0, heartbeat_interval)
            try:
                status, payload = api.heartbeat(
                    job["job_id"], job["lease_token"], lease_seconds=lease_seconds
                )
            except RuntimeError as exc:
                LOG.warning("心跳请求失败（下一轮继续）：%s", exc)
            else:
                if status == 200:
                    pass
                elif status in (404, 409):
                    LOG.warning("心跳被拒（HTTP %s）：%s", status, payload)
                    return "lease_lost", payload
                else:
                    LOG.warning("心跳返回异常 HTTP %s：%s", status, payload)
        if now >= next_foreign:
            next_foreign = now + max(0.5, foreign_interval)
            allowed = {os.getpid()}
            if child.poll() is None:
                allowed.add(child.pid)
                allowed |= descendant_pids(child.pid)
            foreign = foreign_processes(gpu_index, allowed)
            if foreign:
                LOG.info("GPU%d 出现其它计算进程 %s，立即让出", gpu_index, foreign)
                return "yield", {"foreign": foreign}


# ============================================================
# 父进程主循环
# ============================================================


def run_parent() -> int:
    env_file = load_env_file()
    _apply_whisper_env_defaults()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if env_file is not None:
        LOG.info("已加载配置文件：%s", env_file)
    api_base = _env("XSAI_API_BASE", DEFAULT_API_BASE)
    api_key = _env("XSAI_API_KEY")
    if not api_key:
        LOG.error(
            "缺少 XSAI_API_KEY（请写入 %s，或用 XSAI_ENV_FILE 指定配置文件）",
            DEFAULT_ENV_FILE,
        )
        return 2
    agent_name = _env("XSAI_AGENT_NAME", "local-gpu-agent")
    gpu_index_env = _env("XSAI_GPU_INDEX", "auto")
    min_free_mb = _env_float("XSAI_GPU_MIN_FREE_MB", 4000.0)
    lease_seconds = _env_int("XSAI_LEASE_SECONDS", 300)
    heartbeat_override = _env_float("XSAI_HEARTBEAT_SECONDS", 0.0)
    foreign_interval = _env_float("XSAI_FOREIGN_CHECK_SECONDS", 2.0)
    max_jobs = _env_int("XSAI_MAX_JOBS", 0)
    tmp_dir = Path(
        _env(
            "XSAI_TMP_DIR",
            str(Path.home() / ".cache" / "xsai-transcribe-agent" / "tmp"),
        )
    ).expanduser()
    path_map = parse_path_map(_env("XSAI_PATH_MAP", ""))

    stop_state = {"stop": False, "signum": 0}

    def _handle_signal(signum, _frame):
        stop_state["stop"] = True
        stop_state["signum"] = signum

    for sig_name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            continue

    def should_stop() -> bool:
        return bool(stop_state["stop"])

    api = ApiClient(api_base, api_key)
    child: subprocess.Popen | None = None
    locked_gpu: int | None = None
    processed = 0
    try:
        while True:
            if should_stop():
                break
            allowed = {os.getpid()}
            if child is not None and child.poll() is None:
                allowed.add(child.pid)
                allowed |= descendant_pids(child.pid)
            index_env = str(locked_gpu) if locked_gpu is not None else gpu_index_env
            check = check_gpu(index_env, min_free_mb, allowed)
            if not check.ok:
                LOG.info("GPU 不可用或被占用，让出并退出：%s", check.reason)
                break
            gpu_index = int(check.gpu_index)  # type: ignore[arg-type]
            locked_gpu = gpu_index

            try:
                status, payload = api.claim(
                    agent_name=agent_name,
                    lease_seconds=lease_seconds,
                    include_path=bool(path_map),
                )
            except RuntimeError as exc:
                LOG.error("认领任务失败：%s", exc)
                return 1
            if status == 409:
                LOG.warning("平台拒绝认领（可能仍是 internal 模式）：%s", payload)
                return 0
            if status != 200:
                LOG.error("认领任务返回 HTTP %s：%s", status, payload)
                return 1
            job = payload.get("job") if isinstance(payload, dict) else None
            if not job:
                LOG.info("转录队列为空，本次退出")
                break

            job_id = int(job.get("job_id"))
            asset_id = job.get("asset_id")
            token = str(job.get("lease_token") or "")
            media_info = job.get("media") or {}
            LOG.info(
                "认领转录任务 #%s（素材 #%s，文件 %s，GPU%d）",
                job_id,
                asset_id,
                media_info.get("file_name"),
                gpu_index,
            )
            temp_path: Path | None = None
            try:
                try:
                    media_path, is_temp = resolve_media(job, api, path_map, tmp_dir)
                    if is_temp:
                        temp_path = media_path
                except Exception as exc:  # noqa: BLE001
                    LOG.exception("准备素材失败 job=%s", job_id)
                    _best_effort(
                        api.fail, job_id, token, error=f"准备素材失败：{exc}", retryable=True
                    )
                    continue

                if child is None or child.poll() is not None:
                    try:
                        child = spawn_worker(gpu_index)
                    except Exception as exc:  # noqa: BLE001
                        LOG.exception("启动转录子进程失败")
                        _best_effort(
                            api.fail,
                            job_id,
                            token,
                            error=f"启动转录子进程失败：{exc}",
                            retryable=True,
                        )
                        continue

                heartbeat_interval = (
                    heartbeat_override
                    if heartbeat_override > 0
                    else float(job.get("heartbeat_interval_seconds") or 30)
                )
                outcome, data = run_job_with_child(
                    api,
                    child,
                    job,
                    media_path,
                    should_stop=should_stop,
                    gpu_index=gpu_index,
                    heartbeat_interval=heartbeat_interval,
                    lease_seconds=lease_seconds,
                    foreign_interval=foreign_interval,
                )

                if outcome == "done":
                    result = dict(data or {})
                    model_name = str(result.get("model") or "")
                    try:
                        status, resp = api.report(
                            job_id,
                            token,
                            result=result,
                            model=model_name,
                            agent_name=agent_name,
                        )
                    except RuntimeError as exc:
                        LOG.error("回传结果失败 job=%s：%s", job_id, exc)
                        continue
                    if status == 200:
                        body = resp if isinstance(resp, dict) else {}
                        LOG.info(
                            "转录完成 #%s：素材 #%s 状态=%s 字幕段=%s 字数=%s",
                            job_id,
                            asset_id,
                            body.get("status"),
                            body.get("segments"),
                            body.get("chars"),
                        )
                        processed += 1
                    elif status == 422:
                        LOG.error("回传结果被契约拒绝 job=%s：%s", job_id, resp)
                        _best_effort(
                            api.fail,
                            job_id,
                            token,
                            error=f"回传结果被契约拒绝：{resp}",
                            retryable=True,
                        )
                    elif status in (404, 409):
                        LOG.warning("回传被拒（租约失效）job=%s HTTP %s：%s", job_id, status, resp)
                    else:
                        LOG.error("回传失败 job=%s HTTP %s：%s", job_id, status, resp)
                        _best_effort(
                            api.fail,
                            job_id,
                            token,
                            error=f"回传失败 HTTP {status}",
                            retryable=True,
                        )
                elif outcome == "child_error":
                    info = data if isinstance(data, dict) else {}
                    error = str(info.get("error") or "转录失败")
                    if info.get("error_type") == "FileNotFoundError":
                        LOG.error("转录失败（文件不存在）job=%s：%s", job_id, error)
                        _best_effort(
                            api.fail,
                            job_id,
                            token,
                            error=error,
                            retryable=False,
                            code="transcribe_file_missing",
                        )
                    else:
                        LOG.error("转录失败 job=%s：%s", job_id, error)
                        _best_effort(api.fail, job_id, token, error=error, retryable=True)
                elif outcome == "yield":
                    LOG.info("让出 GPU：%s", data)
                    terminate_worker(child)
                    child = None
                    _best_effort(api.release, job_id, token, reason="gpu_busy_yield")
                    break
                elif outcome == "lease_lost":
                    LOG.warning("租约失效，放弃任务 #%s：%s", job_id, data)
                    terminate_worker(child)
                    child = None
                    break
                elif outcome == "stop":
                    LOG.info("收到停止信号，释放任务 #%s 并退出", job_id)
                    terminate_worker(child)
                    child = None
                    _best_effort(api.release, job_id, token, reason="agent_stop")
                    break
            finally:
                if temp_path is not None:
                    try:
                        temp_path.unlink(missing_ok=True)
                    except OSError:
                        pass

            if max_jobs and processed >= max_jobs:
                LOG.info("已达到 XSAI_MAX_JOBS=%s，退出", max_jobs)
                break
            if should_stop():
                break
        return 0
    finally:
        close_worker_idle(child)
        api.close()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--worker" in args:
        return _worker_main()
    return run_parent()


if __name__ == "__main__":
    sys.exit(main())

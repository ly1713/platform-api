"""Read-only diagnostics for a self-hosted deployment.

``doctor`` never changes files, never restarts anything and never prints secret
values.  It checks the mismatches that historically caused silent failures:

* ``PLATFORM_SERVE_FRONTEND=true`` while the active code directory has no
  built ``app/static/index.html`` (blank page / 404 after upgrade);
* the version pinned in ``.env`` / release metadata disagreeing with what the
  running API actually reports, or ``db_in_sync=false``;
* backup/data directories with unsafe permissions (world-writable), or a
  ``secret.key`` readable by other users;
* a database URL/engine mismatch or missing SQLite database;
* the Docker data volume missing.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Mapping

from . import backup, compose, envfile, health
from .services import LocalServices


def _entry(name: str, level: str, detail: str) -> dict:
    return {"name": name, "ok": level != "error", "level": level, "detail": detail}


def _check_serve_frontend(
    mode: str,
    project_dir: Path,
    env_values: Mapping[str, str],
    compose_config: dict | None,
) -> dict:
    if mode == "docker":
        svc_env = (
            (((compose_config or {}).get("services") or {}).get("platform-api") or {})
            .get("environment")
            or {}
        )
        raw = svc_env.get("PLATFORM_SERVE_FRONTEND")
        if raw is None:
            raw = env_values.get("PLATFORM_SERVE_FRONTEND", "true")
        value = str(raw).strip().lower()
    else:
        value = str(env_values.get("PLATFORM_SERVE_FRONTEND") or "false").strip().lower()
    enabled = value in {"1", "true", "yes", "on"}
    static_index = project_dir / "app" / "static" / "index.html"
    if enabled and not static_index.is_file():
        return _entry(
            "serve_frontend",
            "error",
            f"PLATFORM_SERVE_FRONTEND=true 但未找到前端产物：{static_index}",
        )
    if not enabled and static_index.is_file():
        return _entry(
            "serve_frontend",
            "warn",
            "PLATFORM_SERVE_FRONTEND=false，已构建的前端不会被后端提供（API-only 部署可忽略）",
        )
    if enabled:
        return _entry("serve_frontend", "ok", f"前端由后端提供：{static_index}")
    return _entry("serve_frontend", "ok", "PLATFORM_SERVE_FRONTEND=false（仅 API 部署）")


def _check_version_pin(
    mode: str,
    root: Path,
    project_dir: Path,
    env_values: Mapping[str, str],
    base_url: str,
) -> dict:
    pinned = str(env_values.get("PLATFORM_VERSION") or "").strip()
    if mode == "local":
        try:
            meta = json.loads(
                (project_dir / ".release-meta.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            meta = {}
        meta_version = str((meta or {}).get("version") or "").strip()
        declared = meta_version or pinned
    else:
        declared = pinned
    probe = health.probe(base_url, timeout=2.0)
    if not probe.get("reachable"):
        detail = "服务未运行或版本端点不可达，无法核对运行版本"
        if declared:
            detail += f"（配置版本：{declared}）"
        return _entry("version_pin", "warn", detail)
    running = str(probe.get("app_version") or "")
    if not (probe.get("db_in_sync") is True):
        return _entry(
            "version_pin",
            "error",
            f"运行版本 {running or '未知'}，但 db_in_sync=false（数据库迁移未完成）",
        )
    if declared and running != declared:
        return _entry(
            "version_pin",
            "error",
            f"配置/发布版本为 {declared}，运行中的 API 报告 {running}（版本不一致）",
        )
    return _entry(
        "version_pin",
        "ok",
        f"运行版本 {running or '未知'}，数据库已同步"
        + (f"，与配置版本 {declared} 一致" if declared else ""),
    )


def _check_dir_permissions(name: str, path: Path, *, must_exist: bool) -> dict:
    if not path.exists():
        if must_exist:
            return _entry(name, "error", f"目录不存在：{path}")
        return _entry(name, "warn", f"目录尚未创建：{path}")
    if not path.is_dir():
        return _entry(name, "error", f"不是目录：{path}")
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as exc:
        return _entry(name, "error", f"无法读取目录权限：{path}：{exc}")
    if mode & 0o002:
        return _entry(name, "error", f"目录对其他用户可写（权限 {mode:o}）：{path}")
    if not os.access(path, os.W_OK):
        return _entry(name, "error", f"当前用户不可写：{path}")
    return _entry(name, "ok", f"目录权限正常（{mode:o}）：{path}")


def _check_secret_key(path: Path) -> dict:
    if not path.exists():
        return _entry("secret_key_permissions", "warn", f"密钥文件尚未创建：{path}")
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as exc:
        return _entry("secret_key_permissions", "error", f"无法读取权限：{path}：{exc}")
    if mode & 0o077:
        return _entry(
            "secret_key_permissions",
            "error",
            f"密钥文件对同组/其他用户可读（权限 {mode:o}，应为 600）：{path}",
        )
    return _entry("secret_key_permissions", "ok", f"密钥文件权限正常（{mode:o}）：{path}")


def _check_database(
    mode: str,
    root: Path,
    env_values: Mapping[str, str],
    project_dir: Path,
) -> dict:
    url = str(env_values.get("PLATFORM_DATABASE_URL") or "").strip()
    if mode == "docker":
        # Compose deployment always uses the bundled PostgreSQL service unless
        # explicitly overridden; we only validate obvious misconfigurations.
        if url and not url.startswith("postgresql"):
            return _entry(
                "database",
                "error",
                "Docker Compose 部署的 PLATFORM_DATABASE_URL 应指向 PostgreSQL",
            )
        return _entry("database", "ok", "使用 PostgreSQL（Compose db 服务）")
    if url.startswith("postgresql"):
        return _entry("database", "ok", "使用 PostgreSQL")
    if url and not url.startswith("sqlite"):
        return _entry("database", "error", f"不支持的数据库 URL 方案：{url.split(':', 1)[0]}")
    data_dir = Path(env_values.get("PLATFORM_DATA_DIR") or root / "data")
    db_path = backup.sqlite_path_from_config(url, data_dir, project_dir)
    if not db_path.is_file():
        return _entry("database", "warn", f"SQLite 数据库不存在（首次启动会创建）：{db_path}")
    return _entry("database", "ok", f"SQLite 数据库存在：{db_path}")


def _check_docker_volume(root: Path, compose_file: str | None, env, runner) -> dict:
    config = compose.compose_config(compose_file=compose_file, env=env, cwd=root, runner=runner)
    if not config:
        return _entry("docker_data_volume", "warn", "无法解析 docker compose 配置")
    volume = compose.compose_volume_name(
        "platform-data", compose_file=compose_file, env=env, cwd=root, runner=runner
    )
    if not volume:
        return _entry("docker_data_volume", "error", "无法解析 platform-data 卷名")
    try:
        import subprocess

        proc = (runner or subprocess.run)(
            ["docker", "volume", "inspect", volume],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(root),
            check=False,
        )
    except Exception as exc:  # noqa: BLE001
        return _entry("docker_data_volume", "warn", f"无法检查 Docker 卷：{exc}")
    if getattr(proc, "returncode", 1) != 0:
        return _entry("docker_data_volume", "error", f"数据卷不存在：{volume}")
    return _entry("docker_data_volume", "ok", f"数据卷存在：{volume}")


def run_doctor(
    root: str | Path,
    *,
    mode: str | None = None,
    env_file: str | Path | None = None,
    compose_file: str | Path | None = None,
    runner=None,
    environ: Mapping[str, str] | None = None,
) -> dict:
    base = Path(root).resolve()
    local_env = base / ".env.local-install"
    docker_env = base / ".env"
    if mode is None:
        if local_env.is_file():
            mode = "local"
        elif (base / "docker-compose.yml").is_file():
            mode = "docker"
        else:
            mode = "local"
    mode = "local" if mode == "local" else "docker"
    env_path = (
        Path(env_file)
        if env_file is not None
        else (local_env if mode == "local" else docker_env)
    )
    env_values: dict[str, str] = {}
    checks: list[dict] = []
    if env_path.is_file():
        try:
            env_values = envfile.read_env(env_path)
        except (OSError, envfile.EnvFileError) as exc:
            checks.append(_entry("env_file", "error", f"无法解析 {env_path}：{exc}"))
    else:
        checks.append(
            _entry(
                "env_file",
                "warn",
                f"未找到配置文件：{env_path}"
                + ("（请先运行 scripts/install-local.sh）" if mode == "local" else ""),
            )
        )
    if not any(c["name"] == "env_file" for c in checks):
        checks.append(_entry("env_file", "ok", f"配置文件可解析：{env_path}"))

    base_env = dict(os.environ if environ is None else environ)
    base_env.update(env_values)
    compose_path = str(compose_file) if compose_file else None
    compose_cfg = None
    if mode == "docker":
        compose_cfg = compose.compose_config(
            compose_file=compose_path, env=base_env, cwd=base, runner=runner
        )

    if mode == "local":
        svc = LocalServices(base, env_file=env_path, runner=runner, environ=environ)
        project_dir = svc.project_dir
        base_url = svc.base_url
        data_dir = Path(env_values.get("PLATFORM_DATA_DIR") or base / "data")
    else:
        project_dir = base
        port = compose.compose_host_port(
            compose_file=compose_path, env=base_env, cwd=base, runner=runner
        )
        base_url = f"http://127.0.0.1:{port or '9100'}"
        data_dir = Path(env_values.get("PLATFORM_DATA_DIR") or base / "data")

    checks.append(_check_serve_frontend(mode, project_dir, env_values, compose_cfg))
    checks.append(
        _check_version_pin(mode, base, project_dir, env_values, base_url)
    )

    backup_dir = Path(env_values.get("BACKUP_DIR") or base / "backups")
    checks.append(
        _check_dir_permissions("backup_dir_permissions", backup_dir, must_exist=False)
    )
    checks.append(_check_dir_permissions("data_dir_permissions", data_dir, must_exist=False))

    key_file = Path(
        env_values.get("PLATFORM_CREDENTIAL_KEY_FILE")
        or (data_dir / "secret.key")
    )
    checks.append(_check_secret_key(key_file))
    checks.append(_check_database(mode, base, env_values, project_dir))

    if mode == "docker":
        checks.append(_check_docker_volume(base, compose_path, base_env, runner))

    ok = not any(c["level"] == "error" for c in checks)
    return {"ok": ok, "mode": mode, "root": str(base), "checks": checks}

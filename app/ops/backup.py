"""Consistent backup creation for Docker and source (local) deployments."""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping
from urllib.parse import unquote, urlparse

from . import archive, compose, envfile

_VERSION_SAFE_RE = re.compile(r"[^A-Za-z0-9._+-]+")


class BackupError(RuntimeError):
    """The backup could not be produced or is not complete."""


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def filename_version(version: str) -> str:
    cleaned = _VERSION_SAFE_RE.sub("_", version or "dev").strip("._-")
    return cleaned or "dev"


def git_version(root: str | Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "describe", "--tags", "--always"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "dev"
    value = (proc.stdout or "").strip() if proc.returncode == 0 else ""
    return value or "dev"


def sqlite_path_from_config(
    database_url: str, data_dir: Path, root: Path | None = None
) -> Path:
    """Resolve the SQLite database file from ``PLATFORM_DATABASE_URL``."""
    url = (database_url or "").strip()
    if not url:
        return data_dir / "platform.db"
    if not url.startswith("sqlite"):
        return data_dir / "platform.db"
    parsed = urlparse(url)
    # ``sqlite:///data/platform.db`` -> path ``/data/platform.db`` in urlparse
    # (three slashes = absolute).  SQLAlchemy treats ``sqlite:///relative`` as
    # relative to cwd; in this app empty/relative config means data_dir.
    path = unquote(parsed.path or "")
    if url.startswith("sqlite:////"):
        path = "/" + path.lstrip("/")
        candidate = Path(path)
    else:
        raw = url.split("sqlite:///", 1)[-1] if "sqlite:///" in url else ""
        raw = unquote(raw.split("?", 1)[0])
        if not raw:
            return data_dir / "platform.db"
        if raw.startswith("/"):
            return Path(raw)
        candidate = (data_dir / raw) if (data_dir / raw).exists() else (data_dir / "platform.db")
        if not candidate.exists() and root is not None and (root / raw).exists():
            return root / raw
    if candidate.exists() or candidate.is_absolute():
        return candidate
    return data_dir / "platform.db"


def sqlite_snapshot(source: str | Path, destination: str | Path) -> Path:
    """Online, consistent snapshot of a live SQLite DB via the backup API.

    Copying ``platform.db`` while another process writes in WAL mode can miss
    committed transactions or produce a torn database; copying the WAL files
    separately is worse because the main DB and WAL come from different
    moments.  ``Connection.backup`` walks pages through SQLite's own locking.
    The resulting snapshot is self-contained (no ``-wal``/``-shm`` needed).
    """
    src = Path(source)
    dst = Path(destination)
    if not src.is_file():
        raise BackupError(f"找不到 SQLite 数据库：{src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    for leftover in (Path(str(dst) + "-wal"), Path(str(dst) + "-shm")):
        if leftover.exists():
            leftover.unlink()
    src_conn = None
    dst_conn = None
    try:
        src_conn = sqlite3.connect(str(src), timeout=30.0)
        dst_conn = sqlite3.connect(str(dst), timeout=30.0)
        src_conn.backup(dst_conn)
        dst_conn.commit()
        row = dst_conn.execute("PRAGMA integrity_check").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise BackupError(f"SQLite 快照完整性校验失败：{row[0] if row else '无结果'}")
    except sqlite3.Error as exc:
        raise BackupError(f"SQLite 在线备份失败：{exc}") from exc
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()
    try:
        os.chmod(dst, 0o600)
    except OSError:
        pass
    for leftover in (Path(str(dst) + "-wal"), Path(str(dst) + "-shm")):
        if leftover.exists():
            leftover.unlink()
    if dst.stat().st_size == 0:
        raise BackupError("SQLite 快照为空")
    return dst


def check_sqlite_integrity(path: str | Path) -> None:
    db = Path(path)
    if not db.is_file() or db.stat().st_size == 0:
        raise BackupError(f"SQLite 文件不存在或为空：{db}")
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10.0)
        row = conn.execute("PRAGMA integrity_check").fetchone()
    except sqlite3.Error as exc:
        raise BackupError(f"SQLite 文件损坏：{exc}") from exc
    finally:
        if conn is not None:
            conn.close()
    if not row or str(row[0]).lower() != "ok":
        raise BackupError(f"SQLite 文件完整性校验失败：{row[0] if row else '无结果'}")


def _decode(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value or "")


def backup_local(
    root: str | Path,
    *,
    env_file: str | Path | None = None,
    backup_dir: str | Path | None = None,
    version: str | None = None,
    ts: str | None = None,
    environ: Mapping[str, str] | None = None,
    runner=None,
) -> dict:
    """Create a backup of a source install (SQLite online snapshot + files)."""
    base = Path(root).resolve()
    env_path = Path(env_file) if env_file else base / ".env.local-install"
    env_values = envfile.read_env(env_path) if env_path.exists() else {}
    process_env = dict(os.environ if environ is None else environ)
    cfg = dict(process_env)
    cfg.update(env_values)

    data_dir = Path(cfg.get("PLATFORM_DATA_DIR") or base / "data")
    database_url = cfg.get("PLATFORM_DATABASE_URL") or ""
    out_dir = Path(backup_dir) if backup_dir else base / "backups"
    stamp = ts or utc_stamp()
    chosen_version = (
        version
        or process_env.get("PLATFORM_VERSION")
        or env_values.get("PLATFORM_VERSION")
        or git_version(base)
    )
    if not data_dir.is_dir():
        raise BackupError(f"数据目录不存在：{data_dir}")

    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="platform-backup-"))
    try:
        archive.make_data_tar(data_dir, work / "data.tar.gz")

        run = runner or subprocess.run
        if database_url.startswith("postgresql"):
            pg_dump = shutil.which("pg_dump")
            if not pg_dump:
                raise BackupError(
                    "PostgreSQL 部署缺少 pg_dump，无法生成完整备份；请安装 PostgreSQL 客户端后重试"
                )
            dump = work / "db.dump"
            with open(dump, "wb") as out:
                proc = run(
                    [pg_dump, f"--dbname={database_url}", "--format=custom", f"--file={dump}"],
                    capture_output=True,
                    text=True,
                    timeout=3600,
                    check=False,
                )
            if getattr(proc, "returncode", 1) != 0 or dump.stat().st_size == 0:
                raise BackupError(
                    "pg_dump 失败或产物为空：" + _decode(getattr(proc, "stderr", "")).strip()
                )
            db_kind = "postgresql"
            db_file = "db.dump"
        else:
            sqlite_src = sqlite_path_from_config(database_url, data_dir, base)
            if not sqlite_src.is_file():
                raise BackupError(
                    "找不到 SQLite platform.db 且未配置 PostgreSQL；拒绝生成不可恢复的备份"
                )
            sqlite_snapshot(sqlite_src, work / "platform.db")
            db_kind = "sqlite"
            db_file = "platform.db"

        manifest = {
            "version": chosen_version,
            "created_at": stamp,
            "database": db_kind,
            "db_file": db_file,
        }
        payload = ["data.tar.gz", db_file]
        pkg = out_dir / f"backup-{filename_version(chosen_version)}-{stamp}.tar.gz"
        final_manifest = archive.create_package(work, pkg, manifest, payload)
        return {
            "ok": True,
            "package": str(pkg),
            "checksum": str(archive.checksum_path(pkg)),
            "version": chosen_version,
            "database": db_kind,
            "manifest": final_manifest,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _require_volume(data_volume: str, root: Path, runner=None) -> None:
    if not data_volume:
        raise BackupError(
            "找不到 compose 的 data 卷（可用 DATA_VOLUME=xxx 指定）。\n"
            "请确认当前目录是实际部署目录，且 .env 中的 COMPOSE_PROJECT_NAME 与运行时一致。\n"
            "查询：docker volume ls | grep platform-data"
        )
    run = runner or subprocess.run
    proc = run(
        ["docker", "volume", "inspect", data_volume],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if getattr(proc, "returncode", 1) != 0:
        raise BackupError(
            "找不到 compose 的 data 卷（可用 DATA_VOLUME=xxx 指定）。\n"
            "请确认当前目录是实际部署目录，且 .env 中的 COMPOSE_PROJECT_NAME 与运行时一致。\n"
            f"查询：docker volume ls | grep platform-data（解析结果：{data_volume}）"
        )


def backup_docker(
    root: str | Path,
    *,
    compose_file: str | Path | None = None,
    backup_dir: str | Path | None = None,
    version: str | None = None,
    ts: str | None = None,
    data_volume: str | None = None,
    env: Mapping[str, str] | None = None,
    runner=None,
) -> dict:
    """Create a backup package from a Docker Compose deployment."""
    base = Path(root).resolve()
    run = runner or subprocess.run
    compose_path = str(compose_file) if compose_file else None
    cwd = base
    out_dir = Path(backup_dir) if backup_dir else base / "backups"
    stamp = ts or utc_stamp()

    process_env = dict(os.environ if env is None else env)

    chosen_version = version or process_env.get("PLATFORM_VERSION") or ""
    if not chosen_version:
        chosen_version = compose.compose_app_version(
            compose_file=compose_path, env=env, cwd=cwd, runner=runner
        )
    if not chosen_version:
        chosen_version = git_version(base)

    db_user = compose.compose_service_env(
        "db",
        "POSTGRES_USER",
        "platform",
        compose_file=compose_path,
        env=env,
        cwd=cwd,
        runner=runner,
    )
    db_name = compose.compose_service_env(
        "db",
        "POSTGRES_DB",
        "platform",
        compose_file=compose_path,
        env=env,
        cwd=cwd,
        runner=runner,
    )

    volume = data_volume or process_env.get("DATA_VOLUME") or ""
    if not volume:
        volume = compose.compose_volume_name(
            "platform-data", compose_file=compose_path, env=env, cwd=cwd, runner=runner
        )
    _require_volume(volume, base, runner=runner)

    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="platform-backup-"))
    try:
        ps = compose.compose(
            "ps",
            "-q",
            "db",
            compose_file=compose_path,
            env=env,
            cwd=cwd,
            runner=runner,
        )
        if getattr(ps, "returncode", 1) != 0 or not _decode(ps.stdout).strip():
            raise BackupError(
                "未找到运行中的 compose db 容器；请用 DB 相关环境变量或手动备份后重试。"
            )

        dump = work / "db.dump"
        with open(dump, "wb") as out:
            proc = run(
                [
                    *compose.compose_args(compose_path),
                    "exec",
                    "-T",
                    "db",
                    "pg_dump",
                    "-U",
                    db_user,
                    "-d",
                    db_name,
                    "-Fc",
                ],
                cwd=str(cwd),
                env=process_env,
                stdout=out,
                stderr=subprocess.PIPE,
                timeout=3600,
                check=False,
            )
        if getattr(proc, "returncode", 1) != 0 or not dump.exists() or dump.stat().st_size == 0:
            raise BackupError(
                "pg_dump 失败或产物为空：" + _decode(getattr(proc, "stderr", "")).strip()
            )

        data_tar = work / "data.tar.gz"
        proc = run(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{volume}:/data",
                "-v",
                f"{work}:/backup",
                "alpine",
                "tar",
                "czf",
                "/backup/data.tar.gz",
                "-C",
                "/data",
                ".",
            ],
            cwd=str(cwd),
            env=process_env,
            capture_output=True,
            text=True,
            timeout=3600,
            check=False,
        )
        if getattr(proc, "returncode", 1) != 0 or not data_tar.exists() or data_tar.stat().st_size == 0:
            raise BackupError(
                "/data 卷备份失败：" + _decode(getattr(proc, "stderr", "")).strip()
            )
        # Ensure the stream is a readable gzip tar; do not require regular
        # files here (a freshly created volume may hold only directories).
        archive.validate_tar(data_tar, allow_links=True)

        psql = compose.compose(
            "exec",
            "-T",
            "db",
            "psql",
            "-U",
            db_user,
            "-d",
            db_name,
            "-tAc",
            "SELECT version_num FROM alembic_version",
            compose_file=compose_path,
            env=env,
            cwd=cwd,
            runner=runner,
        )
        db_rev = _decode(getattr(psql, "stdout", "")).strip() if getattr(psql, "returncode", 1) == 0 else ""
        db_rev = db_rev or "unknown"

        manifest = {
            "version": chosen_version,
            "created_at": stamp,
            "db_revision": db_rev,
            "note": "data.tar.gz 含 secret.key 与本地文件；恢复时必须一并还原，否则凭证作废。",
        }
        pkg = out_dir / f"backup-{filename_version(chosen_version)}-{stamp}.tar.gz"
        final_manifest = archive.create_package(
            work, pkg, manifest, ["db.dump", "data.tar.gz"]
        )
        return {
            "ok": True,
            "package": str(pkg),
            "checksum": str(archive.checksum_path(pkg)),
            "version": chosen_version,
            "database": "postgresql",
            "manifest": final_manifest,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)

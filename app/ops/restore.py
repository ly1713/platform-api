"""Backup restore with validation-before-stop and staged atomic swaps."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Mapping

from . import archive, backup, compose, health
from .services import LocalServices, ServiceError


class RestoreError(RuntimeError):
    """The backup is invalid or restoring it failed."""


def _decode(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value or "")


def _load_manifest(work: Path) -> dict:
    path = work / "manifest.json"
    if not path.is_file() or path.stat().st_size == 0:
        raise RestoreError("备份缺 manifest.json，拒绝恢复")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RestoreError(f"备份的 manifest.json 无效：{exc}") from exc
    if not isinstance(data, dict):
        raise RestoreError("备份的 manifest.json 不是对象")
    return data


def prepare_package(
    package_path: str | Path,
    work: Path,
    *,
    allowed: tuple[str, ...],
    checksum_required: bool = True,
) -> tuple[dict, dict[str, Path]]:
    pkg = Path(package_path)
    if not pkg.is_file():
        raise RestoreError(f"备份包不存在：{pkg}")
    try:
        archive.verify_checksum(pkg, required=checksum_required)
    except archive.ArchiveError as exc:
        raise RestoreError(str(exc)) from exc
    try:
        files = archive.extract_package_files(pkg, work, allowed)
    except archive.ArchiveError as exc:
        raise RestoreError(str(exc)) from exc
    manifest = _load_manifest(work)
    return manifest, files


def validate_data_tar(path: Path) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise RestoreError("备份缺 data.tar.gz（含 secret.key），拒绝还原")
    try:
        archive.validate_nested_tar(path)
    except archive.ArchiveError as exc:
        message = str(exc)
        if "越界" in message or "链接" in message or "压缩包" in message:
            raise RestoreError(message) from exc
        raise RestoreError(f"data.tar.gz 损坏（无法解压）：{message}") from exc



def validate_package(
    package_path: str | Path,
    *,
    allowed: tuple[str, ...] = ("manifest.json", "data.tar.gz", "db.dump", "platform.db"),
    require_members: tuple[str, ...] = (),
    require_includes: tuple[str, ...] = (),
    checksum_required: bool = True,
) -> dict:
    """Validate a backup package without extracting its large payloads.

    The updater sidecar calls this *before* stopping live services, so a
    truncated, corrupt or tampered backup is rejected before any container is
    taken down.  Payload members are checked for size and the nested data
    tarball is streamed through :func:`archive.unsafe_member`; nothing is
    loaded into memory or written to disk.
    """
    pkg = Path(package_path)
    if not pkg.is_file():
        raise RestoreError(f"备份包不存在：{pkg}")
    try:
        archive.verify_checksum(pkg, required=checksum_required)
    except archive.ArchiveError as exc:
        raise RestoreError(str(exc)) from exc
    allowed_set = set(allowed)
    try:
        with tarfile.open(pkg, "r:gz") as tar:
            members = list(tar)
            for member in members:
                if archive.unsafe_member(member):
                    raise RestoreError(f"备份包含越界路径：{member.name!r}")
                if member.issym() or member.islnk():
                    raise RestoreError(f"备份包含不支持的链接成员：{member.name!r}")
                if not (member.isfile() or member.isdir()):
                    raise RestoreError(f"备份成员类型非法：{member.name!r}")
            found: dict[str, tuple[tarfile.TarInfo, int]] = {}
            for member in members:
                if not member.isfile():
                    continue
                normalized = archive.normalize_member_name(member.name)
                if normalized not in allowed_set:
                    continue
                if normalized in found:
                    raise RestoreError(f"备份包含重复成员：{normalized}")
                found[normalized] = (member, int(member.size or 0))
            if "manifest.json" not in found:
                raise RestoreError("备份缺 manifest.json，拒绝恢复")
            manifest_source = tar.extractfile(found["manifest.json"][0])
            if manifest_source is None:
                raise RestoreError("manifest.json 不可读")
            try:
                manifest = json.load(manifest_source)
            except ValueError as exc:
                raise RestoreError(f"备份的 manifest.json 无效：{exc}") from exc
            if not isinstance(manifest, dict):
                raise RestoreError("备份的 manifest.json 不是对象")
            declared = set(manifest.get("includes") or [])
            if require_includes and not set(require_includes) <= declared:
                missing_decl = [name for name in require_includes if name not in declared]
                raise RestoreError(
                    f"manifest 未同时声明 {' 与 '.join(missing_decl)}，拒绝恢复"
                )
            for name in require_members:
                if name == "manifest.json":
                    continue
                entry = found.get(name)
                if entry is None:
                    if name == "data.tar.gz":
                        raise RestoreError("备份缺 data.tar.gz（含 secret.key），拒绝还原")
                    raise RestoreError(f"备份缺 {name}，拒绝恢复")
                if entry[1] == 0:
                    if name == "data.tar.gz":
                        raise RestoreError("data.tar.gz 为空，拒绝恢复")
                    raise RestoreError(f"{name} 为空")
            data_entry = found.get("data.tar.gz")
            if data_entry is not None:
                source = tar.extractfile(data_entry[0])
                if source is None:
                    raise RestoreError("data.tar.gz 不可读")
                regular = 0
                try:
                    with gzip.GzipFile(fileobj=source) as gz:
                        with tarfile.open(fileobj=gz, mode="r|") as nested:
                            for member in nested:
                                if archive.unsafe_member(member):
                                    raise RestoreError("data.tar.gz 含越界路径，拒绝恢复")
                                if member.isfile():
                                    regular += 1
                except RestoreError:
                    raise
                except (OSError, EOFError, tarfile.TarError) as exc:
                    raise RestoreError(f"data.tar.gz 损坏（无法解压）：{exc}") from exc
                if regular == 0:
                    raise RestoreError("data.tar.gz 没有可用文件，拒绝恢复")
            return manifest
    except RestoreError:
        raise
    except (OSError, EOFError, tarfile.TarError, ValueError) as exc:
        raise RestoreError(f"读取备份失败：{exc}") from exc

def restore_local(
    root: str | Path,
    package_path: str | Path,
    *,
    env_file: str | Path | None = None,
    backup_dir: str | Path | None = None,
    services=None,
    expected_version: str = "",
    wait_timeout: float = 90.0,
    wait_interval: float = 2.0,
    checksum_required: bool = True,
    runner=None,
    environ: Mapping[str, str] | None = None,
) -> dict:
    """Restore a no-Docker install from a backup package.

    Everything that can be validated is checked before services are stopped.
    The new data directory is extracted to a sibling staging directory; the old
    directory is kept under a separate name until the restored service passes
    its health check, and is moved back if anything fails.  A failure never
    deletes the only copy of the original data.
    """
    base = Path(root).resolve()
    env_path = Path(env_file) if env_file else base / ".env.local-install"
    if not env_path.is_file():
        raise RestoreError(
            f"缺少安装配置 {env_path}；请先运行 scripts/install-local.sh"
        )

    svc = services or LocalServices(
        base, env_file=env_path, runner=runner, environ=environ
    )
    env_values = svc.load_env()
    data_dir = Path(env_values.get("PLATFORM_DATA_DIR") or base / "data")
    database_url = env_values.get("PLATFORM_DATABASE_URL") or ""
    out_dir = Path(backup_dir) if backup_dir else base / "backups"
    stamp = backup.utc_stamp()
    token = f"{os.getpid()}-{stamp}"

    work = Path(tempfile.mkdtemp(prefix="platform-restore-"))
    try:
        manifest, files = prepare_package(
            package_path,
            work,
            allowed=("manifest.json", "data.tar.gz", "platform.db", "db.dump"),
            checksum_required=checksum_required,
        )
        data_tar = files.get("data.tar.gz")
        if data_tar is None:
            raise RestoreError("备份缺 data.tar.gz（含 secret.key），拒绝还原")
        validate_data_tar(data_tar)

        db_kind = str(manifest.get("database") or "").strip()
        if db_kind == "sqlite":
            db_file = files.get("platform.db")
            if db_file is None or db_file.stat().st_size == 0:
                raise RestoreError("备份声明为 SQLite 但缺 platform.db")
            try:
                backup.check_sqlite_integrity(db_file)
            except backup.BackupError as exc:
                raise RestoreError(str(exc)) from exc
            if database_url and not database_url.startswith("sqlite"):
                raise RestoreError("当前配置是 PostgreSQL，但备份是 SQLite；拒绝混用")
        elif db_kind == "postgresql":
            dump = files.get("db.dump")
            if dump is None or dump.stat().st_size == 0:
                raise RestoreError("备份声明为 PostgreSQL 但缺 db.dump")
            if not database_url.startswith("postgresql"):
                raise RestoreError("当前配置未指向 PostgreSQL，但备份是 PostgreSQL；拒绝混用")
            if not shutil.which("pg_restore"):
                raise RestoreError("缺少 pg_restore，无法恢复 PostgreSQL 备份")
        else:
            raise RestoreError(f"manifest 的 database 字段无效：{db_kind or '空'}")

        stage = Path(f"{data_dir}.restore-stage-{token}")
        old = Path(f"{data_dir}.restore-old-{token}")
        stopped = False
        swapped = False
        started_new = False

        def _best_effort_start() -> None:
            try:
                svc.start()
            except Exception:  # noqa: BLE001 - never mask the original failure
                pass

        try:
            # All validation above is complete; only now take the service down.
            svc.stop()
            stopped = True

            # Keep a consistent copy of the live SQLite DB for manual recovery.
            if db_kind == "sqlite":
                live_db = backup.sqlite_path_from_config(database_url, data_dir, base)
                if live_db.is_file():
                    out_dir.mkdir(parents=True, exist_ok=True)
                    prior = out_dir / f"pre-restore-{stamp}.db"
                    try:
                        backup.sqlite_snapshot(live_db, prior)
                    except backup.BackupError:
                        # Snapshot may fail if the DB is corrupt; a plain copy
                        # is still better as a last-resort safety net.
                        shutil.copy2(live_db, prior)
                    print(f"    已保留恢复前数据库：{prior}")

            if db_kind == "postgresql":
                dump = files["db.dump"]
                with open(dump, "rb") as stream:
                    proc = (runner or subprocess.run)(
                        [
                            "pg_restore",
                            f"--dbname={database_url}",
                            "--clean",
                            "--if-exists",
                            "--no-owner",
                            "--no-privileges",
                        ],
                        stdin=stream,
                        capture_output=True,
                        text=True,
                        timeout=3600,
                        check=False,
                    )
                if getattr(proc, "returncode", 1) != 0:
                    raise RestoreError(
                        "pg_restore 失败：" + _decode(getattr(proc, "stderr", "")).strip()
                    )

            if stage.exists():
                shutil.rmtree(stage)
            stage.mkdir(parents=True)
            try:
                archive.safe_extract_tar(data_tar, stage)
            except archive.ArchiveError as exc:
                raise RestoreError(str(exc)) from exc
            # Never let a stale WAL/SHM from the archive or old directory be
            # replayed against the restored database, and never carry pid files.
            for stale in ("platform.db-wal", "platform.db-shm", "server.pid", "worker.pid"):
                path = stage / stale
                if path.exists() or path.is_symlink():
                    path.unlink()
            if db_kind == "sqlite":
                shutil.copyfile(files["platform.db"], stage / "platform.db")
                for stale in ("platform.db-wal", "platform.db-shm"):
                    path = stage / stale
                    if path.exists() or path.is_symlink():
                        path.unlink()

            if old.exists():
                raise RestoreError(f"恢复临时目录已存在：{old}")
            if data_dir.exists():
                os.rename(data_dir, old)
            try:
                os.rename(stage, data_dir)
            except OSError as exc:
                if old.exists() and not data_dir.exists():
                    os.rename(old, data_dir)
                raise RestoreError(f"替换数据目录失败：{exc}") from exc
            swapped = True

            svc.start()
            started_new = True
            probe = svc.wait_healthy(
                expected_version,
                timeout=wait_timeout,
                interval=wait_interval,
            )
            if old.exists():
                shutil.rmtree(old)
                old = None
            return {
                "ok": True,
                "package": str(Path(package_path)),
                "database": db_kind,
                "manifest": manifest,
                "health": probe,
            }
        except Exception as exc:  # noqa: BLE001 - roll back and re-raise with context
            notes: list[str] = []
            if swapped:
                if started_new:
                    try:
                        svc.stop()
                    except Exception as stop_exc:  # noqa: BLE001
                        notes.append(f"停止新服务失败：{stop_exc}")
                if old.exists():
                    try:
                        failed = Path(f"{data_dir}.restore-failed-{token}")
                        if data_dir.exists() and not failed.exists():
                            os.rename(data_dir, failed)
                        os.rename(old, data_dir)
                        if failed.exists():
                            shutil.rmtree(failed, ignore_errors=True)
                        notes.append("已回退原数据目录")
                    except Exception as rollback_exc:  # noqa: BLE001
                        notes.append(
                            f"回退原数据目录失败（原数据保留在 {old}）：{rollback_exc}"
                        )
                        old = None  # never delete the only copy below
            if stopped:
                _best_effort_start()
                notes.append("已尝试重新启动原服务")
            if stage.exists():
                shutil.rmtree(stage, ignore_errors=True)
            if isinstance(exc, (RestoreError, ServiceError, health.HealthError)):
                detail = f"{exc}；{'；'.join(notes)}" if notes else str(exc)
                raise RestoreError(detail) from exc
            raise RestoreError(f"恢复失败：{exc}" + (f"；{'；'.join(notes)}" if notes else "")) from exc
        finally:
            # On success ``old`` is already None; on failure it is only kept
            # when it could not be moved back, and must NOT be deleted here.
            if stage.exists():
                shutil.rmtree(stage, ignore_errors=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# Docker data volume helpers


def _volume_script(stage: str, old: str) -> str:
    return f"""
set -e
cd /data
rm -rf "{stage}"
mkdir -p "{stage}"
tar xzf /backup/data.tar.gz -C "{stage}"
mkdir -p "{old}"
# Move everything except our own staging/old directories. Any older
# .restore-* leftovers are preserved in place (they may hold unique data).
find /data -mindepth 1 -maxdepth 1 ! -name "{stage}" ! -name "{old}" \\
  ! -name '.restore-stage-*' ! -name '.restore-old-*' \\
  -exec mv {{}} "{old}"/ \\;
find "{stage}" -mindepth 1 -maxdepth 1 -exec mv {{}} /data/ \\;
rmdir "{stage}"
"""


def _docker_run_alpine(
    volume: str,
    work: Path,
    script: str,
    *,
    runner=None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
):
    return (runner or subprocess.run)(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{volume}:/data",
            "-v",
            f"{work}:/backup",
            "alpine",
            "sh",
            "-c",
            script,
        ],
        cwd=str(cwd) if cwd else None,
        env=dict(os.environ if env is None else env),
        capture_output=True,
        text=True,
        timeout=3600,
        check=False,
    )


def stage_and_swap_data_volume(
    volume: str,
    work: Path,
    data_tar: Path,
    *,
    token: str,
    runner=None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict:
    """Extract ``data_tar`` into the volume and swap while keeping old files.

    The old content is kept under ``old_name`` until the caller either
    finalizes (verified healthy) or rolls back.  Caller must have validated the
    tar members beforehand.
    """
    stage = f".restore-stage-{token}"
    old = f".restore-old-{token}"
    backup_dir = work / "data"
    backup_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(data_tar, backup_dir / "data.tar.gz")
    proc = _docker_run_alpine(
        volume,
        backup_dir,
        _volume_script(stage, old),
        runner=runner,
        cwd=cwd,
        env=env,
    )
    if getattr(proc, "returncode", 1) != 0:
        # Best-effort rollback of partially moved original data.
        rollback_script = f"""
set -e
cd /data
if [ -d "{old}" ]; then
  find "{old}" -mindepth 1 -maxdepth 1 -exec sh -c '
    for p; do b=${{p##*/}}; [ -e "/data/$b" ] || mv "$p" /data/; done
  ' _ {{}} +
fi
"""
        _docker_run_alpine(
            volume, backup_dir, rollback_script, runner=runner, cwd=cwd, env=env
        )
        raise RestoreError(
            "data 卷恢复失败：" + _decode(getattr(proc, "stderr", "")).strip()
        )
    return {"stage": stage, "old": old, "backup_dir": backup_dir}


def finalize_data_volume(
    volume: str,
    token_info: dict,
    *,
    runner=None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Remove the preserved old data directory after health verification."""
    old = token_info.get("old")
    stage = token_info.get("stage")
    if not old:
        return
    script = f'rm -rf "/data/{old}"' + (f' "/data/{stage}"' if stage else "")
    proc = _docker_run_alpine(
        volume,
        token_info["backup_dir"],
        script,
        runner=runner,
        cwd=cwd,
        env=env,
    )
    if getattr(proc, "returncode", 1) != 0:
        raise RestoreError(
            "清理旧 data 目录失败：" + _decode(getattr(proc, "stderr", "")).strip()
        )


def rollback_data_volume(
    volume: str,
    token_info: dict,
    *,
    token: str,
    runner=None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Move preserved old files back, parking restored files aside."""
    old = token_info.get("old")
    if not old:
        return
    failed = f".restore-failed-{token}"
    script = f"""
set -e
cd /data
mkdir -p "{failed}"
find /data -mindepth 1 -maxdepth 1 ! -name "{old}" ! -name "{failed}" \\
  ! -name '.restore-stage-*' ! -name '.restore-old-*' \\
  -exec mv {{}} "{failed}"/ \\;
if [ -d "{old}" ]; then
  find "{old}" -mindepth 1 -maxdepth 1 -exec mv {{}} /data/ \\;
  rmdir "{old}" || true
fi
"""
    proc = _docker_run_alpine(
        volume,
        token_info["backup_dir"],
        script,
        runner=runner,
        cwd=cwd,
        env=env,
    )
    if getattr(proc, "returncode", 1) != 0:
        raise RestoreError(
            f"回退 data 卷失败（原数据保留在 /data/{old}）："
            + _decode(getattr(proc, "stderr", "")).strip()
        )


def restore_docker(
    root: str | Path,
    package_path: str | Path,
    *,
    compose_file: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    data_volume: str | None = None,
    expected_version: str = "",
    wait_timeout: float = 90.0,
    wait_interval: float = 2.0,
    checksum_required: bool = True,
    runner=None,
) -> dict:
    """Restore a Docker Compose deployment from a backup package."""
    base = Path(root).resolve()
    run = runner or subprocess.run
    compose_path = str(compose_file) if compose_file else None
    cwd = base
    process_env = dict(os.environ if env is None else env)
    token = f"{os.getpid()}-{backup.utc_stamp()}"

    work = Path(tempfile.mkdtemp(prefix="platform-restore-"))
    try:
        manifest, files = prepare_package(
            package_path,
            work,
            allowed=("manifest.json", "data.tar.gz", "db.dump", "platform.db"),
            checksum_required=checksum_required,
        )
        data_tar = files.get("data.tar.gz")
        if data_tar is None:
            raise RestoreError("备份缺 data.tar.gz（含 secret.key），拒绝还原")
        validate_data_tar(data_tar)
        dump = files.get("db.dump")
        if dump is None or dump.stat().st_size == 0:
            raise RestoreError("备份缺 db.dump，拒绝恢复")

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
        if not volume:
            raise RestoreError("无法从 compose 解析 data 卷名（可用 DATA_VOLUME=xxx 指定）")
        inspect = run(
            ["docker", "volume", "inspect", volume],
            cwd=str(cwd),
            env=process_env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if getattr(inspect, "returncode", 1) != 0:
            raise RestoreError(f"找不到 data 卷：{volume}")

        def _compose(*args: str):
            return compose.compose(
                *args,
                compose_file=compose_path,
                env=env,
                cwd=cwd,
                runner=runner,
            )

        # All package/volume validation is complete; stop services now.
        stop = _compose("stop", "platform-api", "platform-worker")
        if getattr(stop, "returncode", 1) != 0:
            raise RestoreError(
                "停止 api/worker 失败：" + _decode(getattr(stop, "stderr", "")).strip()
            )

        def _restart_old() -> None:
            try:
                _compose("up", "-d")
            except Exception:  # noqa: BLE001
                pass

        token_info = None
        try:
            with open(dump, "rb") as stream:
                proc = run(
                    [
                        *compose.compose_args(compose_path),
                        "exec",
                        "-T",
                        "db",
                        "pg_restore",
                        "-U",
                        db_user,
                        "-d",
                        db_name,
                        "--clean",
                        "--if-exists",
                    ],
                    cwd=str(cwd),
                    env=process_env,
                    stdin=stream,
                    capture_output=True,
                    text=True,
                    timeout=3600,
                    check=False,
                )
            if getattr(proc, "returncode", 1) != 0:
                raise RestoreError(
                    "pg_restore 失败：" + _decode(getattr(proc, "stderr", "")).strip()
                )

            token_info = stage_and_swap_data_volume(
                volume,
                work,
                data_tar,
                token=token,
                runner=runner,
                cwd=cwd,
                env=process_env,
            )

            up = _compose("up", "-d")
            if getattr(up, "returncode", 1) != 0:
                raise RestoreError(
                    "启动服务失败：" + _decode(getattr(up, "stderr", "")).strip()
                )
            port = compose.compose_host_port(
                compose_file=compose_path, env=env, cwd=cwd, runner=runner
            )
            probe = health.wait_healthy(
                f"http://127.0.0.1:{port}",
                expected_version,
                timeout=wait_timeout,
                interval=wait_interval,
            )
            finalize_data_volume(
                volume, token_info, runner=runner, cwd=cwd, env=process_env
            )
            return {
                "ok": True,
                "package": str(Path(package_path)),
                "database": "postgresql",
                "manifest": manifest,
                "health": probe,
            }
        except Exception as exc:  # noqa: BLE001
            notes: list[str] = []
            if token_info is not None:
                try:
                    _compose("stop", "platform-api", "platform-worker")
                except Exception:  # noqa: BLE001
                    pass
                try:
                    rollback_data_volume(
                        volume,
                        token_info,
                        token=token,
                        runner=runner,
                        cwd=cwd,
                        env=process_env,
                    )
                    notes.append("已回退原 data 卷")
                except Exception as rollback_exc:  # noqa: BLE001
                    notes.append(f"回退 data 卷失败：{rollback_exc}")
            _restart_old()
            notes.append("已尝试重新启动原服务")
            if isinstance(exc, (RestoreError, health.HealthError)):
                detail = f"{exc}；{'；'.join(notes)}" if notes else str(exc)
                raise RestoreError(detail) from exc
            raise RestoreError(f"恢复失败：{exc}；{'；'.join(notes)}") from exc
    finally:
        shutil.rmtree(work, ignore_errors=True)

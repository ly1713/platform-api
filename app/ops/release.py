"""Upgrade state machines for source (local) and Docker Compose installs.

Ordering is the whole point of this module:

1. **prepare** the new release/image (still on the old version);
2. **backup** the old version and verify the package checksum;
3. **stop** the old service;
4. **deploy + migrate** the new version;
5. **start + verify** (HTTP 200, exact target version, ``db_in_sync``);
6. only then **commit** the durable version pointer (``.env`` pin or the
   ``current`` symlink) so a crash before commit leaves the old version pinned.

Any failure after step 3 rolls back: service definitions and the version
pointer are restored, and if migrations may have run the backup is restored
(which also restarts the old service).  A version is never pinned before the
health check proves the new version is serving.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

from app.core.version_re import is_valid_version

from . import archive, backup, compose, envfile, health, restore
from .services import LocalServices, ServiceError


class ReleaseError(RuntimeError):
    """The upgrade could not be prepared, applied or rolled back."""


def _decode(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value or "")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(
    runner,
    args: list[str],
    *,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: int = 3600,
):
    run = runner or subprocess.run
    try:
        return run(
            args,
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ReleaseError(f"缺少命令 {args[0]}：{exc}") from exc


def _require_ok(proc, message: str) -> None:
    if getattr(proc, "returncode", 1) != 0:
        detail = _decode(getattr(proc, "stderr", "")).strip() or _decode(
            getattr(proc, "stdout", "")
        ).strip()
        raise ReleaseError(f"{message}：{detail}" if detail else message)


def _validate_target(target: str) -> None:
    if not is_valid_version(target):
        raise ReleaseError(
            "目标必须是发布 tag（例如 v1.0.9），不能是任意 ref"
        )


def _commit_matches(actual: str, expected: str) -> bool:
    a = (actual or "").strip().lower()
    e = (expected or "").strip().lower()
    if not e:
        return True
    if not a:
        return False
    return a.startswith(e) or e.startswith(a)


def _read_release_meta(project_dir: Path) -> dict:
    try:
        data = json.loads((project_dir / ".release-meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# Local/source releases


def prepare_local_release(
    root: str | Path,
    target: str,
    *,
    expected_commit: str = "",
    skip_web_build: bool = False,
    runner=None,
    environ: Mapping[str, str] | None = None,
) -> dict:
    """Fetch ``target`` tag into ``root/releases/<target>`` and build it.

    Extraction happens into a staging directory; the final release directory is
    assembled there.  The virtualenv is created **at its final path** because
    console-script shebangs embed the absolute interpreter path — creating it
    under staging and renaming would leave ``.venv/bin/alembic`` broken.
    """
    _validate_target(target)
    base = Path(root).resolve()
    env = dict(os.environ if environ is None else environ)

    _require_ok(
        _run(runner, ["git", "fetch", "--tags"], cwd=base, env=env, timeout=600),
        "git fetch --tags 失败",
    )
    _require_ok(
        _run(
            runner,
            ["git", "check-ref-format", f"refs/tags/{target}"],
            cwd=base,
            env=env,
            timeout=60,
        ),
        "目标必须是发布 tag（例如 v1.0.9），不能是任意 ref",
    )
    rev = _run(
        runner,
        ["git", "rev-parse", "--verify", "--quiet", f"refs/tags/{target}^{{commit}}"],
        cwd=base,
        env=env,
        timeout=60,
    )
    commit = _decode(getattr(rev, "stdout", "")).strip()
    if getattr(rev, "returncode", 1) != 0 or not commit:
        raise ReleaseError(
            f"找不到 tag {target}；请确认版本号或先 git fetch --tags"
        )
    if expected_commit and not _commit_matches(commit, expected_commit):
        raise ReleaseError(
            f"tag {target} 指向的提交 {commit[:12]} 与期望的 {expected_commit} 不一致，拒绝升级"
        )

    releases = base / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    candidate = releases / target
    if candidate.exists():
        meta = _read_release_meta(candidate)
        if (
            str(meta.get("version") or "") == target
            and _commit_matches(str(meta.get("commit") or ""), commit)
            and not (candidate / ".release-incomplete").exists()
        ):
            return {
                "ok": True,
                "path": str(candidate),
                "version": target,
                "commit": commit,
                "reused": True,
            }
        if (candidate / ".release-incomplete").exists():
            shutil.rmtree(candidate, ignore_errors=True)
        else:
            raise ReleaseError(
                f"发布目录已存在但元数据不完整或提交不一致：{candidate}"
            )

    stamp = backup.utc_stamp()
    staging = releases / f".staging-{target}-{os.getpid()}-{stamp}"
    tar_tmp = releases / f".archive-{target}-{os.getpid()}-{stamp}.tar"
    created_candidate = False
    try:
        _require_ok(
            _run(
                runner,
                ["git", "archive", "--format=tar", f"--output={tar_tmp}", commit],
                cwd=base,
                env=env,
                timeout=600,
            ),
            f"导出 tag {target} 失败",
        )
        try:
            archive.safe_extract_tar(tar_tmp, staging, mode="r:")
        except archive.ArchiveError as exc:
            raise ReleaseError(f"解包发布内容失败：{exc}") from exc
        finally:
            try:
                tar_tmp.unlink()
            except OSError:
                pass

        os.rename(staging, candidate)
        created_candidate = True
        # Marker so an interrupted build is cleaned up on the next attempt and
        # never mistaken for a complete release.
        (candidate / ".release-incomplete").write_text("incomplete\n", encoding="utf-8")

        _require_ok(
            _run(
                runner,
                [
                    "uv",
                    "sync",
                    "--inexact",
                    "--extra",
                    "postgres",
                    "--extra",
                    "browser",
                    "--extra",
                    "transcribe",
                ],
                cwd=candidate,
                env=env,
                timeout=3600,
            ),
            "同步 Python 依赖失败",
        )

        if not skip_web_build:
            if not shutil.which("node") or not shutil.which("npm"):
                raise ReleaseError(
                    "源码升级缺少 Node/npm，无法重建前端；为免旧页面配新后端，已中止。"
                    "安装 Node 22+ 后重试；仅部署 API 时可用 SKIP_WEB_BUILD=1 并设置 "
                    "PLATFORM_SERVE_FRONTEND=false"
                )
            web = candidate / "web"
            ci = _run(
                runner,
                ["npm", "ci", "--no-audit", "--no-fund"],
                cwd=web,
                env=env,
                timeout=1800,
            )
            if getattr(ci, "returncode", 1) != 0:
                _require_ok(
                    _run(
                        runner,
                        ["npm", "install", "--no-audit", "--no-fund"],
                        cwd=web,
                        env=env,
                        timeout=1800,
                    ),
                    "安装前端依赖失败",
                )
            static_dir = candidate / "app" / "static"
            _require_ok(
                _run(
                    runner,
                    ["npx", "vite", "build", "--outDir", str(static_dir), "--emptyOutDir"],
                    cwd=web,
                    env=env,
                    timeout=1800,
                ),
                "构建前端失败",
            )
            if not (static_dir / "index.html").is_file():
                raise ReleaseError("前端构建未产出 index.html；保留旧版本并中止")

        meta = {
            "version": target,
            "commit": commit,
            "built_at": _utc_now(),
        }
        envfile.atomic_write_text(
            candidate / ".release-meta.json",
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
            mode_if_new=0o644,
        )
        try:
            (candidate / ".release-incomplete").unlink()
        except OSError:
            pass
        return {
            "ok": True,
            "path": str(candidate),
            "version": target,
            "commit": commit,
            "reused": False,
        }
    except Exception:
        if created_candidate:
            # Only remove the directory this call created.
            shutil.rmtree(candidate, ignore_errors=True)
        shutil.rmtree(staging, ignore_errors=True)
        try:
            tar_tmp.unlink()
        except OSError:
            pass
        raise


def _detect_local_version(svc) -> str:
    try:
        probe_result = health.probe(svc.base_url, timeout=2.0)
    except Exception:  # noqa: BLE001
        probe_result = {}
    if probe_result.get("reachable") and probe_result.get("app_version"):
        return str(probe_result["app_version"])
    meta = _read_release_meta(Path(svc.project_dir))
    if meta.get("version"):
        return str(meta["version"])
    try:
        env_values = envfile.read_env(svc.env_file)
    except (OSError, envfile.EnvFileError):
        env_values = {}
    if env_values.get("PLATFORM_VERSION"):
        return str(env_values["PLATFORM_VERSION"])
    try:
        return backup.git_version(svc.project_dir)
    except Exception:  # noqa: BLE001
        return "dev"


def _local_base_env(env_file: Path, environ: Mapping[str, str] | None) -> dict[str, str]:
    env = dict(os.environ if environ is None else environ)
    if env_file.exists():
        env.update(envfile.read_env(env_file))
    return env


def _run_local_migrations(project: Path, env: dict[str, str], runner) -> None:
    venv_py = project / ".venv" / "bin" / "python"
    if venv_py.exists():
        cmd = [str(venv_py), "-m", "alembic", "upgrade", "head"]
    else:
        cmd = ["uv", "run", "alembic", "upgrade", "head"]
    _require_ok(
        _run(runner, cmd, cwd=project, env=env, timeout=1800),
        "数据库迁移失败",
    )


def _read_current_link(link: Path) -> str | None:
    if link.is_symlink():
        try:
            return os.readlink(link)
        except OSError:
            return None
    return None


def _replace_symlink(link: Path, target: str | None) -> None:
    if target is None:
        if link.is_symlink():
            link.unlink()
        return
    tmp = link.parent / f".{link.name}.{os.getpid()}.tmp"
    try:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        os.symlink(target, tmp)
        os.replace(tmp, link)
    finally:
        if os.path.lexists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _switch_current(root: Path, candidate: Path) -> None:
    link = root / "current"
    if os.path.lexists(link) and not link.is_symlink():
        raise ReleaseError(
            f"{link} 已存在且不是符号链接；无法安全切换发布目录"
        )
    rel = os.path.relpath(candidate, root)
    _replace_symlink(link, rel)


def _restore_current(root: Path, previous: str | None) -> None:
    _replace_symlink(root / "current", previous)


def _old_expected_version(from_version: str) -> str:
    return from_version if is_valid_version(from_version) else ""


def upgrade_local(
    root: str | Path,
    target: str,
    *,
    env_file: str | Path | None = None,
    backup_dir: str | Path | None = None,
    expected_commit: str = "",
    skip_web_build: bool = False,
    wait_timeout: float = 90.0,
    wait_interval: float = 2.0,
    runner=None,
    environ: Mapping[str, str] | None = None,
    services_factory: Callable[..., LocalServices] | None = None,
    prepare_fn: Callable[..., dict] | None = None,
    backup_fn: Callable[..., dict] | None = None,
    restore_fn: Callable[..., dict] | None = None,
    health_fn: Callable[..., dict] | None = None,
    from_version: str | None = None,
) -> dict:
    """Upgrade a source install to ``target`` with verified rollback."""
    _validate_target(target)
    base = Path(root).resolve()
    env_path = Path(env_file) if env_file else base / ".env.local-install"
    factory = services_factory or (lambda r, **kw: LocalServices(r, **kw))
    old_svc = factory(base, env_file=env_path, runner=runner, environ=environ)

    steps: list[str] = []
    if from_version is None:
        from_version = _detect_local_version(old_svc)

    # ---- prepare (old version still running) -------------------------
    steps.append("prepare")
    prepare = prepare_fn or prepare_local_release
    if prepare_fn is not None:
        rel = prepare(
            base,
            target,
            expected_commit=expected_commit,
            skip_web_build=skip_web_build,
            runner=runner,
            environ=environ,
        )
    else:
        rel = prepare(
            base,
            target,
            expected_commit=expected_commit,
            skip_web_build=skip_web_build,
            runner=runner,
            environ=environ,
        )
    candidate = Path(rel["path"])
    commit = str(rel.get("commit") or "")

    # ---- backup + checksum verification (old version still running) --
    steps.append("backup")
    if backup_fn is not None:
        backup_result = backup_fn(
            base,
            env_file=env_path,
            backup_dir=backup_dir,
            version=from_version,
            environ=environ,
            runner=runner,
        )
    else:
        backup_result = backup.backup_local(
            base,
            env_file=env_path,
            backup_dir=backup_dir,
            version=from_version,
            environ=environ,
            runner=runner,
        )
    if not backup_result.get("ok") or not backup_result.get("package"):
        raise ReleaseError("升级前备份失败，已中止（旧服务未停止）")
    backup_pkg = str(backup_result["package"])
    try:
        archive.verify_checksum(backup_pkg, required=True)
    except archive.ArchiveError as exc:
        raise ReleaseError(f"备份校验失败，已中止（旧服务未停止）：{exc}") from exc

    new_svc = factory(
        base,
        env_file=env_path,
        runner=runner,
        environ=environ,
        project_dir=candidate,
    )
    previous_link = _read_current_link(base / "current")
    saved_config: dict | None = None
    stopped = False
    db_touched = False
    started = False
    switched = False
    notes: list[str] = []

    try:
        # ---- stop old service ----------------------------------------
        steps.append("stop")
        old_svc.stop()
        stopped = True

        # ---- deploy: rebind service definitions + migrate ------------
        steps.append("deploy")
        saved_config = new_svc.configure_project(candidate)
        db_touched = True
        mig_env = _local_base_env(env_path, environ)
        _run_local_migrations(candidate, mig_env, runner)

        # ---- start + verify new version ------------------------------
        steps.append("verify")
        new_svc.start()
        started = True
        if health_fn is not None:
            probe_result = health_fn(
                new_svc.base_url,
                target,
                expected_commit=commit,
                timeout=wait_timeout,
                interval=wait_interval,
            )
            if not _truthy_health(probe_result, target, commit):
                raise health.HealthError(
                    f"健康检查未通过（期望版本 {target}）：{probe_result}"
                )
        else:
            probe_result = health.wait_healthy(
                new_svc.base_url,
                target,
                expected_commit=commit,
                timeout=wait_timeout,
                interval=wait_interval,
            )

        # ---- commit version pointer only after verification ----------
        steps.append("commit")
        _switch_current(base, candidate)
        switched = True
        return {
            "ok": True,
            "status": "upgraded",
            "target": target,
            "from_version": from_version,
            "backup": backup_pkg,
            "release": rel,
            "health": probe_result,
            "steps": steps,
        }
    except Exception as exc:  # noqa: BLE001 - roll back then re-raise
        # 1. Stop the new service if it is running.
        if started:
            try:
                new_svc.stop()
            except Exception as stop_exc:  # noqa: BLE001
                notes.append(f"停止新版本服务失败：{stop_exc}")
        # 2. Restore service definitions and the version pointer first, so
        #    anything started below runs the old code.
        if saved_config is not None:
            try:
                new_svc.restore_configuration(saved_config)
            except Exception as cfg_exc:  # noqa: BLE001
                notes.append(f"恢复服务配置失败：{cfg_exc}")
        if switched:
            try:
                _restore_current(base, previous_link)
                switched = False
            except Exception as link_exc:  # noqa: BLE001
                notes.append(f"恢复 current 指针失败：{link_exc}")
        # 3. Restore data/DB from the pre-upgrade backup (also restarts old
        #    services) when migrations may have touched the database.
        if db_touched:
            restore_call = restore_fn or restore.restore_local
            try:
                if restore_fn is not None:
                    restore_result = restore_call(
                        base,
                        backup_pkg,
                        env_file=env_path,
                        backup_dir=backup_dir,
                        services=old_svc,
                        expected_version=_old_expected_version(from_version),
                        wait_timeout=wait_timeout,
                        wait_interval=wait_interval,
                        runner=runner,
                        environ=environ,
                    )
                else:
                    restore_result = restore_call(
                        base,
                        backup_pkg,
                        env_file=env_path,
                        backup_dir=backup_dir,
                        services=old_svc,
                        expected_version=_old_expected_version(from_version),
                        wait_timeout=wait_timeout,
                        wait_interval=wait_interval,
                        runner=runner,
                        environ=environ,
                    )
                if restore_result.get("ok") is False:
                    raise ReleaseError("恢复备份返回失败")
                notes.append("已从备份恢复旧版本数据并重新启动旧服务")
            except Exception as restore_exc:  # noqa: BLE001
                notes.append(f"从备份恢复失败：{restore_exc}")
                if stopped:
                    try:
                        old_svc.start()
                        notes.append("已尝试重新启动旧版本服务")
                    except Exception as start_exc:  # noqa: BLE001
                        notes.append(f"重新启动旧版本服务失败：{start_exc}")
        elif stopped:
            try:
                old_svc.start()
                notes.append("已重新启动旧版本服务")
            except Exception as start_exc:  # noqa: BLE001
                notes.append(f"重新启动旧版本服务失败：{start_exc}")

        detail = f"升级失败：{exc}"
        if notes:
            detail += "；" + "；".join(notes)
        raise ReleaseError(detail) from exc


def _truthy_health(result, target: str, commit: str) -> bool:
    if result is None:
        return False
    if isinstance(result, bool):
        return result
    if isinstance(result, dict):
        if result.get("ok") is False:
            return False
        if result.get("reachable") is False:
            return False
        if "app_version" in result:
            return health.health_is_target(result, target, commit)
        # An injected health function may simply return {"ok": True}.
        return bool(result.get("ok", True))
    return bool(result)


# ---------------------------------------------------------------------------
# Docker Compose releases


def _docker_env(
    base_env: Mapping[str, str],
    version: str | None,
) -> dict[str, str]:
    env = dict(base_env)
    if version:
        env["PLATFORM_VERSION"] = version
    else:
        env.pop("PLATFORM_VERSION", None)
    return env


def _docker_from_version(
    base: Path,
    env_path: Path,
    base_env: Mapping[str, str],
    compose_path: str | None,
    runner,
    compose_file: str | Path | None,
    from_version: str | None,
) -> str:
    if from_version:
        return from_version
    try:
        env_values = envfile.read_env(env_path)
    except (OSError, envfile.EnvFileError):
        env_values = {}
    pinned = str(env_values.get("PLATFORM_VERSION") or "").strip()
    if pinned and pinned not in {"latest", "dev"}:
        return pinned
    port = compose.compose_host_port(
        compose_file=compose_path, env=base_env, cwd=base, runner=runner
    )
    try:
        probe_result = health.probe(f"http://127.0.0.1:{port or '9100'}", timeout=2.0)
    except Exception:  # noqa: BLE001
        probe_result = {}
    if probe_result.get("reachable") and probe_result.get("app_version"):
        return str(probe_result["app_version"])
    app_version = compose.compose_app_version(
        compose_file=compose_path, env=base_env, cwd=base, runner=runner
    )
    if app_version and app_version != "latest":
        return app_version
    return backup.git_version(base)


def upgrade_docker(
    root: str | Path,
    target: str,
    *,
    expected_commit: str = "",
    compose_file: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    backup_dir: str | Path | None = None,
    data_volume: str | None = None,
    wait_timeout: float = 90.0,
    wait_interval: float = 2.0,
    runner=None,
    prepare_fn: Callable[..., dict] | None = None,
    backup_fn: Callable[..., dict] | None = None,
    restore_fn: Callable[..., dict] | None = None,
    health_fn: Callable[..., dict] | None = None,
    from_version: str | None = None,
    pin_fn: Callable[..., dict] | None = None,
) -> dict:
    """Upgrade a Docker Compose deployment to ``target``.

    Pull happens before stop; backup is verified before stop; the ``.env``
    pin is written only after the new container passes the version + DB-sync
    health check.
    """
    _validate_target(target)
    base = Path(root).resolve()
    run = runner or subprocess.run
    compose_path = str(compose_file) if compose_file else None
    env_path = base / ".env"
    if not env_path.is_file():
        raise ReleaseError(
            f"缺少 {env_path}，无法在升级成功后固定 PLATFORM_VERSION；已中止"
        )
    base_env = dict(os.environ if env is None else env)
    try:
        pinned_values = envfile.read_env(env_path)
    except (OSError, envfile.EnvFileError) as exc:
        raise ReleaseError(f"无法解析 {env_path}：{exc}") from exc

    if from_version is None:
        from_version = _docker_from_version(
            base,
            env_path,
            base_env,
            compose_path,
            runner,
            compose_file,
            None,
        )

    target_env = _docker_env(base_env, target)
    steps: list[str] = []

    # ---- prepare: pull new images (old containers still serving) -----
    steps.append("prepare")
    if prepare_fn is not None:
        prepare_result = prepare_fn(
            base, target, compose_file=compose_path, env=target_env, runner=runner
        )
    else:
        proc = compose.compose(
            "pull",
            compose_file=compose_path,
            env=target_env,
            cwd=base,
            timeout=3600,
            runner=runner,
        )
        if getattr(proc, "returncode", 1) != 0:
            raise ReleaseError(
                "拉取镜像失败：" + _decode(getattr(proc, "stderr", "")).strip()
            )
        prepare_result = {"ok": True}
    if prepare_result is not None and prepare_result.get("ok") is False:
        raise ReleaseError(f"升级准备失败：{prepare_result}")

    # ---- backup + checksum verification (old containers still up) ----
    steps.append("backup")
    if backup_fn is not None:
        backup_result = backup_fn(
            base,
            compose_file=compose_path,
            backup_dir=backup_dir,
            version=from_version,
            data_volume=data_volume,
            env=base_env,
            runner=runner,
        )
    else:
        backup_result = backup.backup_docker(
            base,
            compose_file=compose_path,
            backup_dir=backup_dir,
            version=from_version,
            data_volume=data_volume,
            env=base_env,
            runner=runner,
        )
    if not backup_result.get("ok") or not backup_result.get("package"):
        raise ReleaseError("升级前备份失败，已中止（旧服务未停止）")
    backup_pkg = str(backup_result["package"])
    try:
        archive.verify_checksum(backup_pkg, required=True)
    except archive.ArchiveError as exc:
        raise ReleaseError(f"备份校验失败，已中止（旧服务未停止）：{exc}") from exc

    stopped = False
    db_touched = False
    notes: list[str] = []
    old_pin = str(pinned_values.get("PLATFORM_VERSION") or "").strip()
    rollback_version = old_pin if is_valid_version(old_pin) else None
    old_env = _docker_env(base_env, rollback_version)

    try:
        # ---- stop old containers -------------------------------------
        steps.append("stop")
        proc = compose.compose(
            "stop",
            "platform-api",
            "platform-worker",
            compose_file=compose_path,
            env=base_env,
            cwd=base,
            timeout=300,
            runner=runner,
        )
        if getattr(proc, "returncode", 1) != 0:
            raise ReleaseError(
                "停止旧服务失败：" + _decode(getattr(proc, "stderr", "")).strip()
            )
        stopped = True

        # ---- deploy new version (api migrates on startup) ------------
        steps.append("deploy")
        db_touched = True
        proc = compose.compose(
            "up",
            "-d",
            compose_file=compose_path,
            env=target_env,
            cwd=base,
            timeout=900,
            runner=runner,
        )
        if getattr(proc, "returncode", 1) != 0:
            raise ReleaseError(
                "启动新版本失败：" + _decode(getattr(proc, "stderr", "")).strip()
            )

        # ---- verify version + DB sync before pinning -----------------
        steps.append("verify")
        port = compose.compose_host_port(
            compose_file=compose_path, env=base_env, cwd=base, runner=runner
        )
        base_url = f"http://127.0.0.1:{port or '9100'}"
        if health_fn is not None:
            probe_result = health_fn(
                base_url,
                target,
                expected_commit=expected_commit,
                timeout=wait_timeout,
                interval=wait_interval,
            )
            if not _truthy_health(probe_result, target, expected_commit):
                raise health.HealthError(
                    f"健康检查未通过（期望版本 {target}）：{probe_result}"
                )
        else:
            probe_result = health.wait_healthy(
                base_url,
                target,
                expected_commit=expected_commit,
                timeout=wait_timeout,
                interval=wait_interval,
            )

        # ---- commit: pin PLATFORM_VERSION only after verification ----
        steps.append("commit")
        if pin_fn is not None:
            pin_result = pin_fn(env_path, target, expected_commit=expected_commit)
            updater_available = bool((pin_result or {}).get("updater_pinned"))
        else:
            try:
                updater_available = compose.updater_image_available(
                    target,
                    compose_file=compose_path,
                    env=base_env,
                    cwd=base,
                    runner=runner,
                )
            except Exception:  # noqa: BLE001 - probe failure just skips updater pin
                updater_available = False
            updates: dict[str, str] = {"PLATFORM_VERSION": target}
            if updater_available:
                updates["PLATFORM_UPDATER_VERSION"] = target
            envfile.upsert_env(env_path, updates)
        return {
            "ok": True,
            "status": "upgraded",
            "target": target,
            "from_version": from_version,
            "backup": backup_pkg,
            "health": probe_result,
            "pinned": True,
            "updater_pinned": updater_available,
            "steps": steps,
        }
    except Exception as exc:  # noqa: BLE001 - roll back then re-raise
        if db_touched:
            restore_call = restore_fn or restore.restore_docker
            try:
                if restore_fn is not None:
                    restore_result = restore_call(
                        base,
                        backup_pkg,
                        compose_file=compose_path,
                        env=old_env,
                        data_volume=data_volume,
                        expected_version=_old_expected_version(from_version),
                        wait_timeout=wait_timeout,
                        wait_interval=wait_interval,
                        runner=runner,
                    )
                else:
                    restore_result = restore_call(
                        base,
                        backup_pkg,
                        compose_file=compose_path,
                        env=old_env,
                        data_volume=data_volume,
                        expected_version=_old_expected_version(from_version),
                        wait_timeout=wait_timeout,
                        wait_interval=wait_interval,
                        runner=runner,
                    )
                if restore_result.get("ok") is False:
                    raise ReleaseError("恢复备份返回失败")
                notes.append("已从备份恢复旧版本数据卷并重新启动旧服务")
            except Exception as restore_exc:  # noqa: BLE001
                notes.append(f"从备份恢复失败：{restore_exc}")
                if stopped:
                    try:
                        proc = compose.compose(
                            "up",
                            "-d",
                            compose_file=compose_path,
                            env=old_env,
                            cwd=base,
                            timeout=900,
                            runner=runner,
                        )
                        if getattr(proc, "returncode", 1) == 0:
                            notes.append("已尝试重新启动旧版本服务（数据未恢复）")
                        else:
                            notes.append(
                                "重新启动旧版本服务失败："
                                + _decode(getattr(proc, "stderr", "")).strip()
                            )
                    except Exception as up_exc:  # noqa: BLE001
                        notes.append(f"重新启动旧版本服务失败：{up_exc}")
        elif stopped:
            try:
                proc = compose.compose(
                    "up",
                    "-d",
                    compose_file=compose_path,
                    env=old_env,
                    cwd=base,
                    timeout=900,
                    runner=runner,
                )
                if getattr(proc, "returncode", 1) == 0:
                    notes.append("已重新启动旧版本服务")
                else:
                    notes.append(
                        "重新启动旧版本服务失败："
                        + _decode(getattr(proc, "stderr", "")).strip()
                    )
            except Exception as up_exc:  # noqa: BLE001
                notes.append(f"重新启动旧版本服务失败：{up_exc}")

        detail = f"升级失败：{exc}"
        if notes:
            detail += "；" + "；".join(notes)
        raise ReleaseError(detail) from exc

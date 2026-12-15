"""Phase 7 (M8): upgrade state machines for local and Docker installs."""

from __future__ import annotations

import io
import json
import os
import tarfile
from pathlib import Path

import pytest

from app.core import version as version_mod
from app.ops import archive, envfile, health, release
from app.ops.release import ReleaseError


class Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _dummy_backup(tmp_path: Path) -> Path:
    pkg = tmp_path / "backup.tar.gz"
    pkg.write_bytes(b"backup-payload")
    archive.write_checksum(pkg)
    return pkg


class FakeService:
    def __init__(self, base, factory_events, **kwargs):
        self.root = Path(base)
        self.kwargs = kwargs
        self.env_file = Path(kwargs.get("env_file") or self.root / ".env.local-install")
        self.project_dir = Path(kwargs.get("project_dir") or self.root)
        self.base_url = "http://127.0.0.1:9100"
        self.events = factory_events
        self.stopped = 0
        self.started = 0
        self.configured = []
        self.restored = []
        self.fail_stop = None
        self.fail_start = None
        self.fail_configure = None

    def stop(self):
        if self.fail_stop is not None:
            raise self.fail_stop
        self.stopped += 1
        self.events.append(f"stop:{self.project_dir.name}")

    def start(self):
        if self.fail_start is not None:
            raise self.fail_start
        self.started += 1
        self.events.append(f"start:{self.project_dir.name}")

    def configure_project(self, project):
        if self.fail_configure is not None:
            raise self.fail_configure
        self.events.append(f"configure:{Path(project).name}")
        self.configured.append(Path(project))
        return {"saved": True, "project": str(project)}

    def restore_configuration(self, saved):
        self.events.append("restore_configuration")
        self.restored.append(saved)


class FakeFactory:
    def __init__(self, events):
        self.events = events
        self.instances: list[FakeService] = []

    def __call__(self, base, **kwargs):
        svc = FakeService(base, self.events, **kwargs)
        self.instances.append(svc)
        return svc


def _local_setup(tmp_path, events):
    root = tmp_path / "install"
    root.mkdir(parents=True)
    (root / ".env.local-install").write_text("PLATFORM_PORT=9100\n", encoding="utf-8")
    candidate = root / "releases" / "v2.0.0"
    candidate.mkdir(parents=True)
    (candidate / ".venv" / "bin").mkdir(parents=True)
    (candidate / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    factory = FakeFactory(events)
    prepare_events = []

    def prepare_fn(base, target, **kwargs):
        events.append("prepare")
        prepare_events.append((base, target, kwargs))
        return {"ok": True, "path": str(candidate), "version": target, "commit": "abcdef1234567890"}

    pkg = _dummy_backup(tmp_path)

    def backup_fn(base, **kwargs):
        events.append("backup")
        return {"ok": True, "package": str(pkg)}

    return root, candidate, factory, prepare_fn, backup_fn, pkg


def test_upgrade_local_success_orders_steps_and_switches_current(tmp_path):
    events: list[str] = []
    root, candidate, factory, prepare_fn, backup_fn, pkg = _local_setup(tmp_path, events)

    def runner(args, **kwargs):
        events.append("migrate" if "alembic" in args else f"runner:{args[0]}")
        return Proc(0)

    def health_fn(base_url, target, **kwargs):
        events.append("verify")
        assert not (root / "current").exists(), "current must not switch before health passes"
        assert envfile.read_env(root / ".env.local-install").get("PLATFORM_VERSION") is None
        return {
            "reachable": True,
            "status": 200,
            "app_version": target,
            "git_commit": "abcdef1234567890",
            "db_in_sync": True,
        }

    result = release.upgrade_local(
        root,
        "v2.0.0",
        backup_dir=root / "backups",
        from_version="v1.0.0",
        runner=runner,
        environ={},
        services_factory=factory,
        prepare_fn=prepare_fn,
        backup_fn=backup_fn,
        health_fn=health_fn,
        wait_timeout=0.1,
        wait_interval=0.01,
    )
    assert result["ok"] is True and result["status"] == "upgraded"
    assert result["from_version"] == "v1.0.0" and result["backup"] == str(pkg)
    assert result["steps"] == ["prepare", "backup", "stop", "deploy", "verify", "commit"]
    assert events == [
        "prepare",
        "backup",
        "stop:install",
        "configure:v2.0.0",
        "migrate",
        "start:v2.0.0",
        "verify",
    ]
    assert os.readlink(root / "current") == "releases/v2.0.0"
    old_svc, new_svc = factory.instances
    assert old_svc.stopped == 1 and new_svc.started == 1
    assert new_svc.configured == [candidate]
    assert new_svc.kwargs["project_dir"] == candidate


def test_upgrade_local_backup_or_checksum_failure_never_stops_old_service(tmp_path):
    events: list[str] = []
    root, candidate, factory, prepare_fn, _backup_fn, pkg = _local_setup(tmp_path, events)

    def failed_backup(base, **kwargs):
        events.append("backup")
        return {"ok": False, "error": "no space"}

    with pytest.raises(ReleaseError, match="升级前备份失败，已中止（旧服务未停止）"):
        release.upgrade_local(
            root,
            "v2.0.0",
            from_version="v1.0.0",
            services_factory=factory,
            prepare_fn=prepare_fn,
            backup_fn=failed_backup,
            environ={},
        )
    assert "stop:install" not in events
    assert factory.instances[0].stopped == 0

    unverified = tmp_path / "unverified.tar.gz"
    unverified.write_bytes(b"no sidecar")

    def no_sidecar_backup(base, **kwargs):
        events.append("backup")
        return {"ok": True, "package": str(unverified)}

    with pytest.raises(ReleaseError, match="备份校验失败，已中止（旧服务未停止）"):
        release.upgrade_local(
            root,
            "v2.0.0",
            from_version="v1.0.0",
            services_factory=factory,
            prepare_fn=prepare_fn,
            backup_fn=no_sidecar_backup,
            environ={},
        )
    assert "stop:install" not in events


def test_upgrade_local_rejects_bad_target_before_doing_anything(tmp_path):
    events: list[str] = []
    factory = FakeFactory(events)
    with pytest.raises(ReleaseError, match="目标必须是发布 tag"):
        release.upgrade_local(tmp_path, "main", services_factory=factory, environ={})
    assert factory.instances == []


def test_upgrade_local_health_failure_restores_config_and_data(tmp_path):
    events: list[str] = []
    root, candidate, factory, prepare_fn, backup_fn, pkg = _local_setup(tmp_path, events)
    restore_calls = []

    def runner(args, **kwargs):
        events.append("migrate")
        return Proc(0)

    def bad_health(base_url, target, **kwargs):
        events.append("verify")
        # Reports the old version instead of the target.
        return {"reachable": True, "status": 200, "app_version": "v1.0.0", "db_in_sync": True}

    def restore_fn(base, backup_pkg, **kwargs):
        events.append("restore")
        restore_calls.append((backup_pkg, kwargs))
        return {"ok": True}

    with pytest.raises(ReleaseError, match="升级失败") as excinfo:
        release.upgrade_local(
            root,
            "v2.0.0",
            from_version="v1.0.0",
            runner=runner,
            environ={},
            services_factory=factory,
            prepare_fn=prepare_fn,
            backup_fn=backup_fn,
            health_fn=bad_health,
            restore_fn=restore_fn,
        )
    message = str(excinfo.value)
    assert "已从备份恢复旧版本数据并重新启动旧服务" in message
    old_svc, new_svc = factory.instances
    assert new_svc.started == 1 and new_svc.stopped == 1
    assert len(new_svc.restored) == 1
    assert events.index("verify") < events.index("stop:v2.0.0") < events.index("restore_configuration") < events.index("restore")
    assert restore_calls[0][0] == str(pkg)
    assert restore_calls[0][1]["expected_version"] == "v1.0.0"
    assert restore_calls[0][1]["services"] is old_svc
    assert not (root / "current").exists()


def test_upgrade_local_migration_failure_restores_backup_before_starting_new(tmp_path):
    events: list[str] = []
    root, candidate, factory, prepare_fn, backup_fn, pkg = _local_setup(tmp_path, events)

    def runner(args, **kwargs):
        events.append("migrate")
        return Proc(1, stderr="migration boom")

    restore_calls = []

    def restore_fn(base, backup_pkg, **kwargs):
        events.append("restore")
        restore_calls.append(backup_pkg)
        return {"ok": True}

    with pytest.raises(ReleaseError, match="数据库迁移失败"):
        release.upgrade_local(
            root,
            "v2.0.0",
            from_version="v1.0.0",
            runner=runner,
            environ={},
            services_factory=factory,
            prepare_fn=prepare_fn,
            backup_fn=backup_fn,
            restore_fn=restore_fn,
        )
    old_svc, new_svc = factory.instances
    assert new_svc.started == 0
    assert events.index("migrate") < events.index("restore_configuration") < events.index("restore")
    assert restore_calls == [str(pkg)]
    assert not (root / "current").exists()


def test_upgrade_local_stop_failure_does_not_restore_or_start(tmp_path):
    events: list[str] = []
    root, candidate, factory, prepare_fn, backup_fn, pkg = _local_setup(tmp_path, events)
    restore_calls = []

    def restore_fn(*args, **kwargs):
        restore_calls.append(1)
        return {"ok": True}

    svc_holder = {}

    def factory_wrapper(base, **kwargs):
        svc = factory(base, **kwargs)
        svc_holder.setdefault("old", svc)
        if "project_dir" not in kwargs:
            svc.fail_stop = RuntimeError("systemd stop failed")
        return svc

    with pytest.raises(ReleaseError, match="systemd stop failed"):
        release.upgrade_local(
            root,
            "v2.0.0",
            from_version="v1.0.0",
            environ={},
            services_factory=factory_wrapper,
            prepare_fn=prepare_fn,
            backup_fn=backup_fn,
            restore_fn=restore_fn,
        )
    assert restore_calls == []
    assert svc_holder["old"].started == 0
    assert "configure:v2.0.0" not in events


def test_upgrade_local_configure_failure_restarts_old_service(tmp_path):
    events: list[str] = []
    root, candidate, factory, prepare_fn, backup_fn, pkg = _local_setup(tmp_path, events)
    restore_calls = []

    def restore_fn(*args, **kwargs):
        restore_calls.append(1)
        return {"ok": True}

    def factory_wrapper(base, **kwargs):
        svc = factory(base, **kwargs)
        if "project_dir" in kwargs:
            svc.fail_configure = RuntimeError("unit missing")
        return svc

    with pytest.raises(ReleaseError, match="unit missing") as excinfo:
        release.upgrade_local(
            root,
            "v2.0.0",
            from_version="v1.0.0",
            environ={},
            services_factory=factory_wrapper,
            prepare_fn=prepare_fn,
            backup_fn=backup_fn,
            restore_fn=restore_fn,
        )
    assert "已重新启动旧版本服务" in str(excinfo.value)
    old_svc, new_svc = factory.instances
    assert old_svc.started == 1
    assert restore_calls == [], "no DB restore when migrations never ran"
    assert new_svc.started == 0


def test_upgrade_local_restore_failure_falls_back_to_restarting_old_service(tmp_path):
    events: list[str] = []
    root, candidate, factory, prepare_fn, backup_fn, pkg = _local_setup(tmp_path, events)

    def bad_health(base_url, target, **kwargs):
        raise health.HealthError("unhealthy")

    def bad_restore(*args, **kwargs):
        raise RuntimeError("restore exploded")

    with pytest.raises(ReleaseError, match="从备份恢复失败：restore exploded") as excinfo:
        release.upgrade_local(
            root,
            "v2.0.0",
            from_version="v1.0.0",
            environ={},
            services_factory=factory,
            prepare_fn=prepare_fn,
            backup_fn=backup_fn,
            health_fn=bad_health,
            restore_fn=bad_restore,
        )
    assert "已尝试重新启动旧版本服务" in str(excinfo.value)
    old_svc, _new_svc = factory.instances
    assert old_svc.started == 1


def test_truthy_health_accepts_bool_ok_dict_and_target_dict():
    assert release._truthy_health(True, "v2.0.0", "") is True
    assert release._truthy_health(False, "v2.0.0", "") is False
    assert release._truthy_health({"ok": True}, "v2.0.0", "") is True
    assert release._truthy_health({"ok": False, "app_version": "v2.0.0"}, "v2.0.0", "") is False
    assert release._truthy_health({"reachable": False}, "v2.0.0", "") is False
    assert release._truthy_health(
        {"reachable": True, "app_version": "v2.0.0", "db_in_sync": True}, "v2.0.0", ""
    ) is True
    assert release._truthy_health(
        {"reachable": True, "app_version": "v1.0.0", "db_in_sync": True}, "v2.0.0", ""
    ) is False
    assert release._truthy_health({"reachable": True, "app_version": "v2.0.0", "db_in_sync": True},
                                  "v2.0.0", "abcdef123456") is False


def _docker_setup(tmp_path, *, updater_available=True, env_extra=""):
    root = tmp_path / "stack"
    root.mkdir(parents=True)
    env_path = root / ".env"
    env_path.write_text(
        "PLATFORM_VERSION=v1.0.0\nPLATFORM_PORT=9100\n"
        "PLATFORM_SERVE_FRONTEND=true\n" + env_extra,
        encoding="utf-8",
    )
    pkg = _dummy_backup(tmp_path)
    calls = []

    def runner(args, **kwargs):
        args = list(args)
        calls.append((args, dict(kwargs.get("env") or {})))
        if args[:3] == ["docker", "manifest", "inspect"]:
            return Proc(0 if updater_available else 1, stderr="not found")
        if args[:2] == ["docker", "compose"] and "config" in args:
            return Proc(
                0,
                json.dumps(
                    {
                        "services": {
                            "platform-updater": {
                                "image": "ghcr.io/x/platform-updater:"
                                + (dict(kwargs.get("env") or {}).get("PLATFORM_VERSION") or "?")
                            }
                        }
                    }
                ),
            )
        return Proc(0)

    return root, env_path, pkg, calls, runner


def test_upgrade_docker_success_pins_version_only_after_health(tmp_path):
    root, env_path, pkg, calls, runner = _docker_setup(tmp_path)
    backup_versions = []

    def backup_fn(base, **kwargs):
        backup_versions.append(kwargs["version"])
        return {"ok": True, "package": str(pkg)}

    def health_fn(base_url, target, **kwargs):
        # While health is checked, .env must still pin the old version.
        values = envfile.read_env(env_path)
        assert values["PLATFORM_VERSION"] == "v1.0.0"
        assert "PLATFORM_UPDATER_VERSION" not in values
        assert base_url == "http://127.0.0.1:9100"
        return {
            "reachable": True,
            "status": 200,
            "app_version": target,
            "git_commit": kwargs.get("expected_commit", ""),
            "db_in_sync": True,
        }

    result = release.upgrade_docker(
        root,
        "v2.0.0",
        backup_dir=root / "backups",
        expected_commit="abcdef123456",
        env={"PLATFORM_PORT": "9100", "PLATFORM_VERSION": "v1.0.0"},
        runner=runner,
        backup_fn=backup_fn,
        health_fn=health_fn,
    )
    assert result["ok"] is True and result["pinned"] is True
    assert result["updater_pinned"] is True
    assert result["from_version"] == "v1.0.0"
    assert result["steps"] == ["prepare", "backup", "stop", "deploy", "verify", "commit"]
    assert backup_versions == ["v1.0.0"]
    final = envfile.read_env(env_path)
    assert final["PLATFORM_VERSION"] == "v2.0.0"
    assert final["PLATFORM_UPDATER_VERSION"] == "v2.0.0"

    compose_calls = [(args, env) for args, env in calls if args[:2] == ["docker", "compose"]]
    pull_index = next(i for i, (a, _e) in enumerate(compose_calls) if "pull" in a)
    stop_index = next(i for i, (a, _e) in enumerate(compose_calls) if "stop" in a)
    up_index = next(
        i for i, (a, _e) in enumerate(compose_calls) if "up" in a and "platform-updater" not in a
    )
    assert pull_index < stop_index < up_index
    pull_env = compose_calls[pull_index][1]
    assert pull_env["PLATFORM_VERSION"] == "v2.0.0"
    stop_env = compose_calls[stop_index][1]
    assert stop_env["PLATFORM_VERSION"] == "v1.0.0"
    up_env = compose_calls[up_index][1]
    assert up_env["PLATFORM_VERSION"] == "v2.0.0"


def test_upgrade_docker_skips_updater_pin_when_sidecar_image_missing(tmp_path):
    root, env_path, pkg, calls, runner = _docker_setup(tmp_path, updater_available=False)

    def backup_fn(base, **kwargs):
        return {"ok": True, "package": str(pkg)}

    def health_fn(base_url, target, **kwargs):
        return {"reachable": True, "app_version": target, "db_in_sync": True}

    result = release.upgrade_docker(
        root,
        "v2.0.0",
        env={"PLATFORM_PORT": "9100", "PLATFORM_VERSION": "v1.0.0"},
        from_version="v1.0.0",
        runner=runner,
        backup_fn=backup_fn,
        health_fn=health_fn,
    )
    assert result["ok"] is True and result["updater_pinned"] is False
    final = envfile.read_env(env_path)
    assert final["PLATFORM_VERSION"] == "v2.0.0"
    assert "PLATFORM_UPDATER_VERSION" not in final
    probe = [args for args, _env in calls if args[:3] == ["docker", "manifest", "inspect"]]
    assert probe == [["docker", "manifest", "inspect", "ghcr.io/x/platform-updater:v2.0.0"]]


def test_upgrade_docker_health_failure_restores_old_volume_and_never_pins(tmp_path):
    root, env_path, pkg, calls, runner = _docker_setup(tmp_path)
    restore_calls = []

    def backup_fn(base, **kwargs):
        return {"ok": True, "package": str(pkg)}

    def bad_health(base_url, target, **kwargs):
        return {"reachable": True, "app_version": "v1.0.0", "db_in_sync": True}

    def restore_fn(base, backup_pkg, **kwargs):
        restore_calls.append((backup_pkg, kwargs))
        return {"ok": True}

    with pytest.raises(ReleaseError, match="已从备份恢复旧版本数据卷并重新启动旧服务"):
        release.upgrade_docker(
            root,
            "v2.0.0",
            env={"PLATFORM_PORT": "9100", "PLATFORM_VERSION": "v1.0.0"},
            from_version="v1.0.0",
            runner=runner,
            backup_fn=backup_fn,
            health_fn=bad_health,
            restore_fn=restore_fn,
        )
    assert restore_calls and restore_calls[0][0] == str(pkg)
    assert restore_calls[0][1]["expected_version"] == "v1.0.0"
    assert restore_calls[0][1]["env"]["PLATFORM_VERSION"] == "v1.0.0"
    assert envfile.read_env(env_path)["PLATFORM_VERSION"] == "v1.0.0"
    assert "PLATFORM_UPDATER_VERSION" not in envfile.read_env(env_path)
    # No rollback `up -d` needed because restore succeeded.
    ups = [args for args, _env in calls if "up" in args]
    assert len(ups) == 1


def test_upgrade_docker_restore_failure_restarts_old_containers(tmp_path):
    root, env_path, pkg, calls, runner = _docker_setup(tmp_path)

    def backup_fn(base, **kwargs):
        return {"ok": True, "package": str(pkg)}

    def bad_health(base_url, target, **kwargs):
        return False

    def bad_restore(*args, **kwargs):
        raise RuntimeError("pg_restore failed")

    with pytest.raises(ReleaseError, match="已尝试重新启动旧版本服务（数据未恢复）"):
        release.upgrade_docker(
            root,
            "v2.0.0",
            env={"PLATFORM_PORT": "9100", "PLATFORM_VERSION": "v1.0.0"},
            from_version="v1.0.0",
            runner=runner,
            backup_fn=backup_fn,
            health_fn=bad_health,
            restore_fn=bad_restore,
        )
    ups = [(args, env) for args, env in calls if "up" in args]
    assert len(ups) == 2
    rollback_env = ups[1][1]
    assert rollback_env["PLATFORM_VERSION"] == "v1.0.0"
    assert envfile.read_env(env_path)["PLATFORM_VERSION"] == "v1.0.0"


def test_upgrade_docker_aborts_before_stop_on_pull_backup_or_checksum_failure(tmp_path):
    root, env_path, pkg, calls, runner = _docker_setup(tmp_path)

    def failing_pull(args, **kwargs):
        args = list(args)
        calls.append((args, dict(kwargs.get("env") or {})))
        if "pull" in args:
            return Proc(1, stderr="pull denied")
        return Proc(0)

    with pytest.raises(ReleaseError, match="拉取镜像失败：pull denied"):
        release.upgrade_docker(
            root,
            "v2.0.0",
            env={"PLATFORM_PORT": "9100", "PLATFORM_VERSION": "v1.0.0"},
            from_version="v1.0.0",
            runner=failing_pull,
            backup_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not back up")),
        )
    assert not any("stop" in args for args, _env in calls)

    backup_calls = []

    def failed_backup(base, **kwargs):
        backup_calls.append(kwargs)
        return {"ok": False, "error": "disk full"}

    with pytest.raises(ReleaseError, match="升级前备份失败，已中止（旧服务未停止）"):
        release.upgrade_docker(
            root,
            "v2.0.0",
            env={"PLATFORM_PORT": "9100", "PLATFORM_VERSION": "v1.0.0"},
            from_version="v1.0.0",
            runner=runner,
            backup_fn=failed_backup,
        )
    assert backup_calls and not any("stop" in args for args, _env in calls)

    bad_pkg = tmp_path / "bad-checksum.tar.gz"
    bad_pkg.write_bytes(b"unverified")
    calls.clear()
    with pytest.raises(ReleaseError, match="备份校验失败，已中止（旧服务未停止）"):
        release.upgrade_docker(
            root,
            "v2.0.0",
            env={"PLATFORM_PORT": "9100", "PLATFORM_VERSION": "v1.0.0"},
            from_version="v1.0.0",
            runner=runner,
            backup_fn=lambda *a, **k: {"ok": True, "package": str(bad_pkg)},
        )
    assert not any("stop" in args for args, _env in calls)


def test_upgrade_docker_requires_env_file_and_valid_target(tmp_path):
    root = tmp_path / "stack"
    root.mkdir()
    with pytest.raises(ReleaseError, match=r"缺少 .*\.env"):
        release.upgrade_docker(root, "v2.0.0", env={})
    with pytest.raises(ReleaseError, match="目标必须是发布 tag"):
        release.upgrade_docker(root, "latest", env={})


def test_prepare_local_release_builds_from_tag_and_reuses_complete_release(tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    calls = []
    archive_members = {
        "app/main.py": b"print('hi')\n",
        "pyproject.toml": b"[project]\nname='x'\n",
    }

    def runner(args, **kwargs):
        args = list(args)
        calls.append(args)
        if args[:2] == ["git", "fetch"]:
            return Proc(0)
        if args[:2] == ["git", "check-ref-format"]:
            return Proc(0)
        if args[:2] == ["git", "rev-parse"]:
            return Proc(0, "abcdef1234567890\n")
        if args[:2] == ["git", "archive"]:
            out = Path(next(a.split("=", 1)[1] for a in args if a.startswith("--output=")))
            with tarfile.open(out, "w") as tar:
                for name, payload in archive_members.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(payload)
                    info.mode = 0o644
                    tar.addfile(info, io.BytesIO(payload))
            return Proc(0)
        if args[0] == "uv":
            return Proc(0)
        raise AssertionError(f"unexpected: {args}")

    result = release.prepare_local_release(
        root,
        "v2.0.0",
        expected_commit="abcdef123456",
        skip_web_build=True,
        runner=runner,
        environ={"PATH": ""},
    )
    candidate = root / "releases" / "v2.0.0"
    assert result["ok"] is True and result["reused"] is False
    assert result["path"] == str(candidate) and result["commit"] == "abcdef1234567890"
    assert (candidate / "app" / "main.py").read_bytes() == b"print('hi')\n"
    assert not (candidate / ".release-incomplete").exists()
    meta = json.loads((candidate / ".release-meta.json").read_text(encoding="utf-8"))
    assert meta["version"] == "v2.0.0" and meta["commit"] == "abcdef1234567890"
    uv_call = next(args for args in calls if args[0] == "uv")
    assert "--extra" in uv_call and "transcribe" in uv_call
    assert not (root / "releases" / ".staging-v2.0.0").exists()

    # Second call sees complete metadata and reuses the release without
    # exporting or rebuilding it.
    calls_before = len(calls)

    def reuse_runner(args, **kwargs):
        args = list(args)
        calls.append(args)
        if args[:2] in (["git", "fetch"], ["git", "check-ref-format"]):
            return Proc(0)
        if args[:2] == ["git", "rev-parse"]:
            return Proc(0, "abcdef1234567890\n")
        raise AssertionError(f"should have reused release: {args}")

    reuse = release.prepare_local_release(
        root,
        "v2.0.0",
        expected_commit="abcdef123456",
        skip_web_build=True,
        runner=reuse_runner,
        environ={},
    )
    assert reuse["reused"] is True and reuse["path"] == str(candidate)
    new_calls = calls[calls_before:]
    assert not any(args[:2] == ["git", "archive"] or args[0] == "uv" for args in new_calls)


def test_prepare_local_release_rejects_commit_mismatch(tmp_path):
    root = tmp_path / "src"
    root.mkdir()

    def runner(args, **kwargs):
        if args[:2] == ["git", "fetch"]:
            return Proc(0)
        if args[:2] == ["git", "check-ref-format"]:
            return Proc(0)
        if args[:2] == ["git", "rev-parse"]:
            return Proc(0, "deadbeef00000000\n")
        return Proc(1)

    with pytest.raises(ReleaseError, match="不一致，拒绝升级"):
        release.prepare_local_release(
            root, "v2.0.0", expected_commit="abcdef123456", runner=runner, environ={}
        )
    assert not (root / "releases" / "v2.0.0").exists()


def test_prepare_local_release_cleans_incomplete_release_on_web_build_failure(tmp_path, monkeypatch):
    root = tmp_path / "src"
    root.mkdir()
    monkeypatch.setattr(release.shutil, "which", lambda name: f"/usr/bin/{name}")

    def runner(args, **kwargs):
        args = list(args)
        if args[:2] in (["git", "fetch"], ["git", "check-ref-format"]):
            return Proc(0)
        if args[:2] == ["git", "rev-parse"]:
            return Proc(0, "abcdef1234567890\n")
        if args[:2] == ["git", "archive"]:
            out = Path(next(a.split("=", 1)[1] for a in args if a.startswith("--output=")))
            with tarfile.open(out, "w") as tar:
                for name, payload in {"app/main.py": b"x", "web/package.json": b"{}"}.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(payload)
                    tar.addfile(info, io.BytesIO(payload))
            return Proc(0)
        if args[0] == "uv":
            return Proc(0)
        if args[:2] == ["npm", "ci"]:
            return Proc(0)
        if args[:2] == ["npx", "vite"]:
            # Succeeds but never writes index.html -> must abort and clean up.
            return Proc(0)
        raise AssertionError(f"unexpected: {args}")

    with pytest.raises(ReleaseError, match="前端构建未产出 index.html"):
        release.prepare_local_release(
            root, "v2.0.0", skip_web_build=False, runner=runner, environ={}
        )
    assert not (root / "releases" / "v2.0.0").exists()


def test_version_module_reads_release_meta_without_git(tmp_path, monkeypatch):
    candidate = tmp_path / "releases" / "v2.0.0"
    candidate.mkdir(parents=True)
    (candidate / ".release-meta.json").write_text(
        json.dumps({"version": "v2.0.0", "commit": "abcdef1234567890", "built_at": "now"}),
        encoding="utf-8",
    )
    monkeypatch.delenv("PLATFORM_BUILD_VERSION", raising=False)
    monkeypatch.setattr(version_mod, "_ROOT", candidate)
    info = version_mod.load_build_info()
    assert info.version == "v2.0.0"
    assert info.commit == "abcdef1234567890"
    assert info.build_time == "now"
    provenance = version_mod.build_provenance()
    assert provenance == {
        "version": "v2.0.0",
        "commit": "abcdef1234567890",
        "source": "release_checkout",
    }

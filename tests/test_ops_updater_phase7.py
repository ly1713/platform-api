"""Phase 7 (M8): updater backup preflight contract and engine ordering."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

from app.ops import archive
from app.updater import service as svc
from app.updater.engine import UpgradeEngine


def _package(
    path: Path,
    *,
    members=(),
    manifest_includes=None,
    manifest=None,
    nested_members=None,
    nested_unsafe: bool = False,
    checksum: bool = False,
) -> Path:
    payload = dict(members)
    if manifest is None:
        manifest = {
            "version": "v1.0.0",
            "database": "postgresql",
            "includes": list(manifest_includes or ["db.dump", "data.tar.gz"]),
        }
    payload.setdefault("manifest.json", json.dumps(manifest).encode())
    if nested_members is not None or nested_unsafe:
        inner = io.BytesIO()
        with tarfile.open(fileobj=inner, mode="w:gz") as nested:
            if nested_unsafe:
                info = tarfile.TarInfo("../escape.txt")
                info.size = 1
                nested.addfile(info, io.BytesIO(b"x"))
            for name, content in (nested_members or {}).items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                nested.addfile(info, io.BytesIO(content))
        payload["data.tar.gz"] = inner.getvalue()
    with tarfile.open(path, "w:gz") as tar:
        for name, content in payload.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    if checksum:
        archive.write_checksum(path)
    return path


def test_updater_validate_backup_accepts_legacy_package_without_sidecar(tmp_path):
    pkg = _package(
        tmp_path / "backup.tar.gz",
        members={"db.dump": b"PGDMP"},
        nested_members={"secret.key": b"key"},
    )
    assert svc._validate_backup(str(pkg)) == {"ok": True}


def test_updater_validate_backup_rejects_missing_file_and_split_packages(tmp_path):
    missing = svc._validate_backup(str(tmp_path / "nope.tar.gz"))
    assert missing["ok"] is False and "备份不存在" in missing["error"]

    no_data = _package(
        tmp_path / "no-data.tar.gz",
        members={"db.dump": b"PGDMP"},
        manifest={"includes": ["db.dump"]},
    )
    result = svc._validate_backup(str(no_data))
    assert result["ok"] is False and "data.tar.gz" in result["error"]

    no_dump = _package(
        tmp_path / "no-dump.tar.gz",
        nested_members={"secret.key": b"k"},
        manifest={"includes": ["db.dump", "data.tar.gz"]},
    )
    result = svc._validate_backup(str(no_dump))
    assert result["ok"] is False and "db.dump" in result["error"]


def test_updater_validate_backup_rejects_unsafe_nested_tar_and_bad_checksum(tmp_path):
    unsafe = _package(
        tmp_path / "unsafe.tar.gz",
        members={"db.dump": b"PGDMP"},
        nested_unsafe=True,
    )
    result = svc._validate_backup(str(unsafe))
    assert result["ok"] is False and "越界" in result["error"]

    tampered = _package(
        tmp_path / "tampered.tar.gz",
        members={"db.dump": b"PGDMP"},
        nested_members={"secret.key": b"k"},
        checksum=True,
    )
    archive.checksum_path(tampered).write_text("0" * 64 + "  tampered.tar.gz\n", encoding="utf-8")
    result = svc._validate_backup(str(tampered))
    assert result["ok"] is False and "不匹配" in result["error"]


def test_updater_validate_backup_rejects_empty_data_tar(tmp_path):
    empty = _package(
        tmp_path / "empty-data.tar.gz",
        members={"db.dump": b"PGDMP"},
        nested_members={},
    )
    result = svc._validate_backup(str(empty))
    assert result["ok"] is False and "没有可用文件" in result["error"]


def _engine_with_recording(events, *, validate_result=None, rollback_result=None,
                           prepare_result=None, stop_result=None, restore_result=None,
                           health_result=None):
    def backup(version):
        events.append(("backup", version))
        return {"ok": True, "path": "/tmp/backup.tar.gz"}

    def pull(version):
        events.append(("pull", version))
        return {"ok": True}

    def recreate(version):
        events.append(("recreate", version))
        return {"ok": True}

    def health(version):
        events.append(("health", version))
        return health_result or {
            "reachable": True,
            "status": 200,
            "app_version": "v1.0.0",
            "db_in_sync": True,
        }

    def rollback(version, *, api_only=False):
        events.append(("rollback", version, api_only))
        return rollback_result or {"ok": True}

    def pin(version):
        events.append(("pin", version))
        return {"ok": True}

    def validate_backup(path):
        events.append(("validate_backup", path))
        return validate_result or {"ok": False, "error": "备份校验错误"}

    def prepare_rollback(version):
        events.append(("prepare_rollback", version))
        return prepare_result or {"ok": True}

    def stop(*services):
        events.append(("stop", services))
        return stop_result or {"ok": True}

    def restore(path):
        events.append(("restore", path))
        return restore_result or {"ok": True, "db_restored": True, "data_restored": True}

    return UpgradeEngine(
        backup=backup,
        pull=pull,
        recreate=recreate,
        health=health,
        rollback=rollback,
        pin=pin,
        restore=restore,
        stop=stop,
        prepare_rollback=prepare_rollback,
        validate_backup=validate_backup,
        health_retries=1,
        health_interval=0,
    )


def test_engine_backup_validation_failure_brings_old_services_back_without_restore():
    events = []
    engine = _engine_with_recording(events, validate_result={"ok": False, "error": "越界路径"})
    job = engine.run_sync("v2.0.0", from_version="v1.0.0")
    assert job.status == "failed"
    assert "升级前备份校验失败（数据库未恢复）" in job.error
    assert "已回滚旧版本服务" in job.error
    steps = [(entry["step"], entry["status"]) for entry in job.steps if entry["status"] != "running"]
    assert steps == [
        ("backup", "ok"),
        ("pull", "ok"),
        ("recreate", "ok"),
        ("verify", "error"),
        ("rollback", "ok"),
    ]
    assert events == [
        ("backup", "v2.0.0"),
        ("pull", "v2.0.0"),
        ("recreate", "v2.0.0"),
        ("health", "v2.0.0"),
        ("validate_backup", "/tmp/backup.tar.gz"),
        ("rollback", "v1.0.0", False),
    ]
    assert ("pin", "v2.0.0") not in events
    assert not any(item[0] in {"prepare_rollback", "stop", "restore"} for item in events)


def test_engine_backup_validation_failure_and_rollback_failure_is_reported():
    events = []
    engine = _engine_with_recording(
        events,
        validate_result={"ok": False, "error": "缺 data.tar.gz"},
        rollback_result={"ok": False, "error": "old image missing"},
    )
    job = engine.run_sync("v2.0.0", from_version="v1.0.0")
    assert job.status == "failed"
    assert "升级前备份校验失败（数据库未恢复）" in job.error
    assert "回滚也失败" in job.error
    assert "old image missing" in job.error
    assert ("restore", "/tmp/backup.tar.gz") not in events


def test_engine_prepare_rollback_failure_leaves_services_untouched():
    events = []
    engine = _engine_with_recording(
        events,
        validate_result={"ok": True},
        prepare_result={"ok": False, "error": "旧镜像不可用"},
    )
    job = engine.run_sync("v2.0.0", from_version="v1.0.0")
    assert job.status == "failed"
    assert "旧镜像不可用，未停止服务、未改动备份" in job.error
    assert not any(item[0] in {"stop", "restore"} for item in events)


def test_engine_stop_failure_skips_restore_and_reports():
    events = []
    engine = _engine_with_recording(
        events,
        validate_result={"ok": True},
        stop_result={"ok": False, "error": "stop timeout"},
    )
    job = engine.run_sync("v2.0.0", from_version="v1.0.0")
    assert job.status == "failed"
    assert "停止新服务失败" in job.error and "未改动备份" in job.error
    assert ("restore", "/tmp/backup.tar.gz") not in events
    assert ("rollback", "v1.0.0", False) not in events


def test_engine_validate_pass_restores_full_backup_and_reports_rolled_back():
    events = []
    engine = _engine_with_recording(
        events,
        validate_result={"ok": True},
        health_result={
            "reachable": True,
            "status": 200,
            "app_version": "v1.0.0",
            "db_in_sync": True,
        },
    )
    job = engine.run_sync("v2.0.0", from_version="v1.0.0")
    assert job.status == "rolled_back"
    assert job.db_restored is True and job.data_restored is True
    order = [item[0] for item in events]
    assert order == [
        "backup",
        "pull",
        "recreate",
        "health",
        "validate_backup",
        "prepare_rollback",
        "stop",
        "restore",
        "rollback",
    ]
    assert events[-1] == ("rollback", "v1.0.0", False)
    assert ("pin", "v2.0.0") not in events

"""Phase 7 (M8): shared operations layer under app/ops.

Covers shell-compatible env files, health/version verification, archive safety,
online SQLite backups, staged restores, compose model helpers, service-control
adapters, doctor diagnostics and the thin CLI wrappers.
"""

from __future__ import annotations

import base64
import gzip
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from app.ops import archive, backup, compose, doctor, envfile, health, restore, services, units
from app.ops.restore import RestoreError

ROOT = Path(__file__).resolve().parent.parent


class Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


# ---------------------------------------------------------------------------
# envfile


def test_envfile_parse_shell_quoting_and_comments():
    text = "\n".join(
        [
            "# comment line",
            "",
            "export A=1",
            "B=hello",
            'C="hello world"',
            "D='it'\"'\"'s ok'",
            'E=a"b"\'c\' # trailing comment',
            "F=",
            'G="say \\"hi\\" \\\\ \\$HOME"',
            'H="$HOME"',
            "I=value#literal",
            "J=  spaced  ",
        ]
    )
    parsed = envfile.parse_env_text(text)
    assert parsed == {
        "A": "1",
        "B": "hello",
        "C": "hello world",
        "D": "it's ok",
        "E": "abc",
        "F": "",
        "G": 'say "hi" \\ $HOME',
        "H": "$HOME",
        "I": "value#literal",
        "J": "spaced",
    }


@pytest.mark.parametrize(
    "line",
    [
        'A="unterminated',
        "A='unterminated",
        "NOT AN ASSIGNMENT",
        "1BAD=value",
        "BAD-KEY=value",
    ],
)
def test_envfile_rejects_malformed_lines(line):
    with pytest.raises(envfile.EnvFileError):
        envfile.parse_env_text(line)


def test_envfile_format_value_quotes_unsafe_values_and_round_trips():
    values = {
        "PLAIN": "abc/1.2:3@x",
        "SPACE": "a b",
        "EMPTY": "",
        "SINGLE": "it's",
        "DOLLAR": "$HOME `id`",
        "HASH": "a#b",
        "NEWLINE": "line1\nline2",
    }
    text = "\n".join(envfile.format_assignment(k, v) for k, v in values.items()) + "\n"
    assert "PLAIN=abc/1.2:3@x" in text
    assert "EMPTY=''" in text
    assert "SPACE='a b'" in text
    assert "SINGLE='it'\"'\"'s'" in text
    assert "DOLLAR='$HOME `id`'" in text
    assert 'NEWLINE="line1\\nline2"' in text
    assert envfile.parse_env_text(text) == values
    with pytest.raises(envfile.EnvFileError):
        envfile.format_assignment("1BAD", "x")


def test_envfile_upsert_preserves_comments_and_deduplicates(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "# header\nPLATFORM_VERSION=v1.0.0\nOTHER=keep\n"
        "PLATFORM_VERSION=v1.0.0\n# tail\n",
        encoding="utf-8",
    )
    result = envfile.upsert_env(path, {"PLATFORM_VERSION": "v1.0.1", "NEW": "a b"})
    assert result["PLATFORM_VERSION"] == "v1.0.1"
    assert result["OTHER"] == "keep"
    assert result["NEW"] == "a b"
    text = path.read_text(encoding="utf-8")
    assert text.count("PLATFORM_VERSION=") == 1
    assert "# header" in text and "# tail" in text
    assert "NEW='a b'" in text


def test_envfile_write_new_file_mode_600_and_preserves_existing_mode(tmp_path):
    path = tmp_path / "nested" / ".env"
    envfile.write_env_file(path, {"A": "1"}, header="generated\n# literal")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# generated\n# literal\n")
    path.chmod(0o640)
    envfile.write_env_file(path, {"A": "2"}, header="again")
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert envfile.read_env(path) == {"A": "2"}
    assert list(path.parent.glob(".*.tmp")) == []


def test_envfile_atomic_write_falls_back_to_in_place_on_ebusy(tmp_path, monkeypatch):
    target = tmp_path / ".env"
    target.write_text("A=1\n", encoding="utf-8")

    def busy_replace(src, dst):
        raise OSError(16, "Device or resource busy")

    monkeypatch.setattr(envfile.os, "replace", busy_replace)
    envfile.atomic_write_text(target, "A=2\n")
    assert target.read_text(encoding="utf-8") == "A=2\n"
    assert list(tmp_path.glob(".*.tmp")) == []


# ---------------------------------------------------------------------------
# health


class _FakeResponse:
    def __init__(self, status: int, body: dict | bytes):
        self.status = status
        self._raw = body if isinstance(body, bytes) else json.dumps(body).encode()

    def read(self):
        return self._raw

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_health_probe_parses_version_endpoint(monkeypatch):
    seen = {}

    def fake_urlopen(url, timeout=5):
        seen["url"] = url
        seen["timeout"] = timeout
        return _FakeResponse(
            200,
            {
                "app_version": "v2.0.0",
                "git_commit": "abcdef1234567890",
                "db_in_sync": True,
                "db_revision": "r2",
                "db_head": "r2",
            },
        )

    monkeypatch.setattr(health.urllib.request, "urlopen", fake_urlopen)
    result = health.probe("http://127.0.0.1:9100/", timeout=2.5)
    assert seen == {"url": "http://127.0.0.1:9100/api/system/version", "timeout": 2.5}
    assert result == {
        "reachable": True,
        "status": 200,
        "app_version": "v2.0.0",
        "git_commit": "abcdef1234567890",
        "db_in_sync": True,
        "db_revision": "r2",
        "db_head": "r2",
    }


def test_health_probe_non_200_and_errors_are_evidence_not_exceptions(monkeypatch):
    monkeypatch.setattr(
        health.urllib.request,
        "urlopen",
        lambda url, timeout=5: _FakeResponse(503, {"detail": "starting"}),
    )
    assert health.probe("http://x") == {"reachable": False, "status": 503}

    def boom(url, timeout=5):
        raise OSError("connection refused")

    monkeypatch.setattr(health.urllib.request, "urlopen", boom)
    result = health.probe("http://x")
    assert result["reachable"] is False and "connection refused" in result["error"]


def test_health_is_target_requires_exact_version_synced_db_and_valid_commit():
    good = {
        "reachable": True,
        "status": 200,
        "app_version": "v2.0.0",
        "db_in_sync": True,
        "git_commit": "abcdef1234567890",
    }
    assert health.health_is_target(good, "v2.0.0") is True
    assert health.health_is_target(good, "v1.9.0") is False
    assert health.health_is_target({**good, "db_in_sync": False}, "v2.0.0") is False
    assert health.health_is_target({**good, "reachable": False}, "v2.0.0") is False
    assert health.health_is_target(good, "v2.0.0", "abcdef123456") is True
    assert health.health_is_target(good, "v2.0.0", "ffffffffffff") is False
    assert health.health_is_target({**good, "git_commit": ""}, "v2.0.0", "abcdef123456") is False
    assert health.health_is_target({**good, "git_commit": "not-a-sha"}, "v2.0.0", "abcdef123456") is False
    assert health.health_is_target(True, "v2.0.0") is True
    assert health.health_is_target(False, "v2.0.0") is False


def test_health_check_and_wait_healthy_retry_until_target(monkeypatch):
    old = {"reachable": True, "status": 200, "app_version": "v1.0.0", "db_in_sync": True}
    new = {"reachable": True, "status": 200, "app_version": "v2.0.0", "db_in_sync": True}
    results = iter([old, new])
    monkeypatch.setattr(health, "probe", lambda base_url, timeout=5.0: next(results))
    sleeps: list[float] = []
    result = health.wait_healthy(
        "http://x", "v2.0.0", timeout=5, interval=0.1, sleep=sleeps.append
    )
    assert result["app_version"] == "v2.0.0"
    assert sleeps == [0.1]

    monkeypatch.setattr(health, "probe", lambda base_url, timeout=5.0: old)
    with pytest.raises(health.HealthError, match="未通过"):
        health.check("http://x", "v2.0.0")
    with pytest.raises(health.HealthError, match="未就绪"):
        health.wait_healthy("http://x", "v2.0.0", timeout=0, sleep=lambda _: None)


# ---------------------------------------------------------------------------
# archive


def _tarinfo(name: str, *, kind=tarfile.REGTYPE, linkname="", size=0) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    info.size = size
    return info


def test_archive_unsafe_member_detection():
    assert archive.unsafe_member(_tarinfo("good/file.txt")) is False
    assert archive.unsafe_member(_tarinfo("../evil")) is True
    assert archive.unsafe_member(_tarinfo("a/../../evil")) is True
    assert archive.unsafe_member(_tarinfo("/etc/passwd")) is True
    assert archive.unsafe_member(_tarinfo("C:\\evil")) is True
    assert archive.unsafe_member(_tarinfo("link", kind=tarfile.SYMTYPE, linkname="../out")) is True
    assert archive.unsafe_member(_tarinfo("a/link", kind=tarfile.SYMTYPE, linkname="../../out")) is True
    assert archive.unsafe_member(_tarinfo("a/link", kind=tarfile.SYMTYPE, linkname="../ok")) is False
    assert archive.unsafe_member(_tarinfo("hard", kind=tarfile.LNKTYPE, linkname="../x")) is True
    assert archive.unsafe_member(_tarinfo("dev", kind=tarfile.CHRTYPE)) is True
    assert archive.unsafe_member(_tarinfo("fifo", kind=tarfile.FIFOTYPE)) is True


def test_archive_safe_extract_rejects_traversal_before_writing(tmp_path):
    tar_path = tmp_path / "bad.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tar:
        good = _tarinfo("good.txt", size=2)
        tar.addfile(good, io.BytesIO(b"ok"))
        tar.addfile(_tarinfo("link", kind=tarfile.SYMTYPE, linkname="../outside"))
    dest = tmp_path / "dest"
    with pytest.raises(archive.ArchiveError, match="越界"):
        archive.safe_extract_tar(tar_path, dest)
    assert not (dest / "good.txt").exists(), "validation must run before extraction"


def test_archive_safe_extract_preserves_safe_symlink_and_rejects_escaping(tmp_path):
    good = tmp_path / "good.tar.gz"
    with tarfile.open(good, "w:gz") as tar:
        info = _tarinfo("sub/link", kind=tarfile.SYMTYPE, linkname="../file.txt")
        tar.addfile(info)
        data = _tarinfo("file.txt", size=3)
        tar.addfile(data, io.BytesIO(b"abc"))
    dest = tmp_path / "out"
    archive.safe_extract_tar(good, dest)
    assert (dest / "file.txt").read_bytes() == b"abc"
    assert (dest / "sub" / "link").is_symlink()
    assert (dest / "sub" / "link").resolve() == (dest / "file.txt").resolve()

    bad = tmp_path / "badlink.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        tar.addfile(_tarinfo("link", kind=tarfile.SYMTYPE, linkname="../../etc/passwd"))
    with pytest.raises(archive.ArchiveError, match="越界"):
        archive.safe_extract_tar(bad, tmp_path / "out2")


def test_archive_checksum_required_and_tamper_detection(tmp_path):
    pkg = tmp_path / "pkg.tar.gz"
    pkg.write_bytes(b"payload")
    with pytest.raises(archive.ArchiveError, match="缺少校验文件"):
        archive.verify_checksum(pkg, required=True)
    assert archive.verify_checksum(pkg, required=False) == ""
    digest = archive.write_checksum(pkg)
    assert archive.verify_checksum(pkg, required=True) == digest
    archive.checksum_path(pkg).write_text("0" * 64 + "  pkg.tar.gz\n", encoding="utf-8")
    with pytest.raises(archive.ArchiveError, match="不匹配"):
        archive.verify_checksum(pkg, required=False)
    archive.checksum_path(pkg).write_text("not-hex\n", encoding="utf-8")
    with pytest.raises(archive.ArchiveError, match="格式非法"):
        archive.verify_checksum(pkg, required=False)


def test_archive_create_package_writes_manifest_and_sha256(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "db.dump").write_bytes(b"dump")
    (work / "data.tar.gz").write_bytes(b"data")
    pkg = tmp_path / "backup-v1.0.0.tar.gz"
    manifest = archive.create_package(
        work, pkg, {"version": "v1.0.0", "database": "postgresql"}, ["db.dump", "data.tar.gz"]
    )
    assert manifest["includes"] == ["db.dump", "data.tar.gz"]
    assert set(manifest["checksums"]) == {"db.dump", "data.tar.gz"}
    assert manifest["members"] == ["manifest.json", "db.dump", "data.tar.gz"]
    assert archive.checksum_path(pkg).is_file()
    archive.verify_checksum(pkg, required=True)
    with tarfile.open(pkg, "r:gz") as tar:
        assert tar.getnames() == ["manifest.json", "db.dump", "data.tar.gz"]
    assert archive.read_manifest(work)["version"] == "v1.0.0"


def test_archive_make_data_tar_excludes_live_database_wal_and_pid(tmp_path):
    data = tmp_path / "data"
    (data / "sub").mkdir(parents=True)
    (data / "secret.key").write_text("key", encoding="utf-8")
    (data / "sub" / "notes.txt").write_text("note", encoding="utf-8")
    for name in (
        "platform.db",
        "platform.db-wal",
        "platform.db-shm",
        "server.pid",
        "worker.pid",
    ):
        (data / name).write_text("x", encoding="utf-8")
    (data / ".restore-stage").mkdir()
    (data / ".restore-stage" / "junk").write_text("junk", encoding="utf-8")
    (data / ".restore-old").mkdir()
    (data / ".restore-old" / "junk").write_text("junk", encoding="utf-8")

    dest = tmp_path / "data.tar.gz"
    count = archive.make_data_tar(data, dest)
    assert count == 2
    with tarfile.open(dest, "r:gz") as tar:
        names = set(tar.getnames())
    assert names == {"secret.key", "sub/notes.txt"}
    assert archive.validate_nested_tar(dest) == 2


def test_archive_validate_nested_tar_rejects_empty_and_traversal(tmp_path):
    empty = tmp_path / "empty.tar.gz"
    with tarfile.open(empty, "w:gz") as tar:
        info = _tarinfo("dir", kind=tarfile.DIRTYPE)
        tar.addfile(info)
    with pytest.raises(archive.ArchiveError, match="没有可用文件"):
        archive.validate_nested_tar(empty)

    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        tar.addfile(_tarinfo("../escape", size=1), io.BytesIO(b"x"))
    with pytest.raises(archive.ArchiveError, match="越界"):
        archive.validate_nested_tar(bad)


# ---------------------------------------------------------------------------
# backup / restore


def _make_sqlite(path: Path, value: str = "original") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES ('state', ?)", (value,))
        conn.commit()
    finally:
        conn.close()


def _sqlite_value(path: Path) -> str:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT v FROM kv WHERE k='state'").fetchone()[0]
    finally:
        conn.close()


def test_backup_sqlite_snapshot_reads_live_wal_without_copying_wal(tmp_path):
    src = tmp_path / "live" / "platform.db"
    src.parent.mkdir(parents=True)
    writer = sqlite3.connect(src)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        writer.execute("INSERT INTO kv VALUES ('state', 'in-wal')")
        writer.commit()
        assert Path(str(src) + "-wal").exists()
        dest = tmp_path / "snap" / "platform.db"
        backup.sqlite_snapshot(src, dest)
        assert not Path(str(dest) + "-wal").exists()
        assert _sqlite_value(dest) == "in-wal"
        assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    finally:
        writer.close()


def test_backup_local_packages_online_snapshot_and_data_files(tmp_path):
    root = tmp_path / "install"
    data = root / "data"
    data.mkdir(parents=True)
    (data / "secret.key").write_text("secret", encoding="utf-8")
    (data / "media").mkdir()
    (data / "media" / "file.bin").write_bytes(b"media")
    _make_sqlite(data / "platform.db", "from-db")
    # A stale WAL/pid must never enter the archive.
    (data / "platform.db-wal").write_bytes(b"stale-wal")
    (data / "server.pid").write_text("123", encoding="utf-8")
    env_file = root / ".env.local-install"
    envfile.write_env_file(
        env_file,
        {
            "PLATFORM_DATA_DIR": str(data),
            "PLATFORM_DATABASE_URL": f"sqlite:////{str(data / 'platform.db').lstrip('/')}",
        },
    )
    result = backup.backup_local(
        root, env_file=env_file, backup_dir=root / "backups", version="v1.0.0", ts="20260101T000000Z"
    )
    assert result["ok"] is True and result["database"] == "sqlite"
    pkg = Path(result["package"])
    assert pkg.name == "backup-v1.0.0-20260101T000000Z.tar.gz"
    assert Path(result["checksum"]).is_file()
    archive.verify_checksum(pkg, required=True)
    extract = tmp_path / "extract"
    files = archive.extract_package_files(pkg, extract, ["manifest.json", "platform.db", "data.tar.gz"])
    assert _sqlite_value(files["platform.db"]) == "from-db"
    assert not Path(str(files["platform.db"]) + "-wal").exists()
    with tarfile.open(files["data.tar.gz"], "r:gz") as tar:
        names = set(tar.getnames())
    assert "secret.key" in names and "media/file.bin" in names
    assert not {"platform.db", "platform.db-wal", "server.pid"} & names


def test_backup_local_refuses_when_sqlite_database_missing(tmp_path):
    root = tmp_path / "install"
    data = root / "data"
    data.mkdir(parents=True)
    env_file = root / ".env.local-install"
    envfile.write_env_file(
        env_file,
        {
            "PLATFORM_DATA_DIR": str(data),
            "PLATFORM_DATABASE_URL": f"sqlite:///{data / 'platform.db'}",
        },
    )
    with pytest.raises(backup.BackupError, match="找不到 SQLite"):
        backup.backup_local(root, env_file=env_file, version="v1.0.0")


def test_backup_docker_uses_injected_data_volume_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_VOLUME", "from-os-environ-must-not-win")
    calls = []
    config = {
        "services": {
            "db": {"environment": {"POSTGRES_USER": "alice", "POSTGRES_DB": "archive"}},
        }
    }

    def runner(args, **kwargs):
        calls.append((list(args), kwargs))
        if args[:2] == ["docker", "compose"] and "config" in args:
            return Proc(0, json.dumps(config))
        if args[:2] == ["docker", "compose"] and args[2:4] == ["ps", "-q"]:
            return Proc(0, "dbcontainer\n")
        if "pg_dump" in args:
            kwargs["stdout"].write(b"PGDUMP")
            return Proc(0)
        if args[:2] == ["docker", "run"]:
            backup_work = None
            for index, token in enumerate(args):
                if token == "-v" and args[index + 1].endswith(":/backup"):
                    backup_work = Path(args[index + 1].rsplit(":", 1)[0])
            assert backup_work is not None
            data_file = backup_work / "scratch"
            data_file.write_text("secret", encoding="utf-8")
            with tarfile.open(backup_work / "data.tar.gz", "w:gz") as tar:
                tar.add(data_file, arcname="secret.key")
            return Proc(0)
        if "psql" in args:
            return Proc(0, "rev_123\n")
        if args[:3] == ["docker", "volume", "inspect"]:
            assert args[3] == "explicit-volume"
            return Proc(0)
        raise AssertionError(f"unexpected command: {args}")

    result = backup.backup_docker(
        tmp_path,
        backup_dir=tmp_path / "backups",
        version="v1.0.0",
        env={"DATA_VOLUME": "explicit-volume", "PLATFORM_VERSION": "v1.0.0"},
        runner=runner,
    )
    assert result["ok"] is True and result["manifest"]["db_revision"] == "rev_123"
    archive.verify_checksum(result["package"], required=True)
    inspect_calls = [args for args, _ in calls if args[:3] == ["docker", "volume", "inspect"]]
    assert inspect_calls and inspect_calls[0][3] == "explicit-volume"


def _build_package(
    path: Path,
    *,
    db_bytes: bytes | None = b"PGDUMP",
    data_members: dict[str, bytes] | None = None,
    manifest: dict | None = None,
    with_checksum: bool = True,
) -> None:
    if manifest is None:
        includes = []
        if db_bytes is not None:
            includes.append("db.dump")
        if data_members is not None:
            includes.append("data.tar.gz")
        manifest = {"version": "v1.0.0", "database": "postgresql", "includes": includes}
    work = path.parent / "build"
    work.mkdir(exist_ok=True)
    manifest_path = work / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    items: list[tuple[str, Path]] = [("manifest.json", manifest_path)]
    if db_bytes is not None:
        dump = work / "db.dump"
        dump.write_bytes(db_bytes)
        items.append(("db.dump", dump))
    if data_members is not None:
        data_tar = work / "data.tar.gz"
        with tarfile.open(data_tar, "w:gz") as tar:
            for name, payload in data_members.items():
                info = _tarinfo(name, size=len(payload))
                tar.addfile(info, io.BytesIO(payload))
        items.append(("data.tar.gz", data_tar))
    with tarfile.open(path, "w:gz") as tar:
        for name, source in items:
            tar.add(source, arcname=name)
    if with_checksum:
        archive.write_checksum(path)


def test_restore_validate_package_checks_structure_and_nested_tar(tmp_path):
    good = tmp_path / "good.tar.gz"
    _build_package(
        good,
        data_members={"secret.key": b"key"},
        manifest={"version": "v1.0.0", "includes": ["db.dump", "data.tar.gz"]},
    )
    manifest = restore.validate_package(
        good,
        allowed=("manifest.json", "data.tar.gz", "db.dump"),
        require_members=("manifest.json", "db.dump", "data.tar.gz"),
        require_includes=("db.dump", "data.tar.gz"),
    )
    assert manifest["version"] == "v1.0.0"

    missing_data = tmp_path / "missing-data.tar.gz"
    _build_package(
        missing_data,
        data_members=None,
        manifest={"version": "v1.0.0", "includes": ["db.dump"]},
    )
    with pytest.raises(RestoreError, match="data.tar.gz"):
        restore.validate_package(missing_data, require_members=("db.dump", "data.tar.gz"))

    missing_dump = tmp_path / "missing-dump.tar.gz"
    _build_package(
        missing_dump,
        db_bytes=None,
        data_members={"secret.key": b"k"},
        manifest={"version": "v1.0.0", "includes": ["db.dump", "data.tar.gz"]},
    )
    with pytest.raises(RestoreError, match="db.dump"):
        restore.validate_package(missing_dump, require_members=("db.dump", "data.tar.gz"))

    escape = tmp_path / "escape.tar.gz"
    _build_package(
        escape,
        data_members={"../evil": b"x"},
        manifest={"version": "v1.0.0", "includes": ["db.dump", "data.tar.gz"]},
    )
    with pytest.raises(RestoreError, match="越界"):
        restore.validate_package(escape, require_members=("db.dump", "data.tar.gz"))

    corrupt = tmp_path / "corrupt.tar.gz"
    _build_package(corrupt, data_members={"secret.key": b"k"})
    work = tmp_path / "corrupt-work"
    archive.extract_package_files(corrupt, work, ["manifest.json", "db.dump", "data.tar.gz"])
    (work / "data.tar.gz").write_bytes(b"not-gzip")
    with tarfile.open(corrupt, "w:gz") as tar:
        for name in ("manifest.json", "db.dump", "data.tar.gz"):
            tar.add(work / name, arcname=name)
    archive.write_checksum(corrupt)
    with pytest.raises(RestoreError, match="data.tar.gz 损坏"):
        restore.validate_package(corrupt, require_members=("db.dump", "data.tar.gz"))

    bad_sum = tmp_path / "bad-sum.tar.gz"
    _build_package(bad_sum, data_members={"secret.key": b"k"})
    archive.checksum_path(bad_sum).write_text("0" * 64 + "  bad-sum.tar.gz\n", encoding="utf-8")
    with pytest.raises(RestoreError, match="不匹配"):
        restore.validate_package(bad_sum)


class FakeLocalServices:
    def __init__(self, env_values, *, health_error: Exception | None = None):
        self.env_values = env_values
        self.health_error = health_error
        self.events: list[str] = []
        self.waited = None

    def load_env(self):
        return dict(self.env_values)

    def stop(self):
        self.events.append("stop")

    def start(self):
        self.events.append("start")

    def wait_healthy(self, expected_version="", **kwargs):
        self.events.append("wait_healthy")
        self.waited = expected_version
        if self.health_error is not None:
            raise self.health_error
        return {"reachable": True, "status": 200, "app_version": expected_version, "db_in_sync": True}


def _sqlite_backup_package(tmp_path: Path, data_members: dict[str, bytes], db_value: str) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    work = tmp_path / "pkgwork"
    work.mkdir(exist_ok=True)
    _make_sqlite(work / "platform.db", db_value)
    data_tar = work / "data.tar.gz"
    with tarfile.open(data_tar, "w:gz") as tar:
        for name, payload in data_members.items():
            info = _tarinfo(name, size=len(payload))
            tar.addfile(info, io.BytesIO(payload))
    pkg = tmp_path / "backup-v1.0.0.tar.gz"
    archive.create_package(
        work,
        pkg,
        {"version": "v1.0.0", "database": "sqlite"},
        ["platform.db", "data.tar.gz"],
    )
    return pkg


def test_restore_local_stages_sqlite_and_strips_stale_wal_and_pid(tmp_path):
    root = tmp_path / "install"
    data = root / "data"
    data.mkdir(parents=True)
    (data / "old-only.txt").write_text("old", encoding="utf-8")
    _make_sqlite(data / "platform.db", "current-live")
    (data / "platform.db-wal").write_bytes(b"stale-old-wal")
    env_file = root / ".env.local-install"
    envfile.write_env_file(env_file, {"PLATFORM_DATA_DIR": str(data)})

    pkg = _sqlite_backup_package(
        tmp_path,
        {
            "secret.key": b"restored-key",
            "new-only.txt": b"new",
            "platform.db-wal": b"archived-stale-wal",
            "server.pid": b"999",
        },
        "restored-db",
    )
    svc = FakeLocalServices(
        {
            "PLATFORM_DATA_DIR": str(data),
            "PLATFORM_DATABASE_URL": f"sqlite:///{data / 'platform.db'}",
        }
    )
    result = restore.restore_local(
        root,
        pkg,
        env_file=env_file,
        backup_dir=root / "backups",
        services=svc,
        expected_version="v1.0.0",
        wait_timeout=0.1,
        wait_interval=0.01,
    )
    assert result["ok"] is True and svc.waited == "v1.0.0"
    assert svc.events[:2] == ["stop", "start"]
    assert (data / "secret.key").read_text(encoding="utf-8") == "restored-key"
    assert (data / "new-only.txt").read_text(encoding="utf-8") == "new"
    assert not (data / "old-only.txt").exists()
    assert not (data / "platform.db-wal").exists()
    assert not (data / "server.pid").exists()
    assert _sqlite_value(data / "platform.db") == "restored-db"
    # Previous live DB is preserved separately as a safety net.
    pre = list((root / "backups").glob("pre-restore-*.db"))
    assert len(pre) == 1 and _sqlite_value(pre[0]) == "current-live"


def test_restore_local_validation_failure_does_not_stop_service(tmp_path):
    root = tmp_path / "install"
    data = root / "data"
    data.mkdir(parents=True)
    _make_sqlite(data / "platform.db", "live")
    env_file = root / ".env.local-install"
    envfile.write_env_file(env_file, {"PLATFORM_DATA_DIR": str(data)})
    svc = FakeLocalServices(
        {
            "PLATFORM_DATA_DIR": str(data),
            "PLATFORM_DATABASE_URL": f"sqlite:///{data / 'platform.db'}",
        }
    )

    pkg = _sqlite_backup_package(tmp_path, {"secret.key": b"k"}, "restored")
    archive.checksum_path(pkg).unlink()
    with pytest.raises(RestoreError, match="缺少校验文件"):
        restore.restore_local(root, pkg, env_file=env_file, services=svc)
    assert svc.events == []

    pkg2 = _sqlite_backup_package(tmp_path / "second", {"secret.key": b"k"}, "restored")
    svc2 = FakeLocalServices(
        {
            "PLATFORM_DATA_DIR": str(data),
            "PLATFORM_DATABASE_URL": "postgresql+psycopg2://u:p@db/x",
        }
    )
    with pytest.raises(RestoreError, match="当前配置是 PostgreSQL"):
        restore.restore_local(root, pkg2, env_file=env_file, services=svc2)
    assert svc2.events == []


def test_restore_local_failure_after_swap_rolls_back_original_data(tmp_path):
    root = tmp_path / "install"
    data = root / "data"
    data.mkdir(parents=True)
    (data / "marker.txt").write_text("original-data", encoding="utf-8")
    _make_sqlite(data / "platform.db", "live")
    env_file = root / ".env.local-install"
    envfile.write_env_file(env_file, {"PLATFORM_DATA_DIR": str(data)})
    pkg = _sqlite_backup_package(
        tmp_path,
        {"marker.txt": b"restored-data", "secret.key": b"restored-key"},
        "restored-db",
    )
    svc = FakeLocalServices(
        {
            "PLATFORM_DATA_DIR": str(data),
            "PLATFORM_DATABASE_URL": f"sqlite:///{data / 'platform.db'}",
        },
        health_error=health.HealthError("未就绪"),
    )
    with pytest.raises(RestoreError, match="已回退原数据目录"):
        restore.restore_local(
            root,
            pkg,
            env_file=env_file,
            backup_dir=root / "backups",
            services=svc,
            wait_timeout=0.1,
            wait_interval=0.01,
        )
    assert (data / "marker.txt").read_text(encoding="utf-8") == "original-data"
    assert not (data / "secret.key").exists()
    # stop (before swap) + start (new) + failed health + stop (new) + start (old)
    assert svc.events == ["stop", "start", "wait_healthy", "stop", "start"]


# ---------------------------------------------------------------------------
# compose helpers


def test_compose_resolve_updater_image_forces_profile_and_version_override():
    seen = {}

    def runner(args, **kwargs):
        seen["args"] = list(args)
        seen["env"] = kwargs.get("env")
        return Proc(
            0,
            json.dumps(
                {
                    "services": {
                        "platform-updater": {"image": "ghcr.io/x/platform-updater:v2.0.0"}
                    }
                }
            ),
        )

    image = compose.resolve_updater_image(
        "v2.0.0",
        compose_file="compose.yml",
        env={"PLATFORM_VERSION": "v1.0.0", "PLATFORM_UPDATER_VERSION": "v0.9.0"},
        runner=runner,
    )
    assert image == "ghcr.io/x/platform-updater:v2.0.0"
    assert seen["args"] == [
        "docker",
        "compose",
        "-f",
        "compose.yml",
        "--profile",
        "updater",
        "config",
        "--format",
        "json",
    ]
    assert seen["env"]["PLATFORM_VERSION"] == "v2.0.0"
    assert seen["env"]["PLATFORM_UPDATER_VERSION"] == "v2.0.0"


def test_compose_updater_image_available_probes_manifest_with_resolved_tag():
    calls = []

    def runner(args, **kwargs):
        calls.append(list(args))
        if "config" in args:
            return Proc(
                0,
                json.dumps(
                    {
                        "services": {
                            "platform-updater": {"image": "ghcr.io/x/platform-updater:v2.0.0"}
                        }
                    }
                ),
            )
        if args[:3] == ["docker", "manifest", "inspect"]:
            return Proc(0)
        return Proc(1)

    assert compose.updater_image_available("v2.0.0", runner=runner) is True
    assert ["docker", "manifest", "inspect", "ghcr.io/x/platform-updater:v2.0.0"] in calls
    assert "--profile" in calls[0] and "updater" in calls[0]


def test_compose_model_queries_handle_ports_volumes_and_service_env():
    config = {
        "name": "customer-stack",
        "services": {
            "platform-api": {
                "image": "ghcr.io/x/platform-api:v1.2.3",
                "ports": [{"target": 9100, "published": "9201"}],
                "environment": {"PLATFORM_SERVE_FRONTEND": "true"},
            },
            "db": {"environment": {"POSTGRES_USER": "alice", "POSTGRES_DB": ""}},
        },
        "volumes": {"platform-data": {"name": "customer-stack_platform-data"}},
    }

    def runner(args, **kwargs):
        if "config" in args:
            return Proc(0, json.dumps(config))
        if args[:3] == ["docker", "volume", "ls"]:
            return Proc(0, "")
        return Proc(1)

    assert compose.compose_host_port(env={}, runner=runner) == "9201"
    assert compose.compose_host_port(env={"PLATFORM_PORT": "9999"}, runner=runner) == "9999"
    assert compose.compose_volume_name("platform-data", env={}, runner=runner) == "customer-stack_platform-data"
    assert compose.compose_service_env("db", "POSTGRES_USER", "fallback", env={}, runner=runner) == "alice"
    assert compose.compose_service_env("db", "POSTGRES_DB", "fallback", env={}, runner=runner) == "fallback"
    assert compose.compose_app_version(env={}, runner=runner) == "v1.2.3"


# ---------------------------------------------------------------------------
# services


def test_service_kind_detection_systemd_launchd_pid(tmp_path):
    def systemd_runner(args, **kwargs):
        return Proc(0 if args[:3] == ["systemctl", "--user", "cat"] else 1)

    svc = services.LocalServices(tmp_path, runner=systemd_runner, environ={})
    assert svc.kind() == "systemd"

    def launchd_runner(args, **kwargs):
        if args[:2] == ["systemctl", "--user"]:
            return Proc(1)
        if args[:2] == ["launchctl", "list"]:
            return Proc(0, f"123 0 {services.API_LABEL}\n")
        return Proc(1)

    svc = services.LocalServices(
        tmp_path, runner=launchd_runner, uname=lambda: "Darwin", environ={}
    )
    assert svc.kind() == "launchd"

    svc = services.LocalServices(tmp_path, runner=lambda a, **k: Proc(1), environ={})
    assert svc.kind() == "pid"


def test_service_systemd_stop_and_start_use_both_units(tmp_path):
    calls = []

    def runner(args, **kwargs):
        calls.append(list(args))
        if args[:3] == ["systemctl", "--user", "cat"]:
            return Proc(0)
        return Proc(0)

    svc = services.LocalServices(tmp_path, runner=runner, environ={})
    svc.stop()
    svc.start()
    assert [
        "systemctl",
        "--user",
        "stop",
        services.API_UNIT,
        services.WORKER_UNIT,
    ] in calls
    assert [
        "systemctl",
        "--user",
        "start",
        services.API_UNIT,
        services.WORKER_UNIT,
    ] in calls

    def failing(args, **kwargs):
        if args[:4] == ["systemctl", "--user", "stop", services.API_UNIT]:
            return Proc(1, stderr=b"nope")
        return Proc(0)

    with pytest.raises(services.ServiceError, match="停止 systemd"):
        services.LocalServices(tmp_path, runner=failing, environ={}).stop()


def test_service_systemd_configure_project_and_restore_configuration(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    unit_dir = home / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    api_unit = unit_dir / f"{services.API_UNIT}.service"
    worker_unit = unit_dir / f"{services.WORKER_UNIT}.service"
    original_api = (
        "[Service]\n"
        "WorkingDirectory=/old/install\n"
        f"ExecStart=/old/install/.venv/bin/python -m uvicorn app.main:app --port 9100\n"
    )
    original_worker = (
        "[Service]\n"
        "WorkingDirectory=/old/install\n"
        "ExecStart=/old/install/.venv/bin/python -m app.workers.runner\n"
    )
    api_unit.write_text(original_api, encoding="utf-8")
    worker_unit.write_text(original_worker, encoding="utf-8")
    calls = []

    def runner(args, **kwargs):
        calls.append(list(args))
        if args[:3] == ["systemctl", "--user", "cat"]:
            return Proc(0)
        if args == ["systemctl", "--user", "daemon-reload"]:
            return Proc(0)
        return Proc(0)

    project = tmp_path / "releases" / "v2.0.0"
    (project / ".venv" / "bin").mkdir(parents=True)
    (project / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    svc = services.LocalServices(tmp_path, runner=runner, environ={})
    saved = svc.configure_project(project)
    text = api_unit.read_text(encoding="utf-8")
    assert f"WorkingDirectory={project}" in text
    assert f"ExecStart={project}/.venv/bin/python -m uvicorn app.main:app --port 9100" in text
    assert f"WorkingDirectory={project}" in worker_unit.read_text(encoding="utf-8")
    assert ["systemctl", "--user", "daemon-reload"] in calls

    svc.restore_configuration(saved)
    assert api_unit.read_text(encoding="utf-8") == original_api
    assert worker_unit.read_text(encoding="utf-8") == original_worker


def test_service_systemd_configure_failure_rolls_back_first_unit(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    unit_dir = home / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    api_unit = unit_dir / f"{services.API_UNIT}.service"
    original = "[Service]\nWorkingDirectory=/old\nExecStart=/old/py -m uvicorn app.main:app\n"
    api_unit.write_text(original, encoding="utf-8")
    # Worker unit intentionally missing -> configure_project fails after updating API.

    def runner(args, **kwargs):
        if args[:3] == ["systemctl", "--user", "cat"]:
            return Proc(0)
        return Proc(0)

    svc = services.LocalServices(tmp_path, runner=runner, environ={})
    with pytest.raises(services.ServiceError, match="找不到 systemd 单元文件"):
        svc.configure_project(tmp_path / "releases" / "v2")
    assert api_unit.read_text(encoding="utf-8") == original


def test_service_launchd_configure_project_escapes_xml_and_restores(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    api_plist = agents / f"{services.API_LABEL}.plist"
    worker_plist = agents / f"{services.WORKER_LABEL}.plist"
    template = (
        "<?xml version=\"1.0\"?><plist><dict>"
        "<key>ProgramArguments</key><array><string>/old/py</string>"
        "<string>-m</string><string>uvicorn</string></array>"
        "<key>WorkingDirectory</key><string>/old</string></dict></plist>"
    )
    api_plist.write_text(template, encoding="utf-8")
    worker_plist.write_text(template, encoding="utf-8")

    def runner(args, **kwargs):
        if args[:2] == ["systemctl", "--user"]:
            return Proc(1)
        if args[:2] == ["launchctl", "list"]:
            return Proc(0, services.API_LABEL)
        return Proc(0)

    project = tmp_path / "releases" / "v2 & <x>"
    (project / ".venv" / "bin").mkdir(parents=True)
    (project / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    svc = services.LocalServices(tmp_path, runner=runner, uname=lambda: "Darwin", environ={})
    saved = svc.configure_project(project)
    text = api_plist.read_text(encoding="utf-8")
    assert "v2 &amp; &lt;x&gt;" in text
    assert "/old/py" not in text
    svc.restore_configuration(saved)
    assert api_plist.read_text(encoding="utf-8") == template


def test_service_pidfile_stop_only_kills_our_process_and_clears_pidfile(tmp_path, monkeypatch):
    pidfile = tmp_path / "server.pid"
    pidfile.write_text("123", encoding="utf-8")
    state = {"alive": True, "cmd": services.API_EXPECTED}

    monkeypatch.setattr(services, "_pid_exists", lambda pid: pid == 123 and state["alive"])
    monkeypatch.setattr(services, "_process_args", lambda pid, runner=None: state["cmd"])
    monkeypatch.setattr(services, "_children", lambda pid, runner=None: [456])
    kills = []

    def kill(pid, sig):
        kills.append((pid, sig))
        if pid == 123:
            state["alive"] = False

    stopped = services.stop_pidfile(
        pidfile,
        services.API_EXPECTED,
        runner=lambda a, **k: Proc(1),
        sleep=lambda _: None,
        kill=kill,
    )
    assert stopped is True
    assert (456, 15) in kills and (123, 15) in kills
    assert pidfile.read_text(encoding="utf-8") == ""

    pidfile.write_text("999", encoding="utf-8")
    state["alive"] = True
    state["cmd"] = "nginx: master process"
    kills.clear()
    stopped = services.stop_pidfile(
        pidfile,
        services.API_EXPECTED,
        runner=lambda a, **k: Proc(1),
        sleep=lambda _: None,
        kill=kill,
    )
    assert stopped is False
    assert kills == []
    assert pidfile.read_text(encoding="utf-8") == ""


# ---------------------------------------------------------------------------
# doctor / units


def test_doctor_local_reports_healthy_deployment_and_errors(tmp_path, monkeypatch):
    root = tmp_path / "install"
    (root / "app" / "static").mkdir(parents=True)
    (root / "app" / "static" / "index.html").write_text("ui", encoding="utf-8")
    data = root / "data"
    data.mkdir(parents=True)
    data.chmod(0o700)
    key = data / "secret.key"
    key.write_text("k" * 44, encoding="utf-8")
    key.chmod(0o600)
    _make_sqlite(data / "platform.db", "x")
    backups = root / "backups"
    backups.mkdir(mode=0o700)
    env_file = root / ".env.local-install"
    envfile.write_env_file(
        env_file,
        {
            "PLATFORM_VERSION": "v1.0.0",
            "PLATFORM_SERVE_FRONTEND": "true",
            "PLATFORM_DATA_DIR": str(data),
            "PLATFORM_DATABASE_URL": f"sqlite:///{data / 'platform.db'}",
            "BACKUP_DIR": str(backups),
        },
    )
    monkeypatch.setattr(
        doctor.health,
        "probe",
        lambda base_url, timeout=2.0: {
            "reachable": True,
            "status": 200,
            "app_version": "v1.0.0",
            "db_in_sync": True,
        },
    )
    result = doctor.run_doctor(root, mode="local", environ={})
    assert result["ok"] is True, result
    by_name = {check["name"]: check for check in result["checks"]}
    assert by_name["serve_frontend"]["level"] == "ok"
    assert by_name["version_pin"]["level"] == "ok"
    assert by_name["secret_key_permissions"]["level"] == "ok"

    key.chmod(0o644)
    assert doctor.run_doctor(root, mode="local", environ={})["ok"] is False
    key.chmod(0o600)

    monkeypatch.setattr(
        doctor.health,
        "probe",
        lambda base_url, timeout=2.0: {
            "reachable": True,
            "status": 200,
            "app_version": "v1.0.0",
            "db_in_sync": False,
        },
    )
    failed = doctor.run_doctor(root, mode="local", environ={})
    assert failed["ok"] is False
    assert {c["name"]: c for c in failed["checks"]}["version_pin"]["level"] == "error"

    monkeypatch.setattr(
        doctor.health,
        "probe",
        lambda base_url, timeout=2.0: {
            "reachable": True,
            "status": 200,
            "app_version": "v0.9.0",
            "db_in_sync": True,
        },
    )
    failed = doctor.run_doctor(root, mode="local", environ={})
    assert {c["name"]: c for c in failed["checks"]}["version_pin"]["level"] == "error"

    (root / "app" / "static" / "index.html").unlink()
    monkeypatch.setattr(
        doctor.health,
        "probe",
        lambda base_url, timeout=2.0: {
            "reachable": True,
            "status": 200,
            "app_version": "v1.0.0",
            "db_in_sync": True,
        },
    )
    failed = doctor.run_doctor(root, mode="local", environ={})
    assert {c["name"]: c for c in failed["checks"]}["serve_frontend"]["level"] == "error"


def test_doctor_docker_checks_compose_and_volume_without_side_effects(tmp_path, monkeypatch):
    root = tmp_path / "stack"
    (root / "app" / "static").mkdir(parents=True)
    (root / "app" / "static" / "index.html").write_text("ui", encoding="utf-8")
    data = root / "data"
    data.mkdir(mode=0o700)
    key = data / "secret.key"
    key.write_text("k", encoding="utf-8")
    key.chmod(0o600)
    env_file = root / ".env"
    envfile.write_env_file(
        env_file,
        {
            "PLATFORM_VERSION": "v1.0.0",
            "PLATFORM_SERVE_FRONTEND": "true",
            "PLATFORM_PORT": "9200",
            "PLATFORM_DATA_DIR": str(data),
        },
    )
    inspect_rc = {"value": 0}

    def runner(args, **kwargs):
        if args[:2] == ["docker", "compose"] and "config" in args:
            return Proc(
                0,
                json.dumps(
                    {
                        "services": {
                            "platform-api": {
                                "environment": {"PLATFORM_SERVE_FRONTEND": "true"},
                                "ports": [{"target": 9100, "published": "9200"}],
                            }
                        },
                        "volumes": {"platform-data": {"name": "stack_platform-data"}},
                    }
                ),
            )
        if args[:3] == ["docker", "volume", "inspect"]:
            return Proc(inspect_rc["value"])
        if args[:3] == ["docker", "volume", "ls"]:
            return Proc(0, "")
        return Proc(1)

    monkeypatch.setattr(
        doctor.health,
        "probe",
        lambda base_url, timeout=2.0: {
            "reachable": True,
            "status": 200,
            "app_version": "v1.0.0",
            "db_in_sync": True,
        },
    )
    result = doctor.run_doctor(root, mode="docker", runner=runner, environ={})
    assert result["ok"] is True, result
    assert {c["name"]: c for c in result["checks"]}["docker_data_volume"]["level"] == "ok"

    inspect_rc["value"] = 1
    failed = doctor.run_doctor(root, mode="docker", runner=runner, environ={})
    assert failed["ok"] is False
    assert {c["name"]: c for c in failed["checks"]}["docker_data_volume"]["level"] == "error"


def test_units_escape_systemd_and_xml_values():
    line = units.systemd_environment_line("PLATFORM_DATABASE_URL", 'p@ss%h "quoted" \\ slash')
    assert line == 'Environment="PLATFORM_DATABASE_URL=p@ss%%h \\"quoted\\" \\\\ slash"'
    assert units.systemd_environment_line("K", "a\nb\tc") == 'Environment="K=a\\nb\\tc"'
    with pytest.raises(ValueError):
        units.systemd_environment_line("1BAD", "x")
    with pytest.raises(ValueError):
        units.systemd_environment_line("K", "bad\x01control")
    assert units.xml_text("a & <b> \"c\" 'd'") == "a &amp; &lt;b&gt; &quot;c&quot; &apos;d&apos;"


# ---------------------------------------------------------------------------
# CLI and script contracts


def test_ops_cli_write_env_and_escaping_commands(tmp_path):
    target = tmp_path / ".env.local-install"
    env = dict(os.environ)
    env.update(
        {
            "PLATFORM_WRITE_HOST": "127.0.0.1",
            "PLATFORM_WRITE_PORT": "9100",
            "PLATFORM_WRITE_DATABASE_URL": "sqlite:///$DATA dir/platform's.db",
            "PLATFORM_WRITE_SERVE_FRONTEND": "true",
            "PLATFORM_WRITE_DATA_DIR": "/data with space",
            "PLATFORM_WRITE_CREDENTIAL_KEY_FILE": "/data with space/secret.key",
        }
    )
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "ops.py"), "write-local-env", "--path", str(target)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    values = envfile.read_env(target)
    assert values["PLATFORM_DATABASE_URL"] == "sqlite:///$DATA dir/platform's.db"
    assert values["PLATFORM_DATA_DIR"] == "/data with space"
    assert values["PLATFORM_AUTO_CREATE_TABLES"] == "false"
    assert values["PLATFORM_RUN_MIGRATIONS"] == "true"

    escaped = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "ops.py"), "systemd-env", "K", "100%"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert escaped.returncode == 0
    assert escaped.stdout.strip() == 'Environment="K=100%%"'
    xml = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "ops.py"), "xml-escape", "<a & b>"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert xml.returncode == 0 and xml.stdout.strip() == "&lt;a &amp; b&gt;"


def test_ops_scripts_have_valid_syntax_and_stdlib_only_imports():
    scripts = sorted((ROOT / "scripts").glob("*.sh")) + sorted((ROOT / "scripts" / "lib").glob("*.sh"))
    assert scripts
    for script in scripts:
        proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert proc.returncode == 0, f"{script}: {proc.stderr}"
    for source in list((ROOT / "app" / "ops").glob("*.py")) + [ROOT / "scripts" / "ops.py"]:
        compile(source.read_text(encoding="utf-8"), str(source), "exec")

    # app/ops must run under the system python (no third-party deps, never
    # importing app.config or HTTP client libraries).
    check = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "import app.ops.archive, app.ops.backup, app.ops.compose, app.ops.doctor, "
                "app.ops.envfile, app.ops.health, app.ops.release, app.ops.restore, "
                "app.ops.services, app.ops.units; "
                "assert 'app.config' not in sys.modules, 'app.ops imported app.config'; "
                "assert 'httpx' not in sys.modules, 'app.ops imported httpx'"
            ),
            str(ROOT),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert check.returncode == 0, check.stderr


def test_ops_phase7_environment_example_serves_frontend():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    parsed = envfile.parse_env_text(text)
    assert parsed.get("PLATFORM_SERVE_FRONTEND") == "true"

    docker = shutil.which("docker")
    if not docker:
        pytest.skip("docker CLI not installed")
    proc = subprocess.run(
        [
            docker,
            "compose",
            "--env-file",
            ".env.example",
            "-f",
            "docker-compose.yml",
            "config",
            "--format",
            "json",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip(f"docker compose unavailable: {proc.stderr.strip()}")
    config = json.loads(proc.stdout)
    api = config["services"]["platform-api"]
    assert (api.get("environment") or {}).get("PLATFORM_SERVE_FRONTEND") == "true"

"""restore.sh 的数据安全契约：缺 data.tar.gz 必须在动 /data 之前拒绝。

回归背景（对抗性审查发现）：旧版只校验 db.dump，却在清空 /data 后才解压
data.tar.gz；一旦备份缺该文件，secret.key 被永久抹掉 = 所有凭证作废。
实现已统一到 app.ops.restore / app.ops.archive：所有校验在 compose stop 和
docker 卷写入之前完成，这里不依赖 Docker，只验证判据与调用顺序。
"""

import json
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
RESTORE = ROOT / "scripts" / "restore.sh"


def _make_package(path: Path, members: dict[str, bytes], *, manifest: dict | None = None) -> None:
    from app.ops import archive

    work = path.parent / "src"
    work.mkdir(exist_ok=True)
    if manifest is not None:
        (work / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        members = {"manifest.json": (work / "manifest.json").read_bytes(), **members}
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members.items():
            tmp = work / name.replace("/", "_")
            tmp.write_bytes(data)
            tar.add(tmp, arcname=name)
    archive.write_checksum(path)


def test_restore_validates_data_tarball_before_touching_volume(tmp_path):
    """必须在 pg_restore / docker 卷改动之前校验 data.tar.gz 存在且可解压。"""
    from app.ops import restore

    text = RESTORE.read_text(encoding="utf-8")
    assert 'exec python3 "$ROOT/scripts/ops.py" restore-docker' in text
    source = (ROOT / "app" / "ops" / "restore.py").read_text(encoding="utf-8")
    body = source[source.index("def restore_docker(") :]
    assert body.index("validate_data_tar(data_tar)") < body.index('_compose("stop"')
    assert body.index("validate_data_tar(data_tar)") < body.index("stage_and_swap_data_volume(")
    assert "rm -rf /data/* /data/.[!.]*" not in source, "禁止先清空 /data 再解压"

    pkg = tmp_path / "incomplete.tar.gz"
    _make_package(
        pkg,
        {"db.dump": b"fakedump"},
        manifest={
            "version": "v1.0.0",
            "includes": ["db.dump"],
        },
    )
    calls = []

    def runner(args, **kwargs):
        calls.append(list(args))
        raise AssertionError("校验失败时不得调用 docker compose / docker run")

    with pytest.raises(restore.RestoreError, match="data.tar.gz"):
        restore.restore_docker(tmp_path, pkg, runner=runner)
    assert calls == []


def test_restore_rejects_incomplete_backup(tmp_path):
    """实测：只有 db.dump 的备份必须被拒绝（走共享 validate_package）。"""
    from app.ops import restore

    pkg = tmp_path / "incomplete.tar.gz"
    _make_package(
        pkg,
        {"db.dump": b"fakedump"},
        manifest={"version": "v1.0.0", "includes": ["db.dump"]},
    )
    with pytest.raises(restore.RestoreError, match="data.tar.gz"):
        restore.validate_package(
            pkg,
            allowed=("manifest.json", "data.tar.gz", "db.dump"),
            require_members=("manifest.json", "db.dump", "data.tar.gz"),
            require_includes=("db.dump", "data.tar.gz"),
        )


def test_restore_script_shell_syntax():
    """脚本 shell 语法有效。"""
    r = subprocess.run(["bash", "-n", str(RESTORE)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr

"""网页升级的版本持久化：升级后必须把目标版本写回 .env，杜绝重启后静默回退。

回归背景（收尾审查发现）：updater 只把 PLATFORM_VERSION 当临时环境变量传给
`docker compose`，从不写盘。结果网页升级到 v1.3.0 后，任何一次 `docker compose up -d`
或服务器重启都会按 .env 的默认值（:latest）重建，**静默切回旧/另一版本**。
"""

from pathlib import Path

import pytest

from app.updater import versionstate


def test_read_pinned_version_missing_file(tmp_path):
    assert versionstate.read_pinned_version(tmp_path / ".env") is None


def test_write_then_read_roundtrip(tmp_path):
    env = tmp_path / ".env"
    versionstate.write_pinned_version(env, "v1.3.0")
    assert versionstate.read_pinned_version(env) == "v1.3.0"


def test_write_preserves_other_lines(tmp_path):
    """写版本不能破坏 .env 里的其它配置（这是用户的生产配置）。"""
    env = tmp_path / ".env"
    env.write_text(
        "# 注释\nPLATFORM_CREDENTIAL_ENC_KEY=abc\nPLATFORM_PORT=9100\n", encoding="utf-8"
    )
    versionstate.write_pinned_version(env, "v1.3.0")
    text = env.read_text(encoding="utf-8")
    assert "PLATFORM_CREDENTIAL_ENC_KEY=abc" in text
    assert "PLATFORM_PORT=9100" in text
    assert "# 注释" in text
    assert versionstate.read_pinned_version(env) == "v1.3.0"


def test_write_replaces_existing_version_line(tmp_path):
    """已有 PLATFORM_VERSION 行应被替换，而不是重复追加。"""
    env = tmp_path / ".env"
    env.write_text("PLATFORM_VERSION=v1.0.0\nPLATFORM_PORT=9100\n", encoding="utf-8")
    versionstate.write_pinned_version(env, "v2.0.0")
    text = env.read_text(encoding="utf-8")
    assert text.count("PLATFORM_VERSION") == 1
    assert "PLATFORM_VERSION=v2.0.0" in text
    assert versionstate.read_pinned_version(env) == "v2.0.0"


def test_write_is_created_atomically(tmp_path):
    """写盘必须是原子替换（临时文件 + rename），避免中途崩溃留下半截 .env。"""
    env = tmp_path / ".env"
    env.write_text("PLATFORM_PORT=9100\n", encoding="utf-8")
    versionstate.write_pinned_version(env, "v1.3.0")
    # 目录里不应残留临时文件
    leftovers = [p.name for p in tmp_path.iterdir() if p.name not in (".env",)]
    assert leftovers == [], f"残留临时文件：{leftovers}"


def test_rejects_invalid_version_on_write(tmp_path):
    """非法版本号不得写入 .env（防止把注入串持久化）。"""
    env = tmp_path / ".env"
    with pytest.raises(ValueError):
        versionstate.write_pinned_version(env, "v1.0.0; rm -rf /")


def test_rejects_invalid_updater_version_on_write(tmp_path):
    """边车版本号走同一套白名单——它是第二个注入面，不能只校验主版本。"""
    env = tmp_path / ".env"
    with pytest.raises(ValueError):
        versionstate.write_pinned_version(env, "v1.0.1", updater_version="v1.0.0; rm -rf /")


def test_pin_updater_version_alongside_platform_version(tmp_path):
    """pin 时必须能把边车版本一起写——否则边车永远不跟着升。

    回归背景：compose 里边车镜像标签是
    ``${PLATFORM_UPDATER_VERSION:-${PLATFORM_VERSION:-latest}}``，.env 里只要单独钉着
    一条旧的，边车就原地不动。2026-12-03 v1.0.12 起连续六次踩到；旧边车镜像哪天
    被清掉，下次 ``docker compose up -d`` 直接 manifest unknown，一键升级入口消失。
    """
    env = tmp_path / ".env"
    env.write_text(
        "PLATFORM_VERSION=v1.0.17\nPLATFORM_UPDATER_VERSION=v1.0.16\n", encoding="utf-8"
    )

    versionstate.write_pinned_version(env, "v1.0.18", updater_version="v1.0.18")

    text = env.read_text(encoding="utf-8")
    assert text.count("PLATFORM_UPDATER_VERSION") == 1
    assert versionstate.read_pinned_version(env) == "v1.0.18"
    assert versionstate.read_pinned_version(env, "PLATFORM_UPDATER_VERSION") == "v1.0.18"


def test_pin_without_updater_version_leaves_it_untouched(tmp_path):
    """没有配套边车镜像时必须**不写**这一条。

    跟着写会把边车钉到不存在的 tag 上，后果比不升级更重：边车起不来，
    网页一键升级入口直接消失，且用户看不出是自己哪一步做的。回溯旧版本、
    镜像仓库迁移都会走到这条路径。
    """
    env = tmp_path / ".env"
    env.write_text(
        "PLATFORM_VERSION=v1.0.17\nPLATFORM_UPDATER_VERSION=v1.0.11\n", encoding="utf-8"
    )

    versionstate.write_pinned_version(env, "v1.0.18")

    assert versionstate.read_pinned_version(env) == "v1.0.18"
    assert versionstate.read_pinned_version(env, "PLATFORM_UPDATER_VERSION") == "v1.0.11"


def test_pin_updater_appends_when_key_absent(tmp_path):
    """原本没有这一条时，pin 应当补上；否则启动时仍回落到主版本，看似无害，
    但下一次单独改主版本就会漏掉边车（正是这个 bug 的另一半）。"""
    env = tmp_path / ".env"
    env.write_text("PLATFORM_VERSION=v1.0.17\n", encoding="utf-8")

    versionstate.write_pinned_version(env, "v1.0.18", updater_version="v1.0.18")

    lines = [ln for ln in env.read_text(encoding="utf-8").splitlines() if ln.startswith("PLATFORM_")]
    assert lines == ["PLATFORM_VERSION=v1.0.18", "PLATFORM_UPDATER_VERSION=v1.0.18"]


def test_importing_versionstate_does_not_load_server_settings(tmp_path):
    """导入这个写盘模块**不能**拉起服务端配置链。

    回归背景（2026-12-09 实测）：`scripts/upgrade.sh` 在部署目录里跑
    `scripts/pin_env_version.py`，工作目录下的 `.env` 有 `PLATFORM_VERSION=...`。
    当时 `app/updater/__init__.py` 在导入期就 `from app.updater.service import app`，
    连带执行 `app.config.Settings()`，把那个键当未知字段抛
    `ValidationError: platform_version Extra inputs are not permitted`——
    一个「写一行版本号」的 CLI 被整条服务端配置链拖死，升级脚本在最后一步崩掉。

    断言方式：子在干净解释器里导入 versionstate 并检查 `app.config` 未被加载。
    """
    import subprocess
    import sys

    root = Path(__file__).resolve().parent.parent
    probe = (
        "import sys; import app.updater.versionstate; "
        "print('app.config' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False", (
        "导入 app.updater.versionstate 把 app.config 一起拉起来了；"
        "部署目录下的 .env 会让 Settings() 抛 ValidationError，CLI pin 必崩"
    )
    # 顺带证明真正的写盘仍然可用（不是靠"什么都没做"过的测试）。
    versionstate.write_pinned_version(tmp_path / ".env", "v1.0.18")


def test_write_keeps_owner_and_mode_of_existing_env(tmp_path):
    """pin 不能把宿主用户的 .env 换成 root:600。

    回归背景：边车以 root 运行，目录挂载后 pin 走「临时文件 + rename」，新 inode
    的属主/权限取进程默认。2026-11-16 本机 E2E 实测升级成功后 `.env` 变成
    `-rw------- root root`，宿主用户与 `docker compose` 随即 `permission denied`。
    """
    import os as _os

    env = tmp_path / ".env"
    env.write_text("PLATFORM_VERSION=v1.0.0\nPLATFORM_PORT=9100\n", encoding="utf-8")
    _os.chmod(env, 0o644)
    before = env.stat()

    versionstate.write_pinned_version(env, "v1.0.1")

    after = env.stat()
    assert versionstate.read_pinned_version(env) == "v1.0.1"
    assert (after.st_uid, after.st_gid) == (before.st_uid, before.st_gid)
    assert after.st_mode & 0o777 == 0o644


def test_write_falls_back_when_target_is_bind_mount(tmp_path, monkeypatch):
    """`.env` 是单文件 bind mount 时 rename 会 EBUSY，必须退回原地写。

    回归背景：在飞牛 NAS（ZFS）上实测，`os.replace(tmp, '/compose/.env')` 抛
    `[Errno 16] Device or resource busy`——compose 把宿主 .env 以单文件方式挂进
    updater 容器，rename 跨不过挂载点。若不兜底，网页升级会在最后一步"记录版本"
    失败并触发回滚，用户看到升级失败。
    """
    import errno
    import os as _os

    env = tmp_path / ".env"
    env.write_text("PLATFORM_VERSION=v1.0.0\nPLATFORM_PORT=9100\n", encoding="utf-8")

    real_replace = _os.replace

    def fake_replace(src, dst):
        # 只对真正的目标 .env 模拟 EBUSY；清理临时文件时的 replace 不拦。
        if str(dst).endswith(".env"):
            raise OSError(errno.EBUSY, "Device or resource busy", str(dst))
        return real_replace(src, dst)

    monkeypatch.setattr(versionstate.os, "replace", fake_replace)
    versionstate.write_pinned_version(env, "v1.0.1")

    assert versionstate.read_pinned_version(env) == "v1.0.1"
    assert "PLATFORM_PORT=9100" in env.read_text(encoding="utf-8")
    # 兜底路径也不能残留临时文件
    leftovers = [p.name for p in tmp_path.iterdir() if p.name != ".env"]
    assert leftovers == [], f"残留临时文件：{leftovers}"

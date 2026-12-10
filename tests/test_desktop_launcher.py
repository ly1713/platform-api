"""桌面启动器回归：绿色包「双击就能用」的地基。

这里的每一条都对应一类真实故障——它们共同的特征是**用户看不到任何线索**：
双击后窗口一闪而过、数据凭空消失、程序永远连不上后端。所以启动器里
"多做一步"的地方（提前生成密钥、先等健康检查再开浏览器、绑回环地址）
都必须钉死，不能因为"看起来多余"被后来的人删掉。
"""

import base64
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app import desktop


# ------------------------------------------------------------------ 数据目录


def test_desktop_data_dir_is_explicit_and_before_config(tmp_path, monkeypatch):
    """启动器必须**显式**把数据目录写进环境，且在导入 config 之前。

    ``settings`` 是模块级单例：一旦 ``app.config`` 被导入，数据目录就定型了，
    之后再改环境变量无效。启动器若忘了做这一步，绿色包会去写安装目录
    （Program Files / .app 内），表现为"数据莫名消失"或直接启动失败。
    """
    target = tmp_path / "chosen-data"
    monkeypatch.setenv("PLATFORM_DATA_DIR", str(target))

    assert desktop.bootstrap_data_dir() == target


def test_portable_data_dir_is_under_user_home():
    """数据目录必须落在用户目录，不能是安装目录。"""
    from app.config import portable_data_dir

    portable = portable_data_dir()

    assert portable.is_relative_to(Path.home()), f"数据目录不在用户主目录下: {portable}"


def test_writable_dir_detection_is_real(tmp_path):
    """可写判断必须真的写文件。

    ``os.access(W_OK)`` 在 Windows 上对 ACL 与 UAC 虚拟化不敏感，会给出
    "可写"的假答案，然后真正写 secret.key 时才失败。
    """
    from app.config import is_writable_dir

    ok = tmp_path / "ok"
    assert is_writable_dir(ok)
    assert (ok / ".write-probe").exists() is False  # 探针必须清掉

    blocked = tmp_path / "blocked-file"
    blocked.write_text("x")
    # 传入一个「父路径是文件」的目录：必然建不出来
    assert is_writable_dir(blocked / "sub") is False


# -------------------------------------------------------------------- 密钥


def test_secret_key_is_created_before_migration(tmp_path):
    """密钥必须在 alembic 之前生成，否则迁移 0018 直接拒绝建库。

    0018 走的是 ``key_is_configured()``（**不**触发自动生成），目的是防止
    覆盖已有凭证的解密能力。启动器若不先铺好密钥，用户第一次启动就会看到
    "模型接入迁移需要 PLATFORM_CREDENTIAL_ENC_KEY"，完全不知道该怎么办。
    """
    key_file = desktop.ensure_secret_key(tmp_path)

    assert key_file.exists()
    assert key_file.parent == tmp_path
    raw = base64.b64decode(key_file.read_text().strip())
    assert len(raw) == 32, "必须是 AES-256 的 32 字节密钥"


def test_secret_key_is_never_overwritten(tmp_path):
    """已有密钥绝不能被覆盖——它是解密存量 Cookie / API Key 的唯一钥匙。"""
    key_file = desktop.ensure_secret_key(tmp_path)
    original = key_file.read_text()

    again = desktop.ensure_secret_key(tmp_path)

    assert again == key_file
    assert again.read_text() == original


def test_generated_key_satisfies_migration_requirement(tmp_path, monkeypatch):
    """启动器生成的密钥要能被 0018 的判据认可（端到端验证约定一致）。"""
    from app.config import settings
    from app.core.crypto import key_is_configured

    desktop.ensure_secret_key(tmp_path)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "credential_enc_key", "")
    monkeypatch.setattr(settings, "credential_key_file", None)

    assert key_is_configured() is True


# ------------------------------------------------------------------ 数据库


def test_desktop_database_is_sqlite_in_data_dir(tmp_path):
    """桌面版数据库固定是数据目录下的 SQLite 文件，且不看 PLATFORM_DATABASE_URL。

    一个残留的旧环境变量会把用户悄悄连到别的库上，数据"凭空消失"且极难排查。
    """
    url = desktop.resolve_database_url(tmp_path)

    assert url.startswith("sqlite:///")
    assert url.endswith("platform.db")
    assert str(tmp_path) in url


def test_migration_needed_for_missing_database(tmp_path):
    from app.core.version import db_head

    db_file = tmp_path / "platform.db"
    url = f"sqlite:///{db_file.as_posix()}"

    assert desktop.database_needs_migration(url) is True

    # 库存在且版本等于 head → 不需要再迁移（避免每次启动都付 alembic 开销）
    import sqlite3

    conn = sqlite3.connect(db_file)
    try:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32))")
        conn.execute("INSERT INTO alembic_version VALUES (?)", (db_head(),))
        conn.commit()
    finally:
        conn.close()

    assert desktop.database_needs_migration(url) is False


def test_migration_needed_when_version_is_behind(tmp_path):
    """版本落后时必须触发迁移——这正是"升级到新版后库结构没跟着变"的防线。"""
    import sqlite3

    db_file = tmp_path / "platform.db"
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32))")
        conn.execute("INSERT INTO alembic_version VALUES ('0001')")
        conn.commit()
    finally:
        conn.close()

    assert desktop.database_needs_migration(f"sqlite:///{db_file.as_posix()}") is True


# -------------------------------------------------------------------- 端口


def test_port_is_loopback_only(tmp_path):
    """监听地址必须是回环地址。

    桌面版没有账号体系（单机单用户）。绑 0.0.0.0 等于把用户的抖音 Cookie、
    素材库和本机文件暴露给同一局域网内的任何人。
    """
    assert desktop.LOOPBACK_HOST == "127.0.0.1"


def test_port_selection_falls_back_when_preferred_busy():
    """首选端口被占用时要能换一个，而不是报错让用户自己想。"""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
        busy.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        taken = busy.getsockname()[1]

        port = desktop.pick_port(taken)

        assert port != taken
        assert port > 0


# ---------------------------------------------------------------- 子进程环境


def test_desktop_exports_sqlite_url_before_any_config_import(tmp_path, monkeypatch):
    """启动器必须在导入 app.config 之前把 SQLite 地址写进环境。

    回归背景（2026-12-10，M1 真机解压绿色包双击 start.command）：
    `run_migrations()` 会 import `app.models` → `app.db`，而 `app.db` 在**模块
    顶层**就 `make_engine(settings.resolved_database_url)`。`settings` 是模块级
    单例，此时环境里若没有 PLATFORM_DATABASE_URL，它就定型为默认的 PostgreSQL
    地址，桌面版随即
    `ModuleNotFoundError: No module named 'psycopg2'`——桌面版只用 SQLite，
    根本没装 psycopg2，于是「双击没反应」。
    `child_env()` 也设置这个变量，但那只管子进程，救不了父进程里的迁移。
    """
    # 顺序契约：把 SQLite 地址写进环境，必须早于**任何** app.config 导入。
    # 只把导入挪进函数还不够——bootstrap_data_dir() 自己只要 import app.config
    # （哪怕只是拿 portable_data_dir 这种纯路径函数），settings 就在那一刻定型。
    # 所以这三个路径工具必须在叶子模块 app/core/paths.py 里，桌面启动器全程
    # 不许碰 app.config。
    #
    # 用 AST 而不是文本查找：注释和 docstring 里到处都在说 "app.config"，
    # 文本匹配会被说明文字误伤（实测）。
    import ast

    tree = ast.parse(Path(desktop.__file__).read_text(encoding="utf-8"))
    imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("app.config")
    ]
    imports += [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        and any((alias.name or "").startswith("app.config") for alias in node.names)
    ]
    pins = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "_pin_sqlite_database_url"
    ]

    assert pins, "启动器必须调用 _pin_sqlite_database_url"
    if imports:  # 当前实现一次都不导入 config，这是最安全的形态
        assert max(pin.lineno for pin in pins) < min(node.lineno for node in imports), (
            "写 SQLite 地址必须早于任何 app.config 导入"
        )
    # 路径工具必须来自叶子模块，不能从 config 借。
    path_imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "") == "app.core.paths"
    ]
    assert path_imports, "数据目录工具应从 app.core.paths 导入（它不 import config）"

    # 行为验证：真的调用一次，环境里必须出现 SQLite 地址而不是默认 PG。
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("PLATFORM_DATA_DIR", str(data_dir))
    monkeypatch.delenv("PLATFORM_DATABASE_URL", raising=False)
    desktop.bootstrap_data_dir()
    pinned = os.environ["PLATFORM_DATABASE_URL"]
    assert pinned.startswith("sqlite:///"), pinned
    assert "psycopg2" not in pinned
    assert pinned.endswith("platform.db")


def test_child_env_pins_the_same_database_and_data_dir(tmp_path):
    """子进程必须拿到与父进程完全一致的配置。

    任何一项不一致都会让 api / worker 连到不同的库或数据目录，表现为
    "任务永远 pending"或"登录态莫名丢失"——这类问题几乎无法靠日志定位。
    """
    data_dir = tmp_path / "data"
    url = desktop.resolve_database_url(data_dir)

    env = desktop.child_env(data_dir=data_dir, database_url=url, port=9123)

    assert env["PLATFORM_DATA_DIR"] == str(data_dir)
    assert env["PLATFORM_DATABASE_URL"] == url
    assert env["PLATFORM_PORT"] == "9123"
    assert env["PLATFORM_HOST"] == "127.0.0.1"
    assert env["PLATFORM_SERVE_FRONTEND"] == "true"
    # 建表交给启动器的 alembic，避免 create_all 与迁移链竞争
    assert env["PLATFORM_AUTO_CREATE_TABLES"] == "false"
    # 桌面版没有 updater 边车，留空避免前端显示一个点了必然失败的按钮
    assert env["PLATFORM_UPDATER_URL"] == ""


# ------------------------------------------------------------------ 启动脚本


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def test_windows_launcher_is_crlf_and_bom_free():
    """start.bat 必须是 **CRLF + 无 BOM**。

    - LF 行尾：cmd.exe 在 ``if`` 块里会解析出诡异错误。
    - UTF-8 BOM：cmd 会把第一行读坏，表现为"双击后窗口闪一下就没了"。
    这两点在 Linux 上编辑时极易被无意破坏，所以用测试守住。
    """
    raw = (_repo_root() / "start.bat").read_bytes()

    assert not raw.startswith(b"\xef\xbb\xbf"), "start.bat 不能带 UTF-8 BOM"
    assert b"\r\n" in raw, "start.bat 必须使用 CRLF 行尾"
    assert raw.count(b"\n") == raw.count(b"\r\n"), "start.bat 里不能有裸 LF"


def test_windows_launcher_pauses_on_failure():
    """出错时必须 pause，否则双击启动的窗口会立刻关闭，用户连报错都看不到。"""
    text = (_repo_root() / "start.bat").read_text(encoding="utf-8")

    assert "pause" in text.lower()
    assert "app.desktop" in text


def test_macos_launcher_is_executable_and_syntax_valid():
    """start.command 必须可执行，且语法正确（双击后没反应最常见的原因就是丢了 +x）。"""
    path = _repo_root() / "start.command"

    assert path.is_file()
    assert os.access(path, os.X_OK), "start.command 丢了可执行位，双击会没反应"

    result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_macos_launcher_restores_own_exec_bit():
    """脚本要自己 chmod +x —— 压缩包/网盘传输后权限经常丢失。"""
    text = (_repo_root() / "start.command").read_text(encoding="utf-8")

    assert "chmod +x" in text


@pytest.mark.parametrize("script", ["start.bat", "start.command"])
def test_launcher_scripts_launch_desktop_module(script):
    """两个平台的启动脚本都必须落到同一个入口，避免双份逻辑漂移。"""
    raw = (_repo_root() / script).read_bytes().decode("utf-8", errors="replace")

    assert "app.desktop" in raw


# ------------------------------------------------------------- 打包脚本的防线
# 这三条都是"只有解压启动才会暴露、源码运行永远正常"的坑，用测试钉死。


def _bundle_script() -> str:
    return (_repo_root() / "scripts" / "build_desktop_bundle.sh").read_text(encoding="utf-8")


def test_bundle_script_never_deletes_dist_info():
    """打包不能删 *.dist-info。

    删了之后 APScheduler 找不到 "interval" 触发器，后端起不来：
    ``LookupError: No trigger by the name "interval" was found``。
    这个错误只有真正解压启动一次才会出现（实测踩过），所以必须静态守住。
    """
    import re

    body = _bundle_script()
    # 找出所有 find ... -name '*dist-info' ... -exec rm 形式的删除语句
    removals = re.findall(r"^.*-name '\*dist-info'.*-exec rm.*$", body, re.M)
    assert not removals, f"打包脚本仍在删 dist-info：{removals}"


def test_bundle_script_refuses_system_interpreter():
    """必须拒收 base_prefix 落在系统目录的解释器。

    ``.venv`` 完全可能是符号链接指向 /usr/bin/python3（本仓库就是），
    此时 base_prefix=/usr，打出来的包会把整个 /usr/lib 拷进去。
    实测：误用系统解释器时产出 7~12G。
    """
    body = _bundle_script()

    assert "base_prefix" in body
    for system_dir in ("/usr", "/opt/homebrew"):
        assert system_dir in body, f"缺少对系统目录 {system_dir} 的拒绝逻辑"


def test_bundle_script_has_size_guard():
    """体积熔断：正常 200~600MB，超过上限必须失败而不是产出巨包。"""
    body = _bundle_script()

    assert "RUNTIME_SIZE_MB" in body
    assert "1536" in body


def test_bundle_script_excludes_transcribe_by_default():
    """首发不含语音转写：打包默认必须排除转写依赖栈。

    打包机（开发者环境）通常装了 `.[transcribe]`，若不排除就会被打进包，
    能力探测报 available=true、前端不显示说明，用户点转录后本机开始下载
    模型、CPU 跑几分钟——与"首发不含、点了要有醒目说明"的产品决定相反。
    """
    body = _bundle_script()

    assert "EXCLUDE_TRANSCRIBE=1" in body, "转写依赖必须默认排除"
    assert "--with-transcribe" in body, "需要显式开关才能打含转写的包"
    for pkg in ("faster_whisper", "ctranslate2"):
        assert pkg in body, f"排除清单里缺少 {pkg}"


def test_sigterm_triggers_cleanup_not_silent_death():
    """SIGTERM 必须走收尾逻辑，不能直接杀死进程。

    实测踩过：收到 SIGTERM 时 Python 默认立即终止，``finally: _terminate()``
    被整段跳过 → api 与 worker 变成孤儿，继续占端口、继续下载。用户看到
    "关掉程序后它还在跑，重启又说端口被占"。

    这不是边角场景：关闭终端窗口、系统关机/注销、任务管理器结束任务、
    systemd/docker 停止服务，发的都是 SIGTERM。只有 SIGINT(Ctrl+C) 因为
    Python 内建 KeyboardInterrupt 才恰好没事。
    """
    source = Path(desktop.__file__).read_text(encoding="utf-8")

    assert "_install_terminate_handler" in source
    assert "SIGTERM" in source
    # 处理器必须抛 KeyboardInterrupt，才能让 finally 生效
    assert "raise KeyboardInterrupt" in source
    # 并且必须在启动主流程之前安装
    assert source.index("_install_terminate_handler()") < source.index(
        "start_desktop(open_browser="
    )

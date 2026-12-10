"""桌面版启动器：绿色包里双击 start.bat / start.command 后真正跑起来的入口。

绿色包的形态是「本地后端 + 系统浏览器」：内置一份 Python 解释器与已装依赖，
启动后只在本机回环地址提供 HTTP 服务，用户用自己的浏览器访问。进程模型与
Docker 部署保持一致——**api 进程 + worker 进程**，两者共用同一个 SQLite 库。

为什么不是单进程跑两个线程：worker 里的下载/转录/探测都是重活，且历史上
一条任务卡住会拖垮整个进程；分成两个进程后 api 始终能响应（用户至少看得到
"任务在跑"），worker 崩了也只是任务不推进。Docker 部署早就是这个结构，桌面版
沿用可以让两条路径共享同一套已验证的并发语义（见 app/db.py 顶部注释）。

启动顺序是有讲究的，不能省：
  1. 建数据目录 + 生成 secret.key —— 必须**在 alembic 之前**。迁移 0018 要求
     加密子系统已就绪且拒绝自动生成新密钥（防止覆盖已有凭证的解密能力），
     没有它 `alembic upgrade head` 会直接报错，用户看到的就是"双击了没反应"。
  2. alembic upgrade head —— 首次建库即全量 schema，之后每次启动都是幂等空操作。
     比 create_all 更值：用户升级到含新迁移的新版本时，这条路径顺带把库升上去。
  3. 起 api，等到健康检查通过 —— 否则浏览器会在服务还没监听时打开，
     用户看到 ERR_CONNECTION_REFUSED 并以为程序坏了。
  4. 起 worker。
  5. 开浏览器。
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

logger = logging.getLogger("platform.desktop")

APP_NAME = "星采工作台"
# 只监听回环地址，绝不用 0.0.0.0。
# 桌面版没有账号体系（单机单用户），绑到 0.0.0.0 等于把用户的抖音 Cookie、
# 素材库和本机文件暴露给同一局域网内的任何人。
LOOPBACK_HOST = "127.0.0.1"
DEFAULT_PORT = 9100
# 首次启动要跑 36 条迁移，低配机器 + 杀毒软件实时扫描下 30 秒不够。
MIGRATION_TIMEOUT_SECONDS = 300
# 健康检查总等待时长：api 启动要初始化数据库、注册路由、预热存储索引。
HEALTH_TIMEOUT_SECONDS = 120

_REQUIRED_MODULES = ("uvicorn", "fastapi", "sqlalchemy", "alembic", "cryptography")


# --------------------------------------------------------------- 环境与自检


def app_root() -> Path:
    """项目根（含 alembic.ini）。绿色包里就是解压出来的目录。"""
    return Path(__file__).resolve().parent.parent


def ensure_runtime_dependencies() -> None:
    """启动前先确认关键依赖真的能 import，否则给出可读的说明。

    漏装依赖时若直接往下跑，用户看到的会是 Alembic 或 uvicorn 的裸 Traceback
    （`ModuleNotFoundError: No module named 'uvicorn'`），完全不知道该怎么办。
    这里在最早的位置拦一道，把「装错了包 / 杀软删了文件」翻译成人话。
    """
    missing = []
    for name in _REQUIRED_MODULES:
        try:
            __import__(name)
        except ImportError:
            missing.append(name)
    if not missing:
        return

    lines = [
        f"{APP_NAME} 启动失败：缺少运行依赖 {', '.join(missing)}。",
        "",
        "可能原因：",
        "  1) 解压不完整（常见于压缩软件只解出部分文件）；",
        "  2) 杀毒软件把 python 目录里的文件隔离了；",
        "  3) 手动把程序目录里的文件挪走了。",
        "",
        "处理办法：重新完整解压一次发布包，并让杀毒软件信任程序目录。",
        f"若问题依旧，请把这段文字发给维护者。程序目录：{app_root()}",
        f"Python：{sys.executable}",
    ]
    _fail("\n".join(lines))


def _fail(message: str) -> None:
    """打印可读错误、落盘、弹窗，然后退出。

    三个通道都要走，因为桌面版可能根本没有终端（双击启动、窗口被用户关掉）：
    stderr 给命令行用户，startup-error.log 给事后排查，弹窗保证"至少被看见一次"。
    """
    print(message, file=sys.stderr)
    log_path: Path | None = None
    try:
        candidate = _data_dir_for_errors() / "startup-error.log"
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text(message + "\n", encoding="utf-8")
        log_path = candidate
    except Exception:  # noqa: BLE001 错误上报本身绝不能抛异常，否则用户什么都看不到
        log_path = None
    _show_error_dialog(message)
    if log_path is not None:
        print(f"\n已保存错误详情：{log_path}", file=sys.stderr)
        # 用户被要求"把日志发给维护者"，但多数人不知道 %LOCALAPPDATA% 在哪。
        # 直接把窗口打开到那个目录，他才知道该拖哪个文件。仅 Windows/macOS 尝试，
        # Linux 上桌面环境差异太大，只在终端里给路径。
        if sys.platform in ("win32", "darwin"):
            open_data_dir(log_path.parent)
    raise SystemExit(1)


def _data_dir_for_errors() -> Path:
    """只求一个能写字的地方。

    刻意不 import app.config：``_fail`` 会在"依赖都没装好"这种最早期阶段被调用，
    那时 import config 很可能也失败，错误处理本身再抛异常等于用户什么提示都拿不到。
    这里只依赖标准库。
    """
    for candidate in (
        os.environ.get("PLATFORM_DATA_DIR"),
        str(Path.home() / ".xingcai"),
        str(Path.home()),
    ):
        if not candidate:
            continue
        path = Path(candidate)
        try:
            path.mkdir(parents=True, exist_ok=True)
            return path
        except OSError:
            continue
    # 连主目录都写不了：返回一个必然会让上层 try/except 吞掉的位置
    return Path(os.devnull).parent


def bootstrap_data_dir() -> Path:
    """决定并**固定**数据目录，必须在任何 ``app.config`` 导入之前调用。

    为什么要在导入前定：``settings`` 是模块级单例，一旦 ``app.config`` 被导入就
    定型了；之后再改环境变量不会生效（这个坑在测试里踩过——子进程静默连到了
    另一个库）。所以桌面版的入口第一件事就是把 PLATFORM_DATA_DIR 写进环境。

    桌面版不用仓库旁 data/：安装目录可能是只读的（macOS .app、Program Files），
    也常被用户随手删掉。数据放系统约定的用户目录，卸载/覆盖安装都不会丢。
    """
    explicit = (os.environ.get("PLATFORM_DATA_DIR") or "").strip()
    if explicit:
        chosen = Path(explicit)
        os.environ["PLATFORM_DATA_DIR"] = str(chosen)
        _pin_sqlite_database_url(chosen)
        return chosen

    # 必须从 app/core/paths.py 拿，**不能** from app.config：那样会在
    # ``_pin_sqlite_database_url()`` 之前把 config 导进来，模块级 ``settings``
    # 定型成默认 PostgreSQL 地址（见下面 _pin_sqlite_database_url 的注释）。
    from app.core.paths import is_writable_dir, portable_data_dir, source_data_dir

    portable = portable_data_dir()
    if is_writable_dir(portable):
        chosen = portable
    elif is_writable_dir(source_data_dir()):
        # 用户目录写不进去（企业策略、只读重定向盘）：退回程序目录。
        # 位置不常规，但启动器会把真实路径打印出来，用户至少能用。
        chosen = source_data_dir()
    else:
        chosen = portable

    os.environ["PLATFORM_DATA_DIR"] = str(chosen)
    _pin_sqlite_database_url(chosen)
    return chosen


def _pin_sqlite_database_url(data_dir: Path) -> None:
    """把桌面版固定的 SQLite 地址写进环境。

    必须早到「**第一次**导入 app.config 之前」——不能只放在 ``start_desktop``
    里 ``run_migrations()`` 之前。因为 ``bootstrap_data_dir()`` 自己也要选目录，
    一旦它顺手 ``from app.config import ...``（哪怕只是拿 ``portable_data_dir``
    这种纯路径函数），模块级 ``settings`` 就在那一刻定型了：
    ``Settings()`` 读不到 PLATFORM_DATABASE_URL 就回落到**默认 PostgreSQL 地址**，
    随后 ``run_migrations()`` → ``app.models`` → ``app.db`` 在模块顶层
    ``make_engine(settings.resolved_database_url)``，直接
    ``ModuleNotFoundError: No module named 'psycopg2'``。

    2026-12-10 在 M1 上解压绿色包双击 ``start.command`` 实测复现：桌面版只用
    SQLite、根本不装 psycopg2，却因为这一次定型在建库第一步就死了，且四个
    "正常"步骤之后才失败。``child_env()`` 也设这个变量，但那只管子进程，
    救不了父进程里已经定型的 ``settings``。所以路径工具住在叶子模块
    ``app/core/paths.py``，本函数只依赖它。
    """
    os.environ["PLATFORM_DATABASE_URL"] = resolve_database_url(data_dir)


def _show_error_dialog(message: str) -> None:
    """尽力弹一个窗口。没有 GUI 环境就静默跳过（终端里已经有输出了）。"""
    try:
        import tkinter
        from tkinter import messagebox

        root = tkinter.Tk()
        root.withdraw()
        messagebox.showerror(f"{APP_NAME} 启动失败", message)
        root.destroy()
    except Exception:  # noqa: BLE001 - 弹窗是尽力而为，失败不影响主流程
        pass


def open_data_dir(path: Path) -> None:
    """用系统文件管理器打开数据目录。

    启动失败时调用：用户被要求"把日志发给维护者"，但多数人不知道 %LOCALAPPDATA%
    在哪。直接把窗口打开到那个目录，他才知道该拖哪个文件。
    """
    try:
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.run(["open", str(path)], check=False)
        else:
            subprocess.run(["xdg-open", str(path)], check=False)
    except Exception:  # noqa: BLE001 - 打不开目录不是致命错误
        logger.warning("无法打开路径：%s", path)


# ----------------------------------------------------------------- 首次引导


def resolve_database_url(data_dir: Path) -> str:
    """桌面版数据库固定为数据目录下的 SQLite 文件。

    这里**不读** PLATFORM_DATABASE_URL：桌面用户不会去设环境变量，而一个残留的
    旧环境变量会把他们悄悄连到别的库上（排查过：子进程连到了开发机的 PostgreSQL，
    数据"凭空消失"）。绿色包的数据位置必须是可预期的。

    注意方向是单向的：**不读**它来决定库，但调用方必须把本函数的结果**写回**
    环境（见 `start_desktop`），否则模块级 `settings` 会定型成默认的 PostgreSQL。
    """

    return f"sqlite:///{(data_dir / 'platform.db').as_posix()}"


def ensure_secret_key(data_dir: Path) -> Path:
    """确保 data_dir/secret.key 存在。

    必须跑在 alembic 之前：迁移 0018 要求密钥已就绪，且它走的是
    ``key_is_configured()``（不触发自动生成），没有文件就直接报错。
    已存在则原样保留——它是解密已存凭证的唯一钥匙，覆盖等于让用户的
    所有 Cookie / API Key 失效。
    """
    key_file = data_dir / "secret.key"
    if key_file.exists():
        return key_file
    data_dir.mkdir(parents=True, exist_ok=True)
    key_file.write_text(base64.b64encode(secrets.token_bytes(32)).decode(), encoding="utf-8")
    try:
        os.chmod(key_file, 0o600)
    except OSError:  # Windows 上 chmod 语义有限，失败不影响功能
        pass
    logger.info("已生成加密密钥：%s", key_file)
    return key_file


def run_migrations(database_url: str) -> None:
    """执行 alembic upgrade head（幂等）。

    直接用 alembic 的编程接口而不是 subprocess：绿色包里没有配好 PATH 的
    alembic 命令，且同进程内能拿到准确的异常信息。
    """
    from alembic import command

    from app.core.alembic_config import make_config
    from app.core.version import db_head

    cfg = make_config(app_root(), database_url)
    command.upgrade(cfg, "head")
    logger.info("数据库已就绪（head=%s）", db_head())


def database_needs_migration(database_url: str) -> bool:
    """判断是否需要跑迁移，避免每次启动都付一次 alembic 的启动开销。"""
    from app.core.version import db_head

    db_file = Path(database_url.removeprefix("sqlite:///"))
    if not db_file.exists():
        return True

    import sqlite3

    try:
        conn = sqlite3.connect(db_file)
        try:
            row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        # 库存在但没有 alembic_version（旧版 create_all 建的库）：仍然让 alembic 跑，
        # 它会依据版本门禁给出明确处理，不要在这里猜。
        return True
    return (row[0] if row else None) != db_head()


# --------------------------------------------------------------- 进程与端口


def pick_port(preferred: int = DEFAULT_PORT) -> int:
    """优先用 9100；被占用则让系统分配一个空闲端口。

    桌面用户的 9100 很可能被别的东西占着（或上一次没退干净）。与其报
    "端口被占用"让用户自己想，不如换一个——反正浏览器地址是启动器打开的，
    用户不需要记端口。为了让"重启后书签还能用"，仍优先 9100。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((LOOPBACK_HOST, preferred))
            return preferred
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK_HOST, 0))
        return sock.getsockname()[1]


def child_env(*, data_dir: Path, database_url: str, port: int) -> dict[str, str]:
    """构造子进程环境。

    子进程必须显式拿到与父进程**完全一致**的配置：任何一项不一致都会让
    api / worker 连到不同的库或不同的数据目录，表现为"任务永远 pending"
    或"登录态莫名丢失"。这里逐项写死，不依赖继承。
    """
    env = dict(os.environ)
    env.update(
        {
            "PLATFORM_DATA_DIR": str(data_dir),
            "PLATFORM_DATABASE_URL": database_url,
            "PLATFORM_HOST": LOOPBACK_HOST,
            "PLATFORM_PORT": str(port),
            # 桌面版由后端托管随包前端产物（绿色包里没有 Vite dev server）
            "PLATFORM_SERVE_FRONTEND": "true",
            # 建表交给启动器的 alembic upgrade，避免 create_all 与迁移链竞争
            "PLATFORM_AUTO_CREATE_TABLES": "false",
            "PLATFORM_AUTO_MIGRATE": "true",
            # 桌面版没有 updater 边车，明确留空：否则「版本与升级」页会显示
            # 一个点了必然失败的升级按钮。
            "PLATFORM_UPDATER_URL": "",
            "PLATFORM_UPDATER_TOKEN": "",
            # 让日志立刻落盘（无缓冲），崩溃时最后几行才不会丢
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return env


def _spawn(args: list[str], env: dict[str, str], log_path: Path) -> subprocess.Popen:
    """拉起一个子进程，stdout/stderr 全部落到日志文件。

    桌面版没有终端可看，日志文件是事后排障的唯一依据，所以两个流都接住，
    并且用行缓冲写入。
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(log_path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115 - 生命周期同进程
    handle.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} 启动 {args[-1]} =====\n")
    creationflags = 0
    if sys.platform == "win32":
        # 独立进程组：用户关掉启动器窗口时子进程不被一起打断，由 stop 信号收尾。
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    return subprocess.Popen(
        args,
        cwd=str(app_root()),
        env=env,
        stdout=handle,
        stderr=subprocess.STDOUT,
        creationflags=creationflags,
    )


def wait_for_health(port: int, timeout: float = HEALTH_TIMEOUT_SECONDS) -> bool:
    """等服务真正可用再开浏览器，避免用户看到连接被拒。"""
    url = f"http://{LOOPBACK_HOST}:{port}/api/system/version"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:  # noqa: S310 - 固定回环地址
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8"))
                    logger.info(
                        "后端就绪：版本 %s，数据库 %s",
                        payload.get("app_version"),
                        "已同步" if payload.get("db_in_sync") else "待升级",
                    )
                    return True
        except (urllib.error.URLError, OSError, json.JSONDecodeError, TimeoutError):
            time.sleep(0.5)
    return False


def tail_log_for_errors(log_paths: list[Path], lines: int = 25) -> str:
    """健康检查失败时，把日志尾部摘出来给用户看。

    只说"启动超时"等于把用户扔进交互黑洞；带上真实报错他至少能复制出来。
    """
    chunks = []
    for path in log_paths:
        if not path.is_file():
            continue
        try:
            tail = path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
        except OSError:
            continue
        if tail:
            chunks.append(f"--- {path.name} ---\n" + "\n".join(tail))
    return "\n\n".join(chunks)


# --------------------------------------------------------------------- 主流程


def start_desktop(*, open_browser: bool = True) -> int:
    """启动桌面版，阻塞到退出。返回进程退出码。"""
    # 输出重定向到文件（start.bat 之外的自动化场景）时 print 默认块缓冲，
    # 启动过程中的提示会全部滞留在缓冲区，用户/日志里看到的是"什么都没打印"。
    # 行缓冲让每一步都立刻可见，也保证崩溃时最后一行不丢。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True, encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(line_buffering=True, encoding="utf-8", errors="replace")

    ensure_runtime_dependencies()

    # 必须先定数据目录再导入 config（settings 是模块级单例，导入即定型）
    data_dir = bootstrap_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    log_dir = data_dir / "logs"

    # 库地址已由 bootstrap_data_dir() → _pin_sqlite_database_url() 在
    # **第一次导入 app.config 之前**写进环境（见那里的长注释：放晚会
    # 定型成默认 PostgreSQL，桌面版随即缺 psycopg2 而起不来）。
    database_url = resolve_database_url(data_dir)
    ensure_secret_key(data_dir)

    # 只在本机控制台要 INFO 级别；子进程日志已单独落文件
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    print(f"{APP_NAME} 正在启动…")
    print(f"  数据目录：{data_dir}")
    print(f"  数据库：  {data_dir / 'platform.db'}")

    if database_needs_migration(database_url):
        print("  首次启动 / 版本升级：正在初始化数据库（可能需要几十秒）…")
        try:
            run_migrations(database_url)
        except Exception as exc:  # noqa: BLE001 建库失败必须给出可读说明
            _fail(
                f"{APP_NAME} 启动失败：数据库初始化没有完成。\n\n"
                f"错误信息：{exc}\n\n"
                f"数据目录：{data_dir}\n"
                "常见原因：数据目录没有写入权限、磁盘已满，或安全软件拦截了写文件。\n"
                "可以尝试：关闭安全软件后重启；或把程序换到有写入权限的目录重新解压。"
            )
    else:
        print("  数据库已是最新版本。")

    port = pick_port()
    env = child_env(data_dir=data_dir, database_url=database_url, port=port)
    api_log = log_dir / "api.log"
    worker_log = log_dir / "worker.log"

    api_proc = _spawn([sys.executable, "-m", "app.main"], env, api_log)
    processes = [api_proc]
    try:
        if not wait_for_health(port):
            detail = tail_log_for_errors([api_log])
            _fail(
                f"{APP_NAME} 启动失败：后端服务没有在规定时间内就绪。\n\n"
                f"日志位置：{api_log}\n\n"
                + (f"最近的日志：\n{detail}\n\n" if detail else "")
                + "可以先看看上面的报错；也可以把日志文件发给维护者。"
            )

        processes.append(_spawn([sys.executable, "-m", "app.workers.runner"], env, worker_log))

        url = f"http://{LOOPBACK_HOST}:{port}/"
        print(f"\n{APP_NAME} 已启动：{url}")
        print(f"  日志目录：{log_dir}")
        print("  关闭本窗口即退出（会先停止正在跑的任务）。")
        if open_browser:
            webbrowser.open(url)

        return _supervise(processes, log_dir=log_dir, env=env)
    finally:
        _terminate(processes)


def _supervise(
    processes: list[subprocess.Popen],
    *,
    log_dir: Path,
    env: dict[str, str],
) -> int:
    """守着子进程：api 挂了就整体退出，worker 挂了就报明白。

    这两个进程的失败含义完全不同：
      - **api 挂**：用户连页面都没有了，继续留着 worker 毫无意义 → 退出。
      - **worker 挂**：页面还能用（用户能看到任务卡住），但采集/下载全停。
        直接退出会让用户莫名其妙地被踢出界面，所以这里重试拉起一次，
        仍失败才停手并说明。
    """
    worker_restarted = False
    worker_abandoned = False
    while True:
        time.sleep(1.0)

        if processes[0].poll() is not None:
            print("后端服务已退出，正在关闭…", file=sys.stderr)
            detail = tail_log_for_errors([log_dir / "api.log"])
            if detail:
                print(detail, file=sys.stderr)
            return processes[0].returncode or 1

        if worker_abandoned or processes[1].poll() is None:
            continue

        if worker_restarted:
            # 不退出：用户还可能想导出数据、看已有素材，直接关掉页面体验更糟。
            # 但也不能无限重启（会变成疯狂的进程风暴），所以只提示一次然后停手。
            worker_abandoned = True
            print(
                "任务进程反复异常退出，已停止重试。页面仍可打开，但采集/下载不会运行。\n"
                f"请查看日志：{log_dir / 'worker.log'}",
                file=sys.stderr,
            )
            _show_error_dialog(
                "任务进程（worker）反复异常退出，采集与下载已停止。\n\n"
                f"页面仍可正常使用。日志：{log_dir / 'worker.log'}"
            )
            continue

        worker_restarted = True
        print("任务进程已退出，正在重启一次…", file=sys.stderr)
        processes[1] = _spawn([sys.executable, "-m", "app.workers.runner"], env, log_dir / "worker.log")


def _terminate(processes: list[subprocess.Popen], grace: float = 15.0) -> None:
    """优雅停止子进程：先发中断，超时才强杀。

    必须给 grace：worker 收到停止信号后会等当前任务收尾（见 app/workers/runner.py）。
    直接 kill 会留下"卡在 running"的任务，下次启动要等 30 分钟才被 janitor 回收，
    用户看到的是"有个任务永远转圈"。
    """
    for proc in processes:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
    deadline = time.monotonic() + grace
    for proc in processes:
        remaining = max(0.0, deadline - time.monotonic())
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            logger.warning("进程 %s 未在 %.0f 秒内退出，强制结束", proc.pid, grace)
            try:
                proc.kill()
            except OSError:
                pass


def _install_terminate_handler() -> None:
    """把 SIGTERM 翻译成 KeyboardInterrupt，让收尾逻辑真正执行。

    实测问题：收到 SIGTERM 时 Python 默认**立即终止进程**，``finally`` 不跑，
    ``_terminate()`` 里的子进程收尾被整段跳过 —— api 与 worker 变成孤儿进程，
    继续占着端口、继续下载。用户看到的是"关掉程序后它还在跑，重启又说端口被占"。

    这不是理论问题：关闭终端窗口、系统关机/注销、任务管理器"结束任务"、
    Docker/systemd 停止服务，发的都是 SIGTERM。SIGINT（Ctrl+C）因为有
    Python 内建的 KeyboardInterrupt 才恰好没事，不能只靠它。
    """
    def _handler(_signum, _frame):
        raise KeyboardInterrupt

    for sig_name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):
            # 非主线程注册信号会被拒；启动器在主线程，正常能成功。
            logger.warning("无法注册 %s 处理，进程异常终止时可能留下孤儿子进程", sig_name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} 桌面版启动器")
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="不自动打开浏览器（用于脚本/自动化验收）",
    )
    parser.add_argument(
        "--print-data-dir",
        action="store_true",
        help="只打印数据目录后退出（启动脚本用它决定日志落点）",
    )
    parser.add_argument(
        "--open-data-dir",
        action="store_true",
        help="打开数据目录后退出（备份/迁移数据时用）",
    )
    args = parser.parse_args(argv)

    if args.print_data_dir:
        print(bootstrap_data_dir())
        return 0

    if args.open_data_dir:
        path = bootstrap_data_dir()
        path.mkdir(parents=True, exist_ok=True)
        open_data_dir(path)
        return 0

    _install_terminate_handler()
    try:
        return start_desktop(open_browser=not args.no_browser)
    except KeyboardInterrupt:
        print("\n已停止。")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

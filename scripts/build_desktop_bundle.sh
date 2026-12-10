#!/usr/bin/env bash
# =============================================================================
#  构建「绿色包」分发包（Windows / macOS / Linux）
#
#  产物结构（解压即用，双击 start.bat 或 start.command）：
#    XingCai-<version>-<platform>/
#      start.bat / start.command      ← 用户双击这个
#      app/                            ← 后端代码（含 app/static 前端产物）
#      alembic/ alembic.ini            ← 迁移链（首次启动建库用）
#      python/runtime/                 ← **内置 Python 解释器 + 已装依赖**
#      README-启动说明.txt
#
#  为什么内置解释器而不是 PyInstaller 单文件：
#  1. 我们的依赖里有 playwright / faster-whisper 这类带原生扩展与数据文件的包，
#     PyInstaller 打包后经常在运行时才报找不到资源，且报错极难读懂。
#  2. 内置解释器保留标准库与 site-packages 的真实目录结构，"源码怎么跑，
#     打包后还怎么跑"，排查路径一致。
#  3. 用户可以自己 pip 装额外依赖（按需下载那部分功能需要）。
#
#  用法：
#    ./scripts/build_desktop_bundle.sh --platform linux-x64
#    ./scripts/build_desktop_bundle.sh --platform win-x64 --python /path/to/win/python
#    ./scripts/build_desktop_bundle.sh --platform mac-arm64 --python /path/to/mac/python
#
#  跨平台注意：内置运行时必须是**目标平台**的解释器。Linux 上无法凭空造出
#  Windows/macOS 运行时，所以交叉打包时要通过 --python 指定该平台的可重定位
#  解释器（python-build-standalone 的产物），本脚本负责验证它的架构是否匹配。
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PLATFORM=""
PYTHON_BIN="${PYTHON:-}"
OUTPUT_DIR="$ROOT/dist"
VERSION=""
SKIP_FRONTEND=0
KEEP_STAGE=0
# 首发**不含**语音转写（产品决定）。打包机若装了 transcribe extra（开发者常装），
# 它会被一并拷进包，导致能力探测报 available=true、前端不显示说明，
# 用户点了转写却在本机跑一个几分钟的模型 —— 与产品决定相反。
# 因此默认把这些可选重依赖排除，除非显式 --with-transcribe。
EXCLUDE_TRANSCRIBE=1

log()  { printf '\033[1;34m[build]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[warn ]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[error]\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
    sed -n '2,32p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0
}

while [ $# -gt 0 ]; do
    case "$1" in
        --platform)      PLATFORM="$2"; shift 2 ;;
        --python)        PYTHON_BIN="$2"; shift 2 ;;
        --output)        OUTPUT_DIR="$2"; shift 2 ;;
        --version)       VERSION="$2"; shift 2 ;;
        --skip-frontend) SKIP_FRONTEND=1; shift ;;
        --keep-stage)    KEEP_STAGE=1; shift ;;
        --with-transcribe) EXCLUDE_TRANSCRIBE=0; shift ;;
        -h|--help)       usage ;;
        *) die "未知参数：$1（用 --help 查看用法）" ;;
    esac
done

# ---------------------------------------------------------------- 参数校验

case "$PLATFORM" in
    linux-x64|win-x64|mac-x64|mac-arm64|linux-arm64) ;;
    "") die "必须用 --platform 指定目标平台：linux-x64|win-x64|mac-x64|mac-arm64|linux-arm64" ;;
    *)  die "不支持的平台：$PLATFORM" ;;
esac

if [ -z "$VERSION" ]; then
    VERSION="$(python3 - <<'PY'
import re, pathlib
text = pathlib.Path("pyproject.toml").read_text(encoding="utf-8")
m = re.search(r'^version\s*=\s*"([^"]+)"', text, re.M)
print(m.group(1) if m else "0.0.0")
PY
)"
fi

# 打包前必须已有前端产物，否则用户打开页面会是空的（后端托管 app/static）
if [ "$SKIP_FRONTEND" -eq 0 ] && [ ! -f "$ROOT/app/static/index.html" ]; then
    die "缺少前端产物 app/static/index.html。
请先构建：cd web && npm ci && npm run build:release
或用 --skip-frontend 显式跳过（仅用于调试，产物会打不开页面）。"
fi

STAGE="$OUTPUT_DIR/stage-$PLATFORM"
BUNDLE_NAME="XingCai-$VERSION-$PLATFORM"
FINAL="$OUTPUT_DIR/$BUNDLE_NAME"

log "目标平台：$PLATFORM    版本：$VERSION"
log "输出目录：$OUTPUT_DIR"

rm -rf "$STAGE" "$FINAL"
mkdir -p "$STAGE" "$OUTPUT_DIR"

# ---------------------------------------------------------------- 代码与迁移

log "复制后端代码与迁移链…"
# 只复制运行期必需的东西：tests/ web/ docs/ 等不进包（体积与整洁）
copy_tree() {
    local src="$1" dest="$2"
    [ -e "$src" ] || return 0
    mkdir -p "$(dirname "$dest")"
    cp -R "$src" "$dest"
}

copy_tree "$ROOT/app"        "$STAGE/app"
copy_tree "$ROOT/alembic"    "$STAGE/alembic"
copy_tree "$ROOT/alembic.ini" "$STAGE/alembic.ini"
copy_tree "$ROOT/pyproject.toml" "$STAGE/pyproject.toml"

# 清掉不该进包的东西：__pycache__ / 本地数据库 / 开发密钥
find "$STAGE/app" "$STAGE/alembic" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
find "$STAGE/app" "$STAGE/alembic" -name '*.pyc' -delete 2>/dev/null || true

# 关键安全检查：绝不能把开发机的密钥/数据库/Cookie 打进分发包
for forbidden in "app/../data/secret.key" "data/secret.key" "data/platform.db" ".env"; do
    if [ -e "$STAGE/$forbidden" ]; then
        die "分发包里出现了不该带的东西：${forbidden}（会泄露本机凭证）"
    fi
done

# ---------------------------------------------------------------- 内置运行时

log "准备内置 Python 运行时…"
RUNTIME_DEST="$STAGE/python/runtime"

if [ -z "$PYTHON_BIN" ]; then
    # 默认必须指向**真正的可重定位虚拟环境**，不能用 `command -v python3`：
    # 那可能命中系统 python（/usr），base_prefix 就是 /usr，会把整个 /usr/lib
    # （JVM、CUDA、固件…）打进包。实测踩过：产出 7~12G。
    #
    # 也不能无条件优先 $ROOT/.venv：本仓库的 .venv 就是个符号链接到
    # /usr/bin/python3.12 的"假环境"。所以逐个候选**实测** base_prefix，
    # 第一个不是系统目录的才用。
    for candidate in \
        "$ROOT/.venv/bin/python" \
        "$HOME/.venvs/platform-api/bin/python" \
        "$ROOT/.venv/bin/python3" \
        "$HOME/.venvs/platform-api/bin/python3"
    do
        [ -x "$candidate" ] || continue
        base="$( "$candidate" -c 'import os,sys; print(os.path.realpath(sys.base_prefix))' 2>/dev/null || true )"
        case "$base" in
            ""|/usr|/usr/local|/opt/homebrew|/opt/local) continue ;;
        esac
        PYTHON_BIN="$candidate"
        break
    done
    if [ -z "$PYTHON_BIN" ]; then
        die "找不到可用的可重定位 Python 环境。
现有候选要么不存在，要么是符号链接到系统解释器的"假虚拟环境"。
请创建一个真正的环境：
  uv python install 3.11 && uv venv --python 3.11 && uv sync
或显式指定：--python /path/to/python-build-standalone/bin/python3"
    fi
    warn "未指定 --python，使用：$PYTHON_BIN"
    warn "它只能打出**本机平台**的包。跨平台打包请用 --python 指定目标平台的可重定位解释器。"
fi

[ -x "$PYTHON_BIN" ] || die "--python 指向的解释器不可执行：$PYTHON_BIN"

# 校验解释器架构与目标平台一致，避免打出"能解压但一跑就报 Exec format error"的包
probe_python() { "$PYTHON_BIN" -c "$1" 2>/dev/null || true; }
PY_PLATFORM="$(probe_python 'import sys; print(sys.platform)')"
PY_MACHINE="$(probe_python 'import platform; print(platform.machine())')"
PY_VERSION="$(probe_python 'import sys; print("%d.%d" % sys.version_info[:2])')"

[ -n "$PY_VERSION" ] || die "无法执行 --python 指定的解释器（可能是跨平台二进制，本机跑不了）：$PYTHON_BIN"

case "$PLATFORM" in
    linux-*) want_platform="linux" ;;
    win-*)   want_platform="win32" ;;
    mac-*)   want_platform="darwin" ;;
esac
if [ "$PY_PLATFORM" != "$want_platform" ]; then
    die "解释器平台是 ${PY_PLATFORM}，但目标平台是 ${PLATFORM}（需要 ${want_platform}）。
跨平台打包请下载 python-build-standalone 对应平台的解释器，用 --python 指过来。"
fi

log "解释器：Python $PY_VERSION / $PY_PLATFORM / $PY_MACHINE"

# 拒收"假 venv"：一个 .venv 完全可能只是符号链接指向系统解释器
# （本仓库的 .venv/bin/python -> /usr/bin/python3.12 就是这种），此时
# base_prefix 是 /usr，打出来的包会把整个系统 lib 拷进去。
PY_BASE_REAL="$(probe_python 'import os,sys; print(os.path.realpath(sys.base_prefix))')"
case "$PY_BASE_REAL" in
    /usr|/usr/local|/opt/homebrew|/opt/local)
        die "解释器的 base_prefix 是系统目录（${PY_BASE_REAL}），不能用来打绿色包。
这通常说明 --python 指向的是一个"假虚拟环境"（符号链接到系统解释器）。
请改用可重定位解释器：
  - 用 uv 装一个：uv python install 3.11 && uv venv --python 3.11
  - 或下载 python-build-standalone 对应平台产物，用 --python 指过来
当前解释器：$PYTHON_BIN -> $(probe_python 'import os,sys;print(os.path.realpath(sys.executable))')"
        ;;
esac

# 复制解释器。只复制运行期需要的部分，测试/文档/头文件不进包。
mkdir -p "$RUNTIME_DEST"
# base_prefix = 干净解释器自身；prefix = 当前虚拟环境。
# 打包必须用前者，理由见 copy_runtime 里的注释（否则会把 /usr 整个打进去）。
PY_PREFIX="$(probe_python 'import sys; print(sys.base_prefix)')"
[ -n "$PY_PREFIX" ] && [ -d "$PY_PREFIX" ] || die "拿不到解释器的根目录（base_prefix）"
log "解释器根目录：${PY_PREFIX}（$(du -sh "$PY_PREFIX" 2>/dev/null | cut -f1)）"

copy_runtime() {
    local base_prefix="$1" dest="$2"

    # 只用 **base_prefix**（干净解释器），绝不用 sys.prefix。
    # 若宿主机跑的是系统 python（/usr），sys.prefix 就是 /usr —— 直接拷过去会把
    # 整个 /usr/lib（JVM、CUDA、固件、几十个 G）打进包。实测踩过：产出 12G。
    # base_prefix 才只是 Python 自身（约 100MB 量级）。
    local sp
    sp="$( "$PYTHON_BIN" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])' 2>/dev/null || true )"

    if [ -d "$base_prefix/bin" ]; then
        # POSIX 布局（Linux/macOS）：bin/python*、lib/pythonX.Y/ 与 lib/*.so
        mkdir -p "$dest/bin"
        for f in "$base_prefix"/bin/python*; do
            [ -e "$f" ] && cp -P "$f" "$dest/bin/" 2>/dev/null || true
        done
        # 只取 libpython 与标准库，不整目录无脑拷
        mkdir -p "$dest/lib"
        for so in "$base_prefix"/lib/libpython*; do
            [ -e "$so" ] && cp -P "$so" "$dest/lib/" 2>/dev/null || true
        done
        [ -d "$base_prefix/lib/python$PY_VERSION" ] && \
            cp -R "$base_prefix/lib/python$PY_VERSION" "$dest/lib/" 2>/dev/null || true
    elif [ -f "$base_prefix/python.exe" ]; then
        # Windows 布局：python.exe 在根，标准库在 Lib/，扩展在 DLLs/
        cp "$base_prefix/python.exe" "$dest/" 2>/dev/null || true
        for dll in python3*.dll python*.dll vcruntime*.dll; do
            [ -e "$base_prefix/$dll" ] && cp "$base_prefix/$dll" "$dest/" 2>/dev/null || true
        done
        [ -d "$base_prefix/DLLs" ] && cp -R "$base_prefix/DLLs" "$dest/" 2>/dev/null || true
        [ -d "$base_prefix/Lib" ] && cp -R "$base_prefix/Lib" "$dest/" 2>/dev/null || true
    else
        die "无法识别的解释器布局：${base_prefix}（既没有 bin/ 也没有 python.exe）"
    fi

    # 第三方依赖：只从 **venv 的 site-packages** 取（--python 指向的那套）。
    # 注意不能从 base_prefix 取——那是解释器自带的空 site-packages。
    if [ -n "$sp" ] && [ -d "$sp" ]; then
        local rel="${sp#"$base_prefix"/}"
        if [ "$rel" = "$sp" ]; then
            # site-packages 不在 base_prefix 下（典型情况：venv），单独放进去
            rel="lib/python$PY_VERSION/site-packages"
        fi
        mkdir -p "$dest/$rel"
        # 只排除字节码缓存。**绝不能删 *.dist-info**：很多库靠 entry_points.txt
        # 注册插件，删了之后运行期才报 LookupError。实测踩过：删掉 dist-info 后
        # APScheduler 找不到 "interval" 触发器，后端起不来——而这种错只有真正
        # 解压启动一次才会暴露，源码运行永远正常。
        ( cd "$sp" && tar -cf - \
            --exclude='__pycache__' --exclude='*.pyc' \
            . 2>/dev/null ) | ( cd "$dest/$rel" && tar -xf - 2>/dev/null ) || \
            cp -R "$sp/." "$dest/$rel/" 2>/dev/null || true
        log "已复制依赖：${rel}（$(du -sh "$dest/$rel" 2>/dev/null | cut -f1)）"

        if [ "$EXCLUDE_TRANSCRIBE" -eq 1 ]; then
            # 剔除语音转写栈（产品要求首发不含）。这里按包名/目录名移除，
            # 而不是靠 pip 重装：打包机环境各不相同，重装既慢又不确定。
            # 移完之后 app/core/runtime_capabilities.py 会如实报 available=false，
            # 前端据此弹出"为什么不能转 / 要补什么"的说明。
            local removed=0
            for pkg in faster_whisper ctranslate2 tokenizers onnxruntime av; do
                for path in "$dest/$rel/$pkg" "$dest/$rel/${pkg}"-*.dist-info; do
                    if [ -e "$path" ]; then
                        rm -rf "$path"
                        removed=$((removed + 1))
                    fi
                done
            done
            if [ "$removed" -gt 0 ]; then
                log "已排除语音转写依赖（首发不含，$removed 项）"
            fi
        fi
    else
        die "找不到 venv 的 site-packages（${sp}）：内置运行时不会有任何第三方依赖"
    fi
}

copy_runtime "$PY_PREFIX" "$RUNTIME_DEST"

# 体积熔断：绿色包正常在 200~600MB。超过 1.5G 几乎一定意味着把宿主机的
# 系统库/另一套环境打进来了（实测：误用 sys.prefix 时产出 12G）。宁可失败，
# 也不要让用户下一个 12G 的包、或者让 CI 卡在上传上。
RUNTIME_SIZE_MB="$(du -sm "$RUNTIME_DEST" 2>/dev/null | cut -f1)"
if [ -n "$RUNTIME_SIZE_MB" ] && [ "$RUNTIME_SIZE_MB" -gt 1536 ]; then
    die "内置运行时体积异常：${RUNTIME_SIZE_MB}MB（上限 1536MB）。
通常是把宿主机的系统库打进来了。请确认 --python 指向的是干净的、可重定位的
解释器（如 python-build-standalone），而不是系统 python（/usr）。"
fi

# 只剔除字节码缓存（会在首次 import 时自动重建，删了纯赚）。
#
# 刻意**不删** *.dist-info 与第三方库的 tests/：
#   - dist-info 里有 entry_points.txt，APScheduler 等库靠它注册插件，
#     删了之后运行期才报 `LookupError: No trigger by the name "interval"`，
#     而后端起不来——源码运行永远复现不了，只有解压启动才会暴露（实测踩过）。
#   - 少数库会从自身 tests/ 里 import 辅助模块，删了是随机的 ImportError。
# 这两块总共占不了多少体积，不值得拿"解压即用"去换。
find "$RUNTIME_DEST" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
find "$RUNTIME_DEST" -name '*.pyc' -delete 2>/dev/null || true

# ---------------------------------------------------------------- 启动脚本

log "放入启动脚本…"
cp "$ROOT/start.bat"     "$STAGE/start.bat"
cp "$ROOT/start.command" "$STAGE/start.command"
chmod +x "$STAGE/start.command"

# ---------------------------------------------------------------- 说明文档

log "生成启动说明…"
cat > "$STAGE/README-启动说明.txt" <<'TXT'
星采工作台 · 启动说明
====================================================

【怎么启动】
  Windows：双击 start.bat
  macOS  ：双击 start.command
           如果提示"无法打开，因为来自身份不明的开发者"，
           请右键点击 start.command → 选择「打开」→ 再点「打开」。
           或者：打开「系统设置 → 隐私与安全性」，在下方点「仍要打开」。

启动后会自动用你的默认浏览器打开工作台页面。
关闭启动器窗口即退出程序。

【数据存在哪里】
  你的数据（账号登录态、素材记录、数据库）不在这个程序目录里，
  而是存在系统的用户数据目录，重新解压/覆盖安装都不会丢：
    Windows：%LOCALAPPDATA%\XingCai
    macOS  ：~/Library/Application Support/XingCai
  想直接打开这个目录：在程序目录里运行
    python/runtime/python.exe -m app.desktop --open-data-dir     （Windows）
    ./python/runtime/bin/python3 -m app.desktop --open-data-dir  （macOS）

【出问题怎么办】
  1. 先看数据目录下 logs 里的 api.log / worker.log；
  2. 启动失败时数据目录下会有 startup-error.log；
  3. 把日志文件发给维护者即可。
  常见原因：
    - 解压不完整（压缩软件只解出一部分）→ 重新完整解压；
    - 杀毒软件拦截了 python 目录 → 把程序目录加入信任列表；
    - 端口 9100 被其他程序占用 → 程序会自动换端口，无需处理。

【备注】
  本程序只在你自己的电脑上运行，服务只监听 127.0.0.1，
  局域网内其他设备无法访问。
TXT

# ---------------------------------------------------------------- 压缩

log "打包…"
ARCHIVE_SUFFIX="tar.gz"
if [ "$want_platform" = "win32" ]; then
    ARCHIVE_SUFFIX="zip"
fi

cd "$OUTPUT_DIR"
mv "$STAGE" "$FINAL"
du -sh "$FINAL" || true

ARCHIVE="$OUTPUT_DIR/$BUNDLE_NAME.$ARCHIVE_SUFFIX"
rm -f "$ARCHIVE"
if [ "$ARCHIVE_SUFFIX" = "zip" ]; then
    if command -v zip >/dev/null 2>&1; then
        zip -qr "$ARCHIVE" "$BUNDLE_NAME"
    else
        warn "没有 zip 命令，Windows 包未压缩，直接分发目录 $FINAL"
        ARCHIVE=""
    fi
else
    tar -czf "$ARCHIVE" "$BUNDLE_NAME"
fi

if [ -n "$ARCHIVE" ]; then
    log "完成：$ARCHIVE"
    log "体积：$(du -h "$ARCHIVE" | cut -f1)"
else
    log "完成：${FINAL}（未压缩）"
fi

if [ "$KEEP_STAGE" -eq 0 ]; then
    : # 目录就是最终产物，不删
fi

cat <<EOF

下一步：
  1. 在目标系统上解压，双击 start.bat / start.command 验证一次真实启动；
  2. 确认数据目录生成在用户目录（不是程序目录）；
  3. 若内置运行时缺依赖，用 --python 指定已装好依赖的目标平台解释器重打。

EOF

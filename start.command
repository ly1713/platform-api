#!/bin/bash
# =============================================================================
#  星采工作台 - macOS 双击启动
#
#  设计约束：
#  1. 每次启动先把自己设为可执行。Git/压缩包传过来的文件会丢 +x 权限，双击后
#     macOS 提示"无法打开，因为它来自身份不明的开发者"或者干脆没反应 —— 用户
#     完全无从下手。chmod 自己这一下把最常见的那类"打不开"直接消掉。
#  2. 用脚本所在目录定位程序（不依赖当前工作目录）。双击时 cwd 是用户主目录。
#  3. 优先用随包 python/runtime/bin/python3（绿色包内置解释器），没有才回落系统
#     python3 —— 前者保证依赖一定齐。
#  4. 出错信息同时 print 和弹 AppleScript 对话框：从 Finder 双击时不会留下终端
#     窗口给用户看，只有弹窗才真的被看见。
# =============================================================================
set -u

SELF="$(cd "$(dirname "$0")" && pwd)"
APPDIR="$SELF"
cd "$APPDIR" || exit 1

# 恢复可执行位（压缩/传输后常丢）
chmod +x "$0" 2>/dev/null || true

alert() {
    local message="$1"
    printf '%s\n' "$message" >&2
    if command -v osascript >/dev/null 2>&1; then
        # 转义双引号与反斜杠，否则 AppleScript 会因字符串未闭合而静默失败
        local escaped="${message//\\/\\\\}"
        escaped="${escaped//\"/\\\"}"
        osascript -e "display alert \"星采工作台启动失败\" message \"$escaped\" as critical" >/dev/null 2>&1 || true
    fi
}

PYTHON_EXE=""
for candidate in "$APPDIR/python/runtime/bin/python3" "$APPDIR/runtime/bin/python3"; do
    if [ -x "$candidate" ]; then
        PYTHON_EXE="$candidate"
        break
    fi
done

if [ -z "$PYTHON_EXE" ]; then
    if command -v python3 >/dev/null 2>&1; then
        PYTHON_EXE="$(command -v python3)"
    else
        alert "找不到 Python 运行环境。

程序目录应包含 python/runtime/bin/python3（绿色包内置）。
如果缺失，通常是解压不完整，或者安全软件删掉了文件。
请重新完整解压发布包后重试。

程序目录：$APPDIR"
        exit 1
    fi
fi

echo "正在启动星采工作台..."
"$PYTHON_EXE" -m app.desktop "$@"
EXITCODE=$?

if [ "$EXITCODE" -ne 0 ]; then
    alert "程序异常退出（代码 ${EXITCODE}）。

更详细的日志在数据目录的 logs 子目录下。
如需查看数据目录位置，可运行：./start.command --print-data-dir"
fi

exit "$EXITCODE"

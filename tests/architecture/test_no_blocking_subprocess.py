"""护栏：services/workers/modules 里禁止阻塞的 subprocess / os.system。

这些代码跑在 asyncio 事件循环里，一次同步 subprocess.run 会冻结整个 worker
所有车道。统一走 app/core/proc.py 的异步 run_tool（Phase 2 落地）。
"""

from __future__ import annotations

import ast
from pathlib import Path

from baselines import BLOCKING_SUBPROCESS_FILES

ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("app/services", "app/workers", "app/modules")
_ALLOWED = {"app/core/proc.py"}

_SUBPROCESS_ATTRS = {"run", "Popen", "call", "check_call", "check_output"}


def _offending_lines(source: str) -> list[int]:
    tree = ast.parse(source)
    subprocess_modules = {"subprocess"}
    direct_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "subprocess":
                    subprocess_modules.add(alias.asname or "subprocess")
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            for alias in node.names:
                if alias.name in _SUBPROCESS_ATTRS:
                    direct_names.add(alias.asname or alias.name)

    hits: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in subprocess_modules
            and func.attr in _SUBPROCESS_ATTRS
        ):
            hits.append(node.lineno)
        elif isinstance(func, ast.Attribute) and func.attr in ("system", "popen"):
            if isinstance(func.value, ast.Name) and func.value.id == "os":
                hits.append(node.lineno)
        elif isinstance(func, ast.Name) and func.id in direct_names:
            hits.append(node.lineno)
    return sorted(set(hits))


def test_no_blocking_subprocess_in_services_workers_modules():
    offenders: dict[str, list[int]] = {}
    for directory in SCAN_DIRS:
        for path in sorted((ROOT / directory).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if rel in _ALLOWED:
                continue
            lines = _offending_lines(path.read_text(encoding="utf-8"))
            if lines:
                offenders[rel] = lines

    allowed = set(BLOCKING_SUBPROCESS_FILES)
    new = sorted(set(offenders) - allowed)
    stale = sorted(allowed - set(offenders))
    detail = ", ".join(f"{path}:{offenders[path]}" for path in new)
    assert not new and not stale, (
        "阻塞子进程调用需迁移到 app/core/proc.py：\n"
        f"  新增违规：{detail}\n"
        f"  白名单已过期（请删除对应条目）：{stale}"
    )


def test_detector_catches_aliases():
    source = "from subprocess import run as r\nr(['ffmpeg'])\n"
    assert _offending_lines(source) == [2]
    assert _offending_lines("import subprocess\nsubprocess.Popen(['x'])\n") == [2]

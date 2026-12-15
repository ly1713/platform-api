"""护栏：除 egress 外禁止直接构造 httpx 客户端或裸 urlopen。

出站边界若被绕过，SSRF/代理/重定向校验全部失效。白名单只允许缩小，迁移完一个
文件就删一条。
"""

from __future__ import annotations

import ast
from pathlib import Path

from baselines import BARE_HTTP_CLIENTS, RAW_URLOPEN

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
EGRESS = "app/core/egress.py"
# Permanent exception: app/ops is standard-library-only so it can run under the
# host's system python3 during an upgrade (it must not import egress/config).
# health.probe is the single shared version/db_in_sync probe used by scripts
# and the updater sidecar.
OPS_HEALTH = "app/ops/health.py"

_HTTPX_CALL_ATTRS = {
    "AsyncClient",
    "Client",
    "get",
    "post",
    "put",
    "patch",
    "delete",
    "head",
    "request",
    "stream",
}


def _httpx_offending_lines(source: str) -> list[int]:
    tree = ast.parse(source)
    httpx_modules = {"httpx"}
    httpx_direct: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "httpx":
                    httpx_modules.add(alias.asname or "httpx")
        elif isinstance(node, ast.ImportFrom) and node.module == "httpx":
            for alias in node.names:
                if alias.name in _HTTPX_CALL_ATTRS:
                    httpx_direct.add(alias.asname or alias.name)

    hits: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in httpx_modules
            and func.attr in _HTTPX_CALL_ATTRS
        ):
            hits.append(node.lineno)
        elif isinstance(func, ast.Name) and func.id in httpx_direct:
            hits.append(node.lineno)
    return sorted(set(hits))


def _urlopen_offending_lines(source: str) -> list[int]:
    tree = ast.parse(source)
    urlopen_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in ("urllib.request",):
            for alias in node.names:
                if alias.name == "urlopen":
                    urlopen_names.add(alias.asname or alias.name)

    hits: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in urlopen_names:
            hits.append(node.lineno)
        elif isinstance(func, ast.Attribute) and func.attr == "urlopen":
            hits.append(node.lineno)
    return sorted(set(hits))


def _scan(py_files: list[Path], detector) -> dict[str, list[int]]:
    result: dict[str, list[int]] = {}
    for path in py_files:
        rel = path.relative_to(ROOT).as_posix()
        lines = detector(path.read_text(encoding="utf-8"))
        if lines:
            result[rel] = lines
    return result


def test_no_bare_httpx_clients_outside_egress():
    files = [p for p in sorted(APP.rglob("*.py")) if p.relative_to(ROOT).as_posix() != EGRESS]
    offenders = _scan(files, _httpx_offending_lines)
    allowed = set(BARE_HTTP_CLIENTS)
    new = sorted(set(offenders) - allowed)
    stale = sorted(allowed - set(offenders))
    detail = ", ".join(f"{path}:{offenders[path]}" for path in new)
    assert not new and not stale, (
        "裸 httpx 客户端/请求调用只能出现在 app/core/egress.py：\n"
        f"  新增违规：{detail}\n"
        f"  白名单已过期（请删除对应条目）：{stale}"
    )


def test_no_raw_urlopen_outside_whitelist():
    offenders = {
        path: lines
        for path, lines in _scan(sorted(APP.rglob("*.py")), _urlopen_offending_lines).items()
        if path != OPS_HEALTH
    }
    allowed = set(RAW_URLOPEN)
    new = sorted(set(offenders) - allowed)
    stale = sorted(allowed - set(offenders))
    assert not new and not stale, (
        "裸 urlopen 需走 egress / internal_request：\n"
        f"  新增违规：{new}: {[offenders[p] for p in new]}\n"
        f"  白名单已过期：{stale}"
    )


def test_detector_catches_direct_import_alias():
    source = "from httpx import AsyncClient as AC\nasync def f():\n    return AC()\n"
    assert _httpx_offending_lines(source) == [3]
    # 只引用异常类型不算出站
    ok = "import httpx\n\ndef f():\n    raise httpx.TimeoutException('x')\n"
    assert _httpx_offending_lines(ok) == []

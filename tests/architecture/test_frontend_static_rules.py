"""护栏：前端静态反模式（重复回车提交、裸剪贴板、HTML 字符串、debug 路由）。

这些规则在 Phase 6 统一收口到 composables 后白名单清零；新增违规直接失败。
"""

from __future__ import annotations

import re
from pathlib import Path

from baselines import (
    FRONTEND_DESIGN_PREVIEW_ROUTES,
    FRONTEND_DIRECT_CLIPBOARD,
    FRONTEND_DUPLICATE_SUBMIT_ENTER,
    FRONTEND_HTML_STRING,
)

ROOT = Path(__file__).resolve().parents[2]
WEB_SRC = ROOT / "web" / "src"

_SUBMIT_RE = re.compile(r'@submit\.prevent="([^"]+)"')
_KEYUP_ENTER_RE = re.compile(r'@keyup\.enter(?:\.[A-Za-z-]+)*="([^"]+)"')
_CLIPBOARD_RE = re.compile(r"navigator\s*(?:\?\.|\.)\s*clipboard")
_DESIGN_PREVIEW_ROUTE_RE = re.compile(r"""['"`]/design-preview['"`]""")


def _frontend_files() -> list[Path]:
    return sorted(
        p for p in WEB_SRC.rglob("*") if p.is_file() and p.suffix in (".vue", ".ts", ".js")
    )


def _duplicate_submit_handler(source: str) -> bool:
    submit_handlers = set(_SUBMIT_RE.findall(source))
    enter_handlers = set(_KEYUP_ENTER_RE.findall(source))
    return bool(submit_handlers & enter_handlers)


def _scan(predicate) -> set[str]:
    hits: set[str] = set()
    for path in _frontend_files():
        source = path.read_text(encoding="utf-8")
        if predicate(path, source):
            hits.add(path.relative_to(ROOT).as_posix())
    return hits


def _assert_baseline(offenders: set[str], baseline: frozenset[str], rule: str) -> None:
    new = sorted(offenders - set(baseline))
    stale = sorted(set(baseline) - offenders)
    assert not new and not stale, (
        f"前端静态规则违规（{rule}）：\n"
        f"  新增违规：{new}\n"
        f"  白名单已过期（请删除对应条目）：{stale}"
    )


def test_no_duplicate_submit_via_keyup_enter():
    offenders = _scan(lambda _p, src: _duplicate_submit_handler(src))
    _assert_baseline(
        offenders, FRONTEND_DUPLICATE_SUBMIT_ENTER, "表单已有 @submit.prevent，又绑了同处理器的 @keyup.enter"
    )


def test_no_direct_navigator_clipboard():
    offenders = _scan(lambda _p, src: bool(_CLIPBOARD_RE.search(src)))
    _assert_baseline(offenders, FRONTEND_DIRECT_CLIPBOARD, "禁止直接调用 navigator.clipboard")


def test_no_dangerously_use_html_string():
    offenders = _scan(lambda _p, src: "dangerouslyUseHTMLString" in src)
    _assert_baseline(offenders, FRONTEND_HTML_STRING, "禁止 dangerouslyUseHTMLString")


def test_design_preview_not_registered_in_production_router():
    router = WEB_SRC / "router.ts"
    source = router.read_text(encoding="utf-8")
    offenders = {"web/src/router.ts"} if _DESIGN_PREVIEW_ROUTE_RE.search(source) else set()
    _assert_baseline(offenders, FRONTEND_DESIGN_PREVIEW_ROUTES, "生产路由不得注册 /design-preview")


def test_detectors_catch_known_shapes():
    assert _duplicate_submit_handler('<form @submit.prevent="submit"><input @keyup.enter="submit" /></form>')
    assert not _duplicate_submit_handler('<form @submit.prevent="submit"><input @keyup.enter="other" /></form>')
    assert _CLIPBOARD_RE.search("navigator.clipboard?.writeText(x)")
    assert _DESIGN_PREVIEW_ROUTE_RE.search("{ path: '/design-preview', component: DesignPreview }")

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


def test_model_verify_action_switches_to_models_tab_and_probes():
    """FE2：检测模型必须切到模型列表并真正发起探测，不能误开供应商弹窗。"""
    source = (WEB_SRC / "pages" / "ModelAccess.vue").read_text(encoding="utf-8")
    start = source.index("async function verifyUnverifiedModels")
    end = source.index("const { run: runSetupAction", start)
    block = source[start:end]
    assert "tab.value = 'models'" in block
    assert "probe_api_model_access_models__model_id__probe_post" in block
    assert "openProviders" not in block
    assert "if (action === 'verify')" in source
    assert "await verifyUnverifiedModels()" in source


def test_crawl_contents_and_semantic_search_are_wired():
    """FE3：仅入库内容列表与素材库语义搜索都要接到真实后端接口。"""
    crawl = (WEB_SRC / "pages" / "Crawl.vue").read_text(encoding="utf-8")
    assert "list_crawled_contents_api_crawl_tasks_contents_get" in crawl
    assert "usePagedList" in crawl
    assert "search_platform_api_crawl_tasks_search_get" in crawl
    assets = (WEB_SRC / "pages" / "Assets.vue").read_text(encoding="utf-8")
    assert "semantic_search_api_api_semantic_search_post" in assets


def test_accounts_form_uses_platform_credential_field_labels():
    """FE14：凭证表单按平台字段的 label/placeholder 渲染，不硬编码泛化提示。"""
    accounts = (WEB_SRC / "pages" / "Accounts.vue").read_text(encoding="utf-8")
    assert 'v-for="f in currentPlatform?.credential_fields"' in accounts
    assert ":label=\"(f.required ? '* ' : '') + f.label\"" in accounts
    assert ':placeholder="f.label"' in accounts


def test_pages_use_shared_run_status_labels():
    """FE15：采集/同步运行状态走共享中文映射，不直接展示英文枚举。"""
    for name in ("Crawl.vue", "FollowedCreators.vue"):
        source = (WEB_SRC / "pages" / name).read_text(encoding="utf-8")
        assert "runStatusText" in source
        assert "runStatusType" in source


def test_model_assignment_saves_explicit_left_empty_choice():
    """FE11：留空必须作为显式意图提交并在重载后还原，避免与「未配置」混淆。"""
    source = (WEB_SRC / "pages" / "ModelAccess.vue").read_text(encoding="utf-8")
    assert "left_empty: isEmpty(workType)" in source
    assert "emptyChoice[item.work_type] = Boolean(item.left_empty)" in source
    assert "不用" in source


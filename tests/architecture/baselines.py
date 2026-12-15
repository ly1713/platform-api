"""架构护栏的现状白名单（只允许缩小，不允许扩大）。

每一条都对应后续阶段要清零的旧路径：
- LEGACY_UNMARKED_ROUTES：Phase 1 迁移为 authz.require(Action.*) 后清空。
- BARE_HTTP_CLIENTS / RAW_URLOPEN：已全部迁移到 egress / internal_request / ops，白名单清空。
- BLOCKING_SUBPROCESS_FILES：已全部迁移到 app/core/proc.py，白名单清空。
- FRONTEND_*：Phase 6 清理后清空。
"""

from __future__ import annotations

LEGACY_UNMARKED_ROUTES: frozenset[str] = frozenset()

BARE_HTTP_CLIENTS: frozenset[str] = frozenset()

RAW_URLOPEN: frozenset[str] = frozenset()

BLOCKING_SUBPROCESS_FILES: frozenset[str] = frozenset()

FRONTEND_DUPLICATE_SUBMIT_ENTER: frozenset[str] = frozenset()

FRONTEND_DIRECT_CLIPBOARD: frozenset[str] = frozenset()

FRONTEND_HTML_STRING: frozenset[str] = frozenset()

FRONTEND_DESIGN_PREVIEW_ROUTES: frozenset[str] = frozenset()

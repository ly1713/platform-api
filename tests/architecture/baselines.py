"""架构护栏的现状白名单（只允许缩小，不允许扩大）。

每一条都对应后续阶段要清零的旧路径：
- LEGACY_UNMARKED_ROUTES：Phase 1 迁移为 authz.require(Action.*) 后清空。
- BARE_HTTP_CLIENTS / RAW_URLOPEN：Phase 1/3/7 迁移到 egress / internal_request / ops 后清空。
- BLOCKING_SUBPROCESS_FILES：Phase 2 迁移到 app/core/proc.py 后清空。
- FRONTEND_*：Phase 6 清理后清空。
"""

from __future__ import annotations

LEGACY_UNMARKED_ROUTES: frozenset[str] = frozenset()

BARE_HTTP_CLIENTS: frozenset[str] = frozenset({
    'app/api/system.py',
    'app/core/rate_limit.py',
    'app/core/version_upgrade.py',
    'app/modules/article_import.py',
    'app/modules/bilibili.py',
    'app/modules/browser_qr.py',
    'app/modules/crawler/client.py',
    'app/modules/douyin.py',
    'app/modules/media_download.py',
    'app/modules/wechat_mp.py',
    'app/modules/xingsuan_account.py',
    'app/services/model_catalog.py',
})

RAW_URLOPEN: frozenset[str] = frozenset({
    'app/desktop.py',
    'app/updater/service.py',
})

BLOCKING_SUBPROCESS_FILES: frozenset[str] = frozenset({
    'app/modules/browser_qr.py',
    'app/modules/transcription.py',
    'app/modules/video_signals.py',
    'app/services/model_probe.py',
    'app/services/understand_service.py',
})

FRONTEND_DUPLICATE_SUBMIT_ENTER: frozenset[str] = frozenset({
    'web/src/pages/Login.vue',
    'web/src/pages/ModelAccess.vue',
})

FRONTEND_DIRECT_CLIPBOARD: frozenset[str] = frozenset({
    'web/src/pages/AiAccess.vue',
})

FRONTEND_HTML_STRING: frozenset[str] = frozenset({
    'web/src/pages/Assets.vue',
})

FRONTEND_DESIGN_PREVIEW_ROUTES: frozenset[str] = frozenset({
    'web/src/router.ts',
})

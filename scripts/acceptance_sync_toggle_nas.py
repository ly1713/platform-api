#!/usr/bin/env python3
"""在**已部署实例（NAS）**上验收「一个开关，打开＝同步并下载」，且不改变用户数据。

与 ``acceptance_followed_sync_toggle.py`` 的区别：那份验收会在真实订阅上开关一次，
适合本地隔离实例；这份专门给有真实数据的部署用，挑一条「本来就没开同步」的博主订阅，
开→验→关，结束后字段回到原值（净变化为零）。

验收点（真鼠标事件驱动，不用 JS 改状态）：
1. 博主卡片上只有一个同步开关（收拢成功，镜像里的前端确实是新版本）；
2. 打开后后端 ``sync_videos`` 与 ``auto_download`` **同时**为 true；
3. 关闭后两者**同时**回到 false，且 ``enabled`` 保持原值（净变化为零）；
4. 页面不再出现独立的「自动下载」控件；
5. 全程 console.error / pageerror / API 5xx 为零。

跑法：
    ACCEPTANCE_BASE=http://192.168.2.4:9100 ACCEPTANCE_PASSWORD=*** \\
        .venv/bin/python scripts/acceptance_sync_toggle_nas.py
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import date
from pathlib import Path

from playwright.async_api import async_playwright

CHROME = os.environ.get(
    "ACCEPTANCE_CHROME",
    "/home/ztb/.cache/ms-playwright/chromium-1243/chrome-linux64/chrome",
)


async def _subs(page) -> list[dict]:
    return await page.evaluate(
        """async () => (await fetch('/api/followed-creators', { credentials: 'include' })).json()"""
    )


async def _sub_fields(page, sub_id: int) -> dict | None:
    rows = await page.evaluate(
        """async () => (await fetch('/api/subscriptions', { credentials: 'include' })).json()"""
    )
    for row in rows:
        if row["id"] == sub_id:
            return {
                "sync_videos": row["sync_videos"],
                "auto_download": row["auto_download"],
                "enabled": row["enabled"],
            }
    return None


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    password = os.environ.get("ACCEPTANCE_PASSWORD", "")
    if not base or not password:
        raise SystemExit("ACCEPTANCE_BASE 和 ACCEPTANCE_PASSWORD 必须提供")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-nas-sync-toggle",
        )
    )
    out.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "passed": True,
        "base": base,
        "checks": [],
        "console_errors": [],
        "page_errors": [],
        "api_5xx": [],
        "target": None,
        "restored": None,
    }

    def check(name: str, ok: bool, detail: object = None) -> None:
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            report["passed"] = False

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        page = await browser.new_page(viewport={"width": 1440, "height": 900})
        page.on(
            "console",
            lambda m: report["console_errors"].append(m.text) if m.type == "error" else None,
        )
        page.on("pageerror", lambda e: report["page_errors"].append(str(e)))
        page.on(
            "response",
            lambda r: report["api_5xx"].append({"url": r.url, "status": r.status})
            if "/api/" in r.url and r.status >= 500
            else None,
        )

        await page.goto(base + "/#/login", wait_until="networkidle")
        await page.fill("input[type=password]", password)
        await page.click('button:has-text("进入工作台")')
        await page.wait_for_url("**/#/overview", timeout=30000)

        await page.goto(base + "/#/followed-creators", wait_until="networkidle")
        await page.wait_for_selector(".ui-card", timeout=30000)

        cards = page.locator(".ui-card")
        card_count = await cards.count()
        check("页面渲染出博主卡片", card_count > 0, {"cards": card_count})
        if card_count == 0:
            await page.screenshot(path=str(out / "empty.png"), full_page=True)
            await browser.close()
            (out / "report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 1

        # ---- 检查 1：每张卡片只有一个同步开关 ----
        per_card = []
        for i in range(card_count):
            per_card.append(await cards.nth(i).locator(".sync-bar .ui-switch").count())
        check(
            "每张博主卡片只有一个同步开关",
            all(n == 1 for n in per_card),
            {"counts": per_card},
        )
        check(
            "页面不再有独立的「自动下载」控件",
            await page.locator('.ui-switch[aria-label*="自动下载"]').count() == 0,
        )

        # ---- 挑一条「本来就没开同步」的订阅：开→验→关，净变化为零 ----
        rows = await _subs(page)
        candidates = [r for r in rows if not r.get("sync_videos") and r.get("enabled", True)]
        check("存在可安全验收的博主订阅（当前未开同步）", bool(candidates), {"count": len(candidates)})
        if not candidates:
            await browser.close()
            (out / "report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 1

        target = candidates[0]
        report["target"] = {"id": target["id"], "author_name": target.get("author_name")}
        before = await _sub_fields(page, target["id"])

        # 用显示名在页面上找到这张卡片（不靠 Vue 内部对象）
        name = (target.get("author_name") or "").strip()
        card = page.locator(".ui-card", has_text=name).first
        await card.scroll_into_view_if_needed()
        switch = card.locator(".sync-bar .ui-switch").first
        await switch.click()
        await page.wait_for_timeout(1500)

        mid = await _sub_fields(page, target["id"])
        check(
            "打开后 sync_videos 与 auto_download 同时为 true",
            bool(mid and mid["sync_videos"] is True and mid["auto_download"] is True),
            {"before": before, "after_on": mid},
        )
        await page.screenshot(path=str(out / "after-on.png"), full_page=True)

        await switch.click()
        await page.wait_for_timeout(1500)
        after = await _sub_fields(page, target["id"])
        check(
            "关闭后两个字段同时回到 false",
            bool(after and after["sync_videos"] is False and after["auto_download"] is False),
            {"after_off": after},
        )
        check(
            "验收未改变用户的订阅状态（enabled 保持原值）",
            bool(after and before and after["enabled"] == before["enabled"]),
            {"enabled_before": before and before["enabled"], "enabled_after": after and after["enabled"]},
        )
        report["restored"] = after
        await page.screenshot(path=str(out / "after-restore.png"), full_page=True)

        check("无 console.error", not report["console_errors"], report["console_errors"][:5])
        check("无 pageerror", not report["page_errors"], report["page_errors"][:5])
        check("无 API 5xx", not report["api_5xx"], report["api_5xx"][:5])

        await browser.close()

    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

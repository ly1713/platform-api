#!/usr/bin/env python3
"""「关注博主」页同步开关收拢的真浏览器验收。

守的是这次收拢的核心承诺：**一个开关，打开＝同步并下载**。

验收点（全部用真实鼠标事件驱动，不用 JS 直接改状态）：
1. 博主卡片上只有一个同步开关，不再有第二个「关注关系」开关；
2. 打开它之后，后端 ``sync_videos`` 与 ``auto_download`` **同时**变成 true；
   只变一个就说明「打开同步＝下载」没有落地，用例失败；
3. 关掉之后两个字段同时回到 false；
4. 页面上不再出现「自动下载」这个独立控件；
5. 全程 console.error / pageerror / API 5xx 必须为零。

跑法（默认指向已部署实例）：
    ACCEPTANCE_BASE=https://... ACCEPTANCE_PASSWORD=... \\
        python scripts/acceptance_followed_sync_toggle.py

也可以指向本地隔离实例。证据写到 ACCEPTANCE_EVIDENCE_DIR（默认 docs/plans/evidence 下按日期建目录）。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import date
from pathlib import Path

from playwright.async_api import async_playwright

CHROME = os.environ.get(
    "ACCEPTANCE_CHROME",
    "/home/ztb/.cache/ms-playwright/chromium-1243/chrome-linux64/chrome",
)


async def _read_subscription(page, sub_id: int) -> dict:
    """直接问后端这一个订阅的真实字段，不看前端缓存。"""
    return await page.evaluate(
        """async (subId) => {
          const r = await fetch('/api/subscriptions', { credentials: 'include' });
          const rows = await r.json();
          const row = rows.find((x) => x.id === subId);
          return row ? { sync_videos: row.sync_videos, auto_download: row.auto_download,
                         enabled: row.enabled } : null;
        }""",
        sub_id,
    )


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    password = os.environ.get("ACCEPTANCE_PASSWORD", "")
    if not base or not password:
        raise SystemExit("ACCEPTANCE_BASE 和 ACCEPTANCE_PASSWORD 必须提供")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-followed-sync-toggle",
        )
    )
    out.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "passed": True,
        "checks": [],
        "console_errors": [],
        "page_errors": [],
        "api_5xx": [],
        "target": None,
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

        # ---- 登录 ----
        await page.goto(base + "/#/login", wait_until="networkidle")
        await page.fill("input[type=password]", password)
        await page.click('button:has-text("进入工作台")')
        await page.wait_for_url("**/#/overview", timeout=20000)

        # ---- 打开关注博主页 ----
        await page.goto(base + "/#/followed-creators", wait_until="networkidle")
        await page.wait_for_selector(".ui-card", timeout=20000)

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

        # ---- 检查 1：卡片上只有一个同步开关 ----
        first = cards.first
        switches_in_card = first.locator(".sync-bar .ui-switch")
        check("卡片上同步开关只有一个", await switches_in_card.count() == 1,
              {"count": await switches_in_card.count()})

        # 旧的「关注关系」小开关必须已经不在卡片主体里
        relation_switches = first.locator(".relation-bar .ui-switch")
        check("卡片上不再有独立的关注关系开关", await relation_switches.count() == 0,
              {"count": await relation_switches.count()})

        # ---- 检查 2：页面上没有独立的「自动下载」控件 ----
        auto_download_controls = page.locator('text="自动下载"')
        check("列表页没有独立的「自动下载」控件", await auto_download_controls.count() == 0,
              {"count": await auto_download_controls.count()})

        # ---- 找到这条订阅的 id，读基线 ----
        # 不去扒 Vue 内部对象（``__vueParentComponent`` 属于实现细节，Vue 升级就失效），
        # 改用页面自己显示的名字去后端列表里对号：卡片名 = 博主昵称，和
        # ``/api/followed-creators`` 的 ``author_name`` 是同一个来源。
        card_name = (await first.locator(".name").inner_text()).split("\n")[0].strip()
        card_name = card_name.replace("认证", "").replace("博主", "").strip()
        sub_id = await page.evaluate(
            """async (name) => {
              const r = await fetch('/api/followed-creators', { credentials: 'include' });
              const rows = await r.json();
              const hit = rows.find((x) => (x.author_name || '').trim() === name);
              return hit ? hit.id : null;
            }""",
            card_name,
        )

        report["target"] = {"sub_id": sub_id}
        check("拿到目标订阅 id", sub_id is not None, {"sub_id": sub_id})

        # ---- 检查 3：打开开关后两个字段必须同时为 true ----
        await switches_in_card.first.click()
        await page.wait_for_timeout(1200)
        on_state = await _read_subscription(page, sub_id) if sub_id else None
        report["target"]["after_on"] = on_state
        check(
            "打开同步后 sync_videos 与 auto_download 同时为 true",
            bool(on_state and on_state["sync_videos"] and on_state["auto_download"]),
            on_state,
        )
        check(
            "打开同步后文案显示「同步中 · 自动下载」",
            "同步中 · 自动下载" in (await first.locator(".sync-label").inner_text()),
            await first.locator(".sync-label").inner_text(),
        )
        await page.screenshot(path=str(out / "after-on.png"), full_page=True)

        # ---- 检查 4：关掉之后两个字段同时回 false ----
        await switches_in_card.first.click()
        await page.wait_for_timeout(1200)
        off_state = await _read_subscription(page, sub_id) if sub_id else None
        report["target"]["after_off"] = off_state
        check(
            "关闭同步后 sync_videos 与 auto_download 同时为 false",
            bool(off_state and not off_state["sync_videos"] and not off_state["auto_download"]),
            off_state,
        )
        await page.screenshot(path=str(out / "after-off.png"), full_page=True)

        # ---- 检查 5：编辑弹窗只有一个「启用同步」，没有「自动下载」 ----
        await first.locator('button:has-text("设置")').click()
        await page.wait_for_selector(".el-dialog", timeout=10000)
        dialog_text = await page.locator(".el-dialog").inner_text()
        check("弹窗里有「启用同步」", "启用同步" in dialog_text, None)
        check("弹窗里没有「自动下载」", "自动下载" not in dialog_text, None)
        check("弹窗里没有「关注视频」", "关注视频" not in dialog_text, None)
        await page.screenshot(path=str(out / "dialog.png"), full_page=True)
        await page.keyboard.press("Escape")

        await browser.close()

    if report["console_errors"] or report["page_errors"] or report["api_5xx"]:
        report["passed"] = False

    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

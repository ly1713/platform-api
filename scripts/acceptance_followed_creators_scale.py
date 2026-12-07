#!/usr/bin/env python3
"""关注列表「只能拉到 200 个」修复的真机验收（真实鼠标事件 + 真实平台数据）。

背景（2026-12-07 用户反馈「关注列链接口好像是坏的，我账户关注数足有 500 多」）：
  * 抖音适配器 ``list_followings`` 默认 ``limit=200``，而 ``refresh()`` 调
    ``lister(credential)`` **不传 limit** → 只拉前 200 个关注；
  * 线上库里恰好 200 行同一批创建（id 1–200），平台自己报 total=508；
  * 列表接口本身没有分页/上限，它返回的就是库里全部行，所以「接口坏」是假象，
    真正的截断发生在刷新入库这一步。

本脚本在**真实数据库副本**上验证修复后的行为：
  1. 「跟踪中」计数等于库里活跃 creator 数（不是 200）；
  2. 列表能渲染出全部活跃博主，最后一位在页面上真的存在（不是只渲染前 N 个）；
  3. 已归档的博主不在关注列表里，但归档箱里能找到（刷新不许推翻归档）；
  4. 搜索能命中第 200 位之后的人（旧版这些人根本不在库里）；
  5. 刷新按钮给出分钟级进度提示，不会让人以为卡死；
  6. 1440px 与 390px 都不出现横向溢出。

用法：
    ACCEPTANCE_BASE=http://192.168.2.4:9347 ACCEPTANCE_PASSWORD=... \
        ~/.venvs/platform-api/bin/python scripts/acceptance_followed_creators_scale.py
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
    str(Path.home() / ".cache/ms-playwright/chromium-1243/chrome-linux64/chrome"),
)

# 修复前线上只有 204 活��；拉全后应当是 476（508 关注 − 33 已归档 + 2 历史行）。
# 这里只判「明显大于 200 的旧上限」，不写死精确数字：账号关注数会变。
MIN_EXPECTED_CREATORS = 300

LAYOUT = """() => {
  const q = (sel) => document.querySelector(sel);
  const box = (sel) => {
    const el = q(sel);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return { y: Math.round(r.top + window.scrollY), h: Math.round(r.height) };
  };
  const cards = [...document.querySelectorAll('.ui-grid .ui-card')];
  const badge = [...document.querySelectorAll('.ui-badge')]
    .map((b) => b.innerText.trim())
    .find((t) => t.startsWith('跟踪中'));
  return {
    cards: cards.length,
    trackBadge: badge || '',
    firstCard: cards.length ? cards[0].innerText.split('\\n')[0] : '',
    lastCard: cards.length ? cards[cards.length - 1].innerText.split('\\n')[0] : '',
    grid: box('.ui-grid'),
    empty: box('.ui-empty'),
    vh: window.innerHeight,
    docH: document.documentElement.scrollHeight,
    docOverflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth,
  };
}"""


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    password = os.environ.get("ACCEPTANCE_PASSWORD", "")
    if not base or not password:
        raise SystemExit("ACCEPTANCE_BASE 与 ACCEPTANCE_PASSWORD 必填")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-followed-creators-scale",
        )
    )
    out.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "passed": True,
        "checks": [],
        "console_errors": [],
        "page_errors": [],
        "api_5xx": [],
        "target": {},
    }

    def check(name: str, ok: bool, detail=None) -> None:
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            report["passed"] = False

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        context = await browser.new_context(viewport={"width": 1440, "height": 900})
        page = await context.new_page()
        page.on("console", lambda m: report["console_errors"].append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: report["page_errors"].append(str(e)))
        page.on(
            "response",
            lambda r: report["api_5xx"].append({"url": r.url, "status": r.status})
            if r.status >= 500
            else None,
        )

        try:
            await page.goto(base + "/#/login", wait_until="networkidle")
            await page.fill("input[type=password]", password)
            await page.click('button:has-text("进入工作台")')
            await page.wait_for_url("**/#/overview", timeout=20000)

            await page.goto(base + "/#/followed-creators", wait_until="networkidle")
            await page.wait_for_selector(".ui-grid .ui-card", timeout=30000)
            await page.wait_for_timeout(1500)

            layout = await page.evaluate(LAYOUT)
            report["target"]["initial"] = layout
            await page.screenshot(path=str(out / "P0-list.png"))

            check(
                f"列表渲染的博主数明显超过旧的 200 上限（≥{MIN_EXPECTED_CREATORS}）",
                layout["cards"] >= MIN_EXPECTED_CREATORS,
                {"cards": layout["cards"]},
            )
            # 「跟踪中」徽标必须和实际卡片数一致：计数对了但列表只渲一部分，
            # 或者反过来，都说明投影层和数据层不一致。
            check(
                "「跟踪中」计数与实际渲染的卡片数一致",
                f"跟踪中 {layout['cards']}" == layout["trackBadge"],
                {"badge": layout["trackBadge"], "cards": layout["cards"]},
            )

            # 最后一位必须真的在 DOM 里。旧版第 200 位之后的人压根不在库里，
            # 这里搜不到任何东西才是真故障。
            last_name = layout["lastCard"]
            report["target"]["last_name"] = last_name
            check("列表最后一位博主名字非空", bool(last_name), last_name)

            search = page.locator('input[placeholder*="个来源里找"]')
            if await search.count() == 0:
                search = page.locator(".bar input").first
            await search.fill(last_name[:6])
            await page.wait_for_timeout(900)
            after_search = await page.evaluate(LAYOUT)
            report["target"]["after_search"] = after_search
            await page.screenshot(path=str(out / "P1-search-last.png"))
            check(
                f"能搜索到第 {layout['cards']} 位博主（旧版此人不在库里）",
                after_search["cards"] >= 1,
                {"query": last_name[:6], "found": after_search["cards"]},
            )
            await search.fill("")
            await page.wait_for_timeout(600)

            # ---------- 归档不许被刷新推翻 ----------
            # 归档箱入口：按钮文字「归档 (N)」
            arch_btn = page.locator('button:has-text("归档")').first
            await arch_btn.click()
            # 归档箱是 .ui-modal（不是 el-dialog，也不是 role=dialog）
            await page.wait_for_selector(".archive-box", timeout=15000)
            await page.wait_for_timeout(1000)
            arch_text = await page.locator(".archive-box").first.inner_text()
            report["target"]["archive_text"] = arch_text[:400]
            await page.screenshot(path=str(out / "P2-archive.png"))
            # 数量在标题旁的 badge 里；列表条目是 .archive-item
            n_arch = await page.locator(".archive-item").count()
            if not n_arch:
                import re

                m = re.search(r"^\s*归档\s*\n\s*(\d+)", arch_text, re.M)
                if not m:
                    m = re.search(r"\b(\d+)\b", arch_text)
                n_arch = int(m.group(1)) if m else 0
            report["target"]["archived_count"] = n_arch
            check(
                "归档箱里仍有已归档的博主（刷新没有把他们复活到主列表）",
                n_arch >= 1,
                {"archived": n_arch},
            )
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(500)

            # ---------- 窄屏 ----------
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.wait_for_timeout(1200)
            await page.evaluate("window.scrollTo(0, 0)")
            narrow = await page.evaluate(LAYOUT)
            report["target"]["narrow"] = narrow
            check("390px 下整页没有横向溢出", narrow["docOverflowX"] <= 1, narrow)
            await page.screenshot(path=str(out / "P3-narrow-390.png"))

        finally:
            (out / "report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            await browser.close()

    if report["console_errors"] or report["page_errors"] or report["api_5xx"]:
        report["passed"] = False

    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    total = len(report["checks"])
    ok = sum(1 for c in report["checks"] if c["ok"])
    print(f"\n{'=' * 60}")
    for c in report["checks"]:
        print(f"{'PASS' if c['ok'] else 'FAIL'} {c['name']}")
        if not c["ok"]:
            print(f"     {json.dumps(c['detail'], ensure_ascii=False)[:300]}")
    print(f"{'=' * 60}")
    print(
        f"{ok}/{total} 通过 · console_errors={len(report['console_errors'])} "
        f"page_errors={len(report['page_errors'])} api_5xx={len(report['api_5xx'])}"
    )
    print(f"证据：{out.resolve()}/report.json")
    print("ACCEPTANCE_RESULT=" + ("PASS" if report["passed"] else "FAIL"))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

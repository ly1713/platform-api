#!/usr/bin/env python3
"""调用审计展开区重设计的真机验收。

背景：2026-12-07 用户在真机上看到「调用审计一条记录占据一整块屏幕」。实测定位到
展开区把供应商原始计费报文当正文渲染：生产里最长的一条 usage 是 862 字 JSON，
在 339px 宽的网格列里撑出 402px 高，整行 648px；900px 高的屏被一条记录占满。

本脚本用**真实鼠标事件**（CDP Input 域，不用 JS 改状态）在真 Chromium 上验证：
  1. 折叠态行高统一，且一屏能装下足够多的记录；
  2. 展开一条带超大 usage 的记录，整行高度必须远低于视口（不占满屏）；
  3. token 用量以「总计 / 输入 / 输出」呈现，不是原始 JSON；
  4. 原始报文与完整报错**默认收起**，点开后能看到；
  5. 1440px 与 390px 都不出现横向溢出；
  6. 控制台无 error、无 pageerror、无 5xx。

用法：
    ACCEPTANCE_BASE=http://127.0.0.1:5201 ACCEPTANCE_PASSWORD=... \
        ~/.venvs/platform-api/bin/python scripts/acceptance_call_audit_density.py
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

# 展开后整行的上限（CSS px）。旧版是 648px，一屏 900 就被一条记录吃掉。
# 175px 是重设计后的实测值，这里留一点余量到 240。
MAX_EXPANDED_ROW = 240
# 折叠态行高上限：超过说明又有东西被塞进主行了。
MAX_COLLAPSED_ROW = 90


async def _read(page, script: str, arg=None):
    return await page.evaluate(script, arg)


EXPANDED_METRICS = """() => {
  const trs = [...document.querySelectorAll('tr.detail-row')];
  const tr = trs[trs.length - 1];
  if (!tr) return null;
  const rect = tr.getBoundingClientRect();
  // details 收起时子元素仍在 layout 树上，offsetParent 判不出来；
  // checkVisibility 才反映「用户看不看得见」。
  const pres = [...tr.querySelectorAll('pre.call-raw')];
  return {
    height: Math.round(rect.height),
    viewportH: window.innerHeight,
    metrics: [...tr.querySelectorAll('.call-metric')].map((m) => ({
      label: (m.querySelector('.call-metric-label') || {}).innerText || '',
      value: (m.querySelector('.call-metric-value') || {}).innerText || '',
      hint: (m.querySelector('.call-metric-hint') || {}).innerText || '',
    })),
    facts: [...tr.querySelectorAll('.call-facts > div')].map((d) =>
      ((d.querySelector('dt') || {}).innerText || '') + '=' +
      ((d.querySelector('dd') || {}).innerText || '')),
    hasFailure: !!tr.querySelector('.call-failure'),
    headline: (tr.querySelector('.call-failure-headline') || {}).innerText || '',
    details: [...tr.querySelectorAll('details.call-raw-block')].map((d) => ({
      summary: (d.querySelector('summary') || {}).innerText || '',
      open: d.open,
      preVisible: (() => {
        const p = d.querySelector('pre.call-raw');
        return p ? p.checkVisibility() : false;
      })(),
    })),
    // 展开区自己的横向溢出（不是整页的）：内容被挤出去就说明还在硬塞。
    detailScrollW: Math.round(tr.querySelector('.call-detail').scrollWidth),
    detailClientW: Math.round(tr.querySelector('.call-detail').clientWidth),
    rawUsageChars: (tr.querySelector('pre.call-raw') || {}).innerText?.length ?? 0,
  };
}"""


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    password = os.environ.get("ACCEPTANCE_PASSWORD", "")
    token = os.environ.get("ACCEPTANCE_TOKEN", "")
    if not base or not (password or token):
        raise SystemExit("ACCEPTANCE_BASE 必填，且需 ACCEPTANCE_PASSWORD 或 ACCEPTANCE_TOKEN")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-call-audit-density",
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
        page.on(
            "console",
            lambda m: report["console_errors"].append(m.text) if m.type == "error" else None,
        )
        page.on("pageerror", lambda e: report["page_errors"].append(str(e)))
        page.on(
            "response",
            lambda r: report["api_5xx"].append({"url": r.url, "status": r.status})
            if r.status >= 500
            else None,
        )

        try:
            await page.goto(base + "/#/login", wait_until="networkidle")
            if password:
                await page.fill("input[type=password]", password)
                await page.click('button:has-text("进入工作台")')
                await page.wait_for_url("**/#/overview", timeout=20000)
            elif token:
                await page.evaluate("(t) => localStorage.setItem('token', t)", token)

            await page.goto(base + "/#/models", wait_until="networkidle")
            await page.wait_for_timeout(1200)
            await page.locator("button.ui-tab", has_text="调用审计").first.click()
            await page.wait_for_selector(".ui-table tbody tr.clickable", timeout=20000)
            await page.wait_for_timeout(800)

            # ---------- A. 折叠态 ----------
            collapsed = await _read(
                page,
                """() => [...document.querySelectorAll('tr.clickable')]
                     .map(r => Math.round(r.getBoundingClientRect().height))""",
            )
            report["target"]["collapsed_heights"] = collapsed
            check("调用记录渲染出来", len(collapsed) > 0, len(collapsed))
            check(
                f"折叠态每行 ≤ {MAX_COLLAPSED_ROW}px（主行没被内容撑开）",
                all(h <= MAX_COLLAPSED_ROW for h in collapsed),
                collapsed,
            )
            # 一屏至少装得下 8 条：否则「翻一页要滚很多屏」。
            per_screen = 900 // max(collapsed or [1])
            report["target"]["rows_per_screen"] = per_screen
            check("一屏至少装得下 8 条折叠记录", per_screen >= 8, per_screen)
            await page.screenshot(path=str(out / "audit-collapsed.png"), full_page=True)

            # ---------- B. 展开一条体积最大的记录 ----------
            # 文案排序里 usage 最大的是视频理解那条（862 字原始 JSON）。
            rows = page.locator(".ui-table tbody tr.clickable")
            n = await rows.count()
            biggest = 0
            best_metric = -1
            for i in range(n):
                # 用真实鼠标点「详情」，不用 JS 改 expandedCalls。
                await rows.nth(i).locator('button:has-text("详情")').click()
                await page.wait_for_timeout(450)
                info = await _read(page, EXPANDED_METRICS)
                # 必须量**最坏情况**：选原始报文最长的那条。收起状态下 <pre> 的
                # innerText 读不到（元素不可见），所以要拿折叠标题里自报的字数，
                # 否则会比到一堆 0，最后挑中一条最小的，得出的高度毫无说服力。
                size = 0
                if info:
                    for d in info["details"]:
                        parts = d["summary"].split()
                        for p in parts:
                            if p.isdigit():
                                size = max(size, int(p))
                if size > best_metric:
                    best_metric = size
                    biggest = i
                await rows.nth(i).locator('button:has-text("收起")').click()
                await page.wait_for_timeout(200)

            report["target"]["widest_usage_row_index"] = biggest
            report["target"]["widest_usage_chars"] = best_metric
            await rows.nth(biggest).locator('button:has-text("详情")').click()
            await page.wait_for_timeout(900)
            info = await _read(page, EXPANDED_METRICS)
            report["target"]["expanded"] = info

            check("展开后能读到详情块", bool(info), info)
            if info:
                check(
                    f"展开整行 ≤ {MAX_EXPANDED_ROW}px（旧版 648px，不再占满整屏）",
                    info["height"] <= MAX_EXPANDED_ROW,
                    {"height": info["height"], "viewportH": info["viewportH"]},
                )
                # 展开后的行 + 表头 + 页顶操作区仍要留出看别的内容的余地。
                check(
                    "展开后整行不超过视口的三分之一",
                    info["height"] * 3 <= info["viewportH"],
                    info["height"] / info["viewportH"],
                )
                check(
                    "token 用量以「总计/输入/输出」呈现，不是原始 JSON",
                    len(info["metrics"]) >= 2
                    and all(m["value"] and "{" not in m["value"] for m in info["metrics"]),
                    info["metrics"],
                )
                check(
                    "原始计费用量默认收起（用户看不见）",
                    all(not d["preVisible"] for d in info["details"]),
                    info["details"],
                )
                check(
                    "原始报文/完整报错给了可点开的入口",
                    len(info["details"]) >= 1,
                    [d["summary"] for d in info["details"]],
                )
                check(
                    "展开区没有横向溢出",
                    info["detailScrollW"] <= info["detailClientW"] + 1,
                    {
                        "scrollW": info["detailScrollW"],
                        "clientW": info["detailClientW"],
                    },
                )
                await page.screenshot(path=str(out / "audit-expanded.png"), full_page=True)

                # ---------- C. 真实点击折叠块，原文要真能展开 ----------
                first = page.locator("tr.detail-row details.call-raw-block").first
                before_visible = await first.locator("pre.call-raw").evaluate(
                    "el => el.checkVisibility()"
                )
                await first.locator("summary").click()
                await page.wait_for_timeout(500)
                after_visible = await first.locator("pre.call-raw").evaluate(
                    "el => el.checkVisibility()"
                )
                opened = await first.evaluate("el => el.open")
                report["target"]["details_toggle"] = {
                    "before": before_visible,
                    "after": after_visible,
                    "open": opened,
                }
                check(
                    "点折叠块标题，原文真的展开",
                    before_visible is False and after_visible is True and opened is True,
                    report["target"]["details_toggle"],
                )
                await page.screenshot(path=str(out / "audit-raw-expanded.png"), full_page=True)
                # 收起，免得后续窄屏测量带着一个展开的 800 字报文。
                await first.locator("summary").click()
                await page.wait_for_timeout(300)

            # ---------- D. 失败记录：结论在前 ----------
            fail_idx = -1
            for i in range(n):
                if "失败" in (await rows.nth(i).inner_text()):
                    fail_idx = i
                    break
            if fail_idx >= 0:
                await rows.nth(fail_idx).locator('button:has-text("详情")').click()
                await page.wait_for_timeout(700)
                f = await _read(page, EXPANDED_METRICS)
                report["target"]["failed"] = f
                check("失败记录给出报错结论", bool(f and f["hasFailure"]), f and f["headline"])
                check(
                    "报错结论是一句话而不是原文全铺",
                    bool(f) and 0 < len(f["headline"]) <= 80,
                    f and len(f["headline"]),
                )
                await page.screenshot(path=str(out / "audit-failed.png"), full_page=True)
                await rows.nth(fail_idx).locator('button:has-text("收起")').click()
                await page.wait_for_timeout(300)

            # ---------- E. 390px 窄屏 ----------
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.wait_for_timeout(700)
            # 窄屏下表格宽度 655px、容器只有 304px，「详情」按钮被横向滚动藏在
            # 右侧（实测 x=642），Playwright 不会自动滚内层容器，点会一直超时。
            # 先把按钮滚进视野，再用真实鼠标点——仍然不是 JS 直接改状态。
            await page.evaluate(
                """(idx) => {
                  const btn = document.querySelectorAll('tr.clickable')[idx]
                    .querySelector('button');
                  btn.scrollIntoView({ block: 'center', inline: 'center' });
                }""",
                biggest,
            )
            await page.wait_for_timeout(400)
            # 前面几段可能还留着展开的行。窄屏只量「展开一条」的情形，所以先把
            # 所有展开行收干净——否则量到的是叠加后的高度，结论没有意义。
            for _ in range(12):
                open_btn = page.locator('button:has-text("收起")')
                if not await open_btn.count():
                    break
                await open_btn.first.click()
                await page.wait_for_timeout(150)
            await page.wait_for_selector("tr.detail-row", state="detached", timeout=10000)
            await page.locator(".ui-table tbody tr.clickable").nth(biggest).locator(
                'button:has-text("详情")'
            ).click(timeout=20000)
            await page.wait_for_timeout(700)
            narrow = await _read(
                page,
                """() => {
                  const tr = [...document.querySelectorAll('tr.detail-row')].pop();
                  const de = document.documentElement;
                  return {
                    rowH: tr ? Math.round(tr.getBoundingClientRect().height) : null,
                    docOverflowX: de.scrollWidth - de.clientWidth,
                    detailOverflowX: tr
                      ? Math.round(tr.querySelector('.call-detail').scrollWidth -
                                   tr.querySelector('.call-detail').clientWidth) : null,
                  };
                }""",
            )
            report["target"]["narrow"] = narrow
            check(
                "390px 下整页没有横向溢出",
                narrow["docOverflowX"] <= 1,
                narrow,
            )
            check(
                "390px 下展开区自身没有横向溢出",
                (narrow["detailOverflowX"] or 0) <= 1,
                narrow,
            )
            await page.screenshot(path=str(out / "audit-narrow-390.png"), full_page=True)

        finally:
            # 中途抛异常也要落盘：否则跑了一半的检查全丢，只能看到一句 Timeout。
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
    print(f"{ok}/{total} 通过 · console_errors={len(report['console_errors'])} "
          f"page_errors={len(report['page_errors'])} api_5xx={len(report['api_5xx'])}")
    print(f"证据：{out.resolve()}/report.json")
    print("ACCEPTANCE_RESULT=" + ("PASS" if report["passed"] else "FAIL"))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

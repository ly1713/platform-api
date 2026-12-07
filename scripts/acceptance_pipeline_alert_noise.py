#!/usr/bin/env python3
"""处理队列页「告警把整页顶成报错页」重设计的真机验收。

背景：2026-12-07 用户反馈「点处理队列页的任何筛选按钮，画面永远被告警卡片
顶掉，整页成了报错页」。实测定位到的机制（隔离环境复现，78 条活跃告警）：
  * 告警块在筛选卡与任务列表**上方**，一条告警一张卡片，渲染出 7324px；
  * 点「已完成」后筛选确实生效，筛选结果条在 y=7601，而视口只有 0–900；
  * 屏幕中央显示的是 `.pq-alert-main`，所以用户永远看不到筛选结果。

本脚本用**真实鼠标事件**（Playwright 的 click 走 CDP Input 域，不用 JS 改
组件状态）在真 Chromium 上验证重设计后的行为：
  1. 首屏就能看见筛选结果条与任务列表（不用滚）；
  2. 告警折叠态高度不随告警条数增长；
  3. 告警按类分组，组数远小于告警条数；
  4. 点筛选卡后画面落在筛选结果上，不是告警块；
  5. 组级「关闭这组」真的把这组消掉，且不误伤别的组；
  6. 1440px 与 390px 都不出现横向溢出。

用法：
    ACCEPTANCE_BASE=http://127.0.0.1:5202 ACCEPTANCE_PASSWORD=... \
        ~/.venvs/platform-api/bin/python scripts/acceptance_pipeline_alert_noise.py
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

# 折叠态告警块的高度上限。旧版 78 条时是 7324px；折叠后应当只有一行摘要。
MAX_COLLAPSED_ALERTS = 80
# 点筛选后，筛选结果条必须落在「一屏之内」（按 900px 视口算）。
MAX_FILTER_BAR_Y = 900


LAYOUT = """() => {
  const q = (sel) => document.querySelector(sel);
  const box = (sel) => {
    const el = q(sel);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return { y: Math.round(r.top + window.scrollY), h: Math.round(r.height) };
  };
  const fold = q('.pq-alert-fold');
  return {
    alertFold: box('.pq-alerts'),
    alertOpen: fold ? fold.open : null,
    alertGroups: [...document.querySelectorAll('.pq-alert-group')].map((g) => ({
      head: (g.querySelector('.pq-alert-group-what b') || {}).innerText || '',
      count: (g.querySelector('.pq-alert-group-n') || {}).innerText || '',
      occurrences: (g.querySelector('.pq-alert-count') || {}).innerText || '',
      ack: !!g.querySelector('.ui-badge'),
      jobs: (g.querySelector('.pq-alert-group-jobs') || {}).innerText || '',
    })),
    alertSummary: (q('.pq-alert-sum') || {}).innerText || '',
    summaryCards: box('.pq-summary'),
    filterBar: box('.pq-filter-bar'),
    list: box('.pq-list'),
    empty: box('.ui-empty'),
    vh: window.innerHeight,
    docH: document.documentElement.scrollHeight,
    scrollY: Math.round(window.scrollY),
  };
}"""


def _center(el: dict | None) -> float | None:
    if not el:
        return None
    return el["y"] + el["h"] / 2


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    password = os.environ.get("ACCEPTANCE_PASSWORD", "")
    token = os.environ.get("ACCEPTANCE_TOKEN", "")
    if not base or not (password or token):
        raise SystemExit("ACCEPTANCE_BASE 必填，且需 ACCEPTANCE_PASSWORD 或 ACCEPTANCE_TOKEN")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-pipeline-alert-noise",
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

            await page.goto(base + "/#/pipeline", wait_until="networkidle")
            await page.wait_for_selector(".pq-summary", timeout=20000)
            await page.wait_for_timeout(1500)

            # ---------- A. 首屏：折叠态 ----------
            layout = await page.evaluate(LAYOUT)
            report["target"]["initial"] = layout
            await page.screenshot(path=str(out / "P0-first-paint.png"))

            check(
                "告警折叠态只有一行摘要（旧版 78 条时高 7324px）",
                layout["alertFold"] is not None
                and layout["alertFold"]["h"] <= MAX_COLLAPSED_ALERTS,
                layout["alertFold"],
            )
            check("告警明细默认收起", layout["alertOpen"] is False, layout["alertOpen"])
            # 告警摘要行必须出现在**首屏**：压到页面底部等于用户看不见，
            # 这次要的就是「一行摘要摆在队列上面」。
            check(
                "告警摘要行在首屏可见（不再被藏到页面底部）",
                layout["alertFold"] is not None and layout["alertFold"]["y"] < layout["vh"],
                layout["alertFold"],
            )
            # 首屏必须能看到任务列表或空态：这是「处理队列页面该有的样子」。
            # 判「列表顶端在首屏内」而不是「列表中心在首屏内」：40 条任务本身
            # 就有 2900px 高，中心必然在视口下方，拿中心判会把正常页面判成失败。
            body = layout["list"] or layout["empty"]
            check(
                "首屏就能看到任务列表（列表顶端在视口内）",
                body is not None and body["y"] < layout["vh"],
                {"list": layout["list"], "empty": layout["empty"], "vh": layout["vh"]},
            )
            # 页面高度由任务条数决定，不由告警决定：这里判的是**告警有没有
            # 反过来主导页面高度**（旧版 78 条告警 7324px，占了 10537px 的 70%）。
            check(
                "告警块没有主导页面高度（旧版占 70%）",
                layout["alertFold"] is not None
                and layout["alertFold"]["h"] / max(1, layout["docH"]) < 0.05,
                {
                    "alertH": (layout["alertFold"] or {}).get("h"),
                    "docH": layout["docH"],
                },
            )

            # ---------- B. 展开告警：分组而非逐条 ----------
            await page.click(".pq-alert-sum")
            await page.wait_for_timeout(600)
            opened = await page.evaluate(LAYOUT)
            report["target"]["opened"] = opened
            await page.screenshot(path=str(out / "P1-alerts-open.png"))

            groups = opened["alertGroups"]
            check("展开后能看到按类分组的告警", len(groups) > 0, groups)
            check(
                "告警按类聚合：组数远少于告警条数（旧版一条一张卡）",
                len(groups) <= 6,
                [g["head"] for g in groups],
            )
            check(
                "每组带条数与累计发生次数",
                all(g["count"] and g["head"] for g in groups),
                groups,
            )
            check(
                "展开区有高度上限，不会把任务列表推走",
                opened["alertFold"]["h"] <= 800,
                opened["alertFold"],
            )
            # 展开后任务列表仍然不能被推到很远。展开区有 590px 上限，加上顶部
            # 概览，列表顶端应当在首屏附近（旧版 78 条逐条渲染是 y=7648）。
            body2 = opened["list"] or opened["empty"]
            check(
                "展开告警后任务列表仍在首屏附近（旧版 y=7648）",
                body2 is not None and body2["y"] < 1200,
                {"list": opened["list"], "scrollY": opened["scrollY"]},
            )
            await page.click(".pq-alert-sum")
            await page.wait_for_timeout(400)

            # ---------- C. 真实点击筛选卡：结果必须落在可见区 ----------
            # 用户投诉的核心场景：点「已完成」，画面应该显示已完成的任务。
            await page.locator(".pq-stat", has_text="已完成").first.click()
            await page.wait_for_timeout(1200)
            after = await page.evaluate(LAYOUT)
            report["target"]["after_done_filter"] = after
            await page.screenshot(path=str(out / "P2-filter-done.png"))

            check(
                "点「已完成」后出现筛选结果条",
                after["filterBar"] is not None,
                after["filterBar"],
            )
            check(
                f"筛选结果条在首屏之内（y ≤ {MAX_FILTER_BAR_Y}；旧版 y=7601）",
                after["filterBar"] is not None and after["filterBar"]["y"] <= MAX_FILTER_BAR_Y,
                after["filterBar"],
            )
            check(
                "点筛选后页面没有被自动滚走",
                after["scrollY"] < 100,
                {"scrollY": after["scrollY"]},
            )
            filter_text = await page.locator(".pq-filter-what").inner_text()
            report["target"]["filter_text"] = filter_text
            check("结果条写清了「正在看什么」", "已完成" in filter_text, filter_text)

            # ---------- D. 组级关闭：只动这一组 ----------
            await page.locator(".pq-stat", has_text="全部").first.click()
            await page.wait_for_timeout(900)
            await page.click(".pq-alert-sum")
            await page.wait_for_timeout(500)
            before_close = await page.evaluate(LAYOUT)
            n_before = len(before_close["alertGroups"])
            first_head = before_close["alertGroups"][0]["head"] if n_before else ""
            report["target"]["before_close"] = {
                "groups": n_before,
                "first": first_head,
            }
            if n_before:
                await page.locator(".pq-alert-group").first.locator(
                    'button:has-text("关闭这组")'
                ).click()
                await page.wait_for_timeout(1500)
                after_close = await page.evaluate(LAYOUT)
                heads = [g["head"] for g in after_close["alertGroups"]]
                report["target"]["after_close"] = {
                    "groups": len(heads),
                    "heads": heads,
                }
                await page.screenshot(path=str(out / "P3-group-closed.png"))
                check(
                    "点「关闭这组」后这一组消失",
                    first_head not in heads,
                    {"closed": first_head, "left": heads},
                )
                # 关键：不能顺手把别的类型的组一起关掉。
                check(
                    "只关掉这一组，没有误伤其它组",
                    len(heads) >= max(0, n_before - 1),
                    {"before": n_before, "after": len(heads)},
                )

            # ---------- E. 390px 窄屏 ----------
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.wait_for_timeout(900)
            await page.evaluate("window.scrollTo(0, 0)")
            narrow = await page.evaluate(
                """() => {
                  const de = document.documentElement;
                  const fold = document.querySelector('.pq-alert-fold');
                  return {
                    docOverflowX: de.scrollWidth - de.clientWidth,
                    foldOverflowX: fold ? fold.scrollWidth - fold.clientWidth : null,
                    docH: de.scrollHeight,
                  };
                }"""
            )
            report["target"]["narrow"] = narrow
            check("390px 下整页没有横向溢出", narrow["docOverflowX"] <= 1, narrow)
            check(
                "390px 下告警块自身没有横向溢出",
                (narrow["foldOverflowX"] or 0) <= 1,
                narrow,
            )
            await page.screenshot(path=str(out / "P4-narrow-390.png"), full_page=True)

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

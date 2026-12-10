#!/usr/bin/env python3
"""「自动转录 / 自动速览」开关搬到处理队列页 + 默认开启的真浏览器验收。

守的承诺：
1. 两个开关**默认是开的**（新库不写任何设置就该开）；
2. 它们在**处理队列页顶部**、进来就能看到，不用点进设置页再翻 tab；
3. 真切一下能落库，且**一次只改一个**——切转录不会顺手把速览改掉；
4. 设置页原来的位置不再有第二个开关（一份配置只有一个写入点），而是指路牌；
5. 两个前提被违反时页面会说清楚：速览开着但转录关着、速览开着但没配文字分析模型。

全部用真实鼠标事件驱动，断言以**后端读回的值**为准。
跑法：
    ACCEPTANCE_BASE=http://127.0.0.1:9100 ACCEPTANCE_TOKEN=<token> \\
        .venv/bin/python scripts/acceptance_auto_process_toggle_ui.py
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


async def _api(page, method: str, path: str, body: dict | None = None):
    """同源 fetch，鉴权照抄前端的 localStorage token + Bearer。"""
    return await page.evaluate(
        """async ({method, path, body}) => {
          const opt = { method, credentials: 'include', headers: {} };
          const token = localStorage.getItem('token');
          if (token) opt.headers['Authorization'] = 'Bearer ' + token;
          if (body !== null) {
            opt.headers['Content-Type'] = 'application/json';
            opt.body = JSON.stringify(body);
          }
          const r = await fetch(path, opt);
          let data = null;
          try { data = await r.json(); } catch (e) { data = null; }
          return { status: r.status, data };
        }""",
        {"method": method, "path": path, "body": body},
    )


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    token = os.environ.get("ACCEPTANCE_TOKEN", "")
    if not base or not token:
        raise SystemExit("ACCEPTANCE_BASE 与 ACCEPTANCE_TOKEN 必填")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-auto-process-toggle",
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
        "screenshots": [],
    }

    def check(name: str, ok: bool, detail: object = None) -> None:
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            report["passed"] = False

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        ctx = await browser.new_context(viewport={"width": 1440, "height": 1000})
        await ctx.add_init_script(
            "try{localStorage.setItem('token', %s);}catch(e){}" % json.dumps(token)
        )
        await ctx.add_cookies(
            [{"name": "xsai_session", "value": token, "url": base,
              "httpOnly": True, "sameSite": "Lax"}]
        )
        page = await ctx.new_page()
        page.on("console",
                lambda m: report["console_errors"].append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: report["page_errors"].append(str(e)))
        page.on("response",
                lambda r: report["api_5xx"].append({"url": r.url, "status": r.status})
                if "/api/" in r.url and r.status >= 500 else None)

        async def shot(name: str, full: bool = False) -> None:
            p = out / f"{name}.png"
            await page.screenshot(path=str(p), full_page=full)
            report["screenshots"].append(str(p))

        try:
            # ---------- A. 默认值：新库不写任何设置就该是开的 ----------
            await page.goto(base + "/#/overview", wait_until="networkidle")
            await page.wait_for_timeout(800)
            defaults = await _api(page, "GET", "/api/system/process-settings")
            d = defaults["data"] or {}
            check("默认自动转录 = 开", d.get("auto_transcribe") is True, d.get("auto_transcribe"))
            check("默认自动速览 = 开", d.get("auto_analyze") is True, d.get("auto_analyze"))

            # ---------- B. 处理队列页：条在、开关在、状态字对 ----------
            await page.goto(base + "/#/pipeline", wait_until="networkidle")
            await page.wait_for_timeout(1500)
            bar = page.locator(".pq-auto-proc")
            check("处理队列页有自动加工条", await bar.count() == 1, await bar.count())
            if await bar.count() == 0:
                await shot("pipeline-no-bar", full=True)
                raise SystemExit(1)

            text = await bar.first.inner_text()
            check("条上写明「自动加工」", "自动加工" in text, text)

            switches = page.locator(".pq-auto-proc .ui-switch")
            check("条上有两个开关", await switches.count() == 2, await switches.count())
            on_count = await page.locator(".pq-auto-proc .ui-switch.on").count()
            check("两个开关初始都是开（读过默认值）", on_count == 2, on_count)
            await bar.first.screenshot(path=str(out / "pipeline-bar-both-on.png"))
            report["screenshots"].append(str(out / "pipeline-bar-both-on.png"))
            await shot("pipeline-top", full=True)

            # 这个隔离库一个模型供应商都没有，所以「速览开着但没配文字分析模型」
            # 必定成立——正好把那条警告真验一遍，而不是只在代码里存在。
            warn = page.locator(".pq-auto-proc-note.warn")
            check("没配文字分析模型时提示速览会跳过", await warn.count() == 1,
                  await warn.count())
            if await warn.count():
                warn_text = await warn.first.inner_text()
                check("警告里给出模型分配入口",
                      "文字分析模型" in warn_text and "模型接入" in warn_text, warn_text)
                await warn.first.screenshot(path=str(out / "pipeline-warn-no-text-model.png"))
                report["screenshots"].append(str(out / "pipeline-warn-no-text-model.png"))

            # 不滚动也能看见：条必须在首屏内，否则「显眼」是假的。
            box = await bar.first.bounding_box()
            in_view = bool(box) and box["y"] + box["height"] <= 1000
            check("自动加工条在首屏内（无需滚动）", in_view, box)

            # ---------- C. 真实点击关「转录」：落库且只改这一个 ----------
            transcribe_sw = page.locator(".pq-auto-proc-field", has_text="转录").locator(".ui-switch")
            await transcribe_sw.first.click()
            await page.wait_for_timeout(1500)
            after = (await _api(page, "GET", "/api/system/process-settings"))["data"] or {}
            check("点关转录后后端 auto_transcribe=False",
                  after.get("auto_transcribe") is False, after.get("auto_transcribe"))
            check("切转录没有顺手改掉速览",
                  after.get("auto_analyze") is True, after.get("auto_analyze"))
            check("界面开关同步变关",
                  await page.locator(".pq-auto-proc .ui-switch.on").count() == 1,
                  await page.locator(".pq-auto-proc .ui-switch.on").count())

            # 速览开着但转录关着 → 必须说清「转录仍会跑」。
            # 只取不带 .warn 的那条：.warn 是「没配模型」，是另一件事。
            hint = page.locator(".pq-auto-proc-note:not(.warn)")
            check("有「速览依赖转录」的说明", await hint.count() >= 1, await hint.count())
            hint_text = " ".join(await hint.all_inner_texts())
            check("说明里点出转录会照常跑", "转录" in hint_text and "速览" in hint_text, hint_text)
            await bar.first.screenshot(path=str(out / "pipeline-bar-analyze-only.png"))
            report["screenshots"].append(str(out / "pipeline-bar-analyze-only.png"))

            # ---------- D. 再点开回来：两个都开 ----------
            await transcribe_sw.first.click()
            await page.wait_for_timeout(1500)
            back = (await _api(page, "GET", "/api/system/process-settings"))["data"] or {}
            check("再点一次恢复 auto_transcribe=True",
                  back.get("auto_transcribe") is True, back.get("auto_transcribe"))
            check("恢复后速览仍是 True", back.get("auto_analyze") is True, back.get("auto_analyze"))

            # ---------- E. 关速览：落库、且不触发「缺模型」提示 ----------
            analyze_sw = page.locator(".pq-auto-proc-field", has_text="速览").locator(".ui-switch")
            await analyze_sw.first.click()
            await page.wait_for_timeout(1500)
            off = (await _api(page, "GET", "/api/system/process-settings"))["data"] or {}
            check("点关速览后后端 auto_analyze=False",
                  off.get("auto_analyze") is False, off.get("auto_analyze"))
            check("关速览后转录保持 True", off.get("auto_transcribe") is True,
                  off.get("auto_transcribe"))
            check("速览关掉后不再显示依赖说明",
                  await page.locator(".pq-auto-proc-note:not(.warn)").count() == 0,
                  await page.locator(".pq-auto-proc-note:not(.warn)").count())
            # 速览一关，「没配文字分析模型」也不该再催——那一步已经不打算跑了。
            check("速览关掉后不再催配模型",
                  await page.locator(".pq-auto-proc-note.warn").count() == 0,
                  await page.locator(".pq-auto-proc-note.warn").count())
            await shot("pipeline-transcribe-only", full=True)

            # 复原：把速览开回来，别在环境里留下被改过的配置。
            await analyze_sw.first.click()
            await page.wait_for_timeout(1200)

            # ---------- F. 设置页不再有第二个写入点，只有指路牌 ----------
            await page.goto(base + "/#/system", wait_until="networkidle")
            await page.wait_for_timeout(1200)
            await page.locator("button.ui-tab", has_text="视频理解").first.click()
            await page.wait_for_timeout(900)
            # 必须限定在**当前可见的那个 pane** 里数。
            # el-tab-pane 是 v-show 隐藏（display:none），里面的文字和控件仍在 DOM 里，
            # 不限定范围就会把「爆款拆解」tab 里同名但不同义的「自动转录」
            # （命中阈值后要不要给拆解补转录）一并算进来，误判成「还有第二个开关」。
            pane = page.locator("#pane-process")
            labels = await pane.locator(".el-form-item__label").all_inner_texts()
            auto_items = [t for t in labels if "自动转录" in t or "自动速览" in t]
            check("设置页仍有指向开关的条目（指路牌）", len(auto_items) == 1, auto_items)
            link = pane.locator("a.proc-elsewhere")
            check("指路牌是一个链接", await link.count() == 1, await link.count())
            if await link.count():
                href = await link.first.get_attribute("href")
                check("指路牌指向处理队列", href and "pipeline" in href, href)
            switches_in_settings = await pane.locator(
                ".el-form-item:has-text('自动转录') .el-switch"
            ).count()
            check("视频理解页这个位置没有第二个开关", switches_in_settings == 0,
                  switches_in_settings)
            await page.screenshot(path=str(out / "settings-signpost.png"), full_page=True)
            report["screenshots"].append(str(out / "settings-signpost.png"))

            # 点指路牌真的跳到处理队列（真实点击，不靠改 URL）
            if await link.count():
                await link.first.click()
                await page.wait_for_timeout(1200)
                check("点指路牌跳到处理队列页", page.url.endswith("#/pipeline"), page.url)

            # ---------- G. 窄屏（390px）不横向溢出 ----------
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.goto(base + "/#/pipeline", wait_until="networkidle")
            await page.wait_for_timeout(1500)
            overflow = await page.evaluate(
                "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
            )
            check("390px 无横向溢出", overflow <= 1, overflow)
            narrow_bar = page.locator(".pq-auto-proc")
            check("窄屏下自动加工条仍在", await narrow_bar.count() == 1, None)
            await page.screenshot(path=str(out / "pipeline-narrow.png"), full_page=True)
            report["screenshots"].append(str(out / "pipeline-narrow.png"))

            check("无 console error", not report["console_errors"], report["console_errors"][:5])
            check("无 page error", not report["page_errors"], report["page_errors"][:5])
            check("无 5xx", not report["api_5xx"], report["api_5xx"][:5])
        finally:
            await browser.close()

    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    failed = [c for c in report["checks"] if not c["ok"]]
    print(f"checks={len(report['checks'])} failed={len(failed)} passed={report['passed']}")
    for c in failed:
        print(f"  FAIL {c['name']}: {c['detail']}")
    print(f"evidence: {out}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

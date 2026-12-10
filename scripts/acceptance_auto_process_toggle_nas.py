#!/usr/bin/env python3
"""「自动加工」常驻条在 NAS 生产实例上的**只读**验收（v1.0.36）。

与 ``acceptance_auto_process_toggle_ui.py`` 的分工：

- 隔离实例那个脚本会真的点开关、改配置，用来证明「点击 → 落库 → 一次只改一个」
  这条链路；它在空库上跑，改坏了也没关系。
- 这个脚本跑在**用户真实数据和生产配置**上，所以只读：只看渲染、默认状态、
  指路牌、窄屏与报错。不点开关，不改任何配置。

真实行为（新素材下载完自动排转录）由 SQL 侧独立核对，不在这里重做。

跑法：
    ACCEPTANCE_BASE=http://<nas>:9100 ACCEPTANCE_TOKEN=<token> \\
        .venv/bin/python scripts/acceptance_auto_process_toggle_nas.py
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


async def _api(page, method: str, path: str):
    return await page.evaluate(
        """async ({method, path}) => {
          const opt = { method, credentials: 'include', headers: {} };
          const token = localStorage.getItem('token');
          if (token) opt.headers['Authorization'] = 'Bearer ' + token;
          const r = await fetch(path, opt);
          let data = null;
          try { data = await r.json(); } catch (e) { data = null; }
          return { status: r.status, data };
        }""",
        {"method": method, "path": path},
    )


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    token = os.environ.get("ACCEPTANCE_TOKEN", "")
    if not base or not token:
        raise SystemExit("ACCEPTANCE_BASE 与 ACCEPTANCE_TOKEN 必填")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-auto-process-toggle-nas",
        )
    )
    out.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "passed": True,
        "base": base,
        "read_only": True,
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

        try:
            # 版本先确认：不要在一个不是 v1.0.36 的实例上证 v1.0.36 的东西。
            await page.goto(base + "/#/overview", wait_until="networkidle")
            await page.wait_for_timeout(1000)
            ver = (await _api(page, "GET", "/api/system/version"))["data"] or {}
            check("实例版本是 v1.0.36", ver.get("app_version") == "v1.0.36",
                  ver.get("app_version"))
            check("数据库与代码同版本", ver.get("db_in_sync") is True, ver.get("db_in_sync"))

            settings = (await _api(page, "GET", "/api/system/process-settings"))["data"] or {}
            check("生产库 auto_transcribe 为开", settings.get("auto_transcribe") is True,
                  settings.get("auto_transcribe"))
            check("生产库 auto_analyze 为开", settings.get("auto_analyze") is True,
                  settings.get("auto_analyze"))

            # 队列页：条形可见、状态与后端一致
            await page.goto(base + "/#/pipeline", wait_until="networkidle")
            await page.wait_for_timeout(2500)
            bar = page.locator(".pq-auto-proc")
            check("处理队列页有自动加工条", await bar.count() == 1, await bar.count())
            if await bar.count() == 0:
                await page.screenshot(path=str(out / "nas-pipeline-no-bar.png"), full_page=True)
                report["screenshots"].append(str(out / "nas-pipeline-no-bar.png"))
                raise SystemExit(1)

            box = await bar.first.bounding_box()
            check("自动加工条在首屏内（无需滚动）",
                  bool(box) and box["y"] + box["height"] <= 1000, box)
            on_count = await page.locator(".pq-auto-proc .ui-switch.on").count()
            check("界面上两个开关都是开", on_count == 2, on_count)
            text = await bar.first.inner_text()
            check("条上写明「自动加工」", "自动加工" in text, text.replace("\n", " | "))

            await bar.first.screenshot(path=str(out / "nas-pipeline-bar.png"))
            report["screenshots"].append(str(out / "nas-pipeline-bar.png"))
            await page.screenshot(path=str(out / "nas-pipeline-top.png"), full_page=True)
            report["screenshots"].append(str(out / "nas-pipeline-top.png"))

            # 设置页：只剩指路牌
            await page.goto(base + "/#/system", wait_until="networkidle")
            await page.wait_for_timeout(1500)
            await page.locator("button.ui-tab", has_text="视频理解").first.click()
            await page.wait_for_timeout(900)
            pane = page.locator("#pane-process")
            link = pane.locator("a.proc-elsewhere")
            check("设置页视频理解 pane 里有指路牌链接", await link.count() == 1,
                  await link.count())
            switches = await pane.locator(
                ".el-form-item:has-text('自动转录') .el-switch").count()
            check("设置页不再有第二个开关", switches == 0, switches)
            await page.screenshot(path=str(out / "nas-settings-signpost.png"), full_page=True)
            report["screenshots"].append(str(out / "nas-settings-signpost.png"))

            # 其它页面回归：升级别把别处弄坏
            for name, path in (("assets", "/#/assets"), ("models", "/#/models"),
                               ("followed", "/#/followed-creators")):
                await page.goto(base + path, wait_until="networkidle")
                await page.wait_for_timeout(1200)
                await page.screenshot(path=str(out / f"nas-{name}.png"), full_page=True)
                report["screenshots"].append(str(out / f"nas-{name}.png"))

            # 窄屏
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.goto(base + "/#/pipeline", wait_until="networkidle")
            await page.wait_for_timeout(2000)
            overflow = await page.evaluate(
                "() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
            check("390px 无横向溢出", overflow <= 1, overflow)
            await page.screenshot(path=str(out / "nas-pipeline-narrow.png"), full_page=True)
            report["screenshots"].append(str(out / "nas-pipeline-narrow.png"))

            check("无 console error", not report["console_errors"],
                  report["console_errors"][:5])
            check("无 page error", not report["page_errors"], report["page_errors"][:5])
            check("无 5xx", not report["api_5xx"], report["api_5xx"][:5])
        finally:
            await browser.close()

    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    failed = [c for c in report["checks"] if not c["ok"]]
    print(f"checks={len(report['checks'])} failed={len(failed)} passed={report['passed']}")
    for c in failed:
        print(f"  FAIL {c['name']}: {c['detail']}")
    print(f"evidence: {out}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

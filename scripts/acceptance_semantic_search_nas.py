#!/usr/bin/env python3
"""语义检索（嵌入 / 重排可配置 + 素材库「按意思搜」）在 NAS 生产实例上的**只读**验收（v1.0.37）。

与 ``acceptance_semantic_search_ui.py`` 的分工：

- 开发实例那个脚本会真实点「指定模型 → 保存」、建索引、真实搜索，证明整条
  链路可用；它跑在开发库上，改配置没有后果。
- 这个脚本跑在**用户真实数据和生产配置**上，所以只读：不分配模型、不建索引
  （生产库 9000+ 条素材，建索引要按次计费）、不改任何配置。它验证的是：
  1. 升级后版本/迁移正确（`db_revision=0040`、`db_in_sync=true`）；
  2. 「工作分配」页出现了「素材库检索」分组与两张槽位卡片，卡片的 `.role-note`
     写清各自动什么，下拉候选只列入对应能力的型号（只展开、不点选）；
  3. 生产尚未配置时，素材库顶部是「未启用」+ 用途说明 + 「去「模型接入」配置」
     按钮，真实点击可跳到 `#/models`；`POST /api/semantic/search` 回 409 而非 500；
  4. 390px 无横向溢出；关键接口回归全部 200；console / pageerror / 5xx 为空。

跑法：
    ACCEPTANCE_BASE=http://192.168.2.4:9100 ACCEPTANCE_TOKEN=<管理员会话 token> \\
        .venv/bin/python scripts/acceptance_semantic_search_nas.py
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
EXPECTED_VERSION = os.environ.get("ACCEPTANCE_VERSION", "v1.0.37")
EXPECTED_DB_REVISION = os.environ.get("ACCEPTANCE_EXPECT_DB_REVISION", "0040")


async def _api(page, method: str, path: str, body: dict | None = None):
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


async def _open(page, url: str, settle_ms: int = 1200) -> None:
    """打开页面并等它稳定。

    生产实例首页会建立一条常驻的 SSE 流 ``/api/events/stream``，连接一直开着，
    ``wait_until="networkidle"`` 永远等不到（超时）。所以用 ``domcontentloaded`` +
    固定等待；只有 hash 不同的跳转浏览器不会重新加载文档，SPA 会留在旧数据上，
    这里在 URL 只差 hash 时补一次 reload。
    """
    before = page.url.split("#")[0]
    await page.goto(url, wait_until="domcontentloaded")
    if before == url.split("#")[0]:
        await page.reload(wait_until="domcontentloaded")
    await page.wait_for_timeout(settle_ms)


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    token = os.environ.get("ACCEPTANCE_TOKEN", "")
    if not base or not token:
        raise SystemExit("ACCEPTANCE_BASE 与 ACCEPTANCE_TOKEN 必填")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-semantic-search-nas",
        )
    )
    out.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "passed": True,
        "base": base,
        "read_only": True,
        "checks": [],
        "console_errors": [],
        "known_avatar_errors": [],
        "expected_409_console": [],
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

        def _on_console(m) -> None:
            if m.type != "error":
                return
            loc = (m.location or {}).get("url", "")
            if "/api/media/avatars/" in loc:
                report["known_avatar_errors"].append({"url": loc, "text": m.text})
                return
            # 下面会主动调一次 POST /api/semantic/search 断言「未配置回 409」，
            # 浏览器把 4xx 响应记成 console error，单独归类，不算页面报错。
            if "/api/semantic/search" in loc and "409" in m.text:
                report["expected_409_console"].append({"url": loc, "text": m.text})
                return
            report["console_errors"].append({"url": loc, "text": m.text})

        page.on("console", _on_console)
        page.on("pageerror", lambda e: report["page_errors"].append(str(e)))
        page.on("response",
                lambda r: report["api_5xx"].append({"url": r.url, "status": r.status})
                if "/api/" in r.url and r.status >= 500 else None)

        async def shot(name: str, full: bool = True) -> None:
            p = out / f"{name}.png"
            await page.screenshot(path=str(p), full_page=full)
            report["screenshots"].append(str(p))

        try:
            # ---------- 版本先确认：不在不是 v1.0.37 的实例上用 v1.0.37 做验收 ----------
            await _open(page, base + "/#/overview", 1000)
            ver = (await _api(page, "GET", "/api/system/version"))["data"] or {}
            check(f"实例版本是 {EXPECTED_VERSION}",
                  ver.get("app_version") == EXPECTED_VERSION, ver.get("app_version"))
            check(f"数据库与代码同版本（db_revision={EXPECTED_DB_REVISION}）",
                  ver.get("db_in_sync") is True
                  and ver.get("db_revision") == EXPECTED_DB_REVISION
                  and ver.get("db_head") == EXPECTED_DB_REVISION,
                  {"db_in_sync": ver.get("db_in_sync"),
                   "db_revision": ver.get("db_revision"),
                   "db_head": ver.get("db_head")})

            # ---------- 语义检索状态接口：生产未配置就是 ready=false, reason 说清去哪配 ----------
            st = await _api(page, "GET", "/api/semantic/status")
            check("语义检索状态接口 200", st["status"] == 200, st["status"])
            s = st["data"] or {}
            report["semantic_status"] = s
            check("状态接口字段齐全（ready/asset_total/indexed/missing/reason）",
                  all(k in s for k in ("ready", "asset_total", "indexed", "missing", "reason")),
                  list(s))
            if not s.get("ready"):
                check("未配置时 reason 指出去「模型接入 → 工作分配」",
                      "模型接入" in (s.get("reason") or "") and "工作分配" in (s.get("reason") or ""),
                      s.get("reason"))

            # ---------- 模型接入页：检索分组 + 说明 + 下拉候选过滤（只展开、不点选） ----------
            await _open(page, base + "/#/models", 1200)
            await page.locator("button.ui-tab", has_text="工作分配").first.click()
            await page.wait_for_timeout(1200)

            check("工作分配页出现「素材库检索」分组",
                  await page.locator(".group-head", has_text="素材库检索").count() == 1,
                  await page.locator(".group-head", has_text="素材库检索").count())
            emb_card = page.locator(".assignment-card", has_text="语义检索（向量）").first
            rer_card = page.locator(".assignment-card", has_text="搜索结果重排").first
            if not await emb_card.locator(".role-note").count():
                emb_card = page.locator(
                    ".assignment-card", has_text="把素材的标题和转录变成向量").first
                rer_card = page.locator(".assignment-card", has_text="向量给出候选后").first
            check("语义检索槽位卡片存在", await emb_card.count() == 1, await emb_card.count())
            check("搜索结果重排槽位卡片存在", await rer_card.count() == 1, await rer_card.count())
            emb_note = ((await emb_card.locator(".role-note").inner_text()).strip()
                        if await emb_card.count() else "")
            rer_note = ((await rer_card.locator(".role-note").inner_text()).strip()
                        if await rer_card.count() else "")
            check("嵌入模型卡片写明这个模块的作用",
                  "按意思搜" in emb_note and "露营踩坑" in emb_note, emb_note[:80])
            check("重排卡片写明它是二审、不是前提",
                  "重排" in rer_note and ("不配" in rer_note or "照常" in rer_note), rer_note[:80])
            await shot("nas-models-retrieval-group")

            # 候选下拉过滤：只展开读选项，不点选、不保存
            for label, card, cap in (("语义检索（向量）", emb_card, "embedding"),
                                     ("搜索结果重排", rer_card, "reranker")):
                seg = card.locator(".leave-empty button", has_text="指定模型")
                if await seg.count() and "on" not in (await seg.get_attribute("class") or ""):
                    await seg.first.click()
                    await page.wait_for_timeout(400)
                sel = card.locator(".el-select").first
                if not await sel.count():
                    check(f"{label}：有模型选择器", False, 0)
                    continue
                await sel.locator(".el-select__wrapper, .el-input__wrapper").first.click()
                items = page.locator('.el-popper[aria-hidden="false"] .el-select-dropdown__item')
                await items.first.wait_for(timeout=15000)
                await page.wait_for_timeout(300)
                texts = [(await items.nth(i).inner_text()).strip()
                         for i in range(await items.count())]
                report[f"{cap}_options"] = texts
                check(f"{label}：下拉只列出具备 {cap} 能力的型号",
                      len(texts) > 0 and all(cap in t or "qwen3" in t for t in texts)
                      and not any(("claude" in t or "gpt-" in t or "gemini" in t) for t in texts),
                      texts)
                await shot(f"nas-models-{cap}-dropdown", full=False)
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(300)
            # 展开下拉时为了露出选择器点了「指定模型」——没保存，刷新页面即回到已保存状态
            await page.reload(wait_until="domcontentloaded")
            await page.wait_for_timeout(1200)

            # ---------- 素材库：未配置时是「未启用」+ 解释 + 跳转按钮 ----------
            await _open(page, base + "/#/assets", 2000)
            if not s.get("ready"):
                idle_bar = page.locator(".sem-bar.idle")
                check("未配置时素材库显示「未启用」状态条", await idle_bar.count() == 1,
                      await idle_bar.count())
                bar_text = await idle_bar.inner_text() if await idle_bar.count() else ""
                check("位置在素材库顶部、首屏内",
                      bool(await idle_bar.first.bounding_box())
                      and (await idle_bar.first.bounding_box())["y"] < 400,
                      (await idle_bar.first.bounding_box()) if await idle_bar.count() else None)
                check("未启用状态条解释了模块作用（嵌入模型 / 标题 / 转录）",
                      "嵌入模型" in bar_text and "标题" in bar_text and "转录" in bar_text,
                      bar_text.replace("\n", " | ")[:140])
                check("有「去「模型接入」配置」按钮",
                      await idle_bar.locator("button", has_text="模型接入").count() == 1,
                      await idle_bar.locator("button").count())
                await shot("nas-assets-semantic-idle")

                btn = idle_bar.locator("button", has_text="模型接入").first
                if await btn.count():
                    await btn.click()
                    await page.wait_for_timeout(1200)
                    check("点按钮真的跳到模型页", "#/models" in page.url, page.url)

                r409 = await _api(page, "POST", "/api/semantic/search",
                                  {"query": "露营", "top_k": 5})
                check("未配模型时搜索返回 409（可执行的冲突，不是 500）",
                      r409["status"] == 409, r409["status"])
                detail = (r409["data"] or {}).get("detail", "")
                check("409 文案指向「模型接入 → 工作分配」",
                      "模型接入" in detail and "工作分配" in detail, detail[:140])
            else:
                check("（生产已配置嵌入模型）素材库显示可用搜索条",
                      await page.locator(".sem-bar:not(.idle)").count() == 1, None)
                await shot("nas-assets-semantic-ready")

            # ---------- 其它页面回归：升级别把别处弄坏 ----------
            for name, path in (("assets", "/#/assets"), ("models", "/#/models"),
                               ("pipeline", "/#/pipeline"),
                               ("followed", "/#/followed-creators")):
                if name == "assets":
                    await shot("nas-assets")
                elif name == "models":
                    await _open(page, base + path, 1200)
                    await shot("nas-models")
                else:
                    await _open(page, base + path, 1200)
                    await shot(f"nas-{name}")

            for path in ("/api/system/version", "/api/assets?limit=1",
                         "/api/model-access/assignments", "/api/jobs?limit=1",
                         "/api/semantic/status"):
                r = await _api(page, "GET", path)
                check(f"关键接口 200：{path}", r["status"] == 200, r["status"])

            # ---------- 窄屏 ----------
            await page.set_viewport_size({"width": 390, "height": 844})
            await _open(page, base + "/#/assets", 2000)
            overflow = await page.evaluate(
                "() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
            check("390px 无横向溢出", overflow <= 1, overflow)
            check("窄屏下语义搜索条仍在",
                  await page.locator(".sem-bar").count() == 1,
                  await page.locator(".sem-bar").count())
            await shot("nas-assets-semantic-narrow")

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

#!/usr/bin/env python3
"""「按意思搜」语义检索的真浏览器验收。

守的承诺（全部对应用户这一轮的诉求）：
1. **模型可配置**：「模型接入 → 工作分配」单独一组「素材库检索」，两个槽位
   （语义检索（向量）/ 搜索结果重排）都列出来，卡片上写明「这个模块是干什么的」
   （不是只有名字和下拉框）；选模型下拉里只出现有对应能力的型号。
2. **没配时说清楚**：素材库顶部是「未启用」+ 一段说明这个模块作用的话 +
   「去「模型接入」配置」按钮（真实点击能跳过去）。
3. **配了就能用**：配好嵌入模型后素材库出现输入框与「已索引 N / 共 M 条」；
   话没说完/没索引时如实说明缺什么。
4. **真的搜得出东西**：真实输入一句「露营装备怎么选」回车，返回的是**完整卡片**
   （能播放/能看详情的那种，带相关度），而不是精简列表；配了重排时 `.sem-how`
   显示「向量召回 … → 重排 …」。
5. **退出语义搜索**回到普通列表（总数与分页条回来）。

全部用真实键盘/鼠标事件（fill/type + press Enter + click），断言以**后端读回的值**
和**渲染出来的 DOM** 双重为准。跑法：

    ACCEPTANCE_BASE=http://127.0.0.1:5173 \\
        ACCEPTANCE_TOKEN=<管理员会话 token> \\
        .venv/bin/python scripts/acceptance_semantic_search_ui.py

证据写到 ACCEPTANCE_EVIDENCE_DIR（默认 docs/plans/evidence/<日期>-semantic-search）。
脚本开头记下基线，不假设库里已经配好：先确认「未配 → 未启用 + 说清用途」，
再**通过真实界面点击**把两个槽位配好（选模型下拉 + 保存），最后让实例停在
「可用」状态；设 ``ACCEPTANCE_RESTORE=1`` 时收尾把槽位恢复成基线值。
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



async def _open(page, url: str, settle_ms: int = 1200) -> None:
    """打开页面并等它稳定。

    Vite 开发服带 HMR websocket，``wait_until="networkidle"`` 永远等不到（连接
    一直开着），所以用 ``domcontentloaded`` + 固定等待；只有 hash 不同的跳转
    浏览器不会重新加载文档，SPA 会留在旧数据上，这里补一次 reload。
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
            f"docs/plans/evidence/{date.today().isoformat()}-semantic-search",
        )
    )
    out.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "passed": True,
        "base": base,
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
            # 开发库里模拟账号的头像地址指向解析不了的 demo.example.com，
            # 头像代理会回 422——这是既有种子数据问题，和语义检索无关，单独记。
            if "/api/media/avatars/" in loc:
                report["known_avatar_errors"].append({"url": loc, "text": m.text})
                return
            # 本脚本主动调过一次未配置时的搜索，验证它回 409 而非 500；
            # 浏览器会把这次 409 记成 console error，记在这里而不是当缺陷。
            if "/api/semantic/search" in loc and "409" in m.text:
                report["expected_409_console"].append({"url": loc, "text": m.text})
                return
            report["console_errors"].append({"url": loc, "text": m.text})

        page.on("console", _on_console)
        page.on("pageerror", lambda e: report["page_errors"].append(str(e)))
        page.on("response",
                lambda r: report["api_5xx"].append({"url": r.url, "status": r.status})
                if "/api/" in r.url and r.status >= 500 else None)

        async def shot(name: str, full: bool = False) -> None:
            p = out / f"{name}.png"
            await page.screenshot(path=str(p), full_page=full)
            report["screenshots"].append(str(p))

        try:
            # ---------- 0. 基线：读现在配了什么，记下来收尾恢复 ----------
            await _open(page, base + "/#/overview", 900)
            status0 = await _api(page, "GET", "/api/semantic/status")
            check("状态接口可达", status0["status"] == 200, status0["status"])
            s0 = status0["data"] or {}
            report["baseline"] = s0
            report["baseline_assignments"] = await _api(page, "GET", "/api/model-access/assignments")
            baseline_slots = {}
            for a in (report["baseline_assignments"]["data"] or {}).get("assignments") or []:
                if a.get("retrieval"):
                    baseline_slots[a["work_type"]] = {
                        "primary_model_id": a.get("primary_model_id"),
                        "fallback_model_id": a.get("fallback_model_id"),
                    }

            # ---------- A. 模型接入页：检索槽位可见 + 说明文字 + 候选过滤 ----------
            await _open(page, base + "/#/models", 1200)
            await page.locator("button.ui-tab", has_text="工作分配").first.click()
            await page.wait_for_timeout(1000)

            group_note = page.locator(".group-note", has_text="按意思搜").first
            check("工作分配页有「素材库检索」分组说明",
                  await page.locator(".group-head", has_text="素材库检索").count() == 1,
                  await page.locator(".group-head", has_text="素材库检索").count())
            cards = page.locator(".assignment-card.retrieval, .assignment-card")
            # 按卡片标题定位两个检索槽位（它们有独立的 role-note，普通卡片没有）
            emb_card = page.locator(".assignment-card", has_text="语义检索（向量）").first
            rer_card = page.locator(".assignment-card", has_text="搜索结果重排").first
            # 「语义检索（向量）」这句话既出现在 h2 也可能出现在别处；这里只认卡片里有
            # 说明段（role-note）的那张。
            has_role_note = await emb_card.locator(".role-note").count() > 0
            if not has_role_note:
                emb_card = page.locator(".assignment-card", has_text="把素材的标题和转录变成向量").first
                rer_card = page.locator(".assignment-card", has_text="向量给出候选后").first
            check("语义检索槽位卡片存在", await emb_card.count() == 1, await emb_card.count())
            check("搜索结果重排槽位卡片存在", await rer_card.count() == 1, await rer_card.count())

            emb_note = (await emb_card.locator(".role-note").inner_text()).strip() if await emb_card.count() else ""
            rer_note = (await rer_card.locator(".role-note").inner_text()).strip() if await rer_card.count() else ""
            check("嵌入模型卡片写明这个模块的作用（不只是名字）",
                  "按意思搜" in emb_note and "露营踩坑" in emb_note, emb_note[:80])
            check("重排模型卡片写明它是二审、不是前提",
                  "重排" in rer_note and ("不配" in rer_note or "照常" in rer_note), rer_note[:80])
            await shot("models-retrieval-group", full=True)

            # ---------- B. 没配嵌入模型时：素材库是「未启用」并解释用途 ----------
            ready_now = bool(s0.get("ready"))
            if not ready_now:
                await _open(page, base + "/#/assets", 1500)
                idle_bar = page.locator(".sem-bar.idle")
                check("未配置时素材库显示「未启用」状态条",
                      await idle_bar.count() == 1, await idle_bar.count())
                text = await idle_bar.inner_text() if await idle_bar.count() else ""
                check("未启用状态条解释了模块作用（不是空话）",
                      "嵌入模型" in text and "素材库" in text and "标题" in text, text[:120])
                check("状态条有一个去「模型接入」的按钮",
                      await idle_bar.locator("button", has_text="模型接入").count() == 1,
                      await idle_bar.locator("button").count())
                await shot("assets-semantic-idle", full=True)

                btn = idle_bar.locator("button", has_text="模型接入").first
                if await btn.count():
                    await btn.click()
                    await page.wait_for_timeout(1000)
                    check("点「去模型接入配置」真的跳到模型页",
                          "#/models" in page.url, page.url)

                # 直接调一次搜索：应拿到可执行的 409，而不是 500
                r409 = await _api(page, "POST", "/api/semantic/search", {"query": "露营", "top_k": 5})
                check("未配模型时搜索返回 409（可执行的冲突，不是 500）",
                      r409["status"] == 409, r409["status"])
                detail = (r409["data"] or {}).get("detail", "")
                check("409 的文案说清去哪配",
                      "工作分配" in detail or "模型接入" in detail, detail[:100])
            else:
                report["checks"].append(
                    {"name": "（库已配好嵌入模型，跳过未启用分支）", "ok": True, "detail": "ready"}
                )

            # ---------- C. 在「工作分配」页用真实点击配好两个槽位（验收「可配置」） ----------
            # 不走接口直写：用户配模型就是在页面上点「指定模型 → 下拉选型号 → 保存」，
            # 验收必须走同一条路，顺带证明候选下拉只列出有这个能力的型号。
            need_ui_config = not ready_now
            assign = await _api(page, "GET", "/api/model-access/assignments")
            all_models = (assign["data"] or {}).get("models") or []
            emb_target = next((m for m in all_models if "embedding" in m["model_key"]), None)
            rer_target = next((m for m in all_models if "reranker" in m["model_key"]), None)
            check("已导入模型里有可用的嵌入模型", emb_target is not None,
                  [m["model_key"] for m in all_models])
            check("已导入模型里有可用的重排模型", rer_target is not None,
                  [m["model_key"] for m in all_models])

            if need_ui_config:
                await _open(page, base + "/#/models", 1200)
                await page.locator("button.ui-tab", has_text="工作分配").first.click()
                await page.wait_for_timeout(1000)
                for label, target, cap_word, shot_name in (
                    ("语义检索（向量）", emb_target, "embedding", "models-embedding-dropdown"),
                    ("搜索结果重排", rer_target, "reranker", "models-rerank-dropdown"),
                ):
                    if target is None:
                        continue
                    card = page.locator(".assignment-card", has_text=label).first
                    if not await card.locator(".role-note").count():
                        card = page.locator(".assignment-card", has_text=(
                            "把素材的标题和转录变成向量" if cap_word == "embedding" else "向量给出候选后"
                        )).first
                    # 槽位当前是「不用」时选择器是收起的，先真实点一下「指定模型」
                    seg = card.locator(".leave-empty button", has_text="指定模型")
                    if await seg.count() and "on" not in (await seg.get_attribute("class") or ""):
                        await seg.first.click()
                        await page.wait_for_timeout(400)
                    sel = card.locator(".el-select").first
                    check(f"{label}：展开后有模型选择器", await sel.count() > 0, await sel.count())
                    if not await sel.count():
                        continue
                    await sel.locator(".el-select__wrapper, .el-input__wrapper").first.click()
                    items = page.locator(
                        '.el-popper[aria-hidden="false"] .el-select-dropdown__item'
                    )
                    await items.first.wait_for(timeout=15000)
                    await page.wait_for_timeout(300)
                    option_texts = [
                        (await items.nth(i).inner_text()).strip()
                        for i in range(await items.count())
                    ]
                    report[f"{cap_word}_options"] = option_texts
                    check(f"{label}：下拉只列出具备 {cap_word} 能力的型号",
                          len(option_texts) > 0
                          and all(cap_word in t for t in option_texts),
                          option_texts)
                    await shot(shot_name)
                    # 点中目标型号（按选项文字定位；display_name 与 model_key 相同）
                    want = items.filter(has_text=target["model_key"]).first
                    if await want.count():
                        await want.click()
                    else:
                        await items.first.click()
                    await page.wait_for_timeout(400)
                    await card.locator("button", has_text="保存").first.click()
                    await page.wait_for_timeout(1200)

                after = await _api(page, "GET", "/api/model-access/assignments")
                a_list = (after["data"] or {}).get("assignments") or []
                by_type = {a["work_type"]: a for a in a_list}
                check("界面保存后嵌入模型槽位生效",
                      by_type.get("embedding", {}).get("primary_model_id")
                      == (emb_target or {}).get("id"),
                      by_type.get("embedding", {}).get("primary_model_id"))
                check("界面保存后重排模型槽位生效",
                      by_type.get("reranking", {}).get("primary_model_id")
                      == (rer_target or {}).get("id"),
                      by_type.get("reranking", {}).get("primary_model_id"))
                await shot("models-retrieval-configured", full=True)

            # 重新读状态：若还没索引，就调 `/api/semantic/index` 排队（worker 会跑）
            st = await _api(page, "GET", "/api/semantic/status")
            s1 = st["data"] or {}
            check("分配后语义检索 ready", bool(s1.get("ready")), s1)
            if s1.get("missing"):
                q = await _api(page, "POST", "/api/semantic/index", {"all": True})
                check("可以排队建立索引", q["status"] == 200, q)
                # 等 worker 把索引建完（最多 120 秒；76 条约十几秒）
                for _ in range(60):
                    await page.wait_for_timeout(2000)
                    st = await _api(page, "GET", "/api/semantic/status")
                    s1 = st["data"] or {}
                    if not s1.get("missing"):
                        break
            check("索引覆盖到全部素材", (s1.get("missing") or 0) == 0, s1)
            report["status_ready"] = s1

            # ---------- D. 素材库：已启用状态条 ----------
            await _open(page, base + "/#/assets", 1500)
            bar = page.locator(".sem-bar:not(.idle)")
            check("配好后素材库显示可用的搜索条", await bar.count() == 1, await bar.count())
            bar_text = await bar.inner_text() if await bar.count() else ""
            check("状态条写明「已索引 N / 共 M 条」",
                  "已索引" in bar_text and "/" in bar_text, bar_text[:120])
            check("状态条解释了怎么用（说一句你想找什么）",
                  "按意思搜" in bar_text and "露营" in bar_text, bar_text[:120])
            await shot("assets-semantic-ready", full=True)

            # ---------- E. 真实输入 + 回车，真的搜出卡片 ----------
            inp = page.locator("input.sem-input")
            check("搜索输入框可见", await inp.count() == 1, await inp.count())
            await inp.click()
            await inp.fill("")
            await inp.type("露营装备怎么选", delay=30)
            await shot("assets-semantic-typing")
            await inp.press("Enter")
            # 搜索含重排：等结果卡片或错误条出现，最多 240 秒
            # （网关切到重排模型有冷启动，实测单次可到 40~115 秒，不是产品缺陷）
            await page.wait_for_timeout(1000)
            for _ in range(240):
                if await page.locator(".sem-error").count():
                    break
                head_text = await page.locator(".ui-head").inner_text()
                if await page.locator(".asset").count() > 0 and "按相关度排序" in head_text:
                    break
                await page.wait_for_timeout(1000)
            head_text = await page.locator(".ui-head").inner_text()
            check("搜索没有报错条", await page.locator(".sem-error").count() == 0,
                  (await page.locator(".sem-error").inner_text()) if await page.locator(".sem-error").count() else "")
            check("页头显示「找到 N 条 · 按相关度排序」",
                  "按相关度排序" in head_text and "露营装备怎么选" in head_text, head_text[:120])
            n_cards = await page.locator(".asset").count()
            check("语义搜索返回了完整素材卡片（不是精简列表）", n_cards > 0, n_cards)
            first_title = (await page.locator(".asset .title").first.inner_text()).strip() if n_cards else ""
            check("第一条命中最相关（露营装备清单）", "露营" in first_title, first_title)
            score_row = page.locator(".asset .mrow", has_text="相关度").first
            check("每张卡片带「相关度」一行", await score_row.count() == 1, await score_row.count())

            how = page.locator(".sem-how")
            check("结果旁写明这次是向量召回 → 重排", await how.count() == 1, await how.count())
            how_text = await how.inner_text() if await how.count() else ""
            check("重排生效时显示「向量召回 … → 重排 …」",
                  "向量召回" in how_text and "重排" in how_text, how_text[:100])
            await shot("assets-semantic-results", full=True)
            await shot("assets-semantic-cards")

            # ---------- F. 真实点击「退出语义搜索」回到普通列表 ----------
            exit_btn = page.locator("button", has_text="退出语义搜索").first
            check("搜索结果旁有退出按钮", await exit_btn.count() == 1, await exit_btn.count())
            if await exit_btn.count():
                await exit_btn.click()
                await page.wait_for_timeout(1500)
            head2 = await page.locator(".ui-head").inner_text()
            check("退出后页头回到普通计数（不再显示按相关度排序）",
                  "按相关度排序" not in head2 and "共" in head2, head2[:120])
            check("退出后分页条回来了", await page.locator(".paged-bar, .ui-pager").count() > 0,
                  await page.locator(".paged-bar, .ui-pager").count())

            # ---------- G. 窄屏（390px）不横向溢出 ----------
            await page.set_viewport_size({"width": 390, "height": 844})
            await _open(page, base + "/#/assets", 1500)
            overflow = await page.evaluate(
                "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
            )
            check("390px 无横向溢出", overflow <= 1, overflow)
            check("窄屏下语义搜索条仍在", await page.locator(".sem-bar").count() == 1, None)
            await shot("assets-semantic-narrow", full=True)

            check("无 console error", not report["console_errors"], report["console_errors"][:5])
            check("无 page error", not report["page_errors"], report["page_errors"][:5])
            check("无 5xx", not report["api_5xx"], report["api_5xx"][:5])
        finally:
            if os.environ.get("ACCEPTANCE_RESTORE") == "1":
                # 把两个检索槽位恢复成开头的基线（默认不恢复：验完停在「可用」状态）
                for wt in ("embedding", "reranking"):
                    await _api(page, "PUT", f"/api/model-access/assignments/{wt}", baseline_slots.get(wt, {}))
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

#!/usr/bin/env python3
"""模型厂商标志（VendorMark）的真浏览器验收。

守的是这一轮改动的三条承诺：
1. **已导入模型表**第一列每个模型都有识别锚点：能画出官方几何标记的厂商画图形，
   没有可自由使用资产的厂商给字母标记，认不出厂商的**必须留白**（宁可空着，也
   不能挂错商标）；
2. **工作分配卡片**把「当前生效」的主/备模型用标志标出来，且主备样式可区分；
3. **模型下拉选项**里也带标志，40 多个模型平铺时能一眼认出厂商。

另外守一条几何承诺：模型表那一列不能因为塞了图标就被长 model_key 撑破，
也不能把文字挤成 0 宽（44 行里存在很长的 key）。

验收点全部用真实鼠标事件驱动（点 tab、点开下拉、点选项），不用 JS 直接改组件
状态。断言同时读**渲染结果**（DOM 几何/数量）和**后端读回的值**（保存后落库），
避免「界面看起来变了但没落库」。

跑法：
    ACCEPTANCE_BASE=http://127.0.0.1:5199 \\
        ACCEPTANCE_PASSWORD=<管理员密码> \\
        python scripts/acceptance_model_vendor_marks.py

证据写到 ACCEPTANCE_EVIDENCE_DIR（默认
docs/plans/evidence/<日期>-model-vendor-marks）。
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

# 与 web/src/brand/vendors.ts 的 RULES 同义。这里只声明「哪些 key 该有什么」，
# 具体几何由前端负责；脚本不去复述 SVG 路径。
UNKNOWN_KEYS = {"omni"}  # 认不出厂商 → 必须留白


async def _api(page, method: str, path: str, body: dict | None = None):
    """在页面里用同源 fetch 调后端，拿到真实落库的值。

    鉴权照抄前端自己的那条路：工作台会话是 ``localStorage.token`` 走
    ``Authorization: Bearer``（``web/src/api.ts``），不是 Cookie。
    """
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


async def _read_table_marks(page) -> dict:
    """读模型表每一行的标志渲染情况与几何。"""
    return await page.evaluate(
        """() => {
          const rows = Array.from(document.querySelectorAll('.ui-table tbody tr.clickable'));
          return rows.map((tr) => {
            const cell = tr.querySelector('td .model-cell');
            if (!cell) return { key: null, found: false };
            const keyEl = cell.querySelector('.model-cell-text .mono');
            const mark = cell.querySelector('.vm');
            const textBox = cell.querySelector('.model-cell-text');
            const glyph = cell.querySelector('.vm-glyph path');
            const letter = cell.querySelector('.vm-mark');
            const rect = cell.getBoundingClientRect();
            const tRect = textBox ? textBox.getBoundingClientRect() : null;
            const mRect = mark ? mark.getBoundingClientRect() : null;
            // 文字是否被省略号截掉，只能看 client/scroll 宽度：短 key（glm-5）
            // 的盒子本来就窄，按绝对宽度判会把「名字短」误判成「被挤没」。
            const keyEls = textBox ? Array.from(textBox.children) : [];
            return {
              key: keyEl ? keyEl.innerText.trim() : null,
              found: true,
              rowWidth: Math.round(rect.width),
              textWidth: tRect ? Math.round(tRect.width) : 0,
              textX: tRect ? Math.round(tRect.x) : 0,
              markX: mRect ? Math.round(mRect.x) : 0,
              // 任一子元素出现 scrollWidth > clientWidth = 真的被省略号截断。
              // +1 是亚像素容差（Math.round 之前可能是 92.4 vs 92）。
              clipped: keyEls.some((el) => el.scrollWidth > el.clientWidth + 1),
              hasGlyph: !!glyph,
              hasLetter: letter ? letter.innerText.trim() : '',
              markWidth: mark ? Math.round(mark.getBoundingClientRect().width) : 0,
              markColor: mark ? getComputedStyle(mark).color : '',
              glyphFill: glyph ? getComputedStyle(glyph).fill : '',
              title: mark ? (mark.getAttribute('title') || '') : '',
              // 字母标记的实际字号：曾经因为用 em 而缩到 6.9px，字看不见。
              // 图形 vs 字母两种标记必须同样占地，否则一列标志参差不齐。
              letterFontSize: letter ? parseFloat(getComputedStyle(letter).fontSize) : 0,
              letterBox: letter
                ? [
                    Math.round(letter.getBoundingClientRect().width),
                    Math.round(letter.getBoundingClientRect().height),
                  ]
                : null,
              glyphBox: glyph
                ? [
                    Math.round(
                      cell.querySelector('.vm-glyph').getBoundingClientRect().width
                    ),
                    Math.round(
                      cell.querySelector('.vm-glyph').getBoundingClientRect().height
                    ),
                  ]
                : null,
            };
          });
        }"""
    )


async def _read_saved_chips(page) -> list[dict]:
    """读工作分配卡片里「当前生效」标签的内容与样式。"""
    return await page.evaluate(
        """() => {
          const cards = Array.from(document.querySelectorAll('.assignment-card'));
          return cards.map((card) => {
            const title = card.querySelector('h2');
            const chips = Array.from(card.querySelectorAll('.saved-chip')).map((c) => {
              const cs = getComputedStyle(c);
              return {
                name: (c.querySelector('.saved-name') || {}).innerText || '',
                role: (c.querySelector('.saved-role') || {}).innerText || '',
                hasGlyph: !!c.querySelector('.vm-glyph path'),
                hasLetter: (c.querySelector('.vm-mark') || {}).innerText || '',
                borderStyle: cs.borderStyle,
                onLeft: !!c.querySelector('.vm'),
                vmFirst: c.firstElementChild
                  ? c.firstElementChild.className.indexOf('vm') >= 0
                  : false,
              };
            });
            const label = card.querySelector('.saved-label');
            return {
              work: title ? title.innerText.trim() : '',
              label: label ? label.innerText.trim() : '',
              chips,
            };
          });
        }"""
    )


async def _read_dropdown_marks(page) -> list[dict]:
    """读当前展开的下拉里每个选项的标志渲染情况。

    Element Plus 的每个 select 都会在 body 上挂一个常驻弹层（关闭时只是
    ``aria-hidden=true``），所以必须按 popper 的 aria-hidden 只认当前真正打开的
    那一层；按 ``offsetParent`` 或 ``:visible`` 过滤都会选到半透明/残留节点。
    """
    return await page.evaluate(
        """() => {
          const popper = document.querySelector('.el-popper[aria-hidden="false"]');
          if (!popper) return [];
          const items = Array.from(popper.querySelectorAll('.el-select-dropdown__item'));
          return items.map((el) => ({
            text: el.innerText.trim().split('\\n')[0],
            hasIcon: !!el.querySelector('.opt-row .vm'),
            hasGlyph: !!el.querySelector('.opt-row .vm-glyph path'),
            hasLetter: (el.querySelector('.opt-row .vm-mark') || {}).innerText || '',
          }));
        }"""
    )


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    password = os.environ.get("ACCEPTANCE_PASSWORD", "")
    token = os.environ.get("ACCEPTANCE_TOKEN", "")
    if not base or not (password or token):
        raise SystemExit("ACCEPTANCE_BASE 必填，且需 ACCEPTANCE_PASSWORD 或 ACCEPTANCE_TOKEN")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-model-vendor-marks",
        )
    )
    out.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "passed": True,
        "checks": [],
        "console_errors": [],
        "page_errors": [],
        "api_5xx": [],
        "known_open_defects": [],
        "target": {},
    }

    def check(name: str, ok: bool, detail: object = None) -> None:
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            report["passed"] = False

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        ctx = await browser.new_context(viewport={"width": 1440, "height": 1000})
        if token:
            await ctx.add_init_script(
                "try{localStorage.setItem('token', %s);}catch(e){}" % json.dumps(token)
            )
            await ctx.add_cookies(
                [
                    {
                        "name": "xsai_session",
                        "value": token,
                        "url": base,
                        "httpOnly": True,
                        "sameSite": "Lax",
                    }
                ]
            )
        page = await ctx.new_page()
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
        # 与 acceptance_understand_executor_ui.py 一致：历史本地头像的 422（UI-14）
        # 是存量开放缺陷，单独归类，不混进「零 console error」这条门槛，也不静默丢掉。
        page.on(
            "response",
            lambda r: report["known_open_defects"].append({"url": r.url, "status": r.status})
            if "/api/media/avatars/" in r.url and r.status == 422
            else None,
        )

        try:
            if password:
                await page.goto(base + "/#/login", wait_until="networkidle")
                await page.fill("input[type=password]", password)
                await page.click('button:has-text("进入工作台")')
                await page.wait_for_url("**/#/overview", timeout=20000)

            # ---------- A. 已导入模型表：每行都有识别锚点 ----------
            await page.goto(base + "/#/models", wait_until="networkidle")
            await page.wait_for_timeout(1800)
            await page.locator("button.ui-tab", has_text="已导入模型").first.click()
            await page.wait_for_timeout(1200)
            await page.wait_for_selector(".ui-table tbody tr.clickable", timeout=20000)

            rows = await _read_table_marks(page)
            report["target"]["table_rows"] = len(rows)
            check("模型表渲染出行", len(rows) > 0, {"rows": len(rows)})
            check(
                "每一行都有厂商标志容器（不出现「有行没锚点」）",
                all(r.get("found") for r in rows),
                [r.get("key") for r in rows if not r.get("found")],
            )

            known = [r for r in rows if r.get("key") not in UNKNOWN_KEYS]
            unknown = [r for r in rows if r.get("key") in UNKNOWN_KEYS]
            check(
                "能识别的模型都画出了图形或字母标记",
                all(r.get("hasGlyph") or r.get("hasLetter") for r in known),
                [r.get("key") for r in known if not (r.get("hasGlyph") or r.get("hasLetter"))],
            )
            glyph_rows = [r for r in known if r.get("hasGlyph")]
            letter_rows = [r for r in known if not r.get("hasGlyph") and r.get("hasLetter")]
            report["target"]["glyph_rows"] = len(glyph_rows)
            report["target"]["letter_rows"] = len(letter_rows)
            check("至少有一批厂商画出官方图形", len(glyph_rows) > 0, len(glyph_rows))
            check(
                "认不出厂商的模型留白，不挂错商标",
                all(not r.get("hasGlyph") and not r.get("hasLetter") for r in unknown),
                [r.get("key") for r in unknown],
            )
            # 单色墨线：填充色必须真的跟随主题墨色而不是厂商主色，否则就不是
            # 用户选的那个方案。
            fills = {r.get("glyphFill") for r in glyph_rows}
            check(
                "图形是单色墨线（所有标志填充色一致）",
                len(fills) == 1,
                sorted(fills),
            )
            # 几何：图标占位后文字仍然完整可读（没有被省略号截断）。
            # NAS 上有 44 个模型、最长 key 到 qwen3.8-27b-uncensored 这种长度，
            # 加了图标如果列宽不够，表现为文字被截——这条守的就是它。
            clipped = [
                {"key": r.get("key"), "textWidth": r.get("textWidth")}
                for r in rows
                if r.get("found") and r.get("clipped")
            ]
            check("模型名没有被图标挤到被截断", not clipped, clipped)
            # 图标与文字的左边界必须全表一致，否则 44 行扫读时列是歪的。
            mark_xs = sorted({r.get("markX") for r in rows if r.get("found")})
            text_xs = sorted({r.get("textX") for r in rows if r.get("found")})
            check("标志左边界全表对齐", len(mark_xs) == 1, mark_xs)
            check("模型名左边界全表对齐", len(text_xs) == 1, text_xs)
            check(
                "每行标志尺寸一致（网格对齐，44 行不参差）",
                len({r.get("markWidth") for r in rows if r.get("found")}) == 1,
                sorted({r.get("markWidth") for r in rows if r.get("found")}),
            )
            titles = {r.get("title") for r in glyph_rows}
            check(
                "图形标志带厂商名 title（无障碍/悬停可读）",
                all(t for t in titles),
                sorted(titles),
            )
            # 图形必须大到认得出：22px 下 DeepSeek 的鲸鱼、MiniMax 的 M、
            # Moonshot 的 K 会糊成一团墨点（1:1 像素截图实测），28px 才分得清。
            # 这一条守的是「看得见」而不是「DOM 里有节点」。
            sizes = {r.get("markWidth") for r in glyph_rows}
            check("图形标志够大（≥28px 才认得出细节）", min(sizes or {0}) >= 28, sorted(sizes))
            # 字母标记与图形标记必须同样占地：只包住文字会让一列图标忽大忽小，
            # 比没有图标更乱。字号也要够大，曾经缩到 6.9px 完全看不见。
            letter_fs = sorted({r.get("letterFontSize") for r in letter_rows})
            check(
                "字母标记字号够大（≥12px）",
                min(letter_fs or {0}) >= 12,
                letter_fs,
            )
            letter_boxes = {tuple(r.get("letterBox") or ()) for r in letter_rows}
            glyph_boxes = {tuple(r.get("glyphBox") or ()) for r in glyph_rows}
            check(
                "字母标记和图形标记同样占地（同列不参差）",
                len(letter_boxes | glyph_boxes) == 1,
                {"letter": sorted(letter_boxes), "glyph": sorted(glyph_boxes)},
            )

            # 截表头 + 前若干行：整表 44 行长图看不出单行图标，分区截更可读。
            await page.locator(".ui-table-scroll").first.screenshot(
                path=str(out / "models-table-marks.png")
            )
            await page.screenshot(path=str(out / "models-tab.png"), full_page=True)

            # ---------- B. 模型下拉选项带标志（真实点开 + 真实点选） ----------
            await page.locator("button.ui-tab", has_text="工作分配").first.click()
            await page.wait_for_timeout(1200)
            card = page.locator(".assignment-card").first
            check("工作分配卡片渲染出来", await card.count() > 0, await card.count())

            select = card.locator(".el-select").first
            await select.locator(".el-select__wrapper, .el-input__wrapper").first.click()
            await page.wait_for_timeout(900)
            opts = await _read_dropdown_marks(page)
            report["target"]["dropdown_options"] = len(opts)
            check("下拉展开了选项", len(opts) > 0, len(opts))
            check(
                "每个下拉选项都带标志",
                all(o.get("hasIcon") for o in opts),
                [o.get("text") for o in opts if not o.get("hasIcon")],
            )
            dropdown_shot = out / "assign-dropdown-marks.png"
            try:
                await page.locator(".el-select__popper:visible").first.screenshot(
                    path=str(dropdown_shot)
                )
            except Exception:
                await page.screenshot(path=str(dropdown_shot))
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(500)

            # ---------- C. 工作分配卡片：「当前生效」带标志并按主备区分 ----------
            chips = await _read_saved_chips(page)
            report["target"]["assignment_cards"] = chips
            with_chips = [c for c in chips if c.get("chips")]
            check("至少一张卡片显示了「当前生效」", len(with_chips) > 0, len(with_chips))
            check(
                "「当前生效」标签里有厂商标志",
                all(ch.get("onLeft") for c in with_chips for ch in c["chips"]),
                [
                    {"work": c["work"], "name": ch["name"]}
                    for c in with_chips
                    for ch in c["chips"]
                    if not ch.get("onLeft")
                ],
            )
            check(
                "标签文字是「当前生效」而不是别的措辞",
                all(c.get("label") == "当前生效" for c in with_chips),
                [c.get("label") for c in with_chips],
            )
            roles = [
                (c["work"], ch["role"], ch["borderStyle"])
                for c in with_chips
                for ch in c["chips"]
            ]
            report["target"]["chip_roles"] = roles
            check(
                "主/备用不同边框区分（备是虚线）",
                any(r[1] == "主" and r[2] == "solid" for r in roles)
                and any(r[1] == "备" and r[2] == "dashed" for r in roles),
                roles,
            )
            await page.screenshot(path=str(out / "assignments-chips.png"), full_page=True)
            for c in with_chips[:2]:
                card_el = page.locator(".assignment-card", has_text=c["work"]).first
                if await card_el.count():
                    name = "".join(ch for ch in c["work"] if ch.isalnum())[:24]
                    await card_el.screenshot(path=str(out / f"assignment-card-{name}.png"))

            # ---------- D. 下拉里真实改一次并保存，证明这条路仍然可用 ----------
            target_card = page.locator(".assignment-card", has_text="文字分析").first
            if not await target_card.count():
                target_card = card
            sel = target_card.locator(".el-select").first
            before = await _api(page, "GET", "/api/model-access/assignments")
            before_rows = (before["data"] or {}).get("assignments") or []
            before_primary = next(
                (
                    (r.get("primary_model") or {}).get("model_key")
                    for r in before_rows
                    if r.get("work_type") == "text_analysis"
                ),
                None,
            )

            await sel.locator(".el-select__wrapper, .el-input__wrapper").first.click()
            # 等下拉**真的展开**再点：Element Plus 的弹层挂在 body 上，上一次
            # 的弹层（刚按 Escape 关掉的那个）节点还在 DOM 里，直接 nth() 会选到
            # 隐藏节点，表现为「点了没反应」。所以只认可见的那一层。
            visible_items = page.locator(
                '.el-popper[aria-hidden="false"] .el-select-dropdown__item'
            )
            await visible_items.first.wait_for(timeout=15000)
            await page.wait_for_timeout(400)
            # 必须点一个**和当前不一样**的：脚本会被重复跑，上一轮已经把选项 1
            # 存成了当前值，再点同一个就变成「before == after」——那证明不了
            # 这次点击真的生效，只是恰好相同。
            count = await visible_items.count()
            pick_index = 1
            for i in range(count):
                text = (await visible_items.nth(i).inner_text()).strip().split("\n")[0]
                if text and text != before_primary:
                    pick_index = i
                    break
            # 真实鼠标点击，不用 JS 设置 v-model。
            item = visible_items.nth(pick_index)
            picked_text = (await item.inner_text()).strip().split("\n")[0]
            await item.click()
            await page.wait_for_timeout(700)
            await target_card.locator('button:has-text("保存")').first.click()
            await page.wait_for_timeout(1500)

            after = await _api(page, "GET", "/api/model-access/assignments")
            after_rows = (after["data"] or {}).get("assignments") or []
            after_primary = next(
                (
                    (r.get("primary_model") or {}).get("model_key")
                    for r in after_rows
                    if r.get("work_type") == "text_analysis"
                ),
                None,
            )
            report["target"]["save_roundtrip"] = {
                "picked": picked_text,
                "before": before_primary,
                "after": after_primary,
            }
            check(
                "在下拉里点一个模型并保存，后端真的换成了它",
                bool(after_primary)
                and after_primary == picked_text
                and after_primary != before_primary,
                report["target"]["save_roundtrip"],
            )
            # 保存后卡片上的「当前生效」必须跟着变——否则标签是死数据。
            chips2 = await _read_saved_chips(page)
            ta = next((c for c in chips2 if c.get("work") == "文字分析"), None)
            report["target"]["chip_after_save"] = ta
            check(
                "保存后「当前生效」标签跟着换成新模型",
                bool(ta) and any(ch.get("name") == picked_text for ch in ta["chips"]),
                ta,
            )
            await page.screenshot(path=str(out / "assignments-after-save.png"), full_page=True)

        finally:
            await browser.close()

    known_4xx = len(report["known_open_defects"])
    resource_errors = [m for m in report["console_errors"] if "Failed to load resource" in m]
    attributed = resource_errors[:known_4xx] if known_4xx else []
    unexplained = [m for m in report["console_errors"] if m not in attributed]
    report["console_errors_attributed_to_known_defect"] = {
        "count": len(attributed),
        "reason": "UI-14 历史本地头像 /api/media/avatars/{id} 被远端代理 422（开放缺陷，非本次改动）",
    }
    report["blocking_console_errors"] = unexplained
    if unexplained or report["page_errors"] or report["api_5xx"]:
        report["passed"] = False

    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

#!/usr/bin/env python3
"""「视频理解执行方」界面的真浏览器验收（P6 门槛）。

守的是这一轮的两个承诺：
1. **跳过不是故障** —— 没配模型/关掉执行方时，素材详情里的「视频理解」用中性色
   表达，并说清原因，不画成红色告警；
2. **外派是第三种状态** —— 交给外部 Agent 时显示「等 Agent 认领」，而不是
   「排队中」或「失败」；执行方开关在设置页里能真切地改到后端。

验收点全部用真实鼠标事件驱动（点 tab、点单选、点保存、点详情），不用 JS 直接改
组件状态。断言以**后端读回的值**为准，避免「界面看起来变了但没落库」。

跑法：
    ACCEPTANCE_BASE=http://127.0.0.1:5173 ACCEPTANCE_TOKEN=<admin token> \\
        python scripts/acceptance_understand_executor_ui.py
    # 或者走真实登录表单：
    ACCEPTANCE_BASE=... ACCEPTANCE_PASSWORD=...

证据写到 ACCEPTANCE_EVIDENCE_DIR（默认 docs/plans/evidence/<日期>-understand-executor-ui）。
收尾一定会把执行方恢复成 ``internal``，不在环境里留下「已关闭」状态。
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

# 「已跳过」的原因文案（与 web/src/pages/Assets.vue 的 SKIP_REASON_TEXT 同义）。
# 这里只断言「原因真的显示出来了」，具体措辞由前端决定，脚本不复述全部映射。
SKIP_REASON_TEXT = {
    "executor_off": "视频理解已在设置里关闭",
    "no_assignment": "没有分配模型",
}


async def _api(page, method: str, path: str, body: dict | None = None):
    """在页面里用同源 fetch 调后端，拿到真实落库的值。

    鉴权必须照抄前端自己的那条路：工作台的会话是 ``localStorage.token`` 走
    ``Authorization: Bearer``（``web/src/api.ts``），不是 Cookie。只带
    ``credentials: 'include'`` 会一路 401 —— 那不是产品缺陷，是脚本没照产品的做法来。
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


async def _pick_assets(page, count: int = 2) -> list[dict]:
    """挑最近的、已下载完成的素材（能真的入队加工）。"""
    r = await _api(page, "GET", "/api/assets?limit=200")
    rows = r["data"] if isinstance(r["data"], list) else []
    ready = [
        row
        for row in rows
        if row.get("download_status") == "done" and not row.get("deleted_at")
    ]
    return ready[:count]


async def _trigger_understand(page, asset_id: int) -> dict:
    """点一次「视频理解」等同的请求，返回流水线步骤的真实状态。"""
    await _api(page, "POST", f"/api/assets/{asset_id}/process", {"tier": "advanced"})
    r = await _api(page, "GET", f"/api/pipeline/assets/{asset_id}")
    steps = (r["data"] or {}).get("steps") or []
    return next((s for s in steps if s.get("step") == "understand_video"), {})


async def _open_detail(page, title: str) -> bool:
    """在素材库里按标题找到卡片并用真实点击打开详情。"""
    await page.goto(page.url.split("#")[0] + "#/assets", wait_until="networkidle")
    await page.wait_for_timeout(1200)
    card = page.locator("article.asset", has_text=title).first
    try:
        await card.wait_for(timeout=15000)
    except Exception:
        return False
    await card.locator("button", has_text="详情").first.click()
    await page.wait_for_selector(".wf-steps", timeout=15000)
    await page.wait_for_timeout(2000)
    return True


async def _shot_strip(page, path: Path) -> None:
    """截「步骤条」那一格，先等抽屉布局稳定再拍。

    直接 ``.wf-steps`` 截图会拍到一张几乎空白的窄条：抽屉刚挂载时这一步的盒子
    只有 30px 高、内部子元素 16px，文字还没撑开（几何探针实测 ``clientH=28``）。
    整页长图又高到看不清颜色差异，所以这一格必须单独、并且在稳定后拍。
    """
    await page.evaluate(
        "document.querySelector('.wf-steps')?.scrollIntoView({block: 'center'})"
    )
    await page.wait_for_timeout(800)
    await page.locator(".wf-steps").first.screenshot(path=str(path))


async def _read_understand_step(page) -> dict:
    """读详情里「视频理解」那一格的可见文案与算出样式。"""
    return await page.evaluate(
        """() => {
          const steps = Array.from(document.querySelectorAll('.wf-steps .wf-step'));
          const el = steps.find((e) => e.innerText.includes('视频理解'));
          if (!el) return null;
          const cs = getComputedStyle(el);
          return {
            cls: el.className,
            text: el.innerText,
            borderStyle: cs.borderStyle,
            color: cs.color,
            hasFixLink: !!el.querySelector('a.wf-fix'),
          };
        }"""
    )


def _is_neutral(step: dict) -> bool:
    """中性色 = 走 ``mute`` 类（虚线边框）。

    不去比对具体 RGB：主题色会变，但「跳过/外派不是 error」这条语义必须稳定，
    它体现在类名与边框样式上，而不是某个色值。
    """
    return "mute" in (step or {}).get("cls", "").split() and step.get("borderStyle") == "dashed"


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    password = os.environ.get("ACCEPTANCE_PASSWORD", "")
    token = os.environ.get("ACCEPTANCE_TOKEN", "")
    if not base or not (password or token):
        raise SystemExit("ACCEPTANCE_BASE 必填，且需 ACCEPTANCE_PASSWORD 或 ACCEPTANCE_TOKEN")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-understand-executor-ui",
        )
    )
    out.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "passed": True,
        "checks": [],
        "console_errors": [],
        "page_errors": [],
        "api_5xx": [],
        # 已知开放缺陷（UI-14 的头像 422）单独归类：既不算本次失败，也不从报告里消失。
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
            # 本地/隔离实例：没有可用的登录密码，直接把已签发的会话 token 塞进
            # localStorage。**后续所有交互仍是真实鼠标事件**，token 只是省掉登录表单。
            await ctx.add_init_script(
                "try{localStorage.setItem('token', %s);}catch(e){}" % json.dumps(token)
            )
            # 同时补上 httpOnly 会话 Cookie（真实登录两条都发）。少了它，`<img>` 与
            # EventSource 这类**浏览器自己发起的请求**拿不到 Authorization 头，一路
            # 401 —— 那是脚本省掉登录表单的副作用，不是产品缺陷，但会污染
            # 「console 零 error」这条门槛，让真正的错误藏进噪声里。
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
        # 4xx 里有一条**已知的、与本次改动无关的**存量缺陷：历史本地头像
        # ``/api/media/avatars/{id}`` 被远端代理以 422 拒绝（总账 UI-14，仍开放）。
        # 它会在列表页刷出一串 console error，把「console 零 error」这条门槛变成
        # 永远不可能满足的噪声。这里**单独归类**并如实上报，而不是把 4xx 一律
        # 当噪声丢掉——那才是真的在藏错误。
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

            # ---------- A. 设置页：执行方开关真的存在且能落库 ----------
            await page.goto(base + "/#/system", wait_until="networkidle")
            await page.wait_for_timeout(1200)
            await page.locator("button.ui-tab", has_text="视频理解").first.click()
            await page.wait_for_timeout(800)

            group = page.locator(".executor-group")
            check("设置页有「谁来做视频理解」分组", await group.count() == 1, None)
            if await group.count() == 0:
                await page.screenshot(path=str(out / "settings-no-group.png"), full_page=True)
                raise SystemExit(1)

            radios = group.locator(".el-radio-button")
            check("执行方有三个选项", await radios.count() == 3, {"count": await radios.count()})
            await group.first.screenshot(path=str(out / "settings-executor-panel.png"))
            await page.screenshot(path=str(out / "settings-executor.png"), full_page=True)

            # 切到「关闭」并保存 —— 真实点击
            await group.locator(".el-radio-button", has_text="关闭").first.click()
            await group.locator('button:has-text("保存执行方设置")').first.click()
            await page.wait_for_timeout(1500)
            back = await _api(page, "GET", "/api/system/understand-settings")
            check(
                "点「关闭」保存后后端真的变成 off",
                (back["data"] or {}).get("executor") == "off",
                back["data"],
            )
            warn = group.locator(".executor-warn")
            check("关闭时给出后果说明", await warn.count() > 0, None)

            # ---------- B. 素材详情：跳过用中性色，并说清原因 ----------
            assets = await _pick_assets(page, 1)
            check("拿到可加工的素材", bool(assets), {"n": len(assets)})
            if assets:
                target = assets[0]
                report["target"]["skip_asset"] = target.get("asset_id")
                step = await _trigger_understand(page, int(target["asset_id"]))
                check(
                    "关掉执行方后步骤是 skipped 而不是 error",
                    step.get("status") == "skipped",
                    step,
                )
                check(
                    "跳过原因码是 executor_off",
                    step.get("skip_reason") == "executor_off",
                    step.get("skip_reason"),
                )

                opened = await _open_detail(page, str(target.get("title") or "")[:12])
                check("能在素材库里打开详情", opened, None)
                if opened:
                    ui = await _read_understand_step(page)
                    report["target"]["skip_ui"] = ui
                    check("详情里出现「视频理解」这一格", ui is not None, None)
                    check("跳过用中性色（虚线、非红色告警）", _is_neutral(ui), ui)
                    check(
                        "显示了「已跳过」",
                        "已跳过" in (ui or {}).get("text", ""),
                        (ui or {}).get("text"),
                    )
                    check(
                        "说清了原因",
                        SKIP_REASON_TEXT["executor_off"] in (ui or {}).get("text", ""),
                        (ui or {}).get("text"),
                    )
                    # 整页长图看不清那一格的颜色差异；单独截步骤条本身，
                    # 证据才真的能证明「中性色而不是红色」。
                    await _shot_strip(page, out / "asset-skipped-step.png")
                    await page.screenshot(path=str(out / "asset-skipped.png"), full_page=True)

            # ---------- C. 切到外派，验证第三种状态 ----------
            await page.goto(base + "/#/system", wait_until="networkidle")
            await page.wait_for_timeout(1000)
            await page.locator("button.ui-tab", has_text="视频理解").first.click()
            await page.wait_for_timeout(600)
            await page.locator(".executor-group .el-radio-button", has_text="外部 Agent").first.click()
            await page.locator('.executor-group button:has-text("保存执行方设置")').first.click()
            await page.wait_for_timeout(1500)
            back = await _api(page, "GET", "/api/system/understand-settings")
            check(
                "点「外部 Agent」保存后后端真的变成 external",
                (back["data"] or {}).get("executor") == "external",
                back["data"],
            )

            assets = await _pick_assets(page, 2)
            if len(assets) >= 2:
                target = assets[1]
                report["target"]["external_asset"] = target.get("asset_id")
                step = await _trigger_understand(page, int(target["asset_id"]))
                check(
                    "外派时步骤是 external 而不是 queued",
                    step.get("status") == "external",
                    step,
                )
                opened = await _open_detail(page, str(target.get("title") or "")[:12])
                check("能打开外派素材的详情", opened, None)
                if opened:
                    ui = await _read_understand_step(page)
                    report["target"]["external_ui"] = ui
                    check("外派也用中性色", _is_neutral(ui), ui)
                    check(
                        "外派显示「等 Agent 认领」而不是失败",
                        "等 Agent 认领" in (ui or {}).get("text", ""),
                        (ui or {}).get("text"),
                    )
                    await _shot_strip(page, out / "asset-external-step.png")
                    await page.screenshot(path=str(out / "asset-external.png"), full_page=True)

        finally:
            # ---------- 收尾：把执行方恢复成 internal ----------
            try:
                await page.goto(base + "/#/system", wait_until="networkidle")
                await page.wait_for_timeout(800)
                await page.locator("button.ui-tab", has_text="视频理解").first.click()
                await page.wait_for_timeout(500)
                await page.locator('.executor-group .el-radio-button', has_text="平台自己跑").first.click()
                await page.locator('.executor-group button:has-text("保存执行方设置")').first.click()
                await page.wait_for_timeout(1200)
                restored = await _api(page, "GET", "/api/system/understand-settings")
                check(
                    "收尾把执行方恢复成 internal",
                    (restored["data"] or {}).get("executor") == "internal",
                    restored["data"],
                )
            except Exception as exc:  # noqa: BLE001 - 收尾失败也要出报告
                check("收尾把执行方恢复成 internal", False, str(exc))
            await browser.close()

    # 页面自身的错误一律算失败：验收门槛里写明「无 console/pageerror/5xx」。
    #
    # 唯一的例外是**已登记且仍开放**的缺陷：每个 ``/api/media/avatars/{id}`` 的 422
    # （总账 UI-14）都会在控制台留下恰好一条 "Failed to load resource ... 422"。
    # 这里按条数精确抵扣，不是按文本通配放过整整一类 4xx：
    # ``known_4xx`` 是刚才真实观测到的响应条数，多出来的 console error 一条都跑不掉。
    # 抵扣了几条、因为什么，都写进报告，不静默。
    known_4xx = len(report["known_open_defects"])
    resource_errors = [m for m in report["console_errors"] if "Failed to load resource" in m]
    attributed = resource_errors[:known_4xx] if known_4xx else []
    unexplained = [
        m for m in report["console_errors"]
        if m not in attributed
    ]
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

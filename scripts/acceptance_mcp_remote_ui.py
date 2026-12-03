#!/usr/bin/env python3
"""AI 接入页接入方式验收：真登录、真点击、真断言。

守这几件事：
1. 三种模式都能切，切换后生成的配置**互斥**（远程模式不出现 uv / 源码目录）；
2. 服务端开关关着时页面明确告警，而不是生成一个假 URL；
3. 端点地址随「平台地址」变化，路径取自后端 manifest 而不是前端写死；
4. **OAuth 模式（Gemini 那种）不要求填 Key、不给请求头配置**——它的表单里
   没有那一格，给了就是让用户去撞墙；未启用时要单独告警（是两个独立开关）；
5. 全程无 console / page / API 5xx 错误。

用法：
    PLATFORM_BASE=http://127.0.0.1:9331 PLATFORM_PASSWORD=test1234 \
        python scripts/acceptance_mcp_remote_ui.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from playwright.async_api import async_playwright

CHROME = os.environ.get(
    "ACCEPTANCE_CHROME",
    "/home/ztb/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome",
)


async def main() -> int:
    base = os.environ.get("PLATFORM_BASE", "").rstrip("/")
    password = os.environ.get("PLATFORM_PASSWORD", "")
    if not base or not password:
        raise SystemExit("PLATFORM_BASE and PLATFORM_PASSWORD are required")

    out = Path(os.environ.get("ACCEPTANCE_EVIDENCE_DIR", "/tmp/mcp-remote-ui"))
    out.mkdir(parents=True, exist_ok=True)
    report: dict = {
        "passed": True,
        "checks": [],
        "console_errors": [],
        "page_errors": [],
        "api_5xx": [],
    }

    def check(name: str, ok: bool, detail: str = "") -> None:
        report["checks"].append({"check": name, "ok": ok, "detail": detail})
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

        # 真登录。登录页只有密码一个输入框。
        await page.goto(base + "/#/login", wait_until="networkidle")
        await page.fill("input[type=password]", password)
        await page.click('button:has-text("进入工作台")')
        await page.wait_for_url("**/#/overview", timeout=20000)

        # 走侧边栏进「AI 接入」：goto 到新 URL 会丢 token 被弹回登录页。
        await page.click("text=AI 接入")
        await page.wait_for_timeout(900)
        await page.screenshot(path=str(out / "01-mcp-tab.png"), full_page=True)

        # 切到 MCP 接入页签
        await page.click("button.ui-tab:has-text('MCP 接入')")
        await page.wait_for_timeout(600)

        seg = page.locator(".ui-seg button")
        check("三种接入方式都渲染", await seg.count() == 3, f"count={await seg.count()}")

        # --- 本机进程模式 ---
        await page.click(".ui-seg button:has-text('本机进程')")
        await page.wait_for_timeout(300)
        stdio_text = await page.locator(".prompt-code").inner_text()
        check("本机模式提示词含 uv", "uv sync --extra mcp" in stdio_text, stdio_text[:80])
        check(
            "本机模式要求填代码目录",
            await page.locator("text=platform-api 目录").count() > 0,
        )
        await page.screenshot(path=str(out / "02-stdio.png"), full_page=True)

        # --- 远程 URL 模式 ---
        await page.click(".ui-seg button:has-text('远程 URL')")
        await page.wait_for_timeout(300)
        remote_text = await page.locator(".prompt-code").inner_text()
        check("远程模式提示词不再要求 uv", "uv sync" not in remote_text, remote_text[:80])
        check("远程模式不再要源码目录", "platform-api 目录" not in remote_text, "")
        check("远程模式提示词含端点地址", "/mcp" in remote_text, "")

        # 模型配置区应给出 url + http_headers，而不是 command/args
        manual = await page.locator(".ui-panel:has-text('手动配置')").inner_text()
        check("远程配置用 url 而非 command", 'url = "http' in manual, manual[:200])
        check("远程配置带 Authorization 头", "Authorization = \"Bearer" in manual, "")
        check("远程配置不含 command", "command =" not in manual, "")
        await page.screenshot(path=str(out / "03-remote.png"), full_page=True)

        # 端点地址应跟随平台地址变化。远程模式下不渲染「平台地址」框，
        # 所以先切回本机模式改地址，再切回来确认联动。
        url_input = page.locator(".gfield:has-text('MCP 端点地址') input").first
        before = await url_input.input_value()
        check("端点地址默认指向当前主机", before.endswith("/mcp"), before)

        await page.click(".ui-seg button:has-text('本机进程')")
        await page.wait_for_timeout(200)
        await page.fill(".gfield:has-text('平台地址') input", "http://10.0.0.23:9100")
        await page.click(".ui-seg button:has-text('远程 URL')")
        await page.wait_for_timeout(300)
        after = await page.locator(".gfield:has-text('MCP 端点地址') input").first.input_value()
        check(
            "端点地址跟随平台地址变化",
            after == "http://10.0.0.23:9100/mcp",
            f"before={before} after={after}",
        )

        # --- OAuth 模式（Gemini / 云端客户端）---
        await page.click(".ui-seg button:has-text('Gemini')")
        await page.wait_for_timeout(300)
        oauth_panel = await page.locator(".ui-panel:has-text('在 Gemini 里怎么填')").inner_text()
        check("OAuth 模式给出 Server URL 指引", "Server URL" in oauth_panel, oauth_panel[:200])
        check(
            "OAuth 模式说明两个 OAuth 格子留空",
            "留空" in oauth_panel,
            "",
        )
        # 这是本模式存在的理由：Gemini 表单里没有请求头格子。
        check(
            "OAuth 模式不出现请求头配置",
            "Authorization" not in oauth_panel and "http_headers" not in oauth_panel,
            oauth_panel[-300:],
        )
        # 先把后端 manifest 里 OAuth 的真实状态取下来，后面的断言全部以它为准
        # （页面显示什么、默认填什么，都必须能对上服务端配置）。
        oauth_state = await page.evaluate(
            "async () => { const r = await fetch('/api/agent/manifest',"
            " {headers: {Authorization: 'Bearer ' + localStorage.getItem('token')}});"
            " const d = await r.json(); const o = (d.remote && d.remote.oauth) || {}; return {"
            "   remote: !!(d.remote && d.remote.enabled === true),"
            "   oauth: !!(o.enabled === true),"
            "   issuer: String(o.issuer || '') }; }"
        )

        # Server URL 默认值必须取后端配的对外地址，而不是浏览器当前地址。
        # 管理员通常在内网打开本页（127.0.0.1 / 局域网 IP），而 Gemini 要求公网
        # https；把内网地址当默认值，用户复制过去只会在 Gemini 里得到「连接失败」。
        server_url = await page.locator(
            ".gfield:has-text('Server URL') input"
        ).first.input_value()
        issuer = oauth_state["issuer"]
        check(
            "OAuth 模式默认用后端对外地址而非页面地址",
            bool(issuer) and server_url.startswith(issuer),
            f"Server URL={server_url} issuer={issuer}（默认值应来自 PLATFORM_MCP_OAUTH_PUBLIC_BASE）",
        )
        # 断言「没有 Key 输入框」，不是「页面上没出现 API Key 这几个字」：
        # 「授权方式」那段说明里本来就要提「选一把 API Key」，按文本断言会误红。
        check(
            "OAuth 模式不再要求填 Key",
            await page.locator("input[type=password]").count() == 0,
            f"password inputs={await page.locator('input[type=password]').count()}",
        )
        # Agent 提示词面板在 OAuth 模式下隐藏：这条路没有可交给 Agent 的配置。
        check(
            "OAuth 模式不显示一键提示词面板",
            await page.locator(".prompt-code").count() == 0,
            "",
        )

        # 告警同样必须反映后端**真实**状态，且 OAuth 与端点开关是两件事。
        ready = await page.locator("text=OAuth 已就绪").count()
        blocked = await page.locator("text=OAuth 未启用").count()
        check(
            "OAuth 告警与后端真实状态一致",
            (ready > 0) == oauth_state["oauth"] and (blocked > 0) == (
                oauth_state["remote"] and not oauth_state["oauth"]
            ),
            f"后端={json.dumps(oauth_state)} 就绪={ready} 未启用={blocked}",
        )
        await page.screenshot(path=str(out / "03b-oauth.png"), full_page=True)

        # 回到远程模式，后续断言依赖它
        await page.click(".ui-seg button:has-text('远程 URL')")
        await page.wait_for_timeout(300)

        # 告警必须反映服务端**真实**状态：开了就不该有，关了就必须有。
        # 写成固定「不该出现」只能在一个实例上成立，换个实例就成了假断言。
        expects_warning = not await page.evaluate(
            "async () => { const r = await fetch('/api/agent/manifest',"
            " {headers: {Authorization: 'Bearer ' + localStorage.getItem('token')}});"
            " const d = await r.json(); return d.remote && d.remote.enabled === true; }"
        )
        warn_count = await page.locator("text=端点未启用").count()
        check(
            "未启用告警与后端状态一致",
            (warn_count > 0) == expects_warning,
            f"后端enabled={not expects_warning} 告警数={warn_count}",
        )

        # 窄屏不横向溢出
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.wait_for_timeout(400)
        dims = await page.evaluate(
            "() => ({s: document.documentElement.scrollWidth, i: window.innerWidth})"
        )
        check("窄屏无横向溢出", dims["s"] <= dims["i"] + 1, json.dumps(dims))
        await page.screenshot(path=str(out / "04-mobile.png"), full_page=True)

        await browser.close()

    if report["console_errors"] or report["page_errors"] or report["api_5xx"]:
        report["passed"] = False
    (out / "mcp-remote-ui.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

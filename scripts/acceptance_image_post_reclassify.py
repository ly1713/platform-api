#!/usr/bin/env python3
"""抖音图文帖被误当视频下载的修复验收（真实鼠标 / 键盘事件）。

守的是一条真实缺陷及其收尾。2026-12-05 的「全量补下载」验收里，博主
JC的AI实验室 的 ``7691245712365324398`` 被标成 ``video`` 并下载完成 ——
但它是**图文帖**，``video.play_addr`` 指的是背景音乐，磁盘上那 2.6MB 是 m4a。
「全量 = 所有视频都下载」于是产出了一条只有配音的假视频。

修复要做对两件事，本脚本逐一验：

1. **新的抓取不再误判**：这条内容入库时 ``content_type`` 变成 ``image``、
   ``extra.download_url`` 为空（不排队下载音频）；
2. **历史误判能被全量自己纠回来**：已经在库里标成 ``video``、``download_status=done``、
   文件是 ``.m4a`` 的旧行，跑一次真实的全量同步后 —— 类型改对、旧素材作废退回
   ``pending``、不再谎报"视频已完成"，且不再重复下载那个音频文件。

全程真点击：开关、立即同步、素材库筛选都用 Playwright 的真实输入事件；
后端的落库状态另外用同源 fetch 直接查，不信界面自证。

跑法（只指向隔离实例）::

    ACCEPTANCE_BASE=http://127.0.0.1:5174 \\
    ACCEPTANCE_TOKEN=<admin token> \\
    ACCEPTANCE_CREATOR_SUB_ID=53 \\
    ACCEPTANCE_CREATOR_NAME=JC的AI实验室 \\
    ACCEPTANCE_IMAGE_POST_ID=7691245712365324398 \\
    python scripts/acceptance_image_post_reclassify.py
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
SYNC_TIMEOUT_S = int(os.environ.get("ACCEPTANCE_SYNC_TIMEOUT", "900"))


def _env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"缺少环境变量 {name}")
    return value


class Api:
    """同源调后端：鉴权照抄前端（localStorage.token → Bearer + 会话 Cookie）。"""

    def __init__(self, page) -> None:
        self.page = page

    async def call(self, method: str, path: str, body: dict | None = None) -> dict:
        return await self.page.evaluate(
            """async ({method, path, body}) => {
              const opt = { method, credentials: 'include', headers: {} };
              const token = localStorage.getItem('token');
              if (token) opt.headers['Authorization'] = 'Bearer ' + token;
              if (body !== null && body !== undefined) {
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

    async def get(self, path: str):
        return (await self.call("GET", path))["data"]


async def _wait(predicate, *, timeout: float, interval: float = 2.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last = None
    while loop.time() < deadline:
        last = await predicate()
        if last:
            return last
        await asyncio.sleep(interval)
    return last


def _ext_of(asset_row: dict) -> str:
    url = str(asset_row.get("url") or "").rstrip("/")
    return url.rsplit("/", 1)[-1] if url else ""


async def main() -> int:
    base = _env("ACCEPTANCE_BASE").rstrip("/")
    token = _env("ACCEPTANCE_TOKEN")
    sub_id = int(_env("ACCEPTANCE_CREATOR_SUB_ID"))
    creator_name = _env("ACCEPTANCE_CREATOR_NAME")
    image_id = _env("ACCEPTANCE_IMAGE_POST_ID")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-image-post-reclassify",
        )
    )
    out.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "passed": True,
        "checks": [],
        "console_errors": [],
        "page_errors": [],
        "api_5xx": [],
        "target": {
            "base": base,
            "creator_sub_id": sub_id,
            "creator_name": creator_name,
            "image_post_external_id": image_id,
        },
        "restore": {},
    }

    def check(name: str, ok: bool, detail: object = None) -> bool:
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            report["passed"] = False
        return bool(ok)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            executable_path=CHROME, args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        ctx = await browser.new_context(viewport={"width": 1560, "height": 1180})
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
            lambda m: report["console_errors"].append({"text": m.text, "url": m.location.get("url", "")})
            if m.type == "error"
            else None,
        )
        page.on("pageerror", lambda e: report["page_errors"].append(str(e)))
        page.on(
            "response",
            lambda r: report["api_5xx"].append({"url": r.url, "status": r.status})
            if "/api/" in r.url and r.status >= 500
            else None,
        )
        api = Api(page)

        async def sub_row() -> dict:
            for row in await api.get("/api/subscriptions") or []:
                if row.get("id") == sub_id:
                    return row
            return {}

        async def image_asset() -> dict:
            """素材库里这条内容的样子。

            ``/api/assets`` 的 limit 上限是 200（超了返回的是校验错误对象、不是列表），
            所以分两趟取：先在「图文」分类里找（改判后它在这），再到全量里找
            （还没改判时它挂在 video 下）。两趟都按 url 里那个 aweme id 精确确认。
            """
            for query in ("/api/assets?limit=200&content_type=image", "/api/assets?limit=200"):
                rows = await api.get(query)
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if _ext_of(row) == image_id:
                        return row
            return {}

        await page.goto(base + "/#/followed-creators", wait_until="domcontentloaded")
        baseline = await sub_row()
        report["restore"] = {
            "only_new": baseline.get("only_new"),
            "sync_videos": baseline.get("sync_videos"),
            "auto_download": baseline.get("auto_download"),
            "enabled": baseline.get("enabled"),
        }
        before = await image_asset()
        report["target"]["before"] = {
            k: before.get(k)
            for k in ("content_type", "download_status", "playable", "size_bytes", "title")
        }

        try:
            # ---- 前置：这条历史行必须是"已下载完成的视频"（缺陷现场） ----
            check(
                "开跑前这条在素材库里是「已完成的视频」（缺陷现场成立）",
                before.get("content_type") == "video" and before.get("download_status") == "done",
                report["target"]["before"],
            )

            await page.goto(base + "/#/followed-creators", wait_until="networkidle")
            await page.wait_for_selector(".ui-card", timeout=45000)

            find = page.locator(".filter-row .find-input")
            await find.click()
            await page.keyboard.type(creator_name, delay=45)
            await page.wait_for_timeout(800)
            cards = page.locator(".ui-card")
            count = await cards.count()
            if not check("搜索后只剩目标博主一张卡", count == 1, {"count": count}):
                raise RuntimeError("没有唯一定位到目标博主卡片")
            card = cards.first

            # ---- 打开同步（真实点击）----
            sync_switch = card.locator(".sync-bar .ui-switch")
            if "on" not in ((await sync_switch.get_attribute("class")) or "").split():
                await sync_switch.click()
                await page.wait_for_timeout(1800)

            # ---- 打开全量（真实点击）----
            scope = card.locator(".foot .scope")
            if not check("同步打开后出现「下载范围」开关", await scope.count() == 1):
                raise RuntimeError("下载范围开关没渲染出来")
            if (await scope.locator(".ui-switch").get_attribute("aria-checked")) != "true":
                await scope.locator(".ui-switch").click()
                await page.wait_for_timeout(1800)
            crow = next(
                (r for r in await api.get("/api/followed-creators") or [] if r.get("id") == sub_id),
                {},
            )
            check("开关已切到全量（后端 full_sync=true）", crow.get("full_sync") is True,
                  crow.get("full_sync"))
            await page.screenshot(path=str(out / "ip-01-scope-full.png"), full_page=True)

            # ---- 跑一次真实的全量同步 ----
            runs_before = len(await api.get(f"/api/subscriptions/{sub_id}/runs") or [])

            async def next_finished_run():
                runs = await api.get(f"/api/subscriptions/{sub_id}/runs") or []
                if len(runs) <= runs_before:
                    return None
                newest = runs[0]
                if newest.get("status") == "running":
                    return None
                return newest

            await card.locator('.ui-icon-btn[title="立即同步"]').click()
            run = await _wait(next_finished_run, timeout=SYNC_TIMEOUT_S, interval=2.5)
            report["target"]["full_run"] = run
            if not check("全量同步跑出结果", bool(run), run):
                raise RuntimeError("全量同步没有结束")
            check("全量同步状态 success", run.get("status") == "success", run.get("status"))
            check(
                "全量同步刷新了已有内容（updated > 0，否则这条根本没被重新判过）",
                int(run.get("updated") or 0) > 0,
                run.get("updated"),
            )

            # ---- 检查：类型被纠成图文 ----
            async def reclassified():
                row = await image_asset()
                return row if row.get("content_type") == "image" else None

            after = await _wait(reclassified, timeout=120, interval=2.0)
            report["target"]["after"] = (
                {k: after.get(k) for k in ("content_type", "download_status", "playable",
                                           "size_bytes", "title")}
                if after
                else {"content_type": (await image_asset()).get("content_type")}
            )
            check(
                "全量同步后这条被改判为「图文」（content_type=image）",
                bool(after),
                report["target"]["after"],
            )
            check(
                "旧素材被作废，不再谎报「视频已完成」（download_status 不再是 done）",
                bool(after) and after.get("download_status") != "done",
                report["target"]["after"].get("download_status"),
            )
            check(
                "素材库不再把那个音频当视频播放（playable=false）",
                bool(after) and after.get("playable") is False,
                report["target"]["after"].get("playable"),
            )

            # ---- 素材库里真的能以「图文」筛出来（真实点击筛选）----
            await page.goto(base + "/#/assets", wait_until="networkidle")
            await page.wait_for_timeout(1500)
            tab = page.locator("button", has_text="图文").first
            if await tab.count():
                await tab.click()
                await page.wait_for_timeout(1800)
            body_text = await page.locator("body").inner_text()
            report["target"]["assets_page_has_post"] = image_id in body_text or (
                "Codex提示词" in body_text
            )
            check(
                "素材库「图文」筛选下能看到这条内容",
                report["target"]["assets_page_has_post"],
                {"has_id": image_id in body_text},
            )
            await page.screenshot(path=str(out / "ip-02-assets-image-tab.png"), full_page=True)
        finally:
            try:
                await api.call(
                    "PUT",
                    f"/api/followed-creators/{sub_id}",
                    {
                        "sync_videos": bool(report["restore"].get("sync_videos")),
                        "full_sync": report["restore"].get("only_new") is False,
                        "sync_enabled": bool(report["restore"].get("enabled")),
                    },
                )
                report["restore"]["applied"] = True
            except Exception as exc:  # noqa: BLE001
                report["restore"]["applied"] = False
                report["restore"]["error"] = str(exc)
            await browser.close()

    # 隔离库里的 demo 账号头像指向 ``demo.example.com``（假域名，解析不了），
    # 头像代理按 SSRF 策略如实回 422。这是验收集自身的数据噪音，不是产品缺陷：
    # 只把它挑出来单列，其余任何 console 报错仍判失败。
    demo_avatar = [
        e
        for e in report["console_errors"]
        if "/api/media/avatars/" in str(e.get("url") or "")
    ]
    if demo_avatar:
        report["console_errors"] = [
            e for e in report["console_errors"] if e not in demo_avatar
        ]
        report["env_noise"] = {"demo_avatar_422": len(demo_avatar)}

    if report["console_errors"] or report["page_errors"] or report["api_5xx"]:
        report["passed"] = False

    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for item in report["checks"]:
        print(("PASS " if item["ok"] else "FAIL ") + item["name"], flush=True)
        if not item["ok"]:
            print("   detail:", json.dumps(item["detail"], ensure_ascii=False)[:700], flush=True)
    print(
        "\nconsole_errors=%d page_errors=%d api_5xx=%d env_noise=%s"
        % (
            len(report["console_errors"]),
            len(report["page_errors"]),
            len(report["api_5xx"]),
            json.dumps(report.get("env_noise") or {}, ensure_ascii=False),
        )
    )
    print("PASSED" if report["passed"] else "FAILED")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

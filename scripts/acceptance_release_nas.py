#!/usr/bin/env python3
"""发版后 NAS 只读验收：版本/迁移 + 关键接口 + 真浏览器页面回归。

只读：不发写请求、不创建任务、不改配置。验收用的临时管理员 token 由调用方
在容器内签发，结束后通过 ``/api/auth/logout`` 注销。

运行方式：
    ACCEPTANCE_BASE=http://192.168.2.4:9100 \
    ACCEPTANCE_TOKEN=<管理员会话 token> \
    ACCEPTANCE_EXPECT_VERSION=v1.0.39 \
    ACCEPTANCE_EXPECT_COMMIT=398d862... \
    ACCEPTANCE_EXPECT_DB_REVISION=0044 \
    .venv/bin/python scripts/acceptance_release_nas.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

from playwright.async_api import async_playwright

CHROME = os.environ.get(
    "ACCEPTANCE_CHROME",
    "/home/ztb/.cache/ms-playwright/chromium-1243/chrome-linux64/chrome",
)
PAGES = [
    ("overview", "/#/overview"),
    ("accounts", "/#/accounts"),
    ("followed", "/#/followed-creators"),
    ("crawl", "/#/crawl"),
    ("assets", "/#/assets"),
    ("pipeline", "/#/pipeline"),
    ("models", "/#/models"),
    ("ai", "/#/ai"),
    ("settings", "/#/system"),
]
NARROW_SHOTS = {"overview", "assets", "models", "ai"}

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _api(base: str, token: str, path: str) -> tuple[int, dict, object]:
    req = urllib.request.Request(
        base + path,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with _OPENER.open(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body) if body else None
        except ValueError:
            parsed = body[:500]
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, parsed


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    token = os.environ.get("ACCEPTANCE_TOKEN", "")
    version = os.environ.get("ACCEPTANCE_EXPECT_VERSION", "").strip()
    commit = os.environ.get("ACCEPTANCE_EXPECT_COMMIT", "").strip()
    db_revision = os.environ.get("ACCEPTANCE_EXPECT_DB_REVISION", "").strip()
    if not base or not token or not version:
        raise SystemExit("ACCEPTANCE_BASE / ACCEPTANCE_TOKEN / ACCEPTANCE_EXPECT_VERSION 必填")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-release-{version}",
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
        "page_errors": [],
        "api_5xx": [],
        "screenshots": [],
    }

    def check(name: str, ok: bool, detail: object = None) -> None:
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            report["passed"] = False

    # ---------------- 版本 / 迁移 ----------------
    st, _, ver = _api(base, token, "/api/system/version")
    ver = ver if isinstance(ver, dict) else {}
    report["version"] = ver
    check(f"版本接口 200 且 app_version = {version}", st == 200, [st, ver.get("app_version")])
    check("app_version 匹配", ver.get("app_version") == version, ver.get("app_version"))
    if commit:
        check("git_commit 与发布 tag commit 一致", ver.get("git_commit") == commit, ver.get("git_commit"))
    if db_revision:
        check(
            f"数据库版本是 {db_revision} 且 db_in_sync=true",
            ver.get("db_revision") == db_revision
            and ver.get("db_head") == db_revision
            and ver.get("db_in_sync") is True,
            {k: ver.get(k) for k in ("db_revision", "db_head", "db_in_sync")},
        )

    status, _, auth = _api(base, token, "/api/auth/status")
    check(
        "管理员已初始化（/api/auth/status 200）",
        status == 200 and isinstance(auth, dict) and auth.get("initialized") is True,
        [status, auth],
    )

    # ---------------- 关键接口回归（只读 GET） ----------------
    status, headers, assets = _api(base, token, "/api/assets?limit=1")
    check(
        "素材库列表接口 200（X-Total-Count）",
        status == 200 and isinstance(assets, list) and "x-total-count" in headers,
        [status, headers.get("x-total-count"), len(assets) if isinstance(assets, list) else None],
    )

    status, _, accounts = _api(base, token, "/api/accounts")
    check("账号列表接口 200", status == 200 and isinstance(accounts, list), [status, len(accounts) if isinstance(accounts, list) else None])

    status, _, platforms = _api(base, token, "/api/platforms")
    platform_ok = False
    platform_detail: object = [status]
    if status == 200 and isinstance(platforms, list):
        by_platform = {p.get("platform"): p for p in platforms if isinstance(p, dict)}
        bili = {f.get("key"): f.get("label") for f in by_platform.get("bilibili", {}).get("credential_fields", [])}
        douyin = {f.get("key"): f.get("label") for f in by_platform.get("douyin", {}).get("credential_fields", [])}
        all_fields = [
            f
            for p in platforms
            if isinstance(p, dict)
            for f in p.get("credential_fields", [])
        ]
        platform_ok = (
            bili.get("sessdata") == "SESSDATA"
            and bili.get("bili_jct") == "bili_jct"
            and "Cookie" in (douyin.get("cookie") or "")
            and any("SecUserId" in (label or "") for key, label in douyin.items() if key == "sec_user_id")
            and all((f.get("label") or "").strip() and f.get("label") != "凭证" for f in all_fields)
        )
        platform_detail = [bili, douyin, len(all_fields)]
    check("平台列表 200 且凭证字段用真实 label（FE14）", platform_ok, platform_detail)

    status, _, assignments = _api(base, token, "/api/model-access/assignments")
    check(
        "模型工作分配接口 200",
        status == 200 and isinstance(assignments, dict) and "assignments" in assignments,
        [status, len(assignments.get("assignments", [])) if isinstance(assignments, dict) else None],
    )

    status, _, keys = _api(base, token, "/api/ai/keys")
    check("AI Key 列表接口 200", status == 200 and isinstance(keys, list), [status, len(keys) if isinstance(keys, list) else None])

    status, headers, logs = _api(base, token, "/api/ai/call-logs?limit=5")
    check(
        "调用日志接口 200 且带 X-Total-Count",
        status == 200 and isinstance(logs, list) and "x-total-count" in headers,
        [status, headers.get("x-total-count"), len(logs) if isinstance(logs, list) else None],
    )

    status, _, sem = _api(base, token, "/api/semantic/status")
    check(
        "语义检索状态接口 200（字段齐全）",
        status == 200
        and isinstance(sem, dict)
        and all(k in sem for k in ("ready", "asset_total", "indexed", "missing", "reason")),
        [status, sem],
    )

    status, _, jobs = _api(base, token, "/api/pipeline/jobs?limit=1")
    check("队列任务接口 200", status == 200, [status, type(jobs).__name__])

    status, _, alerts = _api(base, token, "/api/pipeline/alerts?limit=1")
    check("告警接口 200", status == 200, [status, type(alerts).__name__])

    status, _, subs = _api(base, token, "/api/subscriptions")
    check("订阅接口 200", status == 200 and isinstance(subs, list), [status, len(subs) if isinstance(subs, list) else None])

    status, _, followed = _api(base, token, "/api/followed-creators")
    check("关注博主接口 200", status == 200 and isinstance(followed, list), [status, len(followed) if isinstance(followed, list) else None])

    status, _, crawl_tasks = _api(base, token, "/api/crawl-tasks")
    check("采集任务接口 200", status == 200 and isinstance(crawl_tasks, list), [status, len(crawl_tasks) if isinstance(crawl_tasks, list) else None])

    status, _, crawled = _api(base, token, "/api/crawl-tasks/contents?limit=1")
    check(
        "采集内容接口 200（FE3 接线）",
        status == 200 and isinstance(crawled, dict) and "items" in crawled and "total" in crawled,
        [status, list(crawled) if isinstance(crawled, dict) else None],
    )

    # ---------------- 真浏览器回归 ----------------
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        for width, height, label in ((1440, 900, "1440"), (390, 844, "390")):
            ctx = await browser.new_context(viewport={"width": width, "height": height})
            await ctx.add_init_script(
                "try{localStorage.setItem('token', %s);}catch(e){}" % json.dumps(token)
            )
            await ctx.add_cookies(
                [{"name": "xsai_session", "value": token, "url": base, "httpOnly": True, "sameSite": "Lax"}]
            )
            page = await ctx.new_page()

            def on_console(m, _label=label):
                if m.type != "error":
                    return
                loc = (m.location or {}).get("url", "")
                if "/api/media/avatars/" in loc:
                    report["known_avatar_errors"].append({"view": _label, "url": loc, "text": m.text})
                    return
                report["console_errors"].append({"view": _label, "url": loc, "text": m.text})

            page.on("console", on_console)
            page.on("pageerror", lambda e, _label=label: report["page_errors"].append({"view": _label, "text": str(e)}))
            page.on(
                "response",
                lambda r, _label=label: report["api_5xx"].append({"view": _label, "url": r.url, "status": r.status})
                if "/api/" in r.url and r.status >= 500
                else None,
            )

            async def open_page(path: str, settle_ms: int = 1000) -> None:
                await page.goto(base + path, wait_until="domcontentloaded")
                await page.reload(wait_until="domcontentloaded")
                await page.wait_for_timeout(settle_ms)

            for name, path in PAGES:
                await open_page(path)
                info = await page.evaluate(
                    """() => ({
                      scrollWidth: document.documentElement.scrollWidth,
                      innerWidth: window.innerWidth,
                      h1: document.querySelector('h1')?.textContent?.trim() || '',
                    })"""
                )
                overflow = info["scrollWidth"] > info["innerWidth"] + 1
                entry = {"view": name, "label": label, **info, "overflow": overflow}
                report.setdefault("pages", []).append(entry)
                check(f"页面 {name}@{label} 渲染且无横向溢出", bool(info["h1"]) and not overflow, entry)
                if label == "1440" or name in NARROW_SHOTS:
                    shot = out / f"{label}-{name}.png"
                    await page.screenshot(path=str(shot), full_page=True)
                    report["screenshots"].append(str(shot))

            # 目标交互：新建账号弹窗的凭证字段 label（FE14，只打开/选择平台，不提交）
            await open_page("/#/accounts")
            await page.get_by_role("button", name="新建账号").click()
            dialog = page.locator(".el-dialog").filter(has_text="新建账号")
            await dialog.wait_for(state="visible", timeout=10000)
            await dialog.locator(".plat-opt", has_text="B站").first.click()
            await dialog.get_by_text("手动粘 Cookie", exact=True).click()
            await page.wait_for_timeout(300)
            labels = [t.strip() for t in await dialog.locator(".el-form-item__label").all_inner_texts()]
            report["accounts_dialog_labels"] = labels
            check(
                "新建账号弹窗按平台展示真实凭证 label（FE14）",
                any("SESSDATA" in x for x in labels)
                and any("bili_jct" in x for x in labels)
                and "凭证" not in labels,
                labels,
            )
            shot = out / f"{label}-accounts-credential-labels.png"
            await page.screenshot(path=str(shot), full_page=True)
            report["screenshots"].append(str(shot))
            await dialog.get_by_role("button", name="取消").click()
            await page.wait_for_timeout(200)

            if label == "1440":
                # 素材库「按意思搜」入口（FE3/语义回归）
                await open_page("/#/assets")
                check(
                    "素材库显示「按意思搜」入口",
                    await page.get_by_text("按意思搜", exact=True).count() > 0,
                    await page.get_by_text("按意思搜", exact=True).count(),
                )
                # 工作分配页分组（语义回归）
                await open_page("/#/models")
                await page.locator("button.ui-tab", has_text="工作分配").first.click()
                await page.wait_for_timeout(800)
                check(
                    "模型接入「工作分配」含「素材库检索」分组",
                    await page.locator(".group-head", has_text="素材库检索").count() == 1,
                    await page.locator(".group-head", has_text="素材库检索").count(),
                )
                shot = out / "1440-models-assignments.png"
                await page.screenshot(path=str(shot), full_page=True)
                report["screenshots"].append(str(shot))
                # 调用日志页签（FE8/FE9 回归）
                await open_page("/#/ai")
                await page.locator("button.ui-tab", has_text="调用日志").first.click()
                await page.wait_for_selector("table.log-table tbody tr.clickable", timeout=20000)
                rows = await page.locator("table.log-table tbody tr.clickable").count()
                check("AI 接入 → 调用日志 渲染出真实行", rows > 0, rows)
                shot = out / "1440-ai-call-logs.png"
                await page.screenshot(path=str(shot), full_page=True)
                report["screenshots"].append(str(shot))

            await ctx.close()
        await browser.close()

    if report["console_errors"] or report["page_errors"] or report["api_5xx"]:
        report["passed"] = False
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("passed", "version", "accounts_dialog_labels")}, ensure_ascii=False, indent=2))
    print(
        f"checks={sum(1 for c in report['checks'] if c['ok'])}/{len(report['checks'])} failed, "
        f"console_errors={len(report['console_errors'])}, known_avatar_errors={len(report['known_avatar_errors'])}, "
        f"page_errors={len(report['page_errors'])}, api_5xx={len(report['api_5xx'])}, screenshots={len(report['screenshots'])}"
    )
    if not report["passed"]:
        for c in report["checks"]:
            if not c["ok"]:
                print("FAILED:", c)
        for c in report["console_errors"][:10]:
            print("CONSOLE:", c)
        for c in report["page_errors"][:10]:
            print("PAGEERR:", c)
        for c in report["api_5xx"][:10]:
            print("5XX:", c)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

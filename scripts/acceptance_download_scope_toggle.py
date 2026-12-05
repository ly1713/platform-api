#!/usr/bin/env python3
"""「全量 / 增量」下载范围开关的真浏览器验收（真实鼠标 / 键盘事件）。

守的是用户给的定义，一字不改：

- **增量**（默认）= 从现在开始的新视频下载；
- **全量**（开关打开）= 这个来源名下的**所有**视频都下载。

要证明的不是"界面上多了一个开关"，而是三件最容易被糊弄过去的事：

1. **默认是增量**：首次看到的开关是关的、档位写着「增量」、后端
   ``subscription.only_new`` 是 true；而且增量同步真的不碰历史
   （``sync_run.queued == 0``、``updated == 0``、历史缺口一条没补）；
2. **打开开关 = 真的写后端**：点一下之后 ``only_new`` 变 false（博主页投影成
   ``full_sync=true``），再点回来变回 true；
3. **全量真的会补下载**：全量同步跑完 ``sync_run.queued > 0``，历史缺口重新拿到
   素材行、排进下载队列，worker 真的把文件下到磁盘（``playable=true``），
   同步历史抽屉里的「补下载」列能看到这个数字。

账号中心的收藏同步是**另一个写入口**（``PUT /api/accounts/{id}/sync-switches/{key}``），
单独验一遍。

隔离实例的准备见 ``docs/plans/evidence/2026-12-05-download-scope-toggle/README.md``：
缺口本身是造的（真机 NAS 上同类缺口有 29 条），但开关点击、同步、落库、补下载、
真实落盘全是真实动作。

跑法（只指向隔离实例，绝不指向 NAS / 生产）::

    ACCEPTANCE_BASE=http://127.0.0.1:5174 \\
    ACCEPTANCE_TOKEN=<admin token> \\
    ACCEPTANCE_CREATOR_SUB_ID=53 \\
    ACCEPTANCE_ACCOUNT_ID=7 \\
    ACCEPTANCE_CREATOR_NAME=JC的AI实验室 \\
    ACCEPTANCE_MISSING_IDS=<逗号分隔的 external_id> \\
    python scripts/acceptance_download_scope_toggle.py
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
DOWNLOAD_TIMEOUT_S = int(os.environ.get("ACCEPTANCE_DOWNLOAD_TIMEOUT", "900"))


def _env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"缺少环境变量 {name}")
    return value


class Api:
    """同源调后端：鉴权照抄前端（localStorage.token → Bearer + 会话 Cookie）。

    用它拿"后端到底落了什么"，而不是从界面上反推——界面乐观更新过，不能自证。
    """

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
    """轮询直到 predicate 返回真值；超时返回最后一次观察值（可能是 None）。"""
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
    """素材行对应的视频 id。

    ``/api/assets`` 不返回 ``external_id``，但抖音的 ``url`` 就是 ``.../video/<id>``；
    否则回落到标题比对（只做兜底，不用于断言）。
    """
    url = str(asset_row.get("url") or "").rstrip("/")
    return url.rsplit("/", 1)[-1] if url else ""


async def main() -> int:
    base = _env("ACCEPTANCE_BASE").rstrip("/")
    token = _env("ACCEPTANCE_TOKEN")
    sub_id = int(_env("ACCEPTANCE_CREATOR_SUB_ID"))
    account_id = int(_env("ACCEPTANCE_ACCOUNT_ID"))
    creator_name = _env("ACCEPTANCE_CREATOR_NAME")
    missing_ids = [x.strip() for x in _env("ACCEPTANCE_MISSING_IDS").split(",") if x.strip()]

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-download-scope-toggle",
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
            "account_id": account_id,
            "creator_name": creator_name,
            "missing_external_ids": missing_ids,
        },
        "runs": {},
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
            lambda m: report["console_errors"].append(m.text) if m.type == "error" else None,
        )
        page.on("pageerror", lambda e: report["page_errors"].append(str(e)))
        page.on(
            "response",
            lambda r: report["api_5xx"].append({"url": r.url, "status": r.status})
            if "/api/" in r.url and r.status >= 500
            else None,
        )
        api = Api(page)

        async def creator_row() -> dict:
            for row in await api.get("/api/followed-creators") or []:
                if row.get("id") == sub_id:
                    return row
            return {}

        async def sub_row() -> dict:
            for row in await api.get("/api/subscriptions") or []:
                if row.get("id") == sub_id:
                    return row
            return {}

        async def orphan_state() -> dict:
            """这 3 条历史视频现在的状态：有没有素材行、下没下到磁盘。"""
            rows = await api.get(f"/api/assets?author_id={author_id}&limit=200") or []
            have = {_ext_of(a): a for a in rows if _ext_of(a)}
            return {
                "present": [x for x in missing_ids if x in have],
                "absent": [x for x in missing_ids if x not in have],
                "playable": [x for x in missing_ids if have.get(x, {}).get("playable")],
                "status": {x: have.get(x, {}).get("download_status") for x in missing_ids},
                "asset_ids": {
                    x: have.get(x, {}).get("asset_id") for x in missing_ids if x in have
                },
            }

        # ---------- 回到基线（同步关、增量档），走真实写接口 ----------
        # localStorage 只在真实源下可读，所以先落到页面上再开始调接口。
        await page.goto(base + "/#/followed-creators", wait_until="domcontentloaded")
        baseline = await sub_row()
        author_id = str(
            os.environ.get("ACCEPTANCE_AUTHOR_ID") or baseline.get("remote_id") or ""
        ).strip()
        if not author_id:
            raise SystemExit("拿不到博主 author_id")
        report["target"].update(
            {
                "author_id": author_id,
                "baseline": {
                    k: baseline.get(k)
                    for k in ("title", "only_new", "sync_videos", "auto_download", "enabled")
                },
            }
        )
        report["restore"] = {
            "only_new": baseline.get("only_new"),
            "sync_videos": baseline.get("sync_videos"),
            "auto_download": baseline.get("auto_download"),
            "enabled": baseline.get("enabled"),
        }
        await api.call(
            "PUT",
            f"/api/followed-creators/{sub_id}",
            {"sync_videos": False, "full_sync": False, "sync_enabled": True},
        )

        pre = await orphan_state()
        report["target"]["orphans_before"] = pre
        check(
            "开跑前这 3 条历史视频确实没有素材（缺口真实存在）",
            not pre["present"],
            {"present": pre["present"]},
        )

        try:
            # ==================== A. 关注博主页 ====================
            await page.goto(base + "/#/followed-creators", wait_until="networkidle")
            await page.wait_for_selector(".ui-card", timeout=45000)
            await page.screenshot(path=str(out / "fc-01-list.png"), full_page=True)

            # 真实键盘输入搜索，而不是直接改 JS 状态
            find = page.locator(".filter-row .find-input")
            await find.click()
            await page.keyboard.type(creator_name, delay=45)
            await page.wait_for_timeout(800)
            cards = page.locator(".ui-card")
            count = await cards.count()
            if not check("搜索后只剩目标博主一张卡", count == 1, {"count": count}):
                raise RuntimeError("没有唯一定位到目标博主卡片")
            card = cards.first

            # ---- 打开「同步」（真实点击）----
            sync_switch = card.locator(".sync-bar .ui-switch")
            if "on" not in ((await sync_switch.get_attribute("class")) or "").split():
                await sync_switch.click()
                await page.wait_for_timeout(1800)
            after_on = await sub_row()
            report["target"]["after_sync_on"] = {
                k: after_on.get(k) for k in ("sync_videos", "auto_download", "enabled")
            }
            check(
                "打开同步后 sync_videos 与 auto_download 同时为 true（不留下只拉不下的半吊子）",
                bool(after_on.get("sync_videos")) and bool(after_on.get("auto_download")),
                report["target"]["after_sync_on"],
            )
            await page.wait_for_timeout(800)

            scope = card.locator(".foot .scope")
            if not check("同步打开后出现「下载范围」开关", await scope.count() == 1,
                         {"count": await scope.count()}):
                raise RuntimeError("下载范围开关没渲染出来")

            # ---- 检查 1：默认是增量 ----
            value_text = (await scope.locator(".scope-value").inner_text()).strip()
            note_text = (await scope.locator(".scope-note").inner_text()).strip()
            aria = await scope.locator(".ui-switch").get_attribute("aria-checked")
            now = await sub_row()
            report["target"]["default_scope"] = {
                "value": value_text,
                "note": note_text,
                "aria_checked": aria,
                "only_new": now.get("only_new"),
            }
            check("默认档位写着「增量」", value_text == "增量", value_text)
            check("默认开关是关的（aria-checked=false）", aria == "false", aria)
            check("默认副文案写明「只下载新视频」", note_text == "只下载新视频", note_text)
            check("默认档位与后端一致（only_new=true）", now.get("only_new") is True,
                  now.get("only_new"))
            await page.screenshot(path=str(out / "fc-02-default-incremental.png"), full_page=True)

            async def next_finished_run(count_before: int):
                runs = await api.get(f"/api/subscriptions/{sub_id}/runs") or []
                if len(runs) <= count_before:
                    return None
                newest = runs[0]
                if newest.get("status") == "running":
                    return None
                return newest

            # ---- 检查 2：增量同步不碰历史 ----
            runs_before_inc = len(await api.get(f"/api/subscriptions/{sub_id}/runs") or [])
            await card.locator('.ui-icon-btn[title="立即同步"]').click()
            inc = await _wait(
                lambda: next_finished_run(runs_before_inc),
                timeout=SYNC_TIMEOUT_S,
                interval=2.0,
            )
            report["runs"]["incremental"] = inc
            if check("增量同步跑出结果", bool(inc), inc):
                check("增量同步状态 success", inc.get("status") == "success", inc.get("status"))
                check("增量同步不补下载（queued == 0）", int(inc.get("queued") or 0) == 0,
                      inc.get("queued"))
                check("增量同步不刷新历史（updated == 0）", int(inc.get("updated") or 0) == 0,
                      inc.get("updated"))

            mid = await orphan_state()
            report["target"]["orphans_after_incremental"] = mid
            check(
                "增量同步后这 3 条历史视频仍然没有素材（不碰历史）",
                not mid["present"],
                {"present": mid["present"]},
            )

            # ---- 检查 3：点开关 → 全量，且真的写后端 ----
            await scope.locator(".ui-switch").click()
            await page.wait_for_timeout(1800)
            value_full = (await scope.locator(".scope-value").inner_text()).strip()
            aria_full = await scope.locator(".ui-switch").get_attribute("aria-checked")
            crow = await creator_row()
            srow = await sub_row()
            toasts_full = await page.locator(".el-message").all_inner_texts()
            report["target"]["after_full_toggle"] = {
                "value": value_full,
                "aria_checked": aria_full,
                "full_sync": crow.get("full_sync"),
                "only_new": srow.get("only_new"),
                "toasts": toasts_full,
            }
            check("开关打开后档位显示「全量」", value_full == "全量", value_full)
            check("开关打开后 aria-checked=true", aria_full == "true", aria_full)
            check("开关打开后后端 full_sync=true（博主页写入口落库）",
                  crow.get("full_sync") is True, crow.get("full_sync"))
            check("开关打开后后端 only_new=false（同一行只有一个真相）",
                  srow.get("only_new") is False, srow.get("only_new"))
            check(
                "打开全量后提示写明「所有视频都会下载、缺的会补进队列」",
                any("全量" in t and "补" in t for t in toasts_full),
                toasts_full,
            )
            await page.screenshot(path=str(out / "fc-03-scope-full.png"), full_page=True)

            # ---- 检查 4：全量同步真的补下载 ----
            runs_before_full = len(await api.get(f"/api/subscriptions/{sub_id}/runs") or [])
            await card.locator('.ui-icon-btn[title="立即同步"]').click()
            full = await _wait(
                lambda: next_finished_run(runs_before_full),
                timeout=SYNC_TIMEOUT_S,
                interval=2.5,
            )
            report["runs"]["full"] = full
            if check("全量同步跑出结果", bool(full), full):
                check("全量同步状态 success", full.get("status") == "success", full.get("status"))
                check("全量同步补下载了历史缺口（queued > 0）",
                      int(full.get("queued") or 0) > 0, full.get("queued"))
                check("全量同步刷新了已有内容（updated > 0）",
                      int(full.get("updated") or 0) > 0, full.get("updated"))

            async def all_present():
                state = await orphan_state()
                return state if len(state["present"]) == len(missing_ids) else None

            async def all_playable():
                state = await orphan_state()
                return state if len(state["playable"]) == len(missing_ids) else None

            # 素材行补回来了
            got = await _wait(all_present, timeout=240, interval=2.0)
            report["target"]["orphans_after_full"] = got or await orphan_state()
            check(
                "全量同步后 3 条历史视频都重新拿到了素材行",
                len(report["target"]["orphans_after_full"]["present"]) == len(missing_ids),
                {
                    "present": report["target"]["orphans_after_full"]["present"],
                    "absent": report["target"]["orphans_after_full"]["absent"],
                },
            )

            # 排进了下载队列
            jobs = await api.get("/api/pipeline/jobs?job_type=download&limit=300") or []
            queued_ids = {
                int((j.get("payload") or {})["asset_id"])
                for j in jobs
                if (j.get("payload") or {}).get("asset_id")
            }
            wanted = {
                int(v)
                for v in (report["target"]["orphans_after_full"]["asset_ids"] or {}).values()
                if v is not None
            }
            report["target"]["download_jobs"] = {
                "wanted_asset_ids": sorted(wanted),
                "queued_hit": sorted(wanted & queued_ids),
            }
            check(
                "这 3 条都排进过下载队列（真实 download 任务）",
                bool(wanted) and wanted <= queued_ids,
                report["target"]["download_jobs"],
            )

            # 真的下到了磁盘
            done = await _wait(all_playable, timeout=DOWNLOAD_TIMEOUT_S, interval=3.0)
            report["target"]["orphans_downloaded"] = done or await orphan_state()
            check(
                "这 3 条真的下到了磁盘（playable=true，文件真实存在）",
                len(report["target"]["orphans_downloaded"]["playable"]) == len(missing_ids),
                {
                    "playable": report["target"]["orphans_downloaded"]["playable"],
                    "status": report["target"]["orphans_downloaded"]["status"],
                },
            )

            # ---- 检查 5：同步历史抽屉里的「补下载」列 ----
            await card.locator('button:has-text("历史")').click()
            await page.wait_for_selector(".el-drawer", timeout=20000)
            await page.wait_for_timeout(1400)
            headers = [
                (h or "").strip()
                for h in await page.locator(".el-drawer .el-table__header th").all_inner_texts()
                if (h or "").strip()
            ]
            rows_text = await page.locator(".el-drawer .el-table__body tbody tr").all_inner_texts()
            report["target"]["runs_headers"] = headers
            report["target"]["runs_rows"] = [r.replace("\n", " ")[:180] for r in rows_text[:3]]
            check("同步历史里有「补下载」列", "补下载" in headers, headers)
            await page.screenshot(path=str(out / "fc-04-runs-drawer.png"), full_page=True)
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(600)

            # ---- 检查 6：关回去 = 增量 ----
            await scope.locator(".ui-switch").click()
            await page.wait_for_timeout(1800)
            back = await sub_row()
            back_value = (await scope.locator(".scope-value").inner_text()).strip()
            report["target"]["back_to_incremental"] = {
                "value": back_value,
                "only_new": back.get("only_new"),
                "toasts": await page.locator(".el-message").all_inner_texts(),
            }
            check("关回去后档位显示「增量」", back_value == "增量", back_value)
            check("关回去后后端 only_new=true", back.get("only_new") is True, back.get("only_new"))
            check(
                "关回去后提示写明「只下载从现在开始的新视频」",
                any("增量" in t and "新视频" in t
                    for t in report["target"]["back_to_incremental"]["toasts"]),
                report["target"]["back_to_incremental"]["toasts"],
            )
            await page.screenshot(path=str(out / "fc-05-back-incremental.png"), full_page=True)

            # ---- 检查 7：设置弹窗里两档的说法与「单次上限」联动 ----
            await card.locator('button:has-text("设置")').click()
            await page.wait_for_selector(".el-dialog", timeout=20000)
            await page.wait_for_timeout(800)
            dialog_text = await page.locator(".el-dialog").inner_text()
            report["target"]["dialog"] = {"text": dialog_text.replace("\n", " ")[:400]}
            check("设置弹窗里有「下载范围」", "下载范围" in dialog_text)
            check(
                "弹窗里两档的完整说法都在（增量：只下载新视频 / 全量：所有视频都下载）",
                "增量：只下载新视频" in dialog_text and "全量：所有视频都下载" in dialog_text,
            )
            await page.screenshot(path=str(out / "fc-06-dialog.png"), full_page=True)
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(500)

            # ==================== B. 账号中心：收藏同步 ====================
            await page.goto(base + "/#/accounts", wait_until="networkidle")
            await page.wait_for_selector(".acc", timeout=45000)
            await page.wait_for_timeout(1000)
            kind = page.locator(".acc").filter(has_text="收藏同步").first.locator(
                ".acc-kind"
            ).filter(has_text="收藏同步").first
            if not check("账号卡上出现「收藏同步」这一行", await kind.count() > 0):
                raise RuntimeError("账号页没有收藏同步开关")

            kind_switch = kind.locator(".acc-kind-line .ui-switch")
            if "on" not in ((await kind_switch.get_attribute("class")) or "").split():
                await kind_switch.click()          # 真实点击：打开收藏同步
                await page.wait_for_timeout(2000)

            acc_scope = kind.locator(".scope")
            if not check("收藏同步打开后出现下载范围开关", await acc_scope.count() == 1,
                         {"count": await acc_scope.count()}):
                raise RuntimeError("账号页下载范围开关没渲染出来")

            async def fav_switch() -> dict:
                data = await api.get(f"/api/accounts/{account_id}/sync-switches") or {}
                return next(
                    (s for s in data.get("switches") or [] if s.get("key") == "favorite"), {}
                )

            acc_value = (await acc_scope.locator(".scope-value").inner_text()).strip()
            acc_aria = await acc_scope.locator(".ui-switch").get_attribute("aria-checked")
            fav = await fav_switch()
            report["target"]["account_default"] = {
                "value": acc_value, "aria_checked": acc_aria, "only_new": fav.get("only_new"),
            }
            check("账号页默认也是「增量」", acc_value == "增量", acc_value)
            check("账号页默认开关是关的", acc_aria == "false", acc_aria)
            check("账号页默认与后端一致（only_new=true）", fav.get("only_new") is True,
                  fav.get("only_new"))
            await page.screenshot(path=str(out / "acc-01-incremental.png"), full_page=True)

            await acc_scope.locator(".ui-switch").click()
            await page.wait_for_timeout(1800)
            fav = await fav_switch()
            acc_full_value = (await acc_scope.locator(".scope-value").inner_text()).strip()
            report["target"]["account_full"] = {
                "value": acc_full_value, "only_new": fav.get("only_new")
            }
            check("账号页打开全量后后端 only_new=false（账号级写入口落库）",
                  fav.get("only_new") is False, fav.get("only_new"))
            check("账号页打开全量后档位显示「全量」", acc_full_value == "全量", acc_full_value)
            await page.screenshot(path=str(out / "acc-02-full.png"), full_page=True)

            await acc_scope.locator(".ui-switch").click()
            await page.wait_for_timeout(1800)
            fav = await fav_switch()
            report["target"]["account_back"] = {"only_new": fav.get("only_new")}
            check("账号页关回去后后端 only_new=true", fav.get("only_new") is True,
                  fav.get("only_new"))
            await page.screenshot(path=str(out / "acc-03-back.png"), full_page=True)
        finally:
            # 收尾：把动过的开关恢复成开跑前的样子（仍走真实写接口）。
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
                fav = next(
                    (
                        s
                        for s in (
                            (await api.get(f"/api/accounts/{account_id}/sync-switches") or {}).get(
                                "switches"
                            )
                            or []
                        )
                        if s.get("key") == "favorite"
                    ),
                    {},
                )
                await api.call(
                    "PUT",
                    f"/api/accounts/{account_id}/sync-switches/favorite",
                    {"enabled": bool(fav.get("enabled")), "only_new": True},
                )
                report["restore"]["applied"] = True
            except Exception as exc:  # noqa: BLE001 恢复失败要如实上报，不能静默
                report["restore"]["applied"] = False
                report["restore"]["error"] = str(exc)

            await browser.close()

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
        "\nconsole_errors=%d page_errors=%d api_5xx=%d"
        % (len(report["console_errors"]), len(report["page_errors"]), len(report["api_5xx"]))
    )
    if report["console_errors"]:
        print("console:", report["console_errors"][:5])
    if report["page_errors"]:
        print("page:", report["page_errors"][:5])
    if report["api_5xx"]:
        print("5xx:", report["api_5xx"][:5])
    print("PASSED" if report["passed"] else "FAILED")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

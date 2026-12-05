#!/usr/bin/env python3
"""P7 · 在**已部署实例（NAS）真实数据**上验收「视频理解执行器与优雅降级」。

这份脚本守的是 P0–P6 发布后必须回答的那一个问题：**在一台真实数据、真实配置的机器
上，重复触发同一条素材的理解，会不会还继续产生失败行？**

为什么不能只看「失败总数下降」：历史失败行修好之后也不会消失。NAS 上那 292 条
``understand_video`` 失败、9253 条 ``understand_status=pending`` 都还在库里，总数不该
变。判定标准是**不再新增**：同一素材跑两次，``job_queue``（understand_video）、
``video_understanding``、``pipeline_step`` 三处的**行数**不动，且步骤是 ``skipped``
而不是 ``error``。

为什么把执行方切成 ``off`` 来测：这台机器上三个槽位**都配了可用模型**（probe 全 passed），
执行方留在 ``internal`` 就会真的去调模型——既烧算力又慢，还会污染「净变化为零」这个
判据（真的产出 ``video_understanding`` 行）。``off`` 是唯一能让「重复执行」这件事本身
可判的状态，而且它正是用户原始诉求里那句「没配置的时候这个功能是不运行的」的形态。

跑法：
    ACCEPTANCE_BASE=http://192.168.2.4:9100 ACCEPTANCE_PASSWORD=*** \\
        /home/ztb/.venvs/platform-api/bin/python scripts/acceptance_understand_executor_nas.py

收尾一定会把执行方恢复成 ``internal``（与升级前一致），不留「已关闭」状态。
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

SKIP_REASON_TEXT = {
    "executor_off": "视频理解已在设置里关闭",
    "no_assignment": "没有分配模型",
}


async def _api(page, method: str, path: str, body: dict | None = None):
    """同源 fetch，鉴权照抄前端自己的那条路（localStorage.token → Bearer）。"""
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


async def _system_version(page) -> dict:
    r = await _api(page, "GET", "/api/system/version")
    return r["data"] or {}


async def _jobs_of(page, asset_id: int, job_type: str) -> list[dict]:
    """该素材的某类任务，全量翻页拿完（判定「没有新增」不能只看第一页）。"""
    out: list[dict] = []
    offset = 0
    while True:
        r = await _api(
            page, "GET", f"/api/pipeline/jobs?job_type={job_type}&limit=300&offset={offset}"
        )
        rows = r["data"] or []
        if not rows:
            break
        for row in rows:
            if int((row.get("payload") or {}).get("asset_id") or 0) == asset_id:
                out.append(row)
        if len(rows) < 300:
            break
        offset += 300
    return out


async def _understand_step(page, asset_id: int) -> dict:
    r = await _api(page, "GET", f"/api/pipeline/assets/{asset_id}")
    steps = (r["data"] or {}).get("steps") or []
    return next((s for s in steps if s.get("step") == "understand_video"), {})


async def _pick_asset(page) -> dict | None:
    """挑一条**转录已完成**、下载也完成的素材，让理解这一步真的处于 ``ready``。

    为什么要卡 ``transcribe_status == "done"``：闸门挂在 ``_queue_ready_steps``，只对
    ``ready`` 的步骤生效。挑到一条还没转录的素材，理解会停在 ``waiting_prerequisite``
    ——那时它既不该跳过也不该入队，断言「已跳过」必然失败（第一次跑就踩了这个：
    挑到 9275 而它没有转录，于是报告成了失败，产品其实没问题）。顺带也避免在用户的
    真实数据上顺手触发一次没人要求的转录。
    """
    r = await _api(page, "GET", "/api/assets?limit=200")
    rows = r["data"] if isinstance(r["data"], list) else []
    for row in rows:
        if row.get("deleted_at"):
            continue
        if row.get("download_status") != "done":
            continue
        if row.get("transcribe_status") != "done":
            continue
        return row
    return None


async def _open_detail(page, title: str, *, max_pages: int = 6) -> bool:
    """在素材库里翻页找到这张卡片，再用真实点击打开详情。

    为什么要翻页：素材库默认排序是 ``media_asset.id desc``（**入库顺序**），每页 60 条，
    而脚本挑素材挑的是「已转录完成」的——它往往不是最新入库的那一条。真实数据里
    9266 就落在第 2 页，只找第一页必然「打不开详情」，而那不是产品缺陷。

    只在标题前缀上匹配：卡片把标题截断显示，长标题的完整串在 DOM 里根本不存在。
    """
    key = title[:12]
    await page.goto(page.url.split("#")[0] + "#/assets", wait_until="networkidle")
    await page.wait_for_timeout(1500)
    for _ in range(max_pages):
        card = page.locator("article.asset", has_text=key).first
        if await card.count():
            await card.locator("button", has_text="详情").first.click()
            await page.wait_for_selector(".wf-steps", timeout=20000)
            await page.wait_for_timeout(2000)
            return True
        nxt = page.locator('button:has-text("下一页")')
        if await nxt.count() == 0 or await nxt.is_disabled():
            return False
        await nxt.click()
        await page.wait_for_timeout(1800)
    return False


async def _shot_strip(page, path: Path) -> None:
    await page.evaluate(
        "document.querySelector('.wf-steps')?.scrollIntoView({block: 'center'})"
    )
    await page.wait_for_timeout(800)
    await page.locator(".wf-steps").first.screenshot(path=str(path))


async def _read_understand_step(page) -> dict | None:
    return await page.evaluate(
        """() => {
          const steps = Array.from(document.querySelectorAll('.wf-steps .wf-step'));
          const el = steps.find((e) => e.innerText.includes('视频理解'));
          if (!el) return null;
          const cs = getComputedStyle(el);
          return { cls: el.className, text: el.innerText, borderStyle: cs.borderStyle, color: cs.color };
        }"""
    )


def _is_neutral(step: dict | None) -> bool:
    return "mute" in (step or {}).get("cls", "").split() and (step or {}).get("borderStyle") == "dashed"


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    password = os.environ.get("ACCEPTANCE_PASSWORD", "")
    if not base or not password:
        raise SystemExit("ACCEPTANCE_BASE 和 ACCEPTANCE_PASSWORD 必须提供")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-understand-executor-nas",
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
        "known_open_defects": [],
        "version": {},
        "target": {},
    }

    def check(name: str, ok: bool, detail: object = None) -> None:
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            report["passed"] = False

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        page = await browser.new_page(viewport={"width": 1440, "height": 1000})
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
        page.on(
            "response",
            lambda r: report["known_open_defects"].append({"url": r.url, "status": r.status})
            if "/api/media/avatars/" in r.url and r.status == 422
            else None,
        )

        try:
            await page.goto(base + "/#/login", wait_until="networkidle")
            await page.fill("input[type=password]", password)
            await page.click('button:has-text("进入工作台")')
            await page.wait_for_url("**/#/overview", timeout=30000)

            # ---------- A. 版本与迁移：确认镜像真的是 v1.0.23、DB 已到 0037 ----------
            version = await _system_version(page)
            report["version"] = version
            check(
                "NAS 运行的是 v1.0.23",
                (version.get("app_version") or "") == "v1.0.23",
                version.get("app_version"),
            )
            check(
                "数据库在同步状态（0037 已应用）",
                version.get("db_in_sync") is True and version.get("db_revision") == "0037",
                {"revision": version.get("db_revision"), "head": version.get("db_head")},
            )

            # ---------- B. 设置页：执行方三个选项真的存在（新前端的证据） ----------
            await page.goto(base + "/#/system", wait_until="networkidle")
            await page.wait_for_timeout(1500)
            await page.locator("button.ui-tab", has_text="视频理解").first.click()
            await page.wait_for_timeout(1000)
            group = page.locator(".executor-group")
            radios = group.locator(".el-radio-button")
            check("设置页有「谁来做视频理解」分组", await group.count() == 1, None)
            check("执行方有三个选项", await radios.count() == 3, {"count": await radios.count()})
            await group.first.screenshot(path=str(out / "settings-executor-panel.png"))

            before_settings = await _api(page, "GET", "/api/system/understand-settings")
            report["executor_before"] = (before_settings["data"] or {}).get("executor")

            # 真实点击切到「关闭」并保存
            await group.locator(".el-radio-button", has_text="关闭").first.click()
            await group.locator('button:has-text("保存执行方设置")').first.click()
            await page.wait_for_timeout(1500)
            back = await _api(page, "GET", "/api/system/understand-settings")
            check(
                "点「关闭」保存后后端真的变成 off",
                (back["data"] or {}).get("executor") == "off",
                back["data"],
            )

            # ---------- C. 核心：同一素材重复触发两次，三处行数不动 ----------
            asset = await _pick_asset(page)
            check("拿到一条已下载完成的真实素材", bool(asset), None)
            if not asset:
                raise SystemExit(1)
            asset_id = int(asset["asset_id"])
            title = str(asset.get("title") or "")
            report["target"] = {
                "asset_id": asset_id,
                "title": title[:60],
                "understand_status_before": asset.get("understand_status"),
            }

            jobs_before = await _jobs_of(page, asset_id, "understand_video")
            report["target"]["understand_jobs_before"] = len(jobs_before)

            # 全库层面的「不再新增失败」：读的是流水线汇总（按 job_type × status 计数），
            # 两次触发之间 ``understand_video`` 的 error 数必须一动不动。只看单条素材的
            # 任务数还不够——闸门要是漏了，失败行会新建在那条素材上，但万一错了素材
            # （比如 register_workflow 复用了其它 run），汇总数能兜住。
            async def _understand_error_total() -> int:
                r = await _api(page, "GET", "/api/pipeline/summary")
                row = (r["data"] or {}).get("understand_video") or {}
                return int(row.get("error") or 0)

            errors_before = await _understand_error_total()
            report["target"]["understand_error_total_before"] = errors_before

            runs = []
            for attempt in (1, 2):
                r = await _api(page, "POST", f"/api/assets/{asset_id}/process", {"tier": "advanced"})
                step = await _understand_step(page, asset_id)
                jobs = await _jobs_of(page, asset_id, "understand_video")
                asset_row = await _api(page, "GET", f"/api/assets/{asset_id}")
                # ``GET /api/assets/{id}`` 把三种状态收在 ``status`` 子对象里（``download``
                # / ``transcribe`` / ``analyze`` / ``tier`` / ``understand`` / ``error``），
                # 不是平铺在顶层。按顶层取会永远拿到 ``None``——那是脚本读错字段，不是
                # 产品没写值，两者在报告里必须能区分，所以这里照真实响应形状取。
                status = (asset_row["data"] or {}).get("status") or {}
                runs.append(
                    {
                        "attempt": attempt,
                        "http": r["status"],
                        "response": r["data"],
                        "step_status": step.get("status"),
                        "skip_reason": step.get("skip_reason"),
                        "jobs_count": len(jobs),
                        "understand_status": status.get("understand"),
                        "error": status.get("error"),
                    }
                )
                await page.wait_for_timeout(800)
            report["target"]["runs"] = runs

            first, second = runs[0], runs[1]
            check(
                "第 1 次触发：步骤是 skipped 而不是 error",
                first["step_status"] == "skipped",
                first,
            )
            check(
                "第 1 次触发：原因码是 executor_off（不是空的、也不是模型问题）",
                first["skip_reason"] == "executor_off",
                first["skip_reason"],
            )
            check(
                "第 1 次触发：没有新建 understand_video 任务",
                first["jobs_count"] == report["target"]["understand_jobs_before"],
                {"before": report["target"]["understand_jobs_before"], "after": first["jobs_count"]},
            )
            check(
                "第 1 次触发：素材层也是 skipped（不是排队中）",
                first["understand_status"] == "skipped",
                first["understand_status"],
            )
            check(
                "第 1 次触发：没有污染共享错误位",
                not (first["error"] or ""),
                first["error"],
            )
            check(
                "第 2 次触发：重复执行后任务数仍然不动（净变化为零）",
                second["jobs_count"] == first["jobs_count"],
                {"run1": first["jobs_count"], "run2": second["jobs_count"]},
            )
            check(
                "第 2 次触发：仍是 skipped，状态没有漂移",
                second["step_status"] == "skipped" and second["skip_reason"] == "executor_off",
                second,
            )
            errors_after = await _understand_error_total()
            report["target"]["understand_error_total_after"] = errors_after
            check(
                "全库 understand_video 失败数没有新增（292 不涨）",
                errors_after == errors_before,
                {"before": errors_before, "after": errors_after},
            )

            # ---------- D. 真浏览器：素材详情里「已跳过」是中性色 ----------
            opened = await _open_detail(page, title[:12])
            check("能在素材库里打开这条素材的详情", opened, None)
            if opened:
                ui = await _read_understand_step(page)
                report["target"]["skip_ui"] = ui
                check("详情里出现「视频理解」这一格", ui is not None, None)
                check("跳过用中性色（虚线、非红色告警）", _is_neutral(ui), ui)
                check("显示了「已跳过」", "已跳过" in (ui or {}).get("text", ""), (ui or {}).get("text"))
                check(
                    "用一句人话说清原因",
                    SKIP_REASON_TEXT["executor_off"] in (ui or {}).get("text", ""),
                    (ui or {}).get("text"),
                )
                await _shot_strip(page, out / "asset-skipped-step.png")
                await page.screenshot(path=str(out / "asset-skipped.png"), full_page=True)

        finally:
            try:
                await page.goto(base + "/#/system", wait_until="networkidle")
                await page.wait_for_timeout(1000)
                await page.locator("button.ui-tab", has_text="视频理解").first.click()
                await page.wait_for_timeout(600)
                await page.locator('.executor-group .el-radio-button', has_text="平台自己跑").first.click()
                await page.locator('.executor-group button:has-text("保存执行方设置")').first.click()
                await page.wait_for_timeout(1500)
                restored = await _api(page, "GET", "/api/system/understand-settings")
                report["executor_after"] = (restored["data"] or {}).get("executor")
                check(
                    "收尾把执行方恢复成 internal（与升级前一致）",
                    report["executor_after"] == "internal",
                    report["executor_after"],
                )
            except Exception as exc:  # noqa: BLE001 - 收尾失败也必须出报告
                check("收尾把执行方恢复成 internal", False, str(exc))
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

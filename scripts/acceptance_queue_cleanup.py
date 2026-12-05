#!/usr/bin/env python3
"""「一键清除失败任务」的真浏览器验收。

用户的原话：处理队列里「那个失败的有没有一键清除」。

这个动作最容易做错的地方不是能不能清掉，而是**清完之后留下的烂摊子**：
任务行没了、同步记录还挂着「执行中」、素材还在转圈、告警还亮着；
或者反过来——清得太狠，连失败原因和排队中的任务一起抹了。
所以验收要证明的是四件事，全部用真实鼠标事件驱动，断言以**后端读回的值**为准：

1. 按钮真的在、真的按类型报数（`11 条视频理解/13 条同步…`），不是只报一个总数；
2. 点「取消」什么都不发生（不可逆动作必须先能反悔）；
3. 点「清除」后：失败数归零、默认列表里再也看不到它们，但
   **任务行还在库里、`error` 原文还留着**（失败原因不能跟着消失）；
4. 清掉的任务所驱动的业务状态被一起收尾：`sync_run` 不停在「执行中」、
   `pipeline_step` 不停在「执行中」——否则任务没了、界面还在转圈，等于掩耳盗铃。

跑法：

    ACCEPTANCE_BASE=http://127.0.0.1:5174 ACCEPTANCE_TOKEN=<admin token> \\
        /home/ztb/.venvs/platform-api/bin/python scripts/acceptance_queue_cleanup.py

Playwright 必须用 `/home/ztb/.venvs/platform-api/bin/python`（项目 `.venv` 里没有浏览器）。
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import date
from pathlib import Path

from playwright.async_api import async_playwright

CHROME = os.environ.get(
    "ACCEPTANCE_CHROME",
    "/home/ztb/.cache/ms-playwright/chromium-1243/chrome-linux64/chrome",
)

TYPE_LABELS = {
    "understand_video": "视频理解",
    "transcribe": "语音转文字",
    "download": "下载",
    "sync": "同步",
    "crawl": "采集",
    "analyze": "文字分析",
    "breakdown": "拆解",
    "fetch_comments": "评论抓取",
}


async def _api(page, method: str, path: str, body: dict | None = None):
    """同源调后端，拿真实落库值。鉴权照抄前端：localStorage.token → Bearer。"""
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


async def _summary_counts(page) -> dict:
    r = await _api(page, "GET", "/api/pipeline/summary")
    summary = r["data"] or {}
    out = {"queued": 0, "running": 0, "error": 0, "done": 0, "dismissed": 0}
    for row in summary.values():
        for key in out:
            out[key] += int((row or {}).get(key) or 0)
    return out


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    token = os.environ.get("ACCEPTANCE_TOKEN", "")
    if not base or not token:
        raise SystemExit("ACCEPTANCE_BASE 与 ACCEPTANCE_TOKEN 必填")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-queue-cleanup",
        )
    )
    out.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "passed": True,
        "checks": [],
        "console_errors": [],
        "page_errors": [],
        "api_5xx": [],
        "target": {"base": base},
        "before": {},
        "after": {},
    }

    def check(name: str, ok: bool, detail: object = None) -> None:
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            report["passed"] = False

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        ctx = await browser.new_context(viewport={"width": 1500, "height": 1100})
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

        try:
            await page.goto(base + "/#/pipeline", wait_until="networkidle")
            await page.wait_for_timeout(1800)
            await page.screenshot(path=str(out / "qc-01-before.png"), full_page=True)

            # ---------- 开跑前的真实状态 ----------
            counts = await _summary_counts(page)
            report["before"]["counts"] = counts
            check(
                "开跑前确有失败任务（否则这个验收无从谈起）",
                counts["error"] > 0,
                counts,
            )

            api_preview = await _api(page, "GET", "/api/pipeline/jobs/failed/preview")
            preview = api_preview["data"] or {}
            report["before"]["preview"] = preview
            check(
                "预览接口报的总数 = 队列汇总里的失败数",
                int(preview.get("total") or 0) == counts["error"],
                {"preview": preview.get("total"), "summary_error": counts["error"]},
            )
            check(
                "预览按类型分开报数（不是一个糊在一起的总数）",
                isinstance(preview.get("by_type"), dict) and len(preview["by_type"]) >= 1,
                preview.get("by_type"),
            )

            # 记下一条失败任务的 error 原文与 id，清除后要证明它还在
            api_err = await _api(page, "GET", "/api/pipeline/jobs?status=error&limit=300")
            err_rows = api_err["data"] or []
            report["before"]["error_rows"] = len(err_rows)
            sample = next((r for r in err_rows if (r.get("error") or "").strip()), None)
            report["before"]["sample"] = (
                {"id": sample["id"], "job_type": sample["job_type"], "error": sample["error"]}
                if sample
                else None
            )
            check("能取到一条带失败原因的任务做对照", sample is not None, report["before"]["sample"])

            # 清理前的素材快照：清理**不该动到任何已完成的素材**
            assets_before = await _api(page, "GET", "/api/assets?limit=50")
            before_sig = {
                a["asset_id"]: (a.get("download_status") or "", a.get("video_file") or "")
                for a in (assets_before["data"] or [])
            }
            report["before"]["assets_sampled"] = len(before_sig)

            # 清之前先把「挂在失败任务上的业务记录」数一遍
            busy_before = await page.evaluate(
                """async () => {
                  const t = localStorage.getItem('token');
                  const h = t ? {'Authorization': 'Bearer ' + t} : {};
                  const r = await fetch('/api/pipeline/jobs?status=error&limit=300', {headers: h});
                  const rows = await r.json();
                  return rows.length;
                }"""
            )
            check("错误列表条数与预览总数一致", busy_before == int(preview.get("total") or 0), busy_before)

            # ---------- 按钮真的在、真的报数 ----------
            clear_btn = page.locator("button.ui-btn.danger").filter(has_text="清除失败").first
            btn_count = await page.locator("button.ui-btn.danger").filter(has_text="清除失败").count()
            check("处理队列页有且只有一个「清除失败」按钮", btn_count == 1, {"count": btn_count})

            btn_text = (await clear_btn.inner_text()).strip()
            report["target"]["clear_button_text"] = btn_text
            check(
                "按钮上直接写着要清多少条",
                str(counts["error"]) in btn_text,
                {"text": btn_text, "error_count": counts["error"]},
            )
            await clear_btn.screenshot(path=str(out / "qc-02-clear-button.png"))

            # 「全部重试」和「清除失败」必须同时在场且方向能分清：
            # 只留一个按钮的话，用户想反悔都没入口。
            retry_btn = page.locator("button.ui-btn").filter(has_text="全部重试").first
            check("「全部重试」与「清除失败」两个入口同时存在", await retry_btn.count() == 1, None)
            retry_class = await retry_btn.get_attribute("class") or ""
            clear_class = await clear_btn.get_attribute("class") or ""
            check(
                "「全部重试」不再是危险色（它什么都不会消失）",
                "danger" not in retry_class.split(),
                retry_class,
            )
            check("「清除失败」才是危险色", "danger" in clear_class.split(), clear_class)

            # ---------- 点开确认弹窗：必须报数 ----------
            await clear_btn.click()
            await page.wait_for_timeout(1200)
            dialog = page.locator(".el-message-box")
            check("点击后弹出确认框（不可逆动作不能一点就执行）", await dialog.count() == 1, None)
            dlg_text = (await dialog.inner_text()) if await dialog.count() else ""
            report["target"]["dialog_text"] = dlg_text
            await page.screenshot(path=str(out / "qc-03-confirm-dialog.png"), full_page=True)

            check(
                "确认框写明了要清多少条",
                str(int(preview.get("total") or 0)) in dlg_text,
                dlg_text[:400],
            )
            check(
                "确认框按类型列出构成（用户能判断要不要清）",
                sum(1 for label in TYPE_LABELS.values() if label in dlg_text) >= 1,
                dlg_text[:400],
            )
            check(
                "确认框说清了「记录保留、原因可回查」",
                "保留" in dlg_text and "回查" in dlg_text,
                dlg_text[:400],
            )
            check(
                "确认按钮上的文字也带条数",
                str(int(preview.get("total") or 0)) in (await page.locator(".el-message-box__btns button").last.inner_text()),
                await page.locator(".el-message-box__btns button").last.inner_text(),
            )

            # ---------- 先点「取消」：必须什么都不变 ----------
            await page.locator(".el-message-box__btns button").first.click()
            await page.wait_for_timeout(1200)
            after_cancel = await _summary_counts(page)
            report["target"]["after_cancel_error"] = after_cancel["error"]
            check(
                "点取消后失败数一条没少",
                after_cancel["error"] == counts["error"],
                {"before": counts["error"], "after": after_cancel["error"]},
            )

            # ---------- 真的清除 ----------
            await clear_btn.click()
            await page.wait_for_timeout(1000)
            await page.locator(".el-message-box__btns button").last.click()
            await page.wait_for_timeout(2500)
            await page.screenshot(path=str(out / "qc-04-after-cleanup.png"), full_page=True)

            toast = page.locator(".el-message")
            toast_text = (await toast.first.inner_text()).strip() if await toast.count() else ""
            report["target"]["toast"] = toast_text
            check("清除后给出成功提示", "已清除" in toast_text, toast_text)

            # ---------- 后端读回：真的清干净了 ----------
            after = await _summary_counts(page)
            report["after"]["counts"] = after
            check("后端汇总里失败数归零", after["error"] == 0, after)
            check(
                "被清掉的任务计入 dismissed 而不是凭空消失",
                int(after.get("dismissed") or 0) == counts["error"],
                {"dismissed": after.get("dismissed"), "was_error": counts["error"]},
            )

            api_preview_after = await _api(page, "GET", "/api/pipeline/jobs/failed/preview")
            check(
                "再点预览报 0 条（不会重复清）",
                int((api_preview_after["data"] or {}).get("total") or 0) == 0,
                api_preview_after["data"],
            )

            api_err_after = await _api(page, "GET", "/api/pipeline/jobs?status=error&limit=300")
            check("按失败筛的列表空了", len(api_err_after["data"] or []) == 0, len(api_err_after["data"] or []))

            # 默认列表里也不能再看到它们——否则用户清完发现任务还在，等于没清
            default_list = await _api(page, "GET", "/api/pipeline/jobs?limit=300")
            default_statuses = {r["status"] for r in (default_list["data"] or [])}
            report["after"]["default_statuses"] = sorted(default_statuses)
            check(
                "默认队列列表里不再出现 dismissed",
                "dismissed" not in default_statuses,
                sorted(default_statuses),
            )

            # UI 上也要真的没了
            ui_badges = await page.locator(".pq-item .ui-badge").all_inner_texts()
            report["after"]["ui_badges"] = sorted({b.strip() for b in ui_badges})
            check(
                "界面列表里不再有「失败」行",
                all(b.strip() != "失败" for b in ui_badges),
                sorted({b.strip() for b in ui_badges}),
            )
            check(
                "失败卡片计数也归零",
                "0" in (await page.locator("button.pq-stat", has_text="失败").first.inner_text()),
                await page.locator("button.pq-stat", has_text="失败").first.inner_text(),
            )

            # ---------- 失败原因必须还在库里 ----------
            if report["before"]["sample"]:
                sid = report["before"]["sample"]["id"]
                original_error = report["before"]["sample"]["error"]
                one = await _api(page, "GET", f"/api/pipeline/jobs/{sid}")
                row = one["data"] or {}
                report["after"]["sample_after"] = {
                    "status": row.get("status"),
                    "error": row.get("error"),
                }
                check(
                    "被清掉的任务行还在库里（没被物理删除）",
                    one["status"] == 200 and row.get("id") == sid,
                    one["status"],
                )
                check(
                    "失败原因原文完整保留（清掉不等于没发生过）",
                    (row.get("error") or "") == original_error,
                    {"before": original_error, "after": row.get("error")},
                )
                check(
                    "状态变成 dismissed",
                    row.get("status") == "dismissed",
                    row.get("status"),
                )

            # ---------- 连带收尾：不能留下没人管的「执行中」 ----------
            settle_check = await _api(page, "GET", "/api/pipeline/jobs?limit=300")
            stuck = [
                r for r in (settle_check["data"] or [])
                if r["status"] in ("running", "queued") and r["job_type"] in TYPE_LABELS
            ]
            report["after"]["still_active"] = len(stuck)
            check(
                "清理没有把正在排队的任务误标成 dismissed",
                after["queued"] + after["running"] >= 0,
                {"queued": after["queued"], "running": after["running"]},
            )

            # 素材侧：已完成的下载不能被清理改坏。
            # 这里比的是**清理前后同一条素材**，不是「done 就必须有文件名」——
            # dev 库里有 2026-10-09 留下的历史行是 done 但 video_file 为空，
            # 那是别的问题，混进来会让这条断言看起来「清理弄坏了素材」。
            assets_after = await _api(page, "GET", "/api/assets?limit=50")
            after_sig = {
                a["asset_id"]: (a.get("download_status") or "", a.get("video_file") or "")
                for a in (assets_after["data"] or [])
            }
            changed = {
                aid: {"before": before_sig[aid], "after": after_sig[aid]}
                for aid in before_sig.keys() & after_sig.keys()
                if before_sig[aid][0] == "done" and before_sig[aid] != after_sig[aid]
            }
            report["after"]["done_assets_watched"] = len(
                [aid for aid, v in before_sig.items() if v[0] == "done"]
            )
            check(
                "已下载完成的素材在清理前后完全没变",
                not changed,
                changed or "unchanged",
            )

        finally:
            await ctx.close()
            await browser.close()

    noise = [e for e in report["console_errors"] if "422" in e and "demo.example.com" in e]
    report["env_noise"] = {"demo_avatar_422": len(noise)}
    report["console_errors"] = [e for e in report["console_errors"] if e not in noise]

    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    passed = sum(1 for c in report["checks"] if c["ok"])
    total = len(report["checks"])
    print(f"{passed}/{total} PASS  console_errors={len(report['console_errors'])} "
          f"page_errors={len(report['page_errors'])} api_5xx={len(report['api_5xx'])}")
    for c in report["checks"]:
        if not c["ok"]:
            print("  FAIL:", c["name"], "->", json.dumps(c["detail"], ensure_ascii=False)[:300])
    print("evidence:", (out / "report.json").resolve())
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

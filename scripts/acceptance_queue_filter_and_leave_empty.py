#!/usr/bin/env python3
"""「处理队列状态卡筛选」+「工作分配留空」两块界面的真浏览器验收。

挡下用户报的两件事：

1. **状态卡点了没反应**（处理队列页）——不是没接线，而是「选中」在厚黑边框主题里
   只把边框从 1px 加粗到 2px，肉眼看不出来；再加上计数永远来自全量、列表只取最新
   100 条，切到有几百条的状态时画面几乎一模一样，于是被当成坏按钮。这一轮补了
   反色填充、`▾` 标记、以及一行「正在看：X 条 / 共 Y 条」，并且再点一次可以取消。
   验收要证明的正是这三件事在真实点击下真的发生了。

2. **「视频理解」要能留空且默认不工作**——留空是正式选择，不是漏配。验收要证明
   「留空（不运行）」按钮真的存在、点了文案会变、保存后后端 `primary_model_id`
   真的变成 null，且状态条改口说「已留空，相关步骤会被跳过」。

全部用真实鼠标事件驱动（点卡片、点分段控件、点保存），断言以**后端读回的值**为准。
跑法：

    ACCEPTANCE_BASE=http://127.0.0.1:5173 ACCEPTANCE_TOKEN=<admin token> \\
        python scripts/acceptance_queue_filter_and_leave_empty.py

收尾一定把 `video_understanding` 的分配恢复成开跑前的样子，不在环境里留下半截配置。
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
    out = {"queued": 0, "running": 0, "error": 0, "done": 0}
    for row in summary.values():
        for key in out:
            out[key] += int((row or {}).get(key) or 0)
    out["total"] = sum(out.values())
    return out


async def _assignment(page, work_type: str) -> dict:
    r = await _api(page, "GET", "/api/model-access/assignments")
    data = r["data"] or {}
    for row in data.get("assignments") or []:
        if row.get("work_type") == work_type:
            return {"assignment": row, "setup_state": data.get("setup_state")}
    return {}


def _card(page, title: str):
    """按卡片标题精确取那张卡。

    不能只写 ``filter(has_text="视频理解")``：卡片**正文**里也会提到「视频理解」
    （文字分析那张的说明就写了「拆解吃的是转录和视频理解的结论」），子串匹配
    会先命中第一张卡，后续点击全部打偏。标题是唯一的锚点。
    """
    return page.locator("section.assignment-card").filter(
        has=page.locator(f"h2:text-is('{title}')")
    ).first


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    token = os.environ.get("ACCEPTANCE_TOKEN", "")
    if not base or not token:
        raise SystemExit("ACCEPTANCE_BASE 与 ACCEPTANCE_TOKEN 必填")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-queue-filter-and-leave-empty",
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
        "restore": {},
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
            # ================= A. 处理队列：状态卡筛选是真的 =================
            await page.goto(base + "/#/pipeline", wait_until="networkidle")
            await page.wait_for_timeout(1500)
            await page.screenshot(path=str(out / "pipeline-01-default.png"), full_page=True)

            counts = await _summary_counts(page)
            report["target"]["counts"] = counts

            cards = page.locator("button.pq-stat")
            check("队列页有五张状态卡", await cards.count() == 5, {"count": await cards.count()})

            before = await page.locator(".pq-item").count()
            before_first = await page.locator(".pq-item .ui-badge").first.inner_text() if before else None
            report["target"]["unfiltered_first_badge"] = before_first

            # ---- 点「失败」：真实鼠标 ----
            err_card = page.locator("button.pq-stat", has_text="失败").first
            await err_card.click()
            await page.wait_for_timeout(1500)

            on_class = await err_card.get_attribute("class") or ""
            check("点「失败」后卡片进入选中态（.on 反色）", "on" in on_class.split(), on_class)

            bar = page.locator(".pq-filter-bar")
            check("出现筛选结果条", await bar.count() == 1, None)
            bar_text = (await bar.inner_text()) if await bar.count() else ""
            report["target"]["filter_bar_text"] = bar_text
            check("结果条写明正在看「失败」", "正在看" in bar_text and "失败" in bar_text, bar_text)
            check(
                "结果条给出的总条数等于后端全量失败数",
                str(counts["error"]) in bar_text,
                {"bar": bar_text, "backend_error": counts["error"]},
            )
            # 状态名和条数之间必须有可见分隔，否则会渲染成「失败79 条」糊成一串
            check(
                "状态名与条数之间有可见分隔符",
                await page.locator(".pq-filter-sep").count() == 1,
                bar_text,
            )

            err_badges = await page.locator(".pq-item .ui-badge").all_inner_texts()
            err_rows = len(err_badges)
            report["target"]["error_rows_shown"] = err_rows
            check(
                "筛选后列表真的只剩失败任务",
                err_rows > 0 and all(b.strip() == "失败" for b in err_badges),
                {"rows": err_rows, "distinct": sorted({b.strip() for b in err_badges})},
            )
            check(
                "筛选后行数不等于未筛选行数（画面真的有变化）",
                err_rows != before,
                {"before": before, "after": err_rows},
            )

            # 后端对照：直接用接口数一遍，确认前端不是自己在猜
            api_err = await _api(page, "GET", "/api/pipeline/jobs?status=error")
            api_err_rows = len(api_err["data"] or [])
            check(
                "前端展示的失败行数 = 接口返回的失败行数",
                err_rows == api_err_rows,
                {"ui": err_rows, "api": api_err_rows},
            )
            await page.screenshot(path=str(out / "pipeline-02-filter-error.png"), full_page=True)
            await bar.screenshot(path=str(out / "pipeline-02-filter-bar.png"))

            # ---- 再点一次同一张卡 = 取消筛选 ----
            await err_card.click()
            await page.wait_for_timeout(1500)
            check("再点一次当前卡片会取消筛选", await page.locator(".pq-filter-bar").count() == 0, None)
            after_all = await page.locator(".pq-item").count()
            check(
                "取消后列表回到全量",
                after_all == before,
                {"before": before, "after": after_all},
            )
            await page.screenshot(path=str(out / "pipeline-03-filter-cleared.png"), full_page=True)

            # ---- 点「排队中」：换一张卡也要生效 ----
            q_card = page.locator("button.pq-stat", has_text="排队中").first
            await q_card.click()
            await page.wait_for_timeout(1500)
            q_bar_text = await page.locator(".pq-filter-bar").inner_text() if await page.locator(".pq-filter-bar").count() else ""
            check("点「排队中」也会出现结果条", "排队中" in q_bar_text, q_bar_text)
            q_badges = await page.locator(".pq-item .ui-badge").all_inner_texts()
            check(
                "排队中筛选下每行状态都是「排队中」或「执行中」",
                all(b.strip() in ("排队中", "执行中") for b in q_badges),
                sorted({b.strip() for b in q_badges}),
            )
            await page.screenshot(path=str(out / "pipeline-04-filter-queued.png"), full_page=True)
            await page.locator("button.pq-stat", has_text="全部").first.click()
            await page.wait_for_timeout(800)

            # ================= B. 工作分配：留空是真的一个选项 =================
            await page.goto(base + "/#/models", wait_until="networkidle")
            await page.wait_for_timeout(1200)
            await page.locator("button.ui-tab", has_text="工作分配").first.click()
            await page.wait_for_timeout(1200)

            await page.screenshot(path=str(out / "assign-01-overview.png"), full_page=True)

            cards_loc = page.locator("section.assignment-card")
            card_count = await cards_loc.count()
            check("工作分配有四张卡", card_count == 4, {"count": card_count})

            # 每个槽位卡片的标题必须是中文，不能漏出 video_understanding / prefilter 这类裸槽位名
            titles = await page.locator("section.assignment-card h2").all_inner_texts()
            report["target"]["card_titles"] = titles
            check(
                "四张卡标题全是中文（没有裸槽位名）",
                all(any("一" <= ch <= "鿿" for ch in t) for t in titles)
                and not any("_" in t for t in titles),
                titles,
            )

            leave_cards = page.locator("section.assignment-card").filter(has=page.locator(".leave-empty"))
            leave_titles = await leave_cards.locator("h2").all_inner_texts()
            report["target"]["leave_empty_cards"] = leave_titles
            check(
                "只有「视频理解」「初筛」两张卡给出留空选项",
                sorted(leave_titles) == sorted(["视频理解", "初筛（省钱漏斗）"]),
                leave_titles,
            )

            # 「视频理解」的说明文案就是用户点名要改成中文的那句主标题
            vu_card = _card(page, "视频理解")
            vu_hint = (await vu_card.locator(".ui-panel-head .hint").first.inner_text()).strip()
            report["target"]["video_understanding_hint"] = vu_hint
            check(
                "视频理解的说明是中文且点明「看画面 + 结合转录」",
                "画面" in vu_hint and "转录" in vu_hint and "_" not in vu_hint,
                vu_hint,
            )
            await vu_card.screenshot(path=str(out / "assign-02-video-card-before.png"))

            # 记录开跑前的真实配置，收尾要恢复
            before_state = await _assignment(page, "video_understanding")
            report["restore"]["before"] = {
                "primary_model_id": (before_state.get("assignment") or {}).get("primary_model_id"),
                "fallback_model_id": (before_state.get("assignment") or {}).get("fallback_model_id"),
            }
            check(
                "开跑前「视频理解」有主模型（否则留空这一步无从对比）",
                bool(report["restore"]["before"]["primary_model_id"]),
                report["restore"]["before"],
            )

            # ---- 真实点击「留空（不运行）」 ----
            seg = vu_card.locator(".ui-seg")
            check("视频理解卡有「指定模型 / 留空」分段控件", await seg.count() == 1, None)
            leave_btn = seg.locator("button", has_text="留空").first
            use_btn = seg.locator("button", has_text="指定模型").first
            await leave_btn.click()
            await page.wait_for_timeout(600)

            check(
                "点「留空」后该按钮进入选中态",
                "on" in ((await leave_btn.get_attribute("class")) or "").split(),
                await leave_btn.get_attribute("class"),
            )
            note = (await vu_card.locator(".leave-empty-note").inner_text()).strip()
            report["target"]["leave_empty_note"] = note
            check(
                "留空后文案说清「不会报错但也不会有结果」",
                "跳过" in note or "不运行" in note,
                note,
            )
            check("留空后不再显示主模型选择器", await vu_card.locator("label", has_text="主模型").count() == 0, None)
            await vu_card.screenshot(path=str(out / "assign-03-video-card-left-empty.png"))

            # ---- 保存，看后端是否真的变成 null ----
            await vu_card.locator("button.ui-btn.primary", has_text="保存").first.click()
            await page.wait_for_timeout(2000)

            saved = await _assignment(page, "video_understanding")
            saved_row = saved.get("assignment") or {}
            saved_state = saved.get("setup_state") or {}
            check(
                "保存后后端 primary_model_id 真的是 null",
                saved_row.get("primary_model_id") is None,
                saved_row.get("primary_model_id"),
            )
            check(
                "保存后后端承认「可以留空」且「留空会跳过步骤」",
                saved_row.get("can_leave_empty") is True and saved_row.get("empty_skips_steps") is True,
                {"can_leave_empty": saved_row.get("can_leave_empty"), "empty_skips_steps": saved_row.get("empty_skips_steps")},
            )
            check(
                "留空不算漏配：missing_work_types 里没有 video_understanding",
                "video_understanding" not in (saved_state.get("missing_work_types") or []),
                saved_state.get("missing_work_types"),
            )
            check(
                "状态进入 ready_with_skips 并点名 video_understanding",
                saved_state.get("stage") == "ready_with_skips"
                and "video_understanding" in (saved_state.get("skipped_work_types") or []),
                {"stage": saved_state.get("stage"), "skipped": saved_state.get("skipped_work_types")},
            )

            strip = page.locator(".setup-strip")
            strip_text = (await strip.inner_text()).strip() if await strip.count() else ""
            report["target"]["setup_strip"] = strip_text
            check(
                "状态条改口说「已留空、步骤会被跳过」",
                "留空" in strip_text and "跳过" in strip_text,
                strip_text,
            )
            await page.screenshot(path=str(out / "assign-04-ready-with-skips.png"), full_page=True)

            # 卡片右上角徽标不能是红色「未配置」（那不是漏配）
            badge_text = (await vu_card.locator(".ui-panel-head .ui-badge").first.inner_text()).strip()
            report["target"]["badge_after_leave_empty"] = badge_text
            check(
                "徽标显示「已留空」而不是「未配置」",
                "留空" in badge_text and "未配置" not in badge_text,
                badge_text,
            )

            # ---- 清理：把「视频理解」恢复成开跑前的配置 ----
            restore_body = {
                "primary_model_id": report["restore"]["before"]["primary_model_id"],
                "fallback_model_id": report["restore"]["before"]["fallback_model_id"],
            }
            restored = await _api(
                page,
                "PUT",
                "/api/model-access/assignments/video_understanding",
                restore_body,
            )
            report["restore"]["put_status"] = restored["status"]
            back = (await _assignment(page, "video_understanding")).get("assignment") or {}
            report["restore"]["after"] = {
                "primary_model_id": back.get("primary_model_id"),
                "fallback_model_id": back.get("fallback_model_id"),
            }
            check(
                "收尾把视频理解恢复成开跑前的配置",
                back.get("primary_model_id") == restore_body["primary_model_id"]
                and back.get("fallback_model_id") == restore_body["fallback_model_id"],
                report["restore"],
            )
        finally:
            await browser.close()

    (out / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    ok = report["passed"] and not report["page_errors"] and not report["api_5xx"]
    print(json.dumps(
        {
            "passed": report["passed"],
            "page_errors": report["page_errors"],
            "api_5xx": report["api_5xx"],
            "console_error_count": len(report["console_errors"]),
            "failed_checks": [c for c in report["checks"] if not c["ok"]],
            "evidence": str(out),
        },
        ensure_ascii=False,
        indent=2,
    ))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
